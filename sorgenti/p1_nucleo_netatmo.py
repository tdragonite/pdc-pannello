# Netatmo: token, lettura dello Smarther, webhook e raccolta
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from urllib.parse import urlencode

from p1_nucleo import (
    Giro,
    ErroreAPI,
    ErroreConfig,
    Raccoglitore,
    Rec,
    _num,
    _TokenOAuth,
    classifica,
    http_json,
    indirizzo_pubblico,
    log,
)


class TokenNT(_TokenOAuth):
    def get(self):
        with self.lock:
            n = self.cfg.leggi()["netatmo"]
            for k in ("client_id", "client_secret", "refresh_token"):
                if not n.get(k):
                    raise ErroreConfig(f"Netatmo: manca '{k}' in config.json (sezione netatmo).")
            if (not self.forza and n.get("access_token")
                    and time.time() < float(n.get("expires_at") or 0) - 120):
                return n["access_token"]
            return self._rinnova_oauth(
                "Netatmo", NT_BASE + "/oauth2/token",
                {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                {"grant_type": "refresh_token", "refresh_token": n["refresh_token"],
                 "client_id": n["client_id"], "client_secret": n["client_secret"]},
                "Netatmo: il rinnovo del token e' stato rifiutato. Se hai rigenerato i token dal portale, "
                "copia in config.json quelli NUOVI.", 10800, ("netatmo",))

    def chiama(self, metodo, percorso, dati=None, come_json=False):
        """Chiamata alle API col token; se è il token a non andare si rinnova e si riprova, una volta sola. -> (codice, risposta)"""
        h = {"Accept": "application/json"}
        if come_json and dati is not None:
            h["Content-Type"] = "application/json"
            dati = json.dumps(dati).encode()
        for tentativo in (1, 2):
            h["Authorization"] = "Bearer " + self.get()
            code, js = http_json(metodo, NT_BASE + percorso, dict(h), dati)
            # il refresh token è monouso: un 403 rinnova solo se Netatmo dice che il problema è il token
            if tentativo == 1 and (code == 401 or (code == 403 and "token" in json.dumps(js).lower())):
                self.invalida()
                continue
            return code, js


NT_BASE = "https://api.netatmo.com"
WH_LETTURA_REALE = 15 * 60     # con i webhook attivi lo Smarther si legge "davvero" solo ogni 15 minuti
WH_ATTESA_CONFERMA = 15        # secondi: dopo due eventi di setpoint non ordinabili si rilegge una volta sola
WH_LENTE = ("casa.setpoint", "casa.wifi")   # grandezze "lente" (si risalvano solo se cambiano, vedi DB.salva)


def _scegli(lista, chiave, valore):
    """L'elemento con quella chiave uguale a `valore` (confronto fra testi), altrimenti il primo; None se la lista e' vuota."""
    return next((x for x in lista if str(x.get(chiave)) == valore), lista[0] if lista else None)


def estrai_netatmo(js, room_id, ts):
    rec = Rec()
    home = (js.get("body") or {}).get("home") or {}
    stanza = _scegli(home.get("rooms") or [], "id", str(room_id))
    modulo = _scegli(home.get("modules") or [], "type", "BNS")

    def n(serie, val):
        rec.agg_num(serie, ts, val, serie in WH_LENTE)

    if stanza:
        n("casa.temperatura", stanza.get("therm_measured_temperature"))
        n("casa.umidita", stanza.get("humidity"))
        n("casa.setpoint", stanza.get("therm_setpoint_temperature"))
        rec.agg_stato("info.nt.stanza_id", stanza.get("id"))
        rec.agg_stato("casa.modo", stanza.get("therm_setpoint_mode"))
        if "reachable" in stanza:
            rec.stati["casa.raggiungibile"] = "si" if stanza["reachable"] else "no"
    if modulo:
        if "boiler_status" in modulo:
            n("casa.richiesta_calore", 1.0 if modulo["boiler_status"] else 0.0)
        n("casa.wifi", modulo.get("wifi_strength"))
        rec.agg_stato("info.nt.firmware", modulo.get("firmware_revision"))
        rec.agg_stato("info.nt.id", modulo.get("id"))
        rec.agg_stato("info.nt.tipo", modulo.get("type"))
    rec.agg_stato("info.nt.casa_id", home.get("id"))
    return rec


def _programma_smarther(home, mod):
    """Programma orario dello Smarther da /api/homesdata: {"nome", "fasce": [[minuti da lunedi' 00:00, temperatura], ...]}.
    Senza programma (o in un formato che non conosco) 'fasce' e' vuoto."""
    schede = [s for s in home.get("schedules") or [] if s.get("type", "therm") == "therm"]
    scheda = next((s for s in schede if s.get("selected")), schede[0] if schede else None)
    if not scheda:
        return {"nome": None, "fasce": []}
    stanza = str(mod.get("room_id")) if mod else None
    zone = {}
    for z in scheda.get("zones") or []:
        r = _scegli(z.get("rooms_temp") or [], "room_id", stanza)
        temp = r.get("temp") if r else None
        if temp is None:
            r = _scegli(z.get("rooms") or [], "id", stanza)
            temp = r.get("therm_setpoint_temperature") if r else None
        zone[z.get("id")] = temp
    fasce = []
    for t in sorted(scheda.get("timetable") or [], key=lambda x: x.get("m_offset", 0)):
        temp = zone.get(t.get("zone_id"))
        if temp is not None:
            fasce.append([int(t.get("m_offset", 0)), float(temp)])
    return {"nome": scheda.get("name"), "fasce": fasce}


def estrai_netatmo_casa(js):
    """Dati descrittivi (cambiano di rado) da /api/homesdata: nome del modulo, stanza, data di installazione."""
    rec = Rec()
    homes = (js.get("body") or {}).get("homes") or []
    if not homes:
        return rec
    home = homes[0]
    mod = _scegli(home.get("modules") or [], "type", "BNS")
    s = rec.agg_stato
    s("info.nt.casa", home.get("name"))
    s("info.nt.modo_termico", home.get("therm_mode"))
    s("info.nt.controllo", home.get("temperature_control_mode"))
    try:
        s("info.nt.programma", json.dumps(_programma_smarther(home, mod), ensure_ascii=False))
    except Exception:
        s("info.nt.programma", '{"errore": true}')   # accessorio: la riga dice 'formato non riconosciuto'
    if mod:
        s("info.nt.nome", mod.get("name"))
        s("info.nt.installato", mod.get("setup_date"))
        stanza = next((r for r in home.get("rooms") or [] if str(r.get("id")) == str(mod.get("room_id"))), None)
        if stanza:
            s("info.nt.stanza", stanza.get("name"))
    return rec


class WebhookNT(Giro):
    """Webhook Netatmo: registra il nostro indirizzo pubblico e controlla ogni due minuti che ci resti.
    Se qualcosa non va (indirizzo mancante, registrazione persa, dati che non tornano) il pannello fa come prima: legge lo Smarther
    a intervalli. Il silenzio di Netatmo NON e' un problema (gli eventi arrivano solo quando qualcosa cambia): a controllare i dati
    resta sempre la lettura vera ogni 15 minuti."""

    def __init__(self, app, servizio):
        super().__init__("webhook-nt", app)
        self.srv = servizio
        self.registrato = False     # trovato nell'elenco di Netatmo all'ultimo controllo
        self.ultimo_ok = 0          # ora dell'ultimo controllo riuscito
        self.sospeso_fino = self.sospeso_dal = 0
        self.motivo = "in avvio"
        self.guasto_dal = None      # da quando non va pur dovendo andare (solo per l'avviso)
        self.ricevuti = self.rifiutati = 0
        self.ult_evento = 0

    # ---- stato
    def attivo(self):
        t = time.time()
        return self.registrato and t >= self.sospeso_fino and t - self.ultimo_ok < 300

    def sospendi(self, secondi, motivo):
        self.sospeso_dal = time.time()
        self.sospeso_fino = self.sospeso_dal + secondi
        self.motivo = motivo
        self.guasto_dal = self.guasto_dal or time.time()
        log.warning("Webhook Netatmo sospesi per %d minuti: %s", secondi // 60, motivo)

    def stato(self):
        return {"attivo": self.attivo(), "motivo": "" if self.attivo() else self.motivo, "ricevuti": self.ricevuti,
                "rifiutati": self.rifiutati, "ultimo_evento": int(self.ult_evento) or None}

    def _cfg(self):
        return self.app.cfg.leggi()["netatmo"]

    def segreto(self):
        s = self._cfg().get("webhook_segreto") or ""
        if len(s) < 20:
            s = secrets.token_urlsafe(24)
            self.app.cfg.aggiorna(lambda raw: raw.setdefault("netatmo", {}).update(webhook_segreto=s))
        return s

    # ---- ricezione (chiamata dal server web)
    def ricevi(self, grezzo, firma):
        """Un messaggio di Netatmo. -> codice HTTP. Non solleva mai eccezioni."""
        try:
            corpo = json.loads(grezzo.decode("utf-8"))
            if not isinstance(corpo, dict):
                return 400
            if corpo.get("push_type") == "webhook_activation":    # messaggio di prova alla registrazione: senza dati
                return 200
            chiave = (self._cfg().get("client_secret") or "").encode()
            atteso = hmac.new(chiave, grezzo, hashlib.sha256).hexdigest()
            if not chiave or not firma or not hmac.compare_digest(atteso, firma.strip().lower()):
                self.rifiutati += 1
                return 401
            self.ricevuti += 1
            self.ult_evento = time.time()
            self.srv.applica_evento(corpo)
            return 200
        except (ValueError, UnicodeDecodeError):
            return 400
        except Exception:
            log.exception("webhook Netatmo: errore nel trattare un messaggio")
            return 200      # il messaggio e' arrivato: non serve che Netatmo lo ripeta

    # ---- registrazione
    def _api(self, metodo, corpo=None):
        code, js = self.app.token_nt.chiama(metodo, "/webhooks/v1/", corpo, come_json=True)
        if code >= 400:
            raise classifica("Netatmo", code, js)
        return js

    def _fuori(self, motivo, guasto=False):
        self.registrato = False
        self.motivo = motivo
        self.guasto_dal = (self.guasto_dal or time.time()) if guasto else None
        self._avviso()

    def _avviso(self):
        ev = self.app.eventi
        if self.guasto_dal and time.time() - self.guasto_dal > 600:
            ev.apri("nt_webhook", "I webhook Netatmo non funzionano (" + self.motivo + "): il pannello legge lo Smarther a intervalli, "
                    "come prima. Niente di grave.", "avviso")
        elif not self.guasto_dal:
            ev.chiudi("nt_webhook")

    def controlla(self):
        n = self._cfg()
        if not n.get("webhook_attivo", True):
            return self._fuori("spenti nelle impostazioni")
        base = indirizzo_pubblico(self.app.cfg.leggi())
        if not base:
            return self._fuori("manca generale.indirizzo_pubblico (https://...) in config.json")
        url = f"{base}/nt/{self.segreto()}"
        testo = json.dumps(self._api("GET"))
        if url not in testo:
            altri = re.findall(r"https?://[^\s\"'\\]+", testo)
            nostri = [u for u in altri if u.startswith(base + "/nt/")]
            if [u for u in altri if u not in nostri]:
                return self._fuori("su Netatmo c'e' gia' un altro webhook (non lo tocco)", guasto=True)
            if nostri:       # il nostro, ma con un segreto vecchio: Netatmo ne ammette uno solo per account
                self._api("DELETE")
            self._api("POST", {"url": url})
            if url not in json.dumps(self._api("GET")):
                return self._fuori("Netatmo non conferma la registrazione", guasto=True)
            log.info("Webhook Netatmo registrato")
        elif not self.registrato:   # primo controllo dopo l'avvio, o ritorno dopo un problema
            log.info("Webhook Netatmo: iscrizione già presente")
        self.registrato, self.ultimo_ok = True, time.time()
        if time.time() >= self.sospeso_fino:
            self.motivo, self.guasto_dal = "", None
        else:
            self.guasto_dal = self.guasto_dal or self.sospeso_dal
        self._avviso()

    partenza_s = 20      # lascia partire prima la lettura normale

    def lavoro(self):
        try:
            self.controlla()
        except ErroreConfig as e:
            self._fuori(str(e))
        except ErroreAPI as e:
            self._fuori("Netatmo non risponde (" + e.messaggio + ")", guasto=True)
        except Exception:
            log.exception("webhook Netatmo: errore nel controllo")
            self._fuori("errore interno", guasto=True)
        return 120           # attivo() vale 300 s dall'ultimo controllo: ogni 2 minuti basta e avanza


class ServizioNT(Raccoglitore):
    def __init__(self, app):
        super().__init__(app, "nt")
        self.ult_info = 0          # ultima lettura della modalita' della casa (homesdata)
        self.mem = None            # lo Smarther "in memoria": {"num": {serie: valore}, "stati": {serie: testo}}, dopo una lettura vera
        self.mem_lock = threading.Lock()
        self.ult_reale = 0         # ora dell'ultima lettura vera di homestatus
        self.seq = {"room": None, "mod": None}   # ultimo numero di sequenza visto negli eventi
        self.setp_chiave = (None, 0)             # (sequenza, orario d'inizio) dell'ultimo evento di setpoint applicato
        self.forza_reale = False
        self.divergenze = 0
        self._timer = None
        self.wh = WebhookNT(app, self)
        self.wh.fermo = self.fermo

    def start(self):
        super().start()
        if not self.app.demo:
            self.wh.start()

    def intervallo(self):
        return max(60, int(self.app.cfg.leggi()["generale"]["intervallo_netatmo_secondi"]))

    def _get(self, path, params=None):
        code, js = self.app.token_nt.chiama("GET", path + ("?" + urlencode(params) if params else ""))
        if code >= 400 or (isinstance(js, dict) and "error" in js):
            raise classifica("Netatmo", max(code, 400), js)
        return js

    def passo(self):
        cfg = self.app.cfg.leggi()["netatmo"]
        ts = int(time.time())
        # webhook attivi e lettura vera recente: si salva lo stato tenuto in memoria (aggiornato dagli eventi), senza chiamare Netatmo
        if (self.mem is not None and not self.forza_reale and self.wh.attivo() and ts - self.ult_reale < WH_LETTURA_REALE):
            return self._salva_da_memoria(ts)
        forzata, self.forza_reale = self.forza_reale, False
        home = cfg.get("home_id")
        if not home:
            homes = (self._get("/api/homesdata").get("body") or {}).get("homes") or []
            if not homes:
                raise ErroreConfig("Netatmo: nessuna casa trovata: al token mancano gli scope dello Smarther.")
            home = homes[0]["id"]
            self.app.cfg.aggiorna(lambda raw: raw.setdefault("netatmo", {}).update(home_id=home))
        js = self._get("/api/homestatus", {"home_id": home})
        ts = int(time.time())
        in_wh = self.wh.attivo()
        if ts - self.ult_info > (WH_LETTURA_REALE - 60 if in_wh else 120):  # la modalita' della casa (hg = spento) sta solo in homesdata
            self.ult_info = ts
            try:
                self.app.db.salva(estrai_netatmo_casa(self._get("/api/homesdata")), ts)
            except ErroreAPI:
                pass  # accessorio: se fallisce non e' un problema
        rec = estrai_netatmo(js, cfg.get("room_id"), ts)
        if not rec.num and not rec.stati:
            raise ErroreAPI("richiesta", 200, "Netatmo: risposta senza dati dello Smarther")
        cambiati = self.app.db.salva(rec, ts)
        self._sincronizza(rec, js, ts, in_wh and not forzata)   # la lettura di conferma non conta come 'divergenza'
        return cambiati

    # ---- stato in memoria
    def _sincronizza(self, rec, js, ts, in_wh):
        """Dopo una lettura vera: confronta con la memoria (se i webhook erano attivi) e la rimette a zero."""
        nuovo = {"num": {s: v for s, _t, v, _l in rec.num}, "stati": dict(rec.stati)}
        with self.mem_lock:
            if in_wh and self.mem is not None and time.time() - self.wh.ult_evento > 30:
                mem = self.mem["num"]
                diverso = [s for s, v in nuovo["num"].items() if s != "casa.wifi"
                           and (mem.get(s) is None or abs(mem[s] - v) > (0.5 if s == "casa.umidita" else 0.05))]
                if self.mem["stati"].get("casa.modo") != nuovo["stati"].get("casa.modo"):
                    diverso.append("casa.modo")
                self.divergenze = self.divergenze + 1 if diverso else 0
                if diverso:
                    log.warning("Webhook Netatmo: la lettura vera non coincide con gli eventi (%s)", ", ".join(diverso))
                if self.divergenze >= 2:
                    self.divergenze = 0
                    self.wh.sospendi(3600, "i dati dei webhook non coincidevano con la lettura vera")
            self.mem, self.ult_reale = nuovo, ts
            home = (js.get("body") or {}).get("home") or {}
            st = next((r.get("therm_setpoint_start_time") for r in home.get("rooms") or []
                       if str(r.get("id")) == str(nuovo["stati"].get("info.nt.stanza_id"))), None)
            if isinstance(st, int) and (self.setp_chiave[1] or 0) < st:
                self.setp_chiave = (self.setp_chiave[0], st)

    def _salva_da_memoria(self, ts):
        rec = Rec()
        with self.mem_lock:
            for s, v in self.mem["num"].items():
                rec.agg_num(s, ts, v, s in WH_LENTE)
            for k in ("casa.modo", "casa.raggiungibile"):
                if k in self.mem["stati"]:
                    rec.stati[k] = self.mem["stati"][k]
        return self.app.db.salva(rec, ts)

    @staticmethod
    def _ordine(seq, inizio, cur):
        """Confronta un evento di setpoint con l'ultimo applicato: 'nuovo', 'vecchio', 'uguale' o 'conflitto'
        (sequenza e orario d'inizio che non si accordano). cur = (sequenza, orario d'inizio)."""
        cs, ci = cur
        if seq is not None and cs is not None and seq != cs:
            if seq > cs:
                return "nuovo"
            return "conflitto" if (inizio is not None and ci is not None and inizio > ci) else "vecchio"
        if inizio is None or ci is None:
            return "uguale" if seq is not None and seq == cs else "nuovo"
        return "nuovo" if inizio > ci else "vecchio" if inizio < ci else "uguale"

    def _evento_stanza(self, r, cambia, rec):
        """La stanza dello Smarther in un evento. -> True se due setpoint non si possono ordinare."""
        stati, num, ambiguo = self.mem["stati"], self.mem["num"], False
        seq = r.get("sequence_id") if isinstance(r.get("sequence_id"), int) else None
        vecchio = seq is not None and self.seq["room"] is not None and seq < self.seq["room"]
        if not vecchio:
            cambia("casa.temperatura", r.get("therm_measured_temperature"))
            cambia("casa.umidita", r.get("humidity"))
        if "therm_setpoint_temperature" in r or "therm_setpoint_mode" in r:
            inizio = r.get("therm_setpoint_start_time")
            inizio = inizio if isinstance(inizio, int) else None
            ordine = self._ordine(seq, inizio, self.setp_chiave) if (seq is not None or inizio is not None) else "nuovo"
            if ordine != "vecchio":
                nuovo_sp = _num(r.get("therm_setpoint_temperature"))
                if ordine == "conflitto" or (ordine == "uguale" and nuovo_sp is not None and num.get("casa.setpoint") not in (None, nuovo_sp)):
                    ambiguo = True
                cambia("casa.setpoint", nuovo_sp)
                modo = r.get("therm_setpoint_mode")
                if modo and stati.get("casa.modo") != str(modo):
                    stati["casa.modo"] = rec.stati["casa.modo"] = str(modo)
                if ordine != "uguale" or self.setp_chiave == (None, 0):
                    self.setp_chiave = (seq if seq is not None else self.setp_chiave[0], inizio if inizio is not None else self.setp_chiave[1])
        if seq is not None and (self.seq["room"] is None or seq > self.seq["room"]):
            self.seq["room"] = seq
        return ambiguo

    def _evento_modulo(self, m, cambia):
        seq = m.get("sequence_id") if isinstance(m.get("sequence_id"), int) else None
        if seq is not None and self.seq["mod"] is not None and seq < self.seq["mod"]:
            return
        if "boiler_status" in m:
            cambia("casa.richiesta_calore", 1.0 if m["boiler_status"] else 0.0)
        cambia("casa.wifi", m.get("wifi_strength"))
        if seq is not None:
            self.seq["mod"] = seq

    def applica_evento(self, corpo, ts=None):
        """Un evento dei webhook: aggiorna la memoria, scrive subito sul database i valori cambiati e avvisa le pagine aperte.
        Eventi piu' vecchi di quello gia' visto (arrivano a volte alla rovescia) si ignorano. Due eventi di setpoint che non
        si riescono a ordinare (stessa sequenza e stesso secondo d'inizio, valori diversi: due tocchi rapidi sull'app)
        si applicano nell'ordine d'arrivo e, una volta sola, poco dopo si rilegge Netatmo per sapere chi ha ragione."""
        ts = ts or int(time.time())
        home = (corpo.get("extra_params") or {}).get("home")
        if not isinstance(home, dict):
            return []
        rec, ambiguo = Rec(), False
        with self.mem_lock:
            if self.mem is None:
                return []           # nessuna lettura vera ancora: si parte da quella
            num, stati = self.mem["num"], self.mem["stati"]
            rid, mid = stati.get("info.nt.stanza_id"), stati.get("info.nt.id")

            def cambia(serie, val):
                val = _num(val)
                if val is not None and num.get(serie) != val:
                    num[serie] = val
                    rec.agg_num(serie, ts, val, serie in WH_LENTE)

            for r in home.get("rooms") or []:
                if isinstance(r, dict) and (not rid or str(r.get("id")) == str(rid)):
                    ambiguo |= self._evento_stanza(r, cambia, rec)
            for m in home.get("modules") or []:
                if isinstance(m, dict) and (m.get("id") == mid if mid else m.get("type") == "BNS"):
                    self._evento_modulo(m, cambia)
        cambiati = self.app.db.salva(rec, ts) if (rec.num or rec.stati) else []
        if cambiati:
            self.app.notifica(cambiati)
        if ambiguo:
            self._pianifica_lettura(WH_ATTESA_CONFERMA)
        return cambiati

    def _pianifica_lettura(self, secondi):
        with self.mem_lock:
            if self._timer is not None:
                return          # una lettura e' gia' in programma: basta quella
            self._timer = threading.Timer(secondi, self._lettura_forzata)
            self._timer.daemon = True
            self._timer.start()

    def _lettura_forzata(self):
        self._timer = None
        self.forza_reale = True
        self.sveglia.set()
