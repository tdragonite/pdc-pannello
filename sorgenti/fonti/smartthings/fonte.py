# ==========================================================================
# FONTE SMARTTHINGS: tutto cio' che serve per leggere e comandare la pompa dal cloud Samsung
# ==========================================================================
# I dati (mappatura delle serie, codici dei comandi, decodifica del ciclo, testi, impostazioni) stanno in conf.json.

import base64
import hashlib
import json
import time
from datetime import datetime, UTC

from p1_nucleo import (
    FUNZIONI,
    FONTI,
    NOMI,
    ErroreAPI,
    ErroreConfig,
    Raccoglitore,
    Rec,
    _num,
    _TokenOAuth,
    classifica,
    fonte_in,
    http_json,
    iso_a_epoch,
    log,
    SQL_MISURA,
)
from p8_controlli import _sveglia_tra

ST = FONTI["smartthings"]
ST_BASE = "https://api.smartthings.com"
ST_API = ST_BASE + "/v1"


# --------------------------------------------------------------------------
# Decodifica dei dati ciclo (samsungce.ehsCycleData)
# --------------------------------------------------------------------------
# Fonte del layout: "Cycle Data Decoding Guide" di Dwellsee (reverse engineering, Samsung non lo documenta) + controllo
# sui dati reali. Si sceglie dalla LUNGHEZZA del blob; valore = (byte + offset) * scala; un byte fra i "nulli" = dato non
# disponibile (temperature: byte - 55). Sul formato a 31 byte la portata e' un numero a 16 bit (byte 6-7) in decimi di
# L/min e sopra 60 e' un campione corrotto. Si corregge da config.json -> "mappa_ciclo" (poi: ridecodifica).



_TIPI_CAMPO = {"u8": (1, False), "s8": (1, True), "u16": (2, False), "s16": (2, True)}


def decodifica_ciclo(tipo, hexstr, mappa):
    """tipo = 'indoor' | 'outdoor'.  Restituisce (layout, {nome: valore}, problema)."""
    try:
        b = bytes.fromhex(hexstr)
    except (ValueError, TypeError):
        return None, {}, "dati esadecimali non validi"
    chiave = f"{tipo}_{len(b)}"
    campi = mappa.get(chiave)
    if not isinstance(campi, dict):
        return None, {}, f"formato sconosciuto: {tipo} di {len(b)} byte"
    out = {}
    for nome, c in campi.items():
        if nome.startswith("_") or not isinstance(c, dict) or not c.get("attivo", True):
            continue
        try:
            n, con_segno = _TIPI_CAMPO[c.get("tipo", "u8")]
            i = int(c["byte"])
            if i + n > len(b):
                continue
            grezzo = int.from_bytes(b[i:i + n], "big", signed=con_segno)
            if grezzo in c.get("nulli", []):
                continue
            val = round((grezzo + c.get("offset", 0)) * c.get("scala", 1), 3)
            if c.get("min") is not None and val < c["min"]:
                continue
            if c.get("max") is not None and val > c["max"]:
                continue
            out[nome] = val
        except (KeyError, ValueError, TypeError):
            continue
    return chiave, out, None


def _ogni_refresh(cfg):
    return max(30, int(cfg.get("ogni_secondi") or 60))


def _basic(cid, secret):
    return "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode()


