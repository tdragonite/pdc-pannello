# ==========================================================================
# PAGINA IMPOSTAZIONI (stato dei collegamenti + modifica di config.json dal pannello)
# ==========================================================================

import ipaddress
import math
import os
import re
import string
import sys
import time

from p1_nucleo import FUNZIONI, _leggi_percorso, _scrivi_percorso, DATO, FONTI, PASSWORD_MIN, VERSIONE, leggi_decimale, log, hhmm
from p2_web import api, api_post, q_int
from p2_web_accesso import da_casa, hash_password, ip_client, verifica_password
from p2_web_calcoli import info_accesso, soglie_umidita
from p2_web_efficienza import cornice, elenco_sbrinamenti
from p2_web_meteo import stazione_info, stazione_url_valido
from p3_avvisi import (
    ALLARMI,
    ALLARMI_DEFAULT,
    DEMO_NIENTE_INVIO,
    PUSH_MANCA,
    TITOLI,
    _minuti,
    _Sicuro,
    num_it,
)
from p3_avvisi_invio import telegram_pronto
from p6_manutenzione import cartella_backup, comprimi_db, pacchetti, vacuum
from p7_dispositivi import _mac_normale
from p8_plugin import plugin_con_base, plugin_sincronizza, sezioni_plugin

AVVIO = time.time()

# Tipi di campo: testo, segreto (si scrive ma non si rilegge), bool, int, float, ora (HH:MM), lungo (testo su piu' righe),
# scelta (menu a tendina: opzioni = [[valore, etichetta], ...])
def _c(chiave, tipo, et, aiuto="", **kw):
    return {"chiave": chiave, "tipo": tipo, "et": et, "aiuto": aiuto, **kw}


ETICHETTE_ALLARME = DATO("avvisi.campi_regola")     # etichetta, tipo, minimo, massimo


def schema_impostazioni():
    # «propria»: la pagina Avvisi quelle sezioni le disegna a modo suo (righe come nel Registro), non come riquadro di campi
    sezioni, dopo = [[dict(s, campi=[_c(**c) for c in s["campi"]]) for s in gruppo]
                     for gruppo in (DATO("impostazioni.prima_delle_fonti"), DATO("impostazioni.dopo_le_fonti"))]
    sezioni += [dict(s, fonte=i) for i, f in FONTI.items() for s in f.get("impostazioni", [])]     # sezioni delle fonti (conf.json)
    sezioni += dopo
    allarmi = []
    for codice, regola in ALLARMI_DEFAULT.items():
        if not isinstance(regola, dict):
            continue
        info = ALLARMI.get(codice, {})
        campi = [_c(f"allarmi.{codice}.attivo", "bool", "Attivo")]
        for k in regola:
            if k in ETICHETTE_ALLARME:
                et, tipo, mn, mx = ETICHETTE_ALLARME[k]
                campi.append(_c(f"allarmi.{codice}.{k}", tipo, et, min=mn, max=mx))
        if not info.get("informativo"):
            et, tipo, mn, mx = ETICHETTE_ALLARME["ritardo_minuti"]
            campi.append(_c(f"allarmi.{codice}.ritardo_minuti", tipo, et, "Se si risolve prima, non ti avviso.", min=mn, max=mx))
        allarmi.append({"id": codice, "titolo": TITOLI.get(codice, codice), "descrizione": info.get("descrizione", ""),
                        "campi": campi, "soglie": info.get("soglie", [])})
    tab = DATO("impostazioni.tab")
    for s in sezioni:  # in quale tab della pagina sta ogni riquadro
        s["tab"] = tab.get(s["id"], "dati")
    sezioni += sezioni_plugin()
    return sezioni, allarmi


def _tutti_i_campi():
    sezioni, allarmi = schema_impostazioni()
    return {c["chiave"]: c for s in sezioni + allarmi for c in s["campi"]}


_cache_db = {"t": 0, "v": None}


def info_database(app):
    if time.time() - _cache_db["t"] < 300 and _cache_db["v"]:
        return _cache_db["v"]
    n, primo = app.db.uno("SELECT COUNT(*), MIN(ts) FROM misure")
    try:
        peso = os.path.getsize(app.db.path) / 1e6
    except OSError:
        peso = None
    v = {"righe": n, "dal": primo, "mb": round(peso, 1) if peso is not None else None}
    _cache_db.update(t=time.time(), v=v)
    return v


