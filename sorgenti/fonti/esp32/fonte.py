# ==========================================================================
# FONTE ESP32: la pompa letta dal suo bus da un ESP32, che manda i valori a un server MQTT (conf.json)
# ==========================================================================
# L'ESP manda righe «ora,dispositivo,codice,valore» (valori grezzi), solo quando un valore cambia; in piu' un «battito» al
# minuto finche' la pompa parla. A ogni battito il pannello riscrive i valori fermi, sennò sembrerebbero dati mancanti.
# Il protocollo MQTT lo parla mosquitto_sub: sessione persistente, cosi' il server tiene i messaggi mentre il pannello e' fermo.
# shortcut: mosquitto_sub conferma il messaggio appena lo riceve, quindi un riavvio del pannello mentre smaltisce gli
# arretrati ne puo' perdere qualcuno; se succede, client MQTT interno che conferma solo dopo il salvataggio.

import atexit
import os
import queue
import subprocess
import threading
import time
from contextlib import closing
from datetime import datetime

from p1_nucleo import (
    FUNZIONI,
    hhmm,
    FONTI,
    NOMI,
    ErroreAPI,
    ErroreConfig,
    Raccoglitore,
    Rec,
    log,
)
from p7_dispositivi import qualita_wifi

ESP = FONTI["esp32"]
ARRETRATO = 300              # una riga piu' vecchia di cosi' e' un arretrato
MESSAGGI_PER_PASSO = 50      # oltre, si va al giro dopo (il pannello resta reattivo mentre smaltisce gli arretrati)
FUTURO = 120                 # tolleranza fra l'orologio dell'ESP e quello del pannello
WIFI_DEBOLE = -75            # dBm
_SERIE_ESP = [s for c in ESP["codici"].values() for s in ([c["serie"]] if isinstance(c["serie"], str) else c["serie"])
              if not s.startswith("diag.")]


def esp_converti(codice, grezzo):
    """(serie, valore) per ogni serie del codice: valore e' un numero, oppure un testo per gli stati e le FSV."""
    c = ESP["codici"].get(codice)
    if not c or grezzo > c.get("massimo", grezzo):
        return []
    v = grezzo - 65536 if c.get("segno") and 32767 < grezzo <= 65535 else grezzo
    v = round(v * c.get("scala", 1), 3)
    serie = [c["serie"]] if isinstance(c["serie"], str) else c["serie"]
    if "valori" in c:
        return [(s, c["valori"].get(str(grezzo), str(grezzo))) for s in serie]
    return [(s, f"{v:g}" if s.startswith("fsv.") else float(v)) for s in serie]


def esp_righe(testo, scarta=lambda motivo, riga: None):
    """Le righe valide di un messaggio dati: [(ora, dispositivo, codice, valore grezzo)]; le altre vanno a `scarta`."""
    out = []
    for riga in testo.splitlines():
        try:
            ora, dispositivo, codice, valore = riga.split(",")
            ora, valore = int(ora), int(valore)
        except ValueError:
            scarta("riga non leggibile", riga)
            continue
        if ora < 1_000_000_000:
            scarta("riga senza orario (ESP mai sincronizzato)", riga)
        elif dispositivo not in ESP["indirizzi"]:
            scarta(f"dispositivo sconosciuto {dispositivo}", riga)
        else:
            out.append((ora, dispositivo, codice, valore))
    return out


def _quando(ts):
    return datetime.fromtimestamp(ts).strftime("%d/%m %H:%M:%S")


class Diario:
    """Le righe «ESP32 diario» del registro: di ogni caso la prima subito, le ripetizioni contate e riassunte ogni ora."""

    def __init__(self):
        self.acceso, self.casi, self.dal = True, {}, time.time()

    def nota(self, caso, dettaglio=""):
        if not self.acceso:
            return
        if caso in self.casi:
            self.casi[caso] = [self.casi[caso][0] + 1, dettaglio]
        else:
            self.casi[caso] = [0, dettaglio]
            log.info("ESP32 diario: %s%s", caso, f": {dettaglio}" if dettaglio else "")

    def riassunto(self):
        if time.time() - self.dal < 3600:
            return
        for caso, (volte, ultimo) in self.casi.items():
            if volte:
                log.info("ESP32 diario: %s: altre %d volte nell'ultima ora%s", caso, volte, f" (ultima: {ultimo})" if ultimo else "")
        self.casi, self.dal = {}, time.time()


