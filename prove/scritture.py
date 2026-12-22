#!/usr/bin/env python3
"""Prova di ciò che scrive: indirizzi POST usati dalla pagina, boost che non si ripristina, config.json dagli strumenti.

    python prove/scritture.py
"""
import importlib.util
import json
import re
import tempfile
from pathlib import Path

from confronto import PROGETTO, costruisci

with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp).resolve()
    pp = costruisci(base)
    pp.log.disabled = True

    # ogni indirizzo a cui la pagina manda qualcosa esiste davvero
    js = "".join(p.read_text(encoding="utf-8") for p in (PROGETTO / "sorgenti/web/js").glob("*.js"))
    usati = set(re.findall(r"(?:inviaPost|finInvia|prova|inviaOp)\((?:'\w+', )?'(/api/[^']+)'", js))
    assert len(usati) > 10 and not usati - set(pp.API_POST), usati - set(pp.API_POST)

    # «Ferma boost» fallito: il controllore riprova subito, senza aspettare la scadenza
    pp.Config(base / "config.json").crea_modello()
    app = pp.App(base)
    pp._boost_scrivi(app, {"inizio": 0, "scade": 2**40, "obiettivo": 55, "sp_prima": 45, "modo_prima": "eco"})

    def rifiuta(*a):
        raise pp.ErroreAPI("rete", 0, "rete giù")
    pp._pompa, pp._reg_manda = lambda app: None, rifiuta
    assert pp._boost_ripristina(app, "fermato a mano")[0] is False
    mandati, giri = [], []
    pp._reg_manda = lambda app, pompa, cosa, v: mandati.append(cosa)
    pp.BOOST_PAUSA_S = 0
    pp._boost_vigila(app) if pp._boost_leggi(app).get("da_rimettere") else giri.append("fermo")
    assert not giri and mandati == ["acs_modo", "acs_setpoint"] and pp._boost_leggi(app) is None, (giri, mandati)

    # se il ripristino continua a fallire si rinuncia al trentesimo tentativo, con l'avviso
    pp._boost_scrivi(app, {"inizio": 0, "scade": 0, "obiettivo": 55, "sp_prima": 45, "modo_prima": "eco"})
    tentativi = []

    def rifiuta_e_conta(*a):
        tentativi.append(1)
        rifiuta()
    pp._reg_manda = rifiuta_e_conta
    pp._boost_vigila(app)
    assert len(tentativi) == 30 and pp._boost_leggi(app) is None and app.db.evento_aperto("boost_ripristino"), len(tentativi)

    # un aggiornamento a caldo che si rompe a metà rimette tutto com'era
    versione = pp.VERSIONE
    rotto = compile("VERSIONE = 'x'\nNUOVO = 1\n1 / 0\n", "parte", "exec")
    assert pp._esegui_parti("", {"p": None}, {"p": rotto})
    assert pp.VERSIONE == versione and not hasattr(pp, "NUOVO")

    # gli strumenti cambiano solo le loro chiavi: un token rinnovato intanto dal pannello resta
    spec = importlib.util.spec_from_file_location("pdc_strumenti", base / "pdc_strumenti.py")
    st = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(st)
    st.CONFIG_PATH = base / "config.json"
    st.pp.Config(st.CONFIG_PATH).aggiorna(lambda raw: raw["netatmo"].update(refresh_token="nuovo-del-pannello"))
    cfg = st.load_cfg()
    assert {"device_id", "pat", "oauth"} <= set(cfg["smartthings"]) and "refresh_token" in cfg["netatmo"], cfg["smartthings"]
    st.save_cfg(("smartthings", "oauth"), {"refresh_token": "nuovo-st"})
    # la diagnostica della ripartenza legge il database con le stesse righe del pannello
    pannello = st.pp.App(base)
    rec, adesso = st.pp.Rec(), int(st.time.time())
    for serie, v in (("casa.temperatura", 20.0), ("casa.setpoint", 19.0), ("ciclo.esterna", 8.0)):
        rec.num.append((serie, adesso, v, True))
    pannello.db.salva(rec, adesso)
    st.say = lambda *a: None
    st.cmd_rip_diag({}, st.SimpleNamespace(db=str(pannello.db.path), ultime=5, salva=False))
    scritto = json.loads(st.CONFIG_PATH.read_text(encoding="utf-8"))
    assert scritto["netatmo"]["refresh_token"] == "nuovo-del-pannello"
    assert scritto["smartthings"]["oauth"]["refresh_token"] == "nuovo-st"