class TokenST(_TokenOAuth):
    """Token SmartThings: OAuth (si rinnova da solo) oppure PAT (24 ore, incollato a mano)."""

    def __init__(self, cfg, db):
        super().__init__(cfg)
        self.db = db

    def usa_pat(self):
        oa = self.cfg.leggi()["smartthings"]["oauth"]
        return not (oa.get("client_id") and oa.get("client_secret") and oa.get("refresh_token"))

    def get(self):
        with self.lock:
            c = self.cfg.leggi()["smartthings"]
            oa = c["oauth"]
            if not self.usa_pat():
                if (not self.forza and oa.get("access_token")
                        and time.time() < float(oa.get("expires_at") or 0) - 300):
                    return oa["access_token"]
                return self._rinnova(oa)
            pat = (c.get("pat") or "").strip()
            if not pat or pat.startswith("your-"):
                raise ErroreConfig("SmartThings: manca il token. Incolla il token personale in config.json "
                                   "(smartthings -> pat) oppure configura OAuth.")
            h = hashlib.sha256(pat.encode()).hexdigest()[:16]
            if self.db and self.db.meta_get("st_pat_hash") != h:     # gli strumenti non hanno il database  # token nuovo: parte il conto delle 24 ore
                self.db.meta_set("st_pat_hash", h)
                self.db.meta_set("st_pat_ts", int(time.time()))
            return pat

    def chiama(self, metodo, percorso, dati=None):
        """Chiamata alle API col token; un 401 con OAuth rinnova e riprova, una volta sola. -> (codice, risposta)"""
        h = {"Accept": "application/json"}
        if dati is not None:
            h["Content-Type"] = "application/json"
            dati = json.dumps(dati).encode()
        for tentativo in (1, 2):
            h["Authorization"] = "Bearer " + self.get()
            code, js = http_json(metodo, ST_API + percorso, dict(h), dati)
            if code == 401 and tentativo == 1 and not self.usa_pat():
                self.invalida()
                continue
            return code, js

    def eta_pat_ore(self):
        t = self.db.meta_get("st_pat_ts")
        return (time.time() - float(t)) / 3600 if t else None

    def _rinnova(self, oa):
        return self._rinnova_oauth(
            "SmartThings", ST_BASE + "/oauth/token",
            {"Authorization": _basic(oa["client_id"], oa["client_secret"]),
             "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            {"grant_type": "refresh_token", "client_id": oa["client_id"], "refresh_token": oa["refresh_token"]},
            "SmartThings: il rinnovo del token OAuth e' stato rifiutato. Il refresh token e' scaduto o gia' usato: "
            "rifai 'python pdc_strumenti.py st-oauth'.", 86400, ("smartthings", "oauth"))


def _v(status, comp, cap, attr):
    try:
        return status["components"][comp][cap][attr].get("value")
    except (KeyError, TypeError, AttributeError):
        return None


def _st_consumi(rec, pc, ts):
    """Potenza ed energia: il blocco dei consumi ha un suo orario di fine."""
    cc = ST["consumi"]
    if not isinstance(pc, dict):
        return
    fine = iso_a_epoch(pc.get(cc["fine"])) or ts
    inizio = iso_a_epoch(pc.get(cc["inizio"]))
    kw = _num(pc.get(cc["kw"]))
    if kw is not None:
        rec.agg_num("pot.watt", fine, kw * 1000)  # la potenza arriva in kW
    rec.agg_num("en.totale_wh", fine, pc.get(cc["totale_wh"]))
    rec.agg_num("en.delta_wh", fine, pc.get(cc["delta_wh"]))
    if inizio:
        rec.agg_num("en.finestra_s", fine, fine - inizio)


def _st_ciclo(rec, v, mappa):
    """I campioni grezzi del ciclo frigorifero, decodificati byte per byte."""
    for tipo in ST["ciclo"]["tipi"]:
        campioni = v(ST["ciclo"]["percorso"] + [tipo])
        for campione in campioni if isinstance(campioni, list) else []:
            c = campione if isinstance(campione, dict) else {}
            t, hx = iso_a_epoch(c.get("timestamp")), c.get("data")
            if not t or not hx:
                continue
            rec.ciclo.append((tipo, t, hx))
            _, valori, problema = decodifica_ciclo(tipo, hx, mappa)
            if problema:
                rec.problemi.append(problema)
            for nome, val in valori.items():
                rec.num.append((f"ciclo.{nome}", t, val, False))


def estrai_st(status, mappa, ts):
    """Stato SmartThings -> Rec, con le serie del pannello (quali e da dove: conf.json)."""
    rec = Rec()

    def v(percorso):
        return _v(status, *percorso)

    for serie, percorso in ST["numeri"].items():
        rec.agg_num(serie, ts, v(percorso), serie in ST["lente"])
    _st_consumi(rec, v(ST["consumi"]["percorso"]), ts)

    # stati, identita' e versioni (pagina Dispositivi): cambiano di rado, la tabella "stati" ne tiene lo storico
    for serie, percorso in ST["stati"].items():
        rec.agg_stato(serie, v(percorso))
    for serie, percorsi in ST["stati_uniti"].items():
        rec.agg_stato(serie, " ".join(x for x in map(v, percorsi) if x))
    versioni = v(ST["versioni"])
    if isinstance(versioni, list) and versioni:
        rec.agg_stato("info.pdc.versioni", json.dumps([[x.get("swType"), x.get("versionNumber"), x.get("description")]
                                           for x in versioni if isinstance(x, dict)], ensure_ascii=False))

    fsv = v(ST["fsv"])
    if isinstance(fsv, list):
        for f in fsv:
            if isinstance(f, dict) and f.get("id") is not None and f.get("value") is not None:
                rec.agg_stato(f"fsv.{f['id']}", f["value"])

    _st_ciclo(rec, v, mappa)
    return rec


def e_pompa(dispositivo):
    """Un dispositivo dell'elenco SmartThings e' una pompa di calore EHS?"""
    return any(c.get("id", "").startswith("samsungce.ehs")
               for comp in dispositivo.get("components", []) for c in comp.get("capabilities", []))


class ServizioST(Raccoglitore):
    def __init__(self, app):
        super().__init__(app, "st")
        self.ult_info = 0          # ultima lettura dei dati di info del dispositivo
        self.passi = 0
        self.offline = 0
        # stato del "refresh" (vedi _refresh): lo legge la Dashboard
        self.refresh_info = {"stato": "spento", "inviati": 0, "ultimo": None, "messaggio": None, "bloccato_fino": 0}

    def intervallo(self):
        # SmartThings concede circa 12 richieste/minuto: sotto i 20 secondi non scendiamo
        return self.app.intervallo_pdc()

    def _get(self, path):
        code, js = self.app.token_st.chiama("GET", path)
        if code >= 400:
            raise classifica("SmartThings", code, js)
        return js

    def _trova_device(self):
        items = self._get("/devices").get("items", [])
        ehs = [d for d in items if e_pompa(d)]
        if len(ehs) != 1:
            elenco = ", ".join(f"{d.get('label') or d.get('name')} ({d['deviceId']})" for d in items)
            raise ErroreConfig("SmartThings: non riesco a capire quale sia la PdC. Scrivi il device_id in "
                               "config.json (smartthings -> device_id). Dispositivi: " + elenco)
        dev = ehs[0]["deviceId"]
        self.app.cfg.aggiorna(lambda raw: raw.setdefault("smartthings", {}).update(device_id=dev))
        log.info("PdC trovata e salvata in config.json")
        return dev

    def passo(self):
        cfg = self.app.cfg.leggi()
        dev = cfg["smartthings"]["device_id"] or self._trova_device()
        status = self._get(f"/devices/{dev}/status")
        ts = int(time.time())
        rec = estrai_st(status, cfg["mappa_ciclo"], ts)
        cambiati = self.app.db.salva(rec, ts)
        if rec.problemi:
            self.app.eventi.apri("st_ciclo_formato", "Formato dei dati ciclo non riconosciuto "
                                 f"({rec.problemi[0]}): forse un aggiornamento della PdC. Fammi vedere "
                                 "diagnostica.json.", "avviso")
        elif rec.ciclo:
            self.app.eventi.chiudi("st_ciclo_formato")
        if self.passi % 5 == 0:
            self._salute(dev, ts)
        if time.time() - self.ult_info > 3600:
            self.ult_info = time.time()
            self._info_dispositivo(dev, ts)
        self.passi += 1
        self._controlla_pat()
        try:
            self._refresh(dev, ts)
        except Exception:   # e' un extra: non deve mai rovinare la lettura normale
            log.exception("refresh: errore inatteso (ignorato)")
        return cambiati

    def _pdc_lavora(self, ts):
        """La pompa sta lavorando (o sta per partire / appena finito)? Si guarda solo cio' che e' gia' nel database:
        compressore in marcia in un campione recente, Smarther che chiede calore, acqua dell'impianto che si muove."""
        db = self.app.db

        def ultimo(serie, da):
            r = db.uno("SELECT valore FROM misure WHERE serie=? AND ts>=? ORDER BY ts DESC LIMIT 1", serie, da)
            return r[0] if r else None
        hz = ultimo("ciclo.freq_compressore", ts - 900)
        if (hz is not None and hz > 0) or ultimo("casa.richiesta_calore", ts - 300) == 1.0:
            return True
        acqua = [v for (v,) in db.tutti("SELECT valore FROM misure WHERE serie='risc.acqua' AND ts>=?", ts - 420)]
        return len(acqua) >= 3 and max(acqua) - min(acqua) >= 1.5

    def _refresh(self, dev, ts):
        """Se attivato in config.json (smartthings.refresh), mentre la pompa lavora manda ogni N secondi il comando 'refresh':
        la pdc consegna subito i campioni del ciclo che ha (dalle prove: 4 volte su 7 entro 10 secondi, a volte freschi, a volte
        arretrati). Subito dopo si rilegge. Se il token non ha il permesso di comando, o SmartThings protesta, si smette per un po'."""
        info = self.refresh_info
        cfg = (self.app.cfg.leggi()["smartthings"].get("refresh")) or {}
        if not cfg.get("attivo"):
            info.update(stato="spento", messaggio=None)
            return
        if info["bloccato_fino"] > ts:
            return
        ogni = _ogni_refresh(cfg)
        if info["ultimo"] and ts - info["ultimo"] < ogni - 5:
            return
        if not self._pdc_lavora(ts):
            info.update(stato="a riposo", messaggio=None)
            return
        try:
            code, _ = _st_comando(self.app.token_st, dev, {"component": "main", "capability": "refresh", "command": "refresh"})
        except Exception as e:
            info.update(stato="errore", messaggio=str(e)[:120], bloccato_fino=ts + 300)
            return
        if code < 400:
            info.update(stato="attivo", ultimo=ts, messaggio=None, inviati=info["inviati"] + 1)
            _sveglia_tra(self, 12)   # i dati arrivano in ~10 secondi: rileggi subito dopo
            return
        stato, pausa, messaggio = "errore", 300, f"SmartThings ha risposto {code}"
        if code in (401, 403):
            stato, pausa, messaggio = "permesso", 3600, "il token SmartThings non ha il permesso di comando (x:devices:*)"
            log.warning("refresh: %s; riprovo tra un'ora", messaggio)
        elif code == 429:
            messaggio = "troppe richieste a SmartThings"
        info.update(stato=stato, bloccato_fino=ts + pausa, messaggio=messaggio)

    def _info_dispositivo(self, dev, ts):
        """Dati di registrazione della pompa su SmartThings (non stanno nello 'status'). Sono accessori: se falliscono
        non e' un problema."""
        try:
            d = self._get(f"/devices/{dev}")
        except ErroreAPI:
            return
        rec = Rec()
        reg = iso_a_epoch(d.get("createTime")) if isinstance(d, dict) else None
        if reg:
            rec.stati["info.pdc.registrata"] = str(reg)
        if isinstance(d, dict) and d.get("deviceTypeName"):
            rec.stati["info.pdc.tipo"] = str(d["deviceTypeName"])
        if rec.stati:
            self.app.db.salva(rec, ts)

    def _salute(self, dev, ts):
        try:
            stato = str(self._get(f"/devices/{dev}/health").get("state", "")).upper()
        except ErroreAPI:
            return  # se e' un problema vero lo vede gia' la lettura principale
        rec = Rec()
        rec.stati["pdc.salute"] = stato.lower()
        self.app.db.salva(rec, ts)
        self.offline = 0 if stato == "ONLINE" else self.offline + 1
        if self.offline >= 2:
            self.app.eventi.apri("st_pdc_offline", "SmartThings non raggiunge la pompa di calore "
                                 "(Wi-Fi, router o modulo di comunicazione).", "errore")
        elif self.offline == 0:
            self.app.eventi.chiudi("st_pdc_offline")

    def _controlla_pat(self):
        if not self.app.token_st.usa_pat():
            self.app.eventi.chiudi("st_pat")
            return
        eta = self.app.token_st.eta_pat_ore()
        if eta is not None and eta > 22:
            self.app.eventi.apri("st_pat", "Il token personale SmartThings ha oltre 22 ore (dura 24): sta per "
                                 "scadere. Generane uno nuovo su account.smartthings.com/tokens e incollalo in "
                                 "config.json.", "avviso")
        else:
            self.app.eventi.chiudi("st_pat")


# --------------------------------------------------------------------------
# Comandi verso la pompa (accensioni, regolazioni, FSV)
# --------------------------------------------------------------------------

class ComandiST:
    """Scrive sulla pompa tramite SmartThings: il pannello ne apre uno per ogni operazione."""

    def __init__(self, app):
        self.app = app
        self.sv = app.servizio("st")
        self.dev = app.cfg.leggi()["smartthings"].get("device_id") or self.sv._trova_device()
        if not self.dev:
            raise ErroreAPI("richiesta", 0, "SmartThings: non trovo la pompa di calore.")

    def _manda(self, componente, capacita, comando, argomenti=None):
        d = {"component": componente, "capability": capacita, "command": comando}
        if argomenti is not None:
            d["arguments"] = argomenti
        _posta_st(self.app, self.dev, d)

    def accendi(self, cosa, acceso):
        self._manda(ST["interruttori"][cosa], "switch", "on" if acceso else "off")
        self.rileggi(4, 20)

    def regola(self, cosa, valore):
        """Cambia una regolazione; restituisce il nome del comando usato."""
        componente, capacita, comando = ST["regolazioni"][cosa]
        self._manda(componente, capacita, comando, [valore])
        return comando

    def fsv(self, codice, valore):
        """Scrive un'impostazione installatore; restituisce il nome del comando usato."""
        comando = costruisci_comando_fsv(_definizione_fsv(self.app, self.sv), codice, valore)
        _posta_st(self.app, self.dev, comando)
        return comando["command"]

    def rileggi(self, *ritardi):
        self.sv.ult_info = 0
        _sveglia_tra(self.sv, *ritardi)


# SmartThings espone gli FSV con una funzione di cui non documenta comando e argomenti: si chiede la definizione
# (una volta al giorno) e si costruisce il comando da li'. Se non e' chiara, NON si scrive niente.


def _definizione_fsv(app, sv):
    """La definizione della funzione FSV secondo SmartThings: dict. Si tiene in cache 24 ore."""
    grezzo = app.db.meta_get("fsv_definizione")
    ts = app.db.meta_num("fsv_definizione_ts")
    if grezzo and time.time() - ts < 86400:
        try:
            return json.loads(grezzo)
        except ValueError:
            pass
    d = sv._get(f"/capabilities/{ST['fsv_capability']}/1")
    app.db.meta_set("fsv_definizione", json.dumps(d, ensure_ascii=False))
    app.db.meta_set("fsv_definizione_ts", int(time.time()))
    return d


def _tipo(schema):
    return schema.get("type") if isinstance(schema, dict) else None


def _numero_per(schema, n):
    return int(n) if _tipo(schema) == "integer" else n


def _fsv_comando(cmds):
    """Il comando che scrive le impostazioni installatore: per nome noto, altrimenti l'unico che ci somiglia."""
    scelto = next((n for n in ("setFsvSettings", "setFsvSetting", "setFsvValue", "setValue") if n in cmds), None)
    if scelto:
        return scelto
    c = [n for n in cmds if "fsv" in n.lower()] or [n for n in cmds if n.lower().startswith("set")]
    return c[0] if len(c) == 1 else None


def _fsv_codice(nome):
    return nome.lower().endswith("id")


def _fsv_come(schema, codice):      # il codice FSV nel tipo che lo schema chiede
    return int(codice) if _tipo(schema) == "integer" else str(codice)


def _fsv_oggetto(schema, codice, valore, non_capisco):
    """Comando con un solo argomento: un oggetto (o una lista di oggetti) con dentro codice e valore."""
    t = _tipo(schema)
    elemento = schema.get("items") if t == "array" else schema if t == "object" else None
    props = (elemento or {}).get("properties") if isinstance(elemento, dict) else None
    if not isinstance(props, dict) or not props:
        raise non_capisco("Il formato dell'argomento non e' quello che mi aspetto.")
    oggetto = {}
    for nome, sch in props.items():
        low = nome.lower()
        if _fsv_codice(nome):
            oggetto[nome] = _fsv_come(sch, codice)
        elif "value" in low and "min" not in low and "max" not in low:
            oggetto[nome] = _numero_per(sch, valore)
        elif nome in (elemento.get("required") or []):
            raise non_capisco(f"Il comando richiede anche '{nome}', che non so cosa sia.")
    if len(oggetto) < 2:
        raise non_capisco("Non trovo dove mettere codice e valore.")
    return [[oggetto] if t == "array" else oggetto]


def _fsv_coppia(args, codice, valore, non_capisco):
    """Comando con due argomenti: codice e valore, riconosciuti dal nome."""
    argomenti = []
    for a in args:
        low = str(a.get("name", "")).lower()
        if _fsv_codice(low):
            argomenti.append(_fsv_come(a.get("schema"), codice))
        elif "value" in low:
            argomenti.append(_numero_per(a.get("schema"), valore))
        else:
            raise non_capisco(f"Argomento '{a.get('name')}' sconosciuto.")
    return argomenti


def costruisci_comando_fsv(defn, codice, valore):
    """-> {'component','capability','command','arguments'}. Alza ErroreAPI (con la definizione) se non si capisce."""
    cmds = defn.get("commands") if isinstance(defn, dict) else None
    riassunto = json.dumps(cmds, ensure_ascii=False)[:700] if cmds else "nessun comando"

    def non_capisco(perche):
        return ErroreAPI("richiesta", 0, f"{perche} Non scrivo niente. Definizione trovata: {riassunto}")

    if not isinstance(cmds, dict) or not cmds:
        raise non_capisco("SmartThings non indica nessun comando per le impostazioni installatore.")
    scelto = _fsv_comando(cmds)
    if not scelto:
        raise non_capisco("Non so quale comando serve (ce ne sono diversi).")
    args = cmds[scelto].get("arguments") or []
    if len(args) == 1:
        argomenti = _fsv_oggetto(args[0].get("schema") or {}, codice, valore, non_capisco)
    elif len(args) == 2:
        argomenti = _fsv_coppia(args, codice, valore, non_capisco)
    else:
        raise non_capisco("Il numero di argomenti non e' quello che mi aspetto.")
    return {"component": "main", "capability": ST["fsv_capability"], "command": scelto, "arguments": argomenti}


def _st_comando(token, dev, comando):
    return token.chiama("POST", f"/devices/{dev}/commands", {"commands": [comando]})


def _posta_st(app, dev, comando):
    """Manda UN comando alla pompa tramite SmartThings (unico punto: accensioni, FSV, regolazioni, boost). ErroreAPI se non va."""
    code, js = _st_comando(app.token_st, dev, comando)
    if code in (401, 403):
        raise ErroreAPI("auth", code, "Il token SmartThings non ha il permesso di COMANDO (serve lo scope x:devices:*): "
                                      "rigeneralo come spiegato in docs/comandi-e-regolazioni.md.")
    if code >= 400:
        raise classifica("SmartThings", code, js)
    esiti = [str(r.get("status", "")).upper() for r in (js.get("results") or []) if isinstance(r, dict)]
    if esiti and not any(e in ("ACCEPTED", "COMPLETED") for e in esiti):
        raise ErroreAPI("richiesta", code, "SmartThings ha rifiutato il comando (" + ", ".join(esiti) + ").")


# --------------------------------------------------------------------------
# Cio' che il pannello chiede alla fonte
# --------------------------------------------------------------------------

def _prepara_st(app):
    app.token_st = TokenST(app.cfg, app.db)


def _accesso_st(app):
    """Come ci si autentica: OAuth (si rinnova da solo) o token personale (24 ore)."""
    testi = ST["testi_accesso"]
    if not app.token_st.usa_pat():
        oa = app.cfg.leggi()["smartthings"]["oauth"]
        return dict(testi["oauth"], tipo="oauth", ora=int(float(oa.get("expires_at") or 0)) or None)
    eta = app.token_st.eta_pat_ore()
    out = dict(testi["pat"], tipo="pat")
    modello = out.pop("attivo")
    if eta is not None:
        out["stato"] = modello.format(ore=f"{eta:.0f}")
    return out


def _refresh_st(app):
    """Stato del 'refresh' dei dati del compressore: {attivo, stato, ogni, inviati, ultimo, messaggio}."""
    try:
        cfg = (app.cfg.leggi()["smartthings"].get("refresh")) or {}
        sv = app.servizio("st")
        i = getattr(sv, "refresh_info", None) or {}
        return {"attivo": bool(cfg.get("attivo")), "stato": i.get("stato", "spento"), "ogni": _ogni_refresh(cfg),
                "inviati": i.get("inviati", 0), "ultimo": i.get("ultimo"), "messaggio": i.get("messaggio")}
    except Exception:
        return {"attivo": False, "stato": "spento"}


def _ridecodifica_st(app):
    """Rifa' la decodifica dei dati grezzi salvati: (campioni, valori). Tocca solo i periodi letti da SmartThings."""
    db, mappa = app.db, app.cfg.leggi()["mappa_ciclo"]
    storia = db.storia_fonte()
    with db.scrivi() as c:
        c.create_function("da_st", 1, lambda t: fonte_in(storia, t) == "smartthings")
        c.execute("DELETE FROM misure WHERE serie LIKE 'ciclo.%' AND da_st(ts)")
        c.execute("DELETE FROM ultimo WHERE serie LIKE 'ciclo.%' AND da_st(ts)")
        righe = c.execute("SELECT tipo, ts, hex FROM ciclo ORDER BY ts").fetchall()
        n = 0
        for tipo, ts, hx in righe:
            _, valori, _ = decodifica_ciclo(tipo, hx, mappa)
            for nome, v in valori.items():
                c.execute(SQL_MISURA, (f"ciclo.{nome}", ts, v))
                db._upsert_ultimo(c, f"ciclo.{nome}", ts, v, None)
                n += 1
        return len(righe), n


def _diagnostica_st(app, da):
    """I dati grezzi del ciclo da `da` in poi, con la decodifica: per esporta-diagnostica."""
    mappa, campioni = app.cfg.leggi()["mappa_ciclo"], []
    for tipo, ts, hx in app.db.tutti("SELECT tipo, ts, hex FROM ciclo WHERE ts>=? ORDER BY ts", da):
        _, valori, problema = decodifica_ciclo(tipo, hx, mappa)
        campioni.append({"ts": ts, "ora_utc": datetime.fromtimestamp(ts, UTC).strftime("%H:%M:%S"),
                         "tipo": tipo, "hex": hx, "decodificato": valori, "problema": problema})
    return {"mappa_ciclo": mappa, "campioni_ciclo": campioni}


NOMI[ST["sigla"]] = ST["nome"]
_funzioni = {"prepara": _prepara_st, "lettore": ServizioST, "comandi": ComandiST, "accesso": _accesso_st, "refresh": _refresh_st,
                 "ridecodifica": _ridecodifica_st, "diagnostica": _diagnostica_st}
FUNZIONI["smartthings"] = _funzioni
