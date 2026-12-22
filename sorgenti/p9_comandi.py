# ==========================================================================
# COMANDI
# ==========================================================================

import contextlib
import argparse
import json
import logging
import signal
import socket
import sys
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from p1_nucleo import (
    FUNZIONI,
    AQUI,
    FONTI,
    NOMI,
    PASSWORD_MIN,
    VERSIONE,
    App,
    Config,
    ErroreConfig,
    cartella_log,
    fonte_predefinita,
    indirizzo_pubblico,
    log,
)
from p2_web import avvia_web
from p2_web_accesso import accesso_configurato, hash_password
from p2_web_calcoli import info_accesso
from p2_web_demo import RaccoltaDemo, riempi_demo
from p2_web_meteo import esterni_assicura
from p3_avvisi_invio import telegram_pronto
from p3_avvisi_sentinella import avvia_telegram_e_sentinella
from p6_manutenzione import avvia_manutenzione, cmd_backup, cmd_compatta, cmd_ripristina
from p8_controlli import boost_riprendi
from p8_plugin import plugin_ferma_tutti, plugin_ricarica
from p9_aggiorna import aggiorna_da_segnale


def imposta_log(base):
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%d/%m %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(cartella_log(base) / "pdc_pannello.log", maxBytes=1_000_000,
                                              backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stderr is not None:  # con pythonw (senza terminale) non c'e'
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        log.addHandler(sh)


def fmt_val(num, txt):
    if num is not None:
        return f"{num:g}"
    return txt if txt is not None else "-"


def cmd_stato(app):
    righe = app.db.ultimi()
    if not righe:
        print("Nessun dato salvato ancora. Avvia prima la raccolta.")
        return
    adesso = time.time()
    print(f"{'serie':26} {'valore':>12}   ultimo aggiornamento")
    for serie, ts, num, txt in righe:
        if serie.startswith("fsv."):
            continue
        eta = int(adesso - ts)
        quando = f"{eta} s fa" if eta < 120 else (f"{eta // 60} min fa" if eta < 7200 else f"{eta // 3600} h fa")
        print(f"{serie:26} {fmt_val(num, txt):>12}   {datetime.fromtimestamp(ts):%d/%m %H:%M:%S} ({quando})")
    nf = sum(1 for r in righe if r[0].startswith("fsv."))
    print(f"\n(+ {nf} impostazioni FSV della PdC salvate)")
    ac = info_accesso(app)
    if ac:
        print(f"Accesso {app.fonte['nome']}:", ac.get("esteso", ac.get("testo")))
    aperti = app.db.eventi_aperti()
    for _, cod, _liv, testo, _ in aperti:
        print(f"ANOMALIA APERTA [{cod}]: {testo}")


def cmd_diagnostica(app):
    da = int(time.time()) - 72 * 3600
    out = {"versione": VERSIONE, "generato": datetime.now().isoformat(timespec="seconds"), "serie": {}, "stati": {}}
    for f in FUNZIONI.values():
        if "diagnostica" in f:
            out.update(f["diagnostica"](app, da))
    with closing(app.db._c()) as c:
        for serie, ts, v in c.execute("SELECT serie, ts, valore FROM misure WHERE ts>=? AND serie NOT LIKE 'ciclo.%' "
                                      "ORDER BY serie, ts", (da,)):
            out["serie"].setdefault(serie, []).append([ts, v])
        for serie, ts, v in c.execute("SELECT serie, ts, valore FROM stati WHERE ts>=? AND serie NOT LIKE 'fsv.%' "
                                      "ORDER BY serie, ts", (da,)):
            out["stati"].setdefault(serie, []).append([ts, v])
    out["eventi"] = [list(e) for e in app.db.eventi_recenti(30)]
    p = app.base / "diagnostica" / "diagnostica.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Creato diagnostica/{p.name}: {len(out.get('campioni_ciclo', []))} campioni ciclo, {len(out['serie'])} serie. "
          f"Non contiene password ne' token.")


