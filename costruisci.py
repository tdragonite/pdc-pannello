#!/usr/bin/env python3
"""Riunisce sorgenti/*.py, sorgenti/fonti/*/ e sorgenti/web/* in un unico pdc_pannello.py.  Uso:  python costruisci.py"""
from pathlib import Path
from pprint import pformat
import json
import py_compile
import re

AQUI = Path(__file__).resolve().parent
S = AQUI / "sorgenti"
assets = {}
for f in sorted((S / "web").iterdir()):
    t = f.read_text(encoding="utf-8")
    assert "'''" not in t, f"{f.name}: contiene ''' (non incorporabile)"
    assets[f.name] = t
# i colori delle schede (sc(...) in app.js) sono variabili CSS richiamate per nome: nel CSS sembrano inutilizzate, ma non lo sono
for c in re.findall(r"sc\('\w', '[^']*', '(\w+)'", assets["app.js"]):
    assert f"--{c}:" in assets["app.css"], f"app.css: manca il colore --{c}, lo usa app.js"
blocco = "WEB_ASSETS = {\n" + "".join(f"    {n!r}: r'''{t}''',\n" for n, t in assets.items()) + "}"
out = ""
for i, p in enumerate(sorted(S.glob("[0-9]_*.py"))):
    t = p.read_text(encoding="utf-8")
    t = t.replace("WEB_ASSETS = {}  # @@ASSETS@@  (riempito da costruisci.py: pagine, stile e script)", blocco)
    if i:   # segnalibro di parte: serve al pannello per ricaricare a caldo solo le parti che cambiano (vedi 9_aggiorna.py)
        out += f"#@@PARTE {p.stem.split('_', 1)[1]}@@\n"
    out += t if t.endswith("\n") else t + "\n"
    if not i:   # subito dopo il nucleo: le fonti dei dati
        for d in sorted((S / "fonti").iterdir()):
            conf = json.loads((d / "conf.json").read_text(encoding="utf-8"))
            out += f"#@@PARTE fonte_{d.name}@@\nFONTI[{d.name!r}] = {pformat(conf, width=120, sort_dicts=False)}\n"
            codice = d / "fonte.py"
            if codice.exists():
                out += codice.read_text(encoding="utf-8")
strumenti = (S / "strumenti.py").read_text(encoding="utf-8").replace(     # pdc_strumenti.py: parte comune + quelli delle fonti
    "#@@FONTI@@\n", "".join(p.read_text(encoding="utf-8") for p in sorted((S / "fonti").glob("*/strumenti.py"))))
(AQUI / "pdc_strumenti.py").write_text(strumenti, encoding="utf-8")
py_compile.compile(str(AQUI / "pdc_strumenti.py"), doraise=True)
dest = AQUI / "pdc_pannello.py"
dest.write_text(out, encoding="utf-8")
py_compile.compile(str(dest), doraise=True)
print(f"creato {dest.name}: {len(out.splitlines())} righe, {len(assets)} file web incorporati")