def esp_testo(esadecimale):
    """Il testo di un messaggio a struttura: caratteri leggibili senza riempitivi, altrimenti i byte come sono."""
    try:
        grezzo = bytes.fromhex(esadecimale)
    except ValueError:
        return ""
    pulito = grezzo.strip(b"\x00\xff ")
    return pulito.decode("ascii") if pulito and all(32 <= b < 127 for b in pulito) else grezzo.hex().upper()


class ServizioESP(Raccoglitore):
    def __init__(self, app):
        super().__init__(app, ESP["sigla"])
        self.proc, self.errori_proc = None, ""
        self.coda = queue.Queue(maxsize=2000)
        self.arretrati, self.giro = 0, None      # giro: [prima ora, ultima ora, ritardo massimo, inizio] degli arretrati
        self.avviato = None
        self.diario = Diario()
        atexit.register(lambda: self.proc and self.proc.kill())
        self.viste, self.unita = {}, {}          # (codice, dispositivo) -> ultima (ora, valore); codice -> dispositivi che lo mandano
        self.ultima_ora, self.ultimo_battito = 0, None

    def intervallo(self):
        return 1 if not self.coda.empty() else 5

    # ----- collegamento -----
    def _apri(self):
        c = self.app.cfg.leggi()["esp32"]
        cartella = self.app.base / "dati" / "mqtt"
        cartella.mkdir(parents=True, exist_ok=True)
        opzioni = cartella / "mosquitto_sub"     # la password sta in un file riservato, non nella riga di comando
        opzioni.touch(mode=0o600)
        opzioni.write_text(f"-u {c['utente']}\n-P {c['password']}\n" if c["password"] else "", encoding="utf-8")
        comando = [ESP["comando"], "-h", str(c["host"]), "-p", str(c["porta"]), "-i", "pdcpannello", "-c", "-q", "1", "-F", "%t %x"]
        for argomento in ESP["argomenti"].values():
            comando += ["-t", argomento]
        try:
            self.proc = subprocess.Popen(comando, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                         env=dict(os.environ, XDG_CONFIG_HOME=str(cartella)))
        except OSError as e:
            raise ErroreConfig(f"Non trovo {ESP['comando']} (pacchetto mosquitto-clients): {e}") from e
        self.avviato, self.errori_proc = time.time(), ""
        errori = threading.Thread(target=self._leggi_errori, args=(self.proc,), daemon=True, name="mqtt-errori")
        errori.start()     # se nessuno li legge, mosquitto_sub si blocca quando il tubo e' pieno
        try:
            self.proc.wait(timeout=ESP["attesa_avvio"])     # accesso rifiutato o server spento: esce subito
        except subprocess.TimeoutExpired:
            self.diario.nota("collegato al server MQTT", f"{c['host']}:{c['porta']}")
            threading.Thread(target=self._leggi, args=(self.proc,), daemon=True, name="mqtt").start()
        else:
            self._leggi(self.proc)
            errori.join(2)
            self._caduto()

    def _leggi(self, proc):
        for riga in proc.stdout:
            self.coda.put(riga)

    def _leggi_errori(self, proc):
        for riga in proc.stderr:
            self.errori_proc = (self.errori_proc + "\n" + riga).strip()[-200:]

    def _caduto(self):
        motivo, self.proc = self.errori_proc or f"uscito con codice {self.proc.returncode}", None
        tipo = "auth" if "not authorised" in motivo.lower() or "password" in motivo.lower() else "rete"
        raise ErroreAPI(tipo, 0, f"Server MQTT{' non raggiungibile' if tipo == 'rete' else ''}: {motivo}")     # mosquitto_sub a server spento dice solo «Bad file descriptor»

    def _controlla_collegamento(self):
        if self.proc is None:
            self._apri()
        elif self.proc.poll() is not None and self.coda.empty():
            self._caduto()

    # ----- dati -----
    def passo(self):
        self._controlla_collegamento()
        cambiati, prima = [], self.arretrati
        self.diario.acceso = self.app.cfg.leggi()["esp32"]["diario"]
        if self.coda.full():
            self.diario.nota("coda dei messaggi piena: il pannello non sta dietro al server")
        for _ in range(MESSAGGI_PER_PASSO):
            try:
                argomento, _, esadecimale = self.coda.get_nowait().strip().partition(" ")
                testo = bytes.fromhex(esadecimale).decode("utf-8", "replace")
            except queue.Empty:
                break
            except ValueError:
                self.diario.nota("messaggio non decodificabile")
                continue
            if argomento == ESP["argomenti"]["stato"]:
                cambiati += self._stato_esp(testo.strip())
            elif argomento == ESP["argomenti"]["dati"]:
                cambiati += self._dati(testo)
            elif argomento.startswith(ESP["argomenti"]["testi"].rstrip("#")):
                cambiati += self._testo(argomento.rsplit("/", 1)[1], testo.strip())
        self._controlla_muto()
        if self.arretrati and self.arretrati == prima and self.coda.empty():     # smaltiti: una riga sola
            dal, al, ritardo, inizio = self.giro
            log.info("ESP32: recuperati %d valori arretrati (dal %s al %s, in ritardo fino a %d min, arrivati in %d s)",
                     self.arretrati, _quando(dal), _quando(al), ritardo // 60, time.time() - inizio)
            self.arretrati, self.giro = 0, None
        self.diario.riassunto()
        return cambiati

    def _stato_esp(self, stato):
        if stato not in ("online", "offline"):
            self.diario.nota("stato imprevisto", stato[:80])
            return []
        prima = self.app.db.ultimi_dict().get("pdc.salute")
        if not prima or prima[3] != stato:
            log.info("ESP32: %s", "collegato" if stato == "online" else "non collegato")
        if prima and prima[3] == "offline" and stato == "online":
            self.diario.nota("ESP di nuovo collegato", f"era scollegato da {int(time.time() - prima[1]) // 60} min")
        rec = Rec()
        rec.stati["pdc.salute"] = stato
        if stato == "offline":
            self.app.eventi.apri("esp_offline", "L'ESP32 non e' collegato (corrente, Wi-Fi o rete di casa).", "errore")
        else:
            self.app.eventi.chiudi("esp_offline")
        return self.app.db.salva(rec, int(time.time()))

    def _testo(self, codice, esadecimale):
        serie, v = ESP["testi"].get(codice), esp_testo(esadecimale)
        if not serie or not v:
            self.diario.nota(f"testo della pompa con codice sconosciuto o vuoto ({codice})", esadecimale[:80])
            return []
        if v == esadecimale.strip().upper():
            self.diario.nota(f"testo della pompa non leggibile ({codice})", v[:80])
        rec = Rec()
        rec.stati[serie] = v
        cambiati = self.app.db.salva(rec, int(time.time()))
        if cambiati:
            log.info("ESP32: la pompa comunica %s = %s (codice %s, byte %s)", serie, v, codice, esadecimale)
        return cambiati

    def _dati(self, testo):
        """Un messaggio: le righe si salvano istante per istante, col loro orario (anche quelle arretrate)."""
        istanti = {}
        righe = esp_righe(testo, self.diario.nota)
        if not righe:
            self.diario.nota("messaggio dati senza righe valide", testo[:80])
        for ora, dispositivo, codice, grezzo in righe:
            istanti.setdefault(ora, []).append((codice, grezzo))
            self._controlla_riga(ora, dispositivo, codice, grezzo)
        cambiati = []
        for ora in sorted(istanti):
            rec, battito = Rec(), False
            for codice, grezzo in istanti[ora]:
                battito = battito or codice == ESP["battito"]
                for serie, v in esp_converti(codice, grezzo):
                    self._annota(serie, v)
                    if isinstance(v, str):
                        rec.stati[serie] = v
                    else:
                        rec.agg_num(serie, ora, v)
            self._controlla_tempo(ora, battito)
            ritardo = time.time() - ora
            if ritardo > ARRETRATO:
                self.arretrati += len(istanti[ora])
                dal, al, massimo, inizio = self.giro or (ora, ora, ritardo, time.time())
                self.giro = [min(dal, ora), max(al, ora), max(massimo, ritardo), inizio]
            cambiati += self.app.db.salva(rec, ora)
            if battito:
                cambiati += self._riporta(ora)
        return cambiati

    def _controlla_riga(self, ora, dispositivo, codice, grezzo):
        c = ESP["codici"].get(codice)
        if not c:
            self.diario.nota(f"codice sconosciuto {codice}", f"dispositivo {dispositivo}, valore {grezzo}")
            return
        if grezzo > c.get("massimo", grezzo):
            self.diario.nota(f"valore oltre il limite, scartato ({codice})", str(grezzo))
        unita = self.unita.setdefault(codice, set())
        unita.add(dispositivo)
        if len(unita) > 1:
            self.diario.nota(f"il codice {codice} arriva da due unita'", ", ".join(sorted(unita)))
        prima = self.viste.get((codice, dispositivo))
        if prima and prima[0] == ora:
            self.diario.nota("riga doppia" if prima[1] == grezzo else "due valori diversi per lo stesso istante",
                             f"codice {codice} alle {_quando(ora)}: {prima[1]} e {grezzo}")
        self.viste[(codice, dispositivo)] = (ora, grezzo)

    def _controlla_tempo(self, ora, battito):
        """Ordine, orologio e buchi: l'ESP manda tutto in ordine di tempo, anche gli arretrati."""
        if ora > time.time() + FUTURO:
            self.diario.nota("orario nel futuro", _quando(ora))
        if ora < self.ultima_ora:
            self.diario.nota("righe fuori ordine", f"del {_quando(ora)} dopo quelle del {_quando(self.ultima_ora)}")
        self.ultima_ora = max(self.ultima_ora, ora)
        if not battito:
            return
        if self.ultimo_battito is None:
            r = self.app.db.ultimi_dict().get("diag.esp_bus")
            self.ultimo_battito = r[1] if r else ora
        if ora - self.ultimo_battito > ESP["muto_dopo"]:
            self.diario.nota("buco nei dati della pompa",
                             f"dal {_quando(self.ultimo_battito)} al {_quando(ora)} ({(ora - self.ultimo_battito) // 60} min)")
        self.ultimo_battito = max(self.ultimo_battito, ora)

    def _riporta(self, ora):
        """Al battito: i valori fermi si riscrivono all'istante `ora` (l'ultimo noto fino ad allora)."""
        db, rec, dal = self.app.db, Rec(), self.app.db.cambio_fonte()
        with closing(db._c()) as c:
            for serie in _SERIE_ESP:
                r = c.execute("SELECT ts, num, txt FROM ultimo WHERE serie=?", (serie,)).fetchone()
                if not r or r[0] < dal or r[0] == ora:
                    continue
                testuale = r[1] is None
                if r[0] > ora:       # arretrato: serve il valore di allora, non quello di adesso
                    v = c.execute(f"SELECT valore FROM {'stati' if testuale else 'misure'} WHERE serie=? AND ts<=? AND ts>=? ORDER BY ts DESC LIMIT 1",
                                  (serie, ora, dal)).fetchone()
                    if not v:
                        continue
                    v = v[0]
                else:
                    v = r[2] if testuale else r[1]
                if testuale:
                    rec.stati[serie] = v
                else:
                    rec.agg_num(serie, ora, v)
        return db.salva(rec, ora)

    def _annota(self, serie, v):
        """Le righe del registro per le cose che interessano: riavvii, memoria, errori della pompa."""
        if serie not in ("diag.esp_avvio", "diag.esp_memoria", "diag.esp_attesa", "diag.esp_persi", "diag.esp_wifi", "pdc.errore"):
            return
        r = self.app.db.ultimi_dict().get(serie)
        prima = None if not r else r.testo if serie == "pdc.errore" else r.num
        if serie == "diag.esp_persi" and v and v != prima:      # dati persi davvero: si scrive anche col diario spento
            log.warning("ESP32: memoria piena, %d righe sovrascritte prima di arrivare", v)
        elif serie == "diag.esp_attesa" and bool(v) != bool(prima):
            self.diario.nota("l'ESP ha righe da parte in memoria" if v else "memoria dell'ESP svuotata", f"{v:.0f} righe" if v else "")
        elif serie == "diag.esp_wifi" and v < WIFI_DEBOLE:
            self.diario.nota("segnale Wi-Fi debole", f"{v:.0f} dBm")
        elif serie == "diag.esp_memoria" and v >= ESP["memoria_minima"] and prima is not None and v < prima:
            self.diario.nota("nuovo minimo di memoria libera dell'ESP", f"{v:.0f} byte")
        elif serie == "diag.esp_avvio" and v != prima:
            log.info("ESP32: avviato (accensione numero %d)", v)
        elif serie == "diag.esp_memoria" and v < ESP["memoria_minima"] and (prima is None or v < prima):
            log.warning("ESP32: memoria libera scesa a %d byte", v)
        elif serie == "pdc.errore" and v != prima and (prima is not None or v != "0"):
            log.warning("ESP32: codice errore della pompa %s", v)

    def _controlla_muto(self):
        """ESP collegato ma nessun battito: la pompa non gli parla (fili del bus)."""
        ult = self.app.db.ultimi_dict()
        collegato = _collegato(ult)
        battito = (ult.get("diag.esp_bus") or (0, 0))[1]
        muto = collegato and time.time() - max(battito, self.avviato or 0) > ESP["muto_dopo"]
        if muto:
            self.app.eventi.apri("esp_muto", "L'ESP32 e' collegato ma la pompa non gli parla: controlla i fili F1/F2 (oppure e' fermo il server MQTT).", "errore")
        elif collegato:
            self.app.eventi.chiudi("esp_muto")


def _collegato(ult):
    return (ult.get("pdc.salute") or (0, 0, 0, ""))[3] == "online"


def _righe_stato_esp(app):
    """Le righe della scheda Stato proprie dell'ESP32: [{et, cls, testo, nota}]."""
    ult, ora = app.db.ultimi_dict(), time.time()

    def quando(ts):
        return datetime.fromtimestamp(ts).strftime("dal %d/%m %H:%M")

    righe = []
    salute = ult.get("pdc.salute")
    if salute:
        r = app.db.uno("SELECT MAX(ts) FROM stati WHERE serie='pdc.salute'")
        acceso = _collegato(ult)
        righe.append({"et": "collegamento", "cls": "si" if acceso else "bad", "testo": "Online" if acceso else "Offline", "nota": quando(r[0] or salute[1])})
    else:
        righe.append({"et": "collegamento", "cls": "no", "testo": "mai visto", "nota": ""})
    battito = ult.get("diag.esp_bus")
    fresco = battito and ora - battito[1] <= ESP["muto_dopo"]
    nota = f"ultimo alle {hhmm(battito[1])}" if battito else "mai"
    righe.append({"et": "dati dalla pompa", "cls": "si" if fresco else "bad", "testo": "In arrivo" if fresco else "Fermi", "nota": nota})
    wifi = ult.get("diag.esp_wifi")
    if wifi:
        parola, colore = qualita_wifi(-wifi[2])
        righe.append({"et": "segnale Wi-Fi", "cls": colore, "testo": parola, "nota": f"{wifi[2]:.0f} dBm"})
    return righe


NOMI[ESP["sigla"]] = ESP["nome"]
FUNZIONI["esp32"] = {"lettore": ServizioESP, "righe_stato": _righe_stato_esp}
