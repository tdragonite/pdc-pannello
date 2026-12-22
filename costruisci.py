#!/usr/bin/env python3
"""Riunisce sorgenti/*.py, sorgenti/fonti/*/, sorgenti/dati/*.json e sorgenti/web/* (js/ e css/ riuniti in app.js e app.css) in un unico pdc_pannello.py.  Uso:  python costruisci.py

I sorgenti sono moduli che dichiarano cosa usano gli uni dagli altri (controllo: ruff check --select F sorgenti/p*.py
sorgenti/fonti/*/fonte.py); gli import fra loro servono a quello e qui si tolgono."""
from pathlib import Path
from pprint import pformat
import ast
import base64, json
import py_compile
import re

AQUI = Path(__file__).resolve().parent
S = AQUI / "sorgenti"
assets = {}
CARTELLE = {"css": "app.css", "js": "app.js"}   # divisi per pagina/sezione: i file si incollano in ordine di nome
for nome, f in sorted((CARTELLE.get(f.name, f.name), f) for f in (S / "web").iterdir()):
    t = "".join(p.read_text(encoding="utf-8") for p in sorted(f.iterdir())) if f.is_dir() else f.read_text(encoding="utf-8")
    assert "'''" not in t, f"{nome}: contiene ''' (non incorporabile)"
    assets[nome] = t
# i colori delle schede (sc(...) in app.js) sono variabili CSS richiamate per nome: nel CSS sembrano inutilizzate, ma non lo sono
for c in re.findall(r"sc\('\w', '[^']*', '(\w+)'", assets["app.js"]):
    assert f"--{c}:" in assets["app.css"], f"app.css: manca il colore --{c}, lo usa app.js"
# il carattere viaggia dentro app.css: il pannello non chiede niente a siti esterni (licenza in sorgenti/font)
font = base64.b64encode((S / "font" / "geist-latin.woff2").read_bytes()).decode()
assert "url(geist-latin.woff2)" in assets["app.css"]
assets["app.css"] = assets["app.css"].replace("url(geist-latin.woff2)", f"url(data:font/woff2;base64,{font})")
vuoto = "const CL = {breve: [], versioni: []};"
assert vuoto in assets["app.js"]
cl = json.dumps(json.loads((S / "changelog.json").read_text(encoding="utf-8")), ensure_ascii=False, separators=(",", ":"))
assert "'''" not in cl
assets["app.js"] = assets["app.js"].replace(vuoto, f"const CL = {cl};")
blocco = "WEB_ASSETS = {\n" + "".join(f"    {n!r}: r'''{t}''',\n" for n, t in assets.items()) + "}"
viste = set()     # import esterni già scritti: il file unico ha uno spazio di nomi solo, il secondo sarebbe un doppione


def nomi_di(p):
    """I nomi definiti a livello di modulo (quelli dentro funzioni e classi non contano)."""
    nomi, da_vedere = set(), list(ast.parse(p.read_text(encoding="utf-8")).body)
    while da_vedere:
        n = da_vedere.pop()
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)):
            nomi.add(n.name)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            nomi.add(n.id)
        else:
            da_vedere += ast.iter_child_nodes(n)
    return nomi


dati = {f.stem: json.loads(f.read_text(encoding="utf-8")) for f in sorted((S / "dati").glob("*.json"))}


def riempi_dati(testo):
    """Ogni DATO("file.chiave") diventa il dato di sorgenti/dati/<file>.json."""
    return re.sub(r'DATO\("(\w+)\.(\w+)"\)', lambda m: pformat(dati[m[1]][m[2]], width=120, sort_dicts=False), testo)



def incolla(p):
    """Il sorgente senza gli import fra i moduli del pannello (controllando che i nomi esistano) e senza i doppioni."""
    righe = p.read_text(encoding="utf-8").splitlines(keepends=True)
    via = set()
    for n in ast.parse("".join(righe)).body:
        if not isinstance(n, (ast.Import, ast.ImportFrom)):
            continue
        modulo = getattr(n, "module", None) or ""
        if re.match(r"p\d_", modulo):
            definiti = nomi_di(S / f"{modulo}.py")
            for a in n.names:
                assert a.name in definiti, f"{p.name}: {modulo} non definisce {a.name}"
        else:
            nuovi = [a for a in n.names if (modulo, a.name, a.asname) not in viste]
            viste.update((modulo, a.name, a.asname) for a in nuovi)
            if len(nuovi) == len(n.names):
                continue
            if nuovi:       # in parte già importato: restano solo i nomi nuovi
                n.names = nuovi
                righe[n.lineno - 1] = ast.unparse(n) + "\n"
                via.update(range(n.lineno, n.end_lineno))
                continue
        via.update(range(n.lineno - 1, n.end_lineno))
    testo = "".join(r for i, r in enumerate(righe) if i not in via)
    testo = riempi_dati(testo)
    # dopo gli import rimasti: due righe vuote prima di funzioni e classi, una prima del resto
    return re.sub(r"^((?:import|from) .+\n)\n+(?!\n|import |from )(?=(def |class |@)?)",
                  lambda m: m[1] + ("\n\n" if m[2] else "\n"), testo, flags=re.MULTILINE)


out = parte = ""
def fonti():
    """Le fonti dei dati, subito dopo tutto il nucleo (le loro classi ne estendono le classi)."""
    t = ""
    for d in sorted((S / "fonti").iterdir()):
        conf = json.loads((d / "conf.json").read_text(encoding="utf-8"))
        t += f"#@@PARTE fonte_{d.name}@@\nFONTI[{d.name!r}] = {pformat(conf, width=120, sort_dicts=False)}\n"
        codice = d / "fonte.py"
        if codice.exists():
            t += incolla(codice)
    return t


for i, p in enumerate(sorted(S.glob("p[0-9]_*.py"))):
    t = incolla(p)
    t = t.replace("WEB_ASSETS = {}  # @@ASSETS@@  (riempito da costruisci.py: pagine, stile e script)", blocco)
    nome = p.stem.split("_")[1]    # più file con lo stesso nome (p2_web*.py) sono una parte sola
    if parte == "nucleo" != nome:
        out += fonti()
    if i and nome != parte:   # segnalibro di parte: serve al pannello per ricaricare a caldo solo le parti che cambiano (vedi p9_aggiorna.py)
        out += f"#@@PARTE {nome}@@\n"
    parte = nome
    out += t if t.endswith("\n") else t + "\n"
strumenti = (S / "strumenti.py").read_text(encoding="utf-8").replace(     # pdc_strumenti.py: parte comune + quelli delle fonti
    "#@@FONTI@@\n", "".join(p.read_text(encoding="utf-8") for p in sorted((S / "fonti").glob("*/strumenti.py"))))
strumenti = riempi_dati(strumenti)
(AQUI / "pdc_strumenti.py").write_text(strumenti, encoding="utf-8")
py_compile.compile(str(AQUI / "pdc_strumenti.py"), doraise=True)
dest = AQUI / "pdc_pannello.py"
dest.write_text(out, encoding="utf-8")
py_compile.compile(str(dest), doraise=True)
print(f"creato {dest.name}: {len(out.splitlines())} righe, {len(assets)} file web incorporati")