with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp).resolve()
    pp = costruisci(base)
    pp.log.disabled = True
    pp.Config(base / "config.json").crea_modello()
    app = pp.App(base)

    # anomalie aperte: anche quella vecchia, sepolta da tante gia' chiuse
    app.db.evento_inserisci("vecchia", "errore", "x")
    for i in range(60):
        app.db.evento_inserisci(f"c{i}", "errore", "x")
        app.db.eventi_chiudi(f"c{i}", True)
    assert [e[1] for e in app.db.eventi_aperti()] == ["vecchia"]

    # un allarme spento mentre e' aperto si chiude; una regola rotta non ferma le altre
    se = pp.Sentinella(app)
    app.db.evento_inserisci("casa_fredda", "avviso", "x")
    app.cfg.aggiorna(lambda raw: raw["allarmi"]["casa_fredda"].update(attivo=False))

    def rotta(*a):
        raise KeyError("boom")
    passate = []
    se.REGOLE = {"nessun_dato": rotta, "casa_fredda": pp.Sentinella._r_casa_fredda,
                 "acs_bassa": lambda *a: passate.append(1)}
    assert "nessun_dato" in se.valuta() and passate and not app.db.evento_aperto("casa_fredda")

    # le iscrizioni alle notifiche entrano nel backup e tornano su una macchina senza
    push = base / "dati" / "push.json"
    push.parent.mkdir(exist_ok=True)
    push.write_text("{}", encoding="utf-8")
    (base / "copie").mkdir()
    copia = pp._crea_pacchetto(app, base / "copie")
    push.unlink()
    with tempfile.TemporaryDirectory() as lavoro:
        pp._estrai_copia(copia, lavoro)
        pp._rimetti_mancanti(app, lavoro)
    assert push.read_text(encoding="utf-8") == "{}"

    # database rotto: il finto DB di «ripristina» sa comunque mettere da parte il file
    Path(app.db.path).write_bytes(b"rotto" * 1000)
    for estr in ("-wal", "-shm"):
        Path(str(app.db.path) + estr).unlink(missing_ok=True)
    guasto = pp.App(base, tollera_db=True)
    assert pp._metti_da_parte(guasto, base / "copie", "prova").read_bytes().startswith(b"rotto")

    # la connessione si riusa solo se il corpo e' stato letto tutto
    from io import BytesIO
    from types import SimpleNamespace
    for intestazioni, chiude in (({"Content-Length": "3"}, False), ({}, False), ({"Content-Length": "9"}, True),
                                 ({"Transfer-Encoding": "chunked"}, True)):
        h = SimpleNamespace(rfile=BytesIO(b"abcdefghi"), headers=intestazioni)
        pp.Gestore.leggi_corpo(h, min(int(intestazioni.get("Content-Length", "0")), 3))
        assert h._chiudi is chiude, intestazioni

    # un lavoro di sottofondo che inciampa riparte dopo la pausa
    class Lavoro(pp.Giro):
        riprova_s = 7

        def lavoro(self):
            attese.append("giro")
            if attese.count("giro") == 1:
                raise ValueError
            return 3

        def aspetta(self, secondi):
            attese.append(secondi)
            if len(attese) == 4:
                self.fermo.set()
    attese = []
    Lavoro("prova", app).run()
    assert attese == ["giro", 7, "giro", 3], attese

print("OK: scritture")

# i colori ripetuti nel JavaScript sono gli stessi di :root
css = (PROGETTO / "sorgenti/web/css/00_base.css").read_text(encoding="utf-8")
radice = dict(re.findall(r"--([a-z0-9]+):(#[0-9a-f]{6})", css))
for nome, colore in re.findall(r"\b(casa|acs|sbr|est|en|amb): '(#[0-9a-f]{6})'", js):
    assert radice[nome] == colore, (nome, colore, radice[nome])
print("OK: colori")
