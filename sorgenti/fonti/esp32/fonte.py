# ==========================================================================
# FONTE ESP32: la pompa letta dal suo bus da un ESP32, che manda i valori a un server MQTT (conf.json)
# ==========================================================================
# L'ESP manda righe «ora,dispositivo,codice,valore» (valori grezzi), solo quando un valore cambia; in piu' un «battito» al
# minuto finche' la pompa parla. A ogni battito il pannello riscrive i valori fermi, sennò sembrerebbero dati mancanti.
# Il protocollo MQTT lo parla mosquitto_sub: sessione persistente, cosi' il server tiene i messaggi mentre il pannello e' fermo.
# shortcut: mosquitto_sub conferma il messaggio appena lo riceve, quindi un riavvio del pannello mentre smaltisce gli
# arretrati ne puo' perdere qualcuno; se succede, client MQTT interno che conferma solo dopo il salvataggio.

ESP = FONTI["esp32"]
ARRETRATO = 300              # una riga piu' vecchia di cosi' e' un arretrato
MESSAGGI_PER_PASSO = 50      # oltre, si va al giro dopo (il pannello resta reattivo mentre smaltisce gli arretrati)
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


def esp_righe(testo):
    """Le righe valide di un messaggio dati: [(ora, codice, valore grezzo)]. Senza orario (ESP mai sincronizzato) si saltano."""
    out = []
    for riga in testo.splitlines():
        try:
            ora, dispositivo, codice, valore = riga.split(",")
            ora, valore = int(ora), int(valore)
        except ValueError:
            continue
        if ora >= 1_000_000_000 and dispositivo in ESP["indirizzi"]:
            out.append((ora, codice, valore))
    return out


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
        self.arretrati = 0
        self.avviato = None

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
        atexit.register(self.proc.kill)
        self.avviato = time.time()
        try:
            self.proc.wait(timeout=ESP["attesa_avvio"])     # accesso rifiutato o server spento: esce subito
        except subprocess.TimeoutExpired:
            threading.Thread(target=self._leggi, args=(self.proc,), daemon=True, name="mqtt").start()
        else:
            self._leggi(self.proc)
            self._caduto()

    def _leggi(self, proc):
        for riga in proc.stdout:
            self.coda.put(riga)
        self.errori_proc = proc.stderr.read().strip()[-200:]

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
        for _ in range(MESSAGGI_PER_PASSO):
            try:
                argomento, _, esadecimale = self.coda.get_nowait().strip().partition(" ")
                testo = bytes.fromhex(esadecimale).decode("utf-8", "replace")
            except queue.Empty:
                break
            except ValueError:
                continue
            if argomento == ESP["argomenti"]["stato"]:
                cambiati += self._stato_esp(testo.strip())
            elif argomento == ESP["argomenti"]["dati"]:
                cambiati += self._dati(testo)
            elif argomento.startswith(ESP["argomenti"]["testi"].rstrip("#")):
                cambiati += self._testo(argomento.rsplit("/", 1)[1], testo.strip())
        self._controlla_muto()
        if self.arretrati and self.arretrati == prima and self.coda.empty():     # smaltiti: una riga sola
            log.info("ESP32: recuperati %d valori arretrati", self.arretrati)
            self.arretrati = 0
        return cambiati

    def _stato_esp(self, stato):
        if stato not in ("online", "offline"):
            return []
        prima = self.app.db.ultimi_dict().get("pdc.salute")
        if not prima or prima[3] != stato:
            log.info("ESP32: %s", "collegato" if stato == "online" else "non collegato")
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
            return []
        rec = Rec()
        rec.stati[serie] = v
        cambiati = self.app.db.salva(rec, int(time.time()))
        if cambiati:
            log.info("ESP32: la pompa comunica %s = %s (codice %s, byte %s)", serie, v, codice, esadecimale)
        return cambiati

    def _dati(self, testo):
        """Un messaggio: le righe si salvano istante per istante, col loro orario (anche quelle arretrate)."""
        istanti = {}
        for ora, codice, grezzo in esp_righe(testo):
            istanti.setdefault(ora, []).append((codice, grezzo))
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
            if ora < time.time() - ARRETRATO:
                self.arretrati += len(istanti[ora])
            cambiati += self.app.db.salva(rec, ora)
            if battito:
                cambiati += self._riporta(ora)
        return cambiati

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
                    tabella, colonna = ("stati", "valore") if testuale else ("misure", "valore")
                    v = c.execute(f"SELECT {colonna} FROM {tabella} WHERE serie=? AND ts<=? AND ts>=? ORDER BY ts DESC LIMIT 1",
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
        if serie not in ("diag.esp_avvio", "diag.esp_memoria", "pdc.errore"):
            return
        r = self.app.db.ultimi_dict().get(serie)
        prima = None if not r else r[3] if serie == "pdc.errore" else r[2]
        if serie == "diag.esp_avvio" and v != prima:
            log.info("ESP32: avviato (accensione numero %d)", v)
        elif serie == "diag.esp_memoria" and v < ESP["memoria_minima"] and (prima is None or v < prima):
            log.warning("ESP32: memoria libera scesa a %d byte", v)
        elif serie == "pdc.errore" and v != prima and (prima is not None or v != "0"):
            log.warning("ESP32: codice errore della pompa %s", v)

    def _controlla_muto(self):
        """ESP collegato ma nessun battito: la pompa non gli parla (fili del bus)."""
        ult = self.app.db.ultimi_dict()
        collegato = (ult.get("pdc.salute") or (0, 0, 0, ""))[3] == "online"
        battito = (ult.get("diag.esp_bus") or (0, 0))[1]
        muto = collegato and time.time() - max(battito, self.avviato or 0) > ESP["muto_dopo"]
        if muto:
            self.app.eventi.apri("esp_muto", "L'ESP32 e' collegato ma la pompa non gli parla: controlla i fili F1/F2 (oppure e' fermo il server MQTT).", "errore")
        elif collegato:
            self.app.eventi.chiudi("esp_muto")


def _righe_stato_esp(app):
    """Le righe della scheda Stato proprie dell'ESP32: [{et, cls, testo, nota}]."""
    ult, ora = app.db.ultimi_dict(), time.time()

    def quando(ts):
        return datetime.fromtimestamp(ts).strftime("dal %d/%m %H:%M")

    righe = []
    salute = ult.get("pdc.salute")
    if salute:
        with closing(app.db._c()) as c:
            r = c.execute("SELECT MAX(ts) FROM stati WHERE serie='pdc.salute'").fetchone()
        acceso = salute[3] == "online"
        righe.append({"et": "collegamento", "cls": "si" if acceso else "bad", "testo": "Online" if acceso else "Offline", "nota": quando(r[0] or salute[1])})
    else:
        righe.append({"et": "collegamento", "cls": "no", "testo": "mai visto", "nota": ""})
    battito = ult.get("diag.esp_bus")
    fresco = battito and ora - battito[1] <= ESP["muto_dopo"]
    nota = f"ultimo alle {datetime.fromtimestamp(battito[1]).strftime('%H:%M')}" if battito else "mai"
    righe.append({"et": "dati dalla pompa", "cls": "si" if fresco else "bad", "testo": "In arrivo" if fresco else "Fermi", "nota": nota})
    wifi = ult.get("diag.esp_wifi")
    if wifi:
        parola, colore = qualita_wifi(-wifi[2])
        righe.append({"et": "segnale Wi-Fi", "cls": colore, "testo": parola, "nota": f"{wifi[2]:.0f} dBm"})
    return righe


NOMI[ESP["sigla"]] = ESP["nome"]
ESP.update(lettore=ServizioESP, righe_stato=_righe_stato_esp)