def stato_stazione(app):
    """Riga di stato della stazione meteo vicina per Impostazioni: testo breve (vuoto se la funzione è spenta)."""
    i = stazione_info(app)
    if i is None:
        return ""
    if i["umidita"] is None:
        if i["errore"]:
            return "Non riesco a leggere la stazione: " + i["errore"]
        return "La stazione non manda dati nuovi dalle " + hhmm(i["ts"]) if i["ts"] else "In attesa del primo dato…"
    quando = hhmm(i["ts"]) if i["ts"] else "?"
    return f"Umidità esterna {num_it(i['umidita'])} % · ultimo dato della stazione alle {quando}" + (" · ultima lettura non riuscita" if i["errore"] else "")


def stato_collegamenti(app):
    cfg = app.cfg.leggi()
    srv = {s.sigla: s for s in app.servizi}

    def sv(sigla):
        s = srv.get(sigla)
        return {"ultimo_ok": s.stato["ultimo_ok"], "messaggio": s.stato["messaggio"]} if s else {"ultimo_ok": None, "messaggio": None}
    tg, err = telegram_pronto(app)
    nt = cfg["netatmo"]
    return {
        "versione": VERSIONE, "python": sys.version.split()[0], "demo": app.demo,
        "avviato": int(AVVIO), "porta": cfg["generale"]["porta"], "cartella": str(app.base),
        "fonte": {"nome": app.fonte["nome"], **sv(app.fonte.get("sigla")), "accesso": info_accesso(app), "lettura": app.fonte.get("etichetta_lettura"),
                  "righe": FUNZIONI[app.fonte_id]["righe_stato"](app) if "righe_stato" in FUNZIONI[app.fonte_id] else []} if "lettore" in FUNZIONI[app.fonte_id] else None,
        "fonte_dal": {"nome": app.fonte["nome"], "ts": app.db.cambio_fonte()} if app.db.cambio_fonte() else None,
        "netatmo": {**sv("nt"), "token_scade": int(float(nt.get("expires_at") or 0)) or None,
                    "configurato": bool(nt.get("client_id") and nt.get("refresh_token"))},
        "telegram": {"abilitato": bool(cfg["telegram"]["abilitato"]), "attivo": tg.attivo(), "problema": err,
                     "ultimo_ok": tg.stato["ultimo_ok"], "messaggio": tg.stato["messaggio"]},
        "stazione": stato_stazione(app),
        "database": info_database(app),
        "eventi_aperti": len(app.db.eventi_aperti()),
    }


VUOTI = {"testo": "", "lungo": "", "ora": "", "scelta": "", "bool": False}     # campo senza valore; i numeri: 0


@api("/api/impostazioni")
def api_impostazioni(app, q):
    ora = int(time.time())
    cfg = app.cfg.leggi()
    sezioni, allarmi = schema_impostazioni()
    sezioni = [s for s in sezioni if s.get("fonte", app.fonte_id) == app.fonte_id]   # le sezioni di una fonte spenta non si vedono
    for s in sezioni + allarmi:
        for c in s["campi"]:
            v = _leggi_percorso(cfg, c["chiave"])
            if v is None and c.get("default") is not None:
                v = c["default"]
            if c["tipo"] == "segreto":
                c["valore"], c["impostato"] = "", bool(v)
            else:
                c["valore"] = VUOTI.get(c["tipo"], 0) if v is None else v
    plugin_con_base(sezioni, cfg)
    out = cornice(app, ora)
    out.update({"stato": stato_collegamenti(app), "sezioni": sezioni, "allarmi": allarmi,
                "utente": cfg["accesso"].get("utente") or "", "password_min": PASSWORD_MIN})
    return out


def _valida_numero(c, v):
    try:
        x = leggi_decimale(v)
    except ValueError:
        return None, "Scrivi un numero"
    if not math.isfinite(x) or x < c.get("min", -1e9) or x > c.get("max", 1e9):
        return None, f"Deve stare tra {c.get('min')} e {c.get('max')}"
    return (round(x) if c["tipo"] == "int" else x), None


def _valida_ora(v):
    try:
        m = _minuti(str(v))
    except ValueError:
        return None, "Scrivi l'ora come HH:MM"
    if not (0 <= m < 1440) or len(str(v)) != 5:
        return None, "Scrivi l'ora come HH:MM"
    return str(v), None