def cmd_imposta_password(app):
    import getpass
    acc = app.cfg.leggi()["accesso"]
    predefinito = acc.get("utente") or "admin"
    utente = input(f"Nome utente [{predefinito}]: ").strip() or predefinito
    while True:
        p1 = getpass.getpass(f"Password (minimo {PASSWORD_MIN} caratteri, non si vede mentre scrivi): ")
        p2 = getpass.getpass("Ripeti la password: ")
        if p1 != p2:
            print("Le due password non coincidono, riprova.")
        elif len(p1) < PASSWORD_MIN:
            print(f"Troppo corta: servono almeno {PASSWORD_MIN} caratteri (il pannello potra' essere visibile da internet).")
        else:
            break
    h = hash_password(p1)
    app.cfg.aggiorna(lambda raw: raw.setdefault("accesso", {}).update(utente=utente, password_hash=h, password=""))
    print(f"Fatto: utente '{utente}' e password salvati (la password e' conservata solo come hash).")


def riga_pronto(host, porta, app=None):
    """L'ultima riga dell'avvio: l'indirizzo pubblico se impostato, altrimenti quello della rete locale (o di questo computer).
    L'IP 'di rete' si ricava dalla route verso internet (niente pacchetti inviati davvero), cosi' si evitano
    gli adattatori virtuali di WSL/Hyper-V/VPN."""
    try:
        base = indirizzo_pubblico(app.cfg.leggi()) if app else ""
    except Exception:
        base = ""
    if base:
        return f"Pannello pronto: {base} (porta interna {porta})"
    ip = None
    if host not in ("127.0.0.1", "localhost", "::1"):  # in ascolto solo su questo computer: la rete di casa non arriva
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        except OSError:
            pass
        finally:
            s.close()
        if ip and ip.startswith(("127.", "169.254.")):
            ip = None
    return f"Pannello pronto: http://{ip or 'localhost'}:{porta}"


def cmd_ridecodifica(app):
    righe = valori = 0
    for f in FUNZIONI.values():
        if "ridecodifica" in f:
            r, v = f["ridecodifica"](app)
            righe, valori = righe + r, valori + v
    print(f"Rifatta la decodifica di {righe} campioni ({valori} valori).")


def cmd_telegram_prova(app):
    tg, err = telegram_pronto(app)
    if err:
        print("PROBLEMA:", err)
        return 1
    ok, msg = tg.invia_ora(tg.formatta("prova", "prova", "info", ""))
    print("Messaggio di prova inviato: controlla Telegram." if ok else f"NON inviato -> {msg}")
    return 0 if ok else 1


# comando da terminale -> funzione(app); None vale 0 (tutto bene). «avvia» e' il resto di main().
COMANDI = {"stato": cmd_stato, "ridecodifica": cmd_ridecodifica, "esporta-diagnostica": cmd_diagnostica, "imposta-password": cmd_imposta_password,
           "telegram-prova": cmd_telegram_prova, "compatta": cmd_compatta, "backup": cmd_backup, "ripristina": cmd_ripristina}


def _argomenti(argv):
    ap = argparse.ArgumentParser(description="Pannello locale pompa di calore Samsung EHS")
    ap.add_argument("comando", nargs="?", default="avvia",
                    choices=["avvia", *COMANDI])
    ap.add_argument("--una-volta", action="store_true", help="una sola lettura e poi mostra i valori")
    ap.add_argument("--demo", action="store_true", help="dati finti per provare l'interfaccia (nessun login)")
    ap.add_argument("--porta", type=int, help="porta web (altrimenti quella di config.json, 7000)")
    ap.add_argument("--host", help="indirizzo di ascolto (altrimenti quello di config.json)")
    ap.add_argument("--versione", action="store_true")
    return ap.parse_args(argv)


def _una_volta(app):
    for s in app.servizi:
        s.esegui_una_volta()
        if s.stato["messaggio"]:
            print(f"{NOMI[s.sigla]}: PROBLEMA: {s.stato['messaggio']}")
    cmd_stato(app)
    return 0


def _avvia_raccolta(app, demo):
    if demo:
        print("MODO DEMO: dati finti (30 giorni generati adesso), nessuna password.")
        sim = riempi_demo(app.db)
        RaccoltaDemo(app, sim).start()
    else:
        avvia_telegram_e_sentinella(app)
        avvia_manutenzione(app)
        esterni_assicura(app)
        app.avvia()


