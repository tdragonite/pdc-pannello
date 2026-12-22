#!/usr/bin/env python3
"""Prova di «ripristina»: rimette database, plugin e loghi mancanti, e se l'estrazione fallisce non tocca il database.

    python prove/ripristino.py
"""
import shutil
import tempfile
from pathlib import Path

from confronto import costruisci

with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp).resolve()
    pp = costruisci(base)
    pp.Config(base / "config.json").crea_modello()
    app = pp.App(base)
    plugin, loghi = base / "plugin", base / "dati" / "loghi"
    for f in (plugin / "uno.py", plugin / "due.py", loghi / "samsung.svg"):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("copia")
    app.db.meta_set("prova", "copia")
    pp.fai_backup(app)
    app.db.meta_set("prova", "dopo")
    (plugin / "uno.py").write_text("piu' nuovo")
    (plugin / "due.py").unlink()
    shutil.rmtree(loghi)

    vera, giri = pp._estrai_copia, []

    def guasta(*a):
        if giri:                # il primo giro e' l'elenco delle copie, il secondo il ripristino vero
            raise OSError("disco pieno")
        giri.append(1)
        return vera(*a)

    wal = Path(app.db.path + "-wal")
    aperta = app.db._c()        # una connessione aperta tiene in vita il file -wal
    aperta.execute("SELECT * FROM meta").fetchall()
    app.db.meta_set("altro", "1")
    pp._estrai_copia = guasta
    risposte = iter(["1", "SI", "n"])
    try:
        pp.cmd_ripristina(app, lambda _: next(risposte))
    except OSError:
        pass
    assert wal.exists(), "-wal cancellato prima di avere il ricambio"
    aperta.close()

    pp._estrai_copia = vera
    risposte = iter(["1", "SI", "n"])
    assert pp.cmd_ripristina(app, lambda _: next(risposte)) == 0
    assert app.db.meta_get("prova") == "copia"
    assert (plugin / "uno.py").read_text() == "piu' nuovo"
    assert (plugin / "due.py").read_text() == (loghi / "samsung.svg").read_text() == "copia"
    print("ripristino: OK")