def _valida_modello(s):
    """Testi con segnaposto {nome}: solo il nome tra le graffe, niente {testo.qualcosa} o {testo[0]}."""
    try:
        s.format_map(_Sicuro({}))
        campi = [nome for _, nome, _, _ in string.Formatter().parse(s) if nome is not None]
    except (ValueError, IndexError, AttributeError, KeyError, TypeError):
        return None, "Le parentesi graffe non tornano: i segnaposto vanno scritti come {testo}"
    if not all(re.fullmatch(r"\w+", nome) for nome in campi):
        return None, "I segnaposto vanno scritti come {testo}: solo il nome tra le graffe"
    return s, None


def _valida_rete(chiave, s):
    """Indirizzo della stazione meteo, IP e MAC dei dispositivi; gli altri testi passano."""
    if not s:
        return s, None
    if chiave == "stazione.url" and not stazione_url_valido(s):
        return None, "Scrivi un indirizzo https:// di weatherlink.com"
    if chiave in ("dispositivi.ip_pdc", "dispositivi.ip_smarther"):
        try:
            ipaddress.IPv4Address(s)
        except ValueError:
            return None, "Scrivi un indirizzo IP, per es. 192.168.1.50"
    if chiave in ("dispositivi.mac_pdc", "dispositivi.mac_smarther"):
        mac = _mac_normale(s)
        if not mac or len(s) != 17:
            return None, "Scrivi un indirizzo MAC, per es. 28:6B:B4:00:00:00"
        return mac, None
    return s, None


def _valida(c, v):
    """-> (valore_pulito, errore)"""
    t = c["tipo"]
    if t == "bool":
        return (v, None) if isinstance(v, bool) else (None, "Valore non valido")
    if t in ("int", "float"):
        return _valida_numero(c, v)
    if t == "ora":
        return _valida_ora(v)
    if t == "scelta":
        return (v, None) if any(v == o[0] for o in c.get("opzioni", [])) else (None, "Scelta non valida")
    s = str(v if v is not None else "")
    if len(s) > 4000:
        return None, "Testo troppo lungo"
    return _valida_modello(s) if t == "lungo" else _valida_rete(c["chiave"], s.strip())


@api_post("/api/impostazioni/salva")
def salva_impostazioni(app, corpo, h):
    if app.demo:
        return {"ok": False, "errore": "In modalità demo non si salva nulla."}
    mod = corpo.get("modifiche")
    campi = _tutti_i_campi()
    if not isinstance(mod, dict) or not mod:
        return {"ok": True, "salvati": 0}
    puliti, errori = {}, {}
    for chiave, v in mod.items():
        c = campi.get(chiave)
        if not c:
            errori[chiave] = "Impostazione sconosciuta"
            continue
        if c["tipo"] == "segreto" and not str(v).strip():
            continue                      # vuoto = non cambiare
        val, err = _valida(c, v)
        if err:
            errori[chiave] = err
        else:
            puliti[chiave] = val
    if "umidita.giallo" in puliti or "umidita.rosso" in puliti:
        giallo, rosso = soglie_umidita(app)
        g, r = puliti.get("umidita.giallo", giallo), puliti.get("umidita.rosso", rosso)
        if float(r) <= float(g) and "umidita.rosso" not in errori and "umidita.giallo" not in errori:
            errori["umidita.rosso"] = "Deve essere maggiore della soglia gialla."
    if errori:
        return {"ok": False, "errori": errori}

    def scrivi(raw):
        for k, v in puliti.items():
            _scrivi_percorso(raw, k, v)
    app.cfg.aggiorna(scrivi)
    log.info("Impostazioni modificate dal pannello: %s", ", ".join(sorted(k for k in puliti if campi[k]["tipo"] != "segreto"))
             + (" (+ segreti)" if any(campi[k]["tipo"] == "segreto" for k in puliti) else ""))
    if any(k.startswith("plugin.") for k in puliti):
        plugin_sincronizza(app)
    riavvio = [k for k in puliti if k.startswith("generale.")]
    return {"ok": True, "salvati": len(puliti), "riavvio": bool(riavvio)}


@api_post("/api/impostazioni/telegram-prova")
def prova_telegram(app, corpo, h):
    if app.demo:
        return {"ok": False, "messaggio": DEMO_NIENTE_INVIO}
    tg, err = telegram_pronto(app)
    if err:
        return {"ok": False, "messaggio": err}
    ok, msg = tg.invia_ora(tg.formatta("prova", "prova", "info", ""))
    return {"ok": ok, "messaggio": "Messaggio inviato: guarda Telegram." if ok else msg}


@api("/api/push/chiave")
def push_chiave(app, q):
    try:
        return {"chiave": telegram_pronto(app)[0].push.chiave_pubblica()}
    except ImportError:
        return {"errore": PUSH_MANCA}