def _riprendi(app):
    try:
        plugin_ricarica(app)
    except Exception:
        log.exception("caricamento dei plugin fallito (il pannello parte lo stesso)")
    try:
        boost_riprendi(app)
    except Exception:
        log.exception("boost: ripresa dopo il riavvio")


def _spegni(app):
    app.ferma()
    try:
        plugin_ferma_tutti()
    except Exception:
        log.exception("arresto dei plugin")
    if getattr(app, "telegram", None):
        app.telegram.ferma()
        app.sentinella.fermo.set()
    if getattr(app, "manutenzione", None):
        app.manutenzione.fermo.set()


def _servi(app, a):
    """Raccolta, server web e attesa fino a Ctrl+C o «stop» del sistema."""
    _avvia_raccolta(app, a.demo)
    try:
        srv, _ = avvia_web(app, a.host, a.porta)
    except OSError as e:
        msg = f"Non riesco ad aprire la porta web ({e}). Un altro programma la usa? Cambia generale.porta in config.json."
        print(msg)
        log.error(msg)
        app.ferma()
        return 1
    _riprendi(app)
    porta = srv.server_address[1]
    log.info("%s", riga_pronto(srv.server_address[0], porta, app))
    if not a.demo and not accesso_configurato(app):
        log.warning("Manca la password del pannello. Si imposta con:  python3 pdc_pannello.py imposta-password")
    if hasattr(signal, "SIGHUP"):          # solo Linux/macOS: su Windows non esiste, resta il pulsante nella pagina
        signal.signal(signal.SIGHUP, lambda *_: threading.Thread(target=aggiorna_da_segnale, args=(app,), daemon=True).start())
    signal.signal(signal.SIGTERM, signal.default_int_handler)     # «stop» del sistema (systemd): si chiude come con Ctrl+C
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("Fermato.")
    _spegni(app)
    return 0


def _prepara_config(base, demo):
    """config.json: lo crea se manca e aggiunge le impostazioni nuove. -> codice d'uscita, oppure None per andare avanti."""
    cfg = Config(base / "config.json")
    if not cfg.esiste():
        cfg.crea_modello()
        print(f"Ho creato config.json (vuoto) in:\n  {base}\n"
              f"Aprilo con un editor di testo, compila almeno la sezione {fonte_predefinita()} (e netatmo), poi rilancia.")
        if not demo:
            return 0
    imposta_log(base)
    if not demo:
        try:
            if cfg.completa():
                print("config.json aggiornato: ho aggiunto le impostazioni nuove (le tue non sono state toccate).")
        except ErroreConfig as e:
            print("ERRORE:", e)
            return 1
    return None


def _avvia(app, a):
    """Il pannello vero e proprio: una sola copia alla volta, poi servizi e pagina web."""
    if not a.demo and not app.blocca_istanza():
        print("Un'altra copia del pannello e' gia' attiva (o la porta_lock e' occupata). Chiudila prima.")
        return 1
    log.info("Pannello %s avviato, fonte dei dati: %s", VERSIONE, app.fonte["nome"])
    ac = None if a.demo else info_accesso(app)
    if ac:
        log.info("%s: accesso con %s", app.fonte["nome"], ac["registro"])
    try:
        if a.una_volta:
            _una_volta(app)
            return 0
        return _servi(app, a)
    finally:
        srv = getattr(app, "server_web", None)
        if srv is not None:
            srv.shutdown()
        app.sblocca_istanza()


def main(argv=None, base=AQUI):
    for st in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            st.reconfigure(encoding="utf-8", errors="replace")
    a = _argomenti(argv)
    if a.versione:
        print(VERSIONE)
        return 0

    base = Path(base)
    esito = _prepara_config(base, a.demo)
    if esito is not None:
        return esito
    try:
        if a.demo:
            for n in ("dati/demo.db", "dati/demo.db-wal", "dati/demo.db-shm", "demo.db"):
                (base / n).unlink(missing_ok=True)
        app = App(base, demo=a.demo, tollera_db=(a.comando == "ripristina"))
    except ErroreConfig as e:
        print("ERRORE:", e)
        return 1

    if a.comando in COMANDI:
        return COMANDI[a.comando](app) or 0
    return _avvia(app, a)


if __name__ == "__main__":
    sys.exit(main())
