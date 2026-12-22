#!/usr/bin/env python3
"""Risposte del pannello su dati finti sempre identici, per il confronto prima/dopo una modifica.

    python prove/confronto.py prima.json      (prima di toccare il codice)
    python prove/confronto.py dopo.json       (dopo: i due file devono essere uguali)

Con un secondo argomento (cartella) ci scrive anche i file web ricostruiti, per prove/pagine.js.
Ricostruisce il pannello dai sorgenti in una cartella temporanea: nel progetto non scrive niente.
"""
import importlib.util
import json
import re
import random
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

PROGETTO = Path(__file__).resolve().parents[1]
ORA = 1_768_471_200        # 15-01-2026 11:00 (inverno: riscaldamento acceso)


def costruisci(dove):
    shutil.copytree(PROGETTO / "sorgenti", dove / "sorgenti")
    shutil.copy(PROGETTO / "costruisci.py", dove)
    subprocess.run([sys.executable, "-B", dove / "costruisci.py"], check=True, capture_output=True)
    spec = importlib.util.spec_from_file_location("pdc_pannello", dove / "pdc_pannello.py")
    modulo = importlib.util.module_from_spec(spec)
    sys.modules["pdc_pannello"] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def ferma_orologio(pp):
    time.time = lambda: float(ORA)

    class Fermo(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(ORA, tz)
    pp.datetime = Fermo
    random.seed(1)


def risposte(pp, base):
    pp.Config(base / "config.json").crea_modello()
    app = pp.App(base, demo=True)
    pp.riempi_demo(app.db, giorni=10)
    app.sessioni = pp.Sessioni(app.db)
    out = {}
    richieste = [(p, {}) for p in pp.API if not p.startswith("/api/aggiornamento")]
    richieste += [(p, {"giorni": ["7"]}) for p in ("/api/analisi", "/api/efficienza")]
    richieste += [("/api/storico", {"serie": ["risc.acqua,pot.watt"], "ore": ["48"]})]
    for percorso, q in richieste:
        chiave = percorso + json.dumps(q, sort_keys=True)
        try:
            out[chiave] = pp.API[percorso](app, {"_casa": ["1"], **q})
        except Exception as e:      # anche un errore deve restare identico prima e dopo
            out[chiave] = f"{type(e).__name__}: {e}"
    out["csv"] = pp.csv_esporta(app, {})[0].decode("utf-8", "replace")
    out["/api/push/chiave{}"] = "CHIAVE"     # casuale a ogni avvio
    testo = json.dumps(out, sort_keys=True, indent=1, default=str, ensure_ascii=False)
    testo = re.sub(r'("avviato": )\d+', r"\g<1>0", testo)     # orologio interno del sistema
    return testo.replace(str(base), "BASE").replace(pp.BUILD, "BUILD")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        pp = costruisci(base)
        ferma_orologio(pp)
        Path(sys.argv[1]).write_text(risposte(pp, base), encoding="utf-8")
        if len(sys.argv) > 2:
            web = Path(sys.argv[2])
            web.mkdir(exist_ok=True)
            for nome, testo in pp.WEB_ASSETS.items():
                (web / nome).write_text(testo, encoding="utf-8")
