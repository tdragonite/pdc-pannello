#!/usr/bin/env python3
"""Prova della coda degli avvisi (Telegram e notifiche push), senza rete e con l'orologio finto.

    python prove/coda.py
"""
import tempfile
import time
from pathlib import Path

from confronto import costruisci

with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp).resolve()
    pp = costruisci(base)
    pp.log.disabled = True
    pp.Config(base / "config.json").crea_modello()
    app = pp.App(base)
    app.cfg.aggiorna(lambda raw: raw["avvisi"].update(max_messaggi_ora=2))
    tg = pp.Telegram(app)

    ora = [time.time()]
    time.time = lambda: ora[0]
    mandati, rotti = [], set()
    tg.destinazioni = lambda: ["telegram", "tel"]

    def manda(dove, codice, testo, muto=False):
        mandati.append((dove, codice))
        return dove not in rotti, "giù"
    tg.manda = manda

    def giro(dopo=0):
        ora[0] += dopo
        mandati.clear()
        tg._giro()
        return list(mandati)

    # risolto da solo durante il ritardo: nessun messaggio
    tg.accoda("apertura", "mai", "errore", "x")
    assert giro() == [] and not tg.coda

    # uno solo dei due riceve: si ritenta solo con l'altro, con attese crescenti
    app.db.evento_inserisci("a", "errore", "x")
    rotti.add("tel")
    tg.accoda("apertura", "a", "errore", "x")
    assert giro() == [("telegram", "a"), ("tel", "a")] and "a" in tg.notificati
    assert giro(59) == [] and giro(1) == [("tel", "a")]
    assert giro(119) == [] and giro(1) == [("tel", "a")]
    # al sesto tentativo si rinuncia
    assert [bool(giro(900)) for _ in range(4)] == [True, True, True, False] and not tg.coda

    # tutto rotto: non risulta avvisato
    ora[0] += 3600
    app.db.evento_inserisci("b", "errore", "x")
    rotti.update({"telegram", "tel"})
    tg.accoda("apertura", "b", "errore", "x")
    assert len(giro()) == 2 and "b" not in tg.notificati and tg.stato["messaggio"] == "giù" and not tg.ult_invio
    # ripristino prima di essere riusciti ad avvisare: sparisce tutto, in silenzio
    tg.ascolta("ripristino", "b", "info", "x")
    assert not tg.coda

    # limite orario: un solo avviso «troppi messaggi», il resto si butta; i forzati passano
    rotti.clear()
    for n in range(4):
        tg.accoda("riepilogo", f"r{n}", "info", "x")
    fatti = giro()
    assert [c for d, c in fatti if d == "telegram"] == ["r0", "r1", "troppi"] and not tg.coda, fatti
    tg.accoda("riepilogo", "f", "info", "x", forza=True)
    assert len(giro()) == 2

    # chi era stato avvisato riceve il ripristino
    ora[0] += 3600
    tg.ascolta("ripristino", "a", "info", "x")
    assert giro() == [("telegram", "a"), ("tel", "a")] and "a" not in tg.notificati

    # senza destinatari il messaggio aspetta un'ora e poi si butta
    tg.destinazioni = lambda: []
    tg.accoda("riepilogo", "z", "info", "x")
    assert giro(3600) == [] and tg.coda
    assert giro(1) == [] and not tg.coda

print("OK: coda")