@api_post("/api/push/iscrivi")
def push_iscrivi(app, corpo, h):
    if app.demo:
        return {"ok": False, "messaggio": DEMO_NIENTE_INVIO}
    err = telegram_pronto(app)[0].push.iscrivi(corpo, h.headers.get("Origin") or "")
    return {"ok": not err, "messaggio": err or "Notifiche attive su questo dispositivo."}


@api_post("/api/push/togli")
def push_togli(app, corpo, h):
    telegram_pronto(app)[0].push.togli(corpo.get("endpoint"))
    return {"ok": True, "messaggio": "Notifiche spente su questo dispositivo."}


@api_post("/api/push/prova")
def push_prova(app, corpo, h):
    tg = telegram_pronto(app)[0]
    if corpo.get("endpoint") not in tg.push.indirizzi():
        return {"ok": False, "messaggio": "Questo dispositivo non risulta iscritto: spegni e riaccendi le notifiche."}
    ok, msg = tg.manda(corpo["endpoint"], "prova", tg.formatta("prova", "prova", "info", ""))
    return {"ok": ok, "messaggio": "Notifica inviata." if ok else msg}


def _password_giusta(app, h, pw, acc):
    """La password per le azioni delicate: un errore conta come tentativo fallito e fa aspettare."""
    if verifica_password(str(pw), acc.get("password_hash") or ""):
        return True
    app.limite.fallito(ip_client(h))
    time.sleep(1.0)
    return False


@api_post("/api/impostazioni/password")
def cambia_password(app, corpo, h):
    if app.demo:
        return {"ok": False, "messaggio": "In modalità demo non si cambia la password."}
    if app.limite.bloccato(ip_client(h), da_casa(h)):
        return {"ok": False, "messaggio": "Troppi tentativi. Riprova più tardi."}
    acc = app.cfg.leggi()["accesso"]
    if not _password_giusta(app, h, corpo.get("attuale", ""), acc):
        return {"ok": False, "messaggio": "La password attuale non è corretta."}
    nuova = str(corpo.get("nuova", ""))
    if len(nuova) < PASSWORD_MIN:
        return {"ok": False, "messaggio": f"La nuova password deve avere almeno {PASSWORD_MIN} caratteri."}
    nuovo_hash = hash_password(nuova)
    utente = str(corpo.get("utente", "")).strip() or acc.get("utente")
    app.cfg.aggiorna(lambda raw: raw.setdefault("accesso", {}).update(password_hash=nuovo_hash, utente=utente, password=""))
    app.sessioni.elimina_altre(h._cookie("pdc_sid"))
    app.limite.ok(ip_client(h))
    log.info("Password del pannello cambiata dal pannello (le altre sessioni sono state chiuse)")
    return {"ok": True, "messaggio": "Fatto. Gli altri dispositivi dovranno rifare il login."}


# --------------------------------------------------------------------------
# Registro del pannello (Impostazioni > Registro): ultime righe del log, senza segreti
# --------------------------------------------------------------------------

_SEGRETI = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=\-]{8,}"), r"\1***"),
    (re.compile(r"(?i)((?:access_token|refresh_token|client_secret|secret|password|passwd|pat|token|api_key|apikey)[\"']?\s*[:=]\s*[\"']?)[^\s,\"'}&]+"), r"\1***"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{30,}\b"), "***"),
    (re.compile(r"(/plugin/)[^\s\"'?]+"), r"\1***"),             # le rotte pubbliche dei plugin contengono un segreto
    (re.compile(r"(/nt/)[^\s\"'?]+"), r"\1***"),                 # idem il webhook Netatmo (segreto da 32 caratteri: sotto la soglia della regola generica)
    (re.compile(r"[A-Za-z0-9_\-]{40,}"), "***"),
]


def pulisci_riga(t):
    for rx, sost in _SEGRETI:
        t = rx.sub(sost, t)
    return t


def leggi_coda_log(percorso, n=120, max_byte=300_000):
    """Ultime n righe del log: [{livello, testo}]. Le righe senza data (traceback) ereditano il livello della precedente."""
    try:
        with open(percorso, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - max_byte))
            testo = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    righe = testo.splitlines()[-n:]
    rx, liv, out = re.compile(r"^\d\d/\d\d \d\d:\d\d:\d\d (\w+) "), "INFO", []
    for r in righe:
        m = rx.match(r)
        if m:
            liv = m.group(1)
        out.append({"livello": liv, "testo": pulisci_riga(r)})
    return out


STORICO_GIORNI = 30


@api("/api/storico")
def api_storico(app, q):
    """Anomalie (quelle aperte anche se piu' vecchie) e sbrinamenti, piu' recenti per primi."""
    ora = int(time.time())
    da = ora - STORICO_GIORNI * 86400
    anomalie = app.db.tutti("SELECT ts, codice, livello, testo, chiuso_ts FROM eventi WHERE chiuso_ts IS NULL OR ts>=?", da)
    voci = [{"ts": ts, "titolo": TITOLI.get(codice, codice), "testo": testo, "livello": livello,
             "fine": chiuso,
             "min": None if chiuso is None else round((chiuso - ts) / 60)} for ts, codice, livello, testo, chiuso in anomalie]
    voci += [{"ts": s["ts"], "titolo": "Sbrinamento", "min": None if s["incorso"] else s["min"]}
             for s in elenco_sbrinamenti(app.db, da, ora, ora)["elenco"]]
    voci.sort(key=lambda v: v["ts"], reverse=True)
    return {"giorni": STORICO_GIORNI, "voci": voci}


@api("/api/registro")
def api_registro(app, q):
    n = q_int(q, "righe", 150, 20, 400)
    base = app.base

    def peso(p):
        try:
            return os.path.getsize(p)
        except OSError:
            return 0
    dbp = str(app.db.path)
    cfg_b = app.cfg.leggi().get("backup") or {}
    cart = cartella_backup(app)
    copie = pacchetti(cart) if cart.is_dir() else []
    return {
        "righe": leggi_coda_log(base / "log" / "pdc_pannello.log", n),
        "db_byte": peso(dbp) + peso(dbp + "-wal"), "log_byte": peso(base / "log" / "pdc_pannello.log"),
        "backup_ts": app.db.meta_num("backup_ts") or None,
        "backup_copie": len(copie), "backup_bucket": bool(cfg_b.get("bucket")),
        "backup_errore": app.db.meta_num("backup_errore") or None, "backup_attivo": bool(cfg_b.get("attivo", True)),
        "versione": VERSIONE, "avviato": int(AVVIO), "ora": int(time.time()),
    }


@api_post("/api/database/reset")
def reset_database(app, corpo, h):
    """Azzera i dati raccolti (misure, stati, cicli, anomalie). Restano config.json, la password e i login.
    Prima di toccare qualcosa fa una copia del database; se la copia non riesce non cancella niente."""
    if app.demo:
        return {"ok": False, "messaggio": "In modalità demo non si azzera niente."}
    if app.limite.bloccato(ip_client(h), da_casa(h)):
        return {"ok": False, "messaggio": "Troppi tentativi. Riprova più tardi."}
    if str(corpo.get("conferma", "")).strip() != "RESETTA":
        return {"ok": False, "messaggio": "Per confermare scrivi esattamente RESETTA (tutto maiuscolo)."}
    acc = app.cfg.leggi()["accesso"]
    if not _password_giusta(app, h, corpo.get("password", ""), acc):
        return {"ok": False, "messaggio": "La password non è corretta: non ho cancellato niente."}
    cart = cartella_backup(app)
    copia = cart / f"prima-del-reset-{time.strftime('%d-%m-%Y-%H%M%S')}.db"
    try:
        cart.mkdir(parents=True, exist_ok=True)
        app.db.copia_in(copia)
        if not copia.exists() or copia.stat().st_size < 4096:
            raise OSError("la copia è vuota")
        copia = comprimi_db(copia)
    except Exception as e:
        copia.unlink(missing_ok=True)
        log.error("Reset database annullato: copia non riuscita (%s)", e)
        return {"ok": False, "messaggio": f"Non sono riuscito a fare la copia di sicurezza ({e}): non ho cancellato niente."}
    with app.db.scrivi() as c:
        for tab in ("misure", "stati", "ultimo", "ciclo", "eventi", "finestre"):
            c.execute(f"DELETE FROM {tab}")
        c.execute("DELETE FROM meta WHERE k IN ('tg_notificati', 'fin_soglie')")
    try:
        vacuum(app.db)
    except Exception:
        log.exception("reset: compattazione non riuscita (non è grave)")
    log.warning("DATABASE AZZERATO dal pannello (da %s). Copia di sicurezza: %s", ip_client(h), copia.name)
    for s in app.servizi:
        s.sveglia.set()     # rileggi subito: i primi dati ricompaiono in pochi secondi
    return {"ok": True, "messaggio": "Database azzerato. I dati ricominciano da adesso.", "copia": copia.name}
