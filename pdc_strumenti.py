#!/usr/bin/env python3
"""
pdc_strumenti.py - strumenti di appoggio per il progetto "pannello pompa di calore".

Fa queste cose, tutte con la sola libreria standard di Python (i comandi di una fonte dei dati, per esempio
quelli «st-» di SmartThings, sono elencati da «python pdc_strumenti.py --help»):

  nt-dump      salva i dati dello Smarther letti dalle API Netatmo (idem)
  rip-diag     diagnostica della «ripartenza prevista» dello Smarther: perche' c'e' o non c'e', quali pause usa
  sbrinamenti  elenca gli sbrinamenti trovati nel database, uno per uno, con i cambi di stato grezzi (per controllare il conteggio)
  analisi      UN file con tutti i dati (impostazioni, cicli, sbrinamenti, serie nel tempo) per farli analizzare a Claude

Usa un unico config.json nella stessa cartella dello script (lo stesso che
usera' poi il pannello vero). I token rinnovati vengono riscritti li' dentro.

Esempi:
    python pdc_strumenti.py nt-dump
    python pdc_strumenti.py rip-diag
    python pdc_strumenti.py analisi
    python pdc_strumenti.py sbrinamenti --giorni 28
"""

import contextlib
import argparse
import atexit
import bisect
from datetime import datetime
import functools
import getpass
import json
import platform
import math
import re
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

if sys.version_info < (3, 11):
    sys.exit(f"Serve Python 3.11 o piu' recente (hai la {sys.version.split()[0]}): scaricalo da python.org.")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pdc_pannello as pp            # sta accanto a questo script: stessi calcoli, rete e database del pannello
import itertools

CONFIG_PATH = HERE / "config.json"


# chiavi che non voglio nei dump (dati personali o inutili per l'analisi)
REDACT_KEYS = set(['address',
 'altitude',
 'city',
 'coordinates',
 'country',
 'email',
 'installedAppId',
 'lat',
 'latitude',
 'locationId',
 'lon',
 'longitude',
 'mail',
 'ownerId',
 'pseudo',
 'roomId',
 'street',
 'user',
 'zip'])
MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")


# --------------------------------------------------------------------------
# utilita'
# --------------------------------------------------------------------------

def say(*a):
    print(*a, flush=True)


def die(msg):
    print("\nERRORE: " + msg, file=sys.stderr, flush=True)
    sys.exit(1)


def save_cfg(percorso, valori):
    """Cambia solo queste chiavi, rileggendo il file com'è adesso: il pannello acceso intanto può aver rinnovato i token."""
    def scrivi(raw):
        for chiave in percorso:
            raw = raw.setdefault(chiave, {})
        raw.update(valori)
    pp.Config(CONFIG_PATH).aggiorna(scrivi)


def load_cfg():
    cfg = pp.Config(CONFIG_PATH)
    if not CONFIG_PATH.exists():
        cfg.crea_modello()
        say(f"Ho creato il file {CONFIG_PATH.name} (vuoto) in:\n  {CONFIG_PATH.parent}")
        say("Aprilo con il Blocco note, compila i campi che ti servono, poi rilancia lo stesso comando.")
        sys.exit(0)
    try:
        return cfg.leggi()
    except pp.ErroreConfig as e:
        die(str(e))


def http(metodo, url, headers=None, dati=None):
    """Come quella del pannello; se la rete non va il comando si ferma."""
    try:
        return pp.http_json(metodo, url, headers, dati)
    except pp.ErroreAPI as e:
        die(str(e))


def sanitize(obj, macs=None):
    """Toglie dati personali e sostituisce i MAC address con nomi neutri."""
    macs = {} if macs is None else macs
    if isinstance(obj, dict):
        return {k: ("<omesso>" if k in REDACT_KEYS else sanitize(v, macs)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v, macs) for v in obj]
    if isinstance(obj, str) and MAC_RE.match(obj):
        return macs.setdefault(obj.lower(), f"mac-{len(macs) + 1}")
    return obj


def write_dump(name, obj):
    cartella = HERE / "diagnostica"      # i file da mandare a Claude stanno in una cartella a parte, non in mezzo al resto
    cartella.mkdir(exist_ok=True)
    path = cartella / name
    path.write_text(json.dumps(sanitize(obj), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    say(f"  salvato: diagnostica/{path.name}  ({path.stat().st_size // 1024 + 1} KB)")
    return path


# --------------------------------------------------------------------------
# Diagnostica degli algoritmi del pannello (legge il database, non scrive niente)
# --------------------------------------------------------------------------

def _config_letta():
    """config.json com'e' su disco, senza valori aggiunti ({} se manca o non si legge)."""
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def _trova_db(esplicito=None):
    """Il database del pannello: --db, oppure quello indicato in config.json, oppure i posti soliti."""
    if esplicito:
        p = Path(esplicito).expanduser()
        return p if p.exists() else die(f"Non trovo il database: {p}")
    nome = _config_letta().get("generale", {}).get("database") or "dati/pdc.db"
    for c in (HERE / nome, HERE / "dati" / "pdc.db", HERE / "pdc.db"):
        if c.exists():
            return c
    return die("Non trovo il database del pannello. Lancia il comando dalla cartella del pannello, oppure indicalo con:\n"
               "  python pdc_strumenti.py rip-diag --db C:\\pdc\\dati\\pdc.db")


class _DbSolaLettura(pp.DB):
    """Il database del pannello, con le sue funzioni di lettura, aperto senza poterlo scrivere (ne' crearne le tabelle)."""

    def __init__(self, path):
        self._storia, self.path = None, str(path)

    def _c(self):
        return sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def _db_leggibile(path):
    """Apre il database in sola lettura (anche con il pannello acceso); se non si riesce, lavora su una copia temporanea,
    che sparisce da sola alla fine del comando. Ritorna (database, cartella della copia oppure None)."""
    import shutil
    import tempfile
    db = _DbSolaLettura(path)
    try:
        with db._c() as c:
            c.execute("SELECT 1 FROM misure LIMIT 1").fetchall()
        return db, None
    except sqlite3.Error:
        tmp = Path(tempfile.mkdtemp(prefix="pdc_diag_"))
        atexit.register(shutil.rmtree, tmp, True)                # la copia sparisce anche se il comando si ferma con un errore
        for suff in ("", "-wal", "-shm"):
            src = Path(str(path) + suff)
            if src.exists():
                shutil.copy2(src, tmp / (Path(path).name + suff))
        say("  (il database e' in uso: lavoro su una copia temporanea)")
        return _DbSolaLettura(tmp / Path(path).name), tmp


def _fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%d/%m %H:%M") if ts else "—"


def _valore(ult, serie, colonna=2):
    """Dal dizionario {serie: riga di «ultimo»}: il numero (o, con colonna=1, l'istante) dell'ultima lettura."""
    return ult[serie][colonna] if serie in ult else None


def _ripartenza(db, ult, ora, diag):
    casa = (_valore(ult, "casa.temperatura"), _valore(ult, "casa.temperatura", 1), _valore(ult, "casa.richiesta_calore") == 1.0)
    return pp.stima_ripartenza(SimpleNamespace(db=db), ora, casa, _valore(ult, "ciclo.esterna"), _valore(ult, "casa.setpoint"), diag=diag)


def _rip_pause(diag, ultime):
    pause = diag.get("pause")
    if pause is not None:
        buone = [p for p in pause if p["valida"]]
        say(f"\n2) Pause trovate nello storico (ultimi {pp.RIP_GIORNI} giorni): {len(pause)}, valide {len(buone)} "
            f"(ne servono {pp.RIP_MIN_CAMPIONI})")
        if diag.get("celle"):
            ce = diag["celle"]
            say(f"   celle da 5 minuti con dati: temperatura {ce['temperatura']}, richiesta {ce['richiesta']}, esterna {ce['esterna']}, target {ce['target']}")
        for p in pause[-ultime:]:
            if p["valida"]:
                say(f"   {_fmt_ts(p['da'])} -> {_fmt_ts(p['a'])}   OK   k={p['k']:.3f}/h  sovraelongazione {p['sovra']:.2f} °C")
            else:
                say(f"   {_fmt_ts(p['da'])} -> {_fmt_ts(p['a'])}   scartata: {p['motivo']}")
        if len(pause) > ultime:
            say(f"   (le ultime {ultime} su {len(pause)}; con --ultime N ne vedi di piu')")
        if not pause:
            say("   nessuna: servono cicli di riscaldamento di almeno 15 minuti seguiti da una pausa di almeno un'ora e dalla ripartenza.")


def _rip_parametri(diag):
    fit = diag.get("fit")
    if fit:
        say("\n3) Parametri stimati")
        say(f"   k (raffreddamento): {fit['k']:.3f} /ora   sovraelongazione: {fit['sovra']:.2f} °C   coda: {fit['coda_min']:.0f} min")
        say(f"   soglia di ripartenza: {fit['soglia']:.2f} °C" + (f" (target - {fit['scarto']:.2f})" if fit.get("scarto") is not None else ""))
        say(f"   basati su {fit['n']} pause, peso complessivo {diag.get('peso', 0):.1f}")
    elif diag.get("pause") is not None:
        fm = [m for m in diag.get("motivi", []) if m.startswith(("storico", "pause valide"))]
        say("\n3) Parametri stimati: non calcolabili (" + (fm[0] if fm else "storico insufficiente") + ")")


def _rip_stima(diag, eta, ora):
    say("\n4) Stima di adesso")
    if eta:
        d = diag.get("eta_dettagli", {})
        say(f"   ripartenza prevista: {datetime.fromtimestamp(eta):%H:%M} (tra {pp.durata_it(eta - ora)})")
        if d.get("soglia") is not None:
            say(f"   (casa di riferimento {d['t_rif']:.2f} °C, soglia {d['soglia']:.2f} °C)")
    else:
        motivi = diag.get("motivi") or ["motivo sconosciuto"]
        say("   nessuna stima, perche':" if len(motivi) > 1 else f"   nessuna stima: {motivi[0]}")
        if len(motivi) > 1:
            for m in motivi:
                say(f"    - {m}")


def cmd_rip_diag(cfg, args):
    """Perche' la «ripartenza prevista» c'e' o non c'e': usa le STESSE funzioni del pannello (pdc_pannello.py, stessa cartella)."""
    db_path = _trova_db(args.db)
    db, _ = _db_leggibile(db_path)
    ora = int(time.time())
    say(f"Diagnostica ripartenza prevista - {datetime.fromtimestamp(ora):%d/%m/%Y %H:%M}")
    say(f"Database: {db_path}  ({db_path.stat().st_size // (1024 * 1024)} MB)")

    with db._c() as c:
        ult = {r[0]: pp.Riga(*r) for r in c.execute("SELECT serie, ts, num, txt FROM ultimo").fetchall()}
        primo = c.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM misure WHERE serie='casa.temperatura'").fetchone()
    t_casa, ts_casa = _valore(ult, "casa.temperatura"), _valore(ult, "casa.temperatura", 1)
    esterna, target = _valore(ult, "ciclo.esterna"), _valore(ult, "casa.setpoint")
    richiesta = _valore(ult, "casa.richiesta_calore") == 1.0

    say("\n1) Dati dello Smarther nel database")
    if primo and primo[0]:
        say(f"   temperatura casa: {primo[2]} misure, dal {_fmt_ts(primo[0])} ({pp.durata_it(ora - primo[0])} di storico)")
    else:
        say("   nessuna misura di temperatura casa: lo Smarther non e' mai stato letto.")
    say(f"   adesso: casa {t_casa if t_casa is not None else '—'} °C (dato delle {_fmt_ts(ts_casa)}), target {target if target is not None else '—'}, "
        f"esterna {esterna if esterna is not None else '—'} °C, richiesta calore: {'SI' if richiesta else 'no'}")

    diag = {}
    try:
        eta = _ripartenza(db, ult, ora, diag)
    except Exception as e:
        die(f"Errore nel calcolo: {e}")
    _rip_pause(diag, int(args.ultime))
    _rip_parametri(diag)
    _rip_stima(diag, eta, ora)
    if args.salva:
        write_dump("rip_diag.json", {"ora": ora, "db": db_path.name, "t_casa": t_casa, "ts_casa": ts_casa, "esterna": esterna, "target": target,
                                     "richiesta": richiesta, "stima": eta, "diag": diag})


def _sbr_dubbi(r, cambi, wh):
    """Cose sospette nell'elenco degli sbrinamenti, da dire a parole. wh = (letture del contatore nel periodo, ...)."""
    dubbi = []
    if len(r["elenco"]) >= pp.SBR_MAX_ELENCO:
        dubbi.append(f"l'elenco e' limitato agli ultimi {pp.SBR_MAX_ELENCO}: il conteggio resta giusto")
    finiti = [x for x in r["elenco"] if not x["incorso"]]
    brevi, lunghi = sum(x["min"] < 2 for x in finiti), sum(x["min"] > 20 for x in finiti)
    if brevi:
        dubbi.append(f"{brevi} sbrinamenti sotto i 2 minuti: durano davvero cosi' poco o sono un dato isolato?")
    if lunghi:
        dubbi.append(f"{lunghi} sbrinamenti sopra i 20 minuti: insolito, controlla le righe sopra")
    vuoti, zero = sum(x["kwh"] is None for x in r["elenco"]), sum(x["kwh"] == 0 for x in r["elenco"])
    if vuoti:
        dubbi.append(f"{vuoti} senza kWh: manca il contatore dell'energia in quel momento")
    if zero:
        dubbi.append(f"{zero} con 0,00 kWh: il contatore e' a scatti, uno sbrinamento corto puo' cadere tra due scatti (e' normale)")
    if wh and wh[0]:
        dubbi.append(f"contatore dell'energia: {wh[0]} letture nel periodo")
    if cambi and not any(x == "on" for _, x in cambi):
        dubbi.append("ci sono cambi di stato ma nessuno e' 'on': guarda i valori della colonna sopra")
    return dubbi


def cmd_sbrinamenti(cfg, args):
    """Sbrinamenti nel database: i cambi di stato grezzi e l'elenco che ne ricava il pannello (stessa funzione del pannello)."""
    db_path = _trova_db(args.db)
    db, _ = _db_leggibile(db_path)
    ora = int(time.time())
    da = ora - int(args.giorni) * 86400
    say(f"Sbrinamenti - ultimi {args.giorni} giorni - {datetime.fromtimestamp(ora):%d/%m/%Y %H:%M}")
    say(f"Database: {db_path}  ({db_path.stat().st_size // (1024 * 1024)} MB)")
    with db._c() as c:
        cambi = c.execute("SELECT ts, valore FROM stati WHERE serie='pdc.sbrinamento' AND ts>? AND ts<=? ORDER BY ts", (da, ora)).fetchall()
        prima = c.execute("SELECT ts, valore FROM stati WHERE serie='pdc.sbrinamento' AND ts<=? ORDER BY ts DESC LIMIT 1", (da,)).fetchone()
        primo = c.execute("SELECT MIN(ts) FROM stati WHERE serie='pdc.sbrinamento'").fetchone()[0]
        ult = c.execute("SELECT ts, txt FROM ultimo WHERE serie='pdc.sbrinamento'").fetchone()
        wh = c.execute("SELECT COUNT(*), MIN(ts) FROM misure WHERE serie='en.totale_wh' AND ts>?", (da,)).fetchone()
    say("\n1) Cambi di stato grezzi (serie pdc.sbrinamento)")
    say(f"   stato prima del periodo: {prima[1] if prima else '— (nessun dato precedente)'}   primo dato in assoluto: {_fmt_ts(primo)}")
    say(f"   stato adesso: {ult[1] if ult else '—'} (letto alle {_fmt_ts(ult[0]) if ult else '—'})")
    prec = prima[0] if prima else None
    for ts, v in cambi:
        say(f"   {_fmt_ts(ts)}  ->  {v:<4}" + (f"  (dopo {round((ts - prec) / 60)} min)" if prec else ""))
        prec = ts
    if not cambi:
        say("   nessun cambio nel periodo.")
    r = pp.elenco_sbrinamenti(db, da, ora, ora)
    say(f"\n2) Sbrinamenti ricavati dal pannello: {r['n']}")
    for x in r["elenco"][::-1]:
        fine = "IN CORSO" if x["incorso"] else _fmt_ts(x["fine"])
        say(f"   {_fmt_ts(x['ts'])} -> {fine:<12} {x['min']:>3} min   "
            f"{('~' + format(x['kwh'], '.2f') + ' kWh') if x['kwh'] is not None else 'kWh n.d.':<12} "
            f"esterna {x['esterna'] if x['esterna'] is not None else '—'} °C")
    say(f"   totale {r['kwh'] if r['kwh'] is not None else '—'} kWh, durata media {r['media_min'] if r['media_min'] is not None else '—'} min, "
        f"esterna media {r['esterna'] if r['esterna'] is not None else '—'} °C")
    say("\n3) Cose da controllare")
    dubbi = _sbr_dubbi(r, cambi, wh)
    say("\n".join("   - " + d for d in dubbi) if dubbi else "   niente di strano.")
    if args.salva:
        write_dump("sbrinamenti.json", {"ora": ora, "db": db_path.name, "giorni": args.giorni, "cambi": cambi, "elenco": r})


# --------------------------------------------------------------------------
# Netatmo (Smarther)
# --------------------------------------------------------------------------

def nt_get(path, params=None):
    token = pp.TokenNT(pp.Config(CONFIG_PATH))
    try:
        code, js = token.chiama("GET", path + ("?" + urlencode(params) if params else ""))
    except (pp.ErroreAPI, pp.ErroreConfig) as e:
        die(str(e))
    if scope := getattr(token, "scope", None):
        say("Scope concessi al token Netatmo: " + (", ".join(scope) if isinstance(scope, list) else str(scope)))
    if code >= 400 or (isinstance(js, dict) and "error" in js):
        err = js.get("error") if isinstance(js, dict) else js
        die(f"Netatmo {path}: HTTP {code}: {err}\n"
            "Possibili cause: scope mancante nel token (rigeneralo dal portale selezionando quelli dello Smarther/BTicino), "
            "oppure token scaduto.")
    return js


def walk(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk(v, f"{path}.{k}" if path else k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk(v, f"{path}[{i}]")
    else:
        yield path, obj


def cmd_nt_dump(cfg, args):
    say("\nLeggo le case Netatmo ...")
    homesdata = nt_get("/api/homesdata")
    homes = homesdata.get("body", {}).get("homes", [])
    say("")
    write_dump("dump_netatmo_homesdata.json", homesdata)
    if not homes:
        die("Nessuna casa trovata: il token probabilmente non ha lo scope dello Smarther.")
    for i, home in enumerate(homes, 1):
        types = sorted({m.get("type", "?") for m in home.get("modules", [])})
        say(f"\nCasa {i}: {len(home.get('rooms', []))} stanze, tipi di modulo: {', '.join(types) or 'nessuno'}")
        status = nt_get("/api/homestatus", {"home_id": home["id"]})
        write_dump(f"dump_netatmo_homestatus_{i}.json", status)
        found = [(p, v) for p, v in walk(sanitize(status.get("body", {})))
                 if re.search(r"hum|temp|heat|boiler|therm|setpoint", p, re.IGNORECASE)]
        if found:
            say("  Valori interessanti trovati:")
            for p, v in found[:25]:
                say(f"    {p} = {v}")
        humidity = any(re.search(r"hum", p, re.IGNORECASE) for p, _ in found)
        say("  Umidita': " + ("TROVATA nei dati." if humidity else "NON trovata nei dati di questa casa."))
    say("\nFatto. Allega a Claude questi file (controllali prima con il Blocco note, NON config.json):")
    say("  dump_netatmo_homesdata.json\n  dump_netatmo_homestatus_*.json")


# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Analisi completa: tutto quello che il database sa, in UN file (legge il database, non scrive niente nel pannello)
# --------------------------------------------------------------------------

ANALISI_VERSIONE = 2
# Dati dell'impianto che NON vanno nel file (identificativi, nomi, posti): servono solo a riconoscere i dispositivi.
ANALISI_ESCLUDI = ['info.pdc.id_ocf',
 'info.pdc.vid',
 'info.pdc.registrata',
 'info.pdc.nome',
 'info.pdc.descrizione',
 'info.nt.id',
 'info.nt.casa',
 'info.nt.nome',
 'info.nt.stanza',
 'info.pdc.seriale',
 'info.nt.casa_id',
 'info.nt.stanza_id']
ANALISI_CONFIG_OK = ['intervallo_pdc_secondi', 'intervallo_netatmo_secondi', 'litri', 'prezzo_kwh']


def _arr(x, n=3):
    return None if x is None else round(x, n)


def _stat(vals):
    """Riassunto di una lista di numeri: quanti, minimo, percentili, massimo, media."""
    vs = sorted(v for v in vals if v is not None)
    n = len(vs)
    if not n:
        return None
    q = lambda p: vs[min(n - 1, int(p * (n - 1) + 0.5))]
    return {"n": n, "min": _arr(vs[0]), "p5": _arr(q(.05)), "p25": _arr(q(.25)), "mediana": _arr(q(.5)), "p75": _arr(q(.75)),
            "p95": _arr(q(.95)), "max": _arr(vs[-1]), "media": _arr(sum(vs) / n)}


@functools.cache
def _giorno_blocco(blocco):
    return time.strftime("%Y-%m-%d", time.localtime(blocco * 900))


def _giorno(ts):
    """Il giorno locale 'AAAA-MM-GG' di un istante. Si calcola una volta per blocco di 15 minuti (tutti i fusi orari, ora legale compresa,
    cambiano giorno su un multiplo di 15 minuti): con centinaia di migliaia di misure fa la differenza."""
    return _giorno_blocco(int(ts) // 900)


def _ore(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _fra(serie, t0, t1):
    """I valori di una serie ordinata tra t0 e t1 (estremi compresi)."""
    i, j = bisect.bisect_left(serie, (t0, float("-inf"))), bisect.bisect_right(serie, (t1, float("inf")))
    return [v for _, v in serie[i:j]]


def _sezione(out, nome, fn):
    """Una sezione che sbaglia non rovina le altre: l'errore finisce nel file e il resto va avanti."""
    try:
        out[nome] = fn()
    except Exception as e:
        out.setdefault("errori", {})[nome] = f"{type(e).__name__}: {e}"
        say(f"   (sezione «{nome}» non riuscita: {e})")


def _buchi(serie):
    """Intervallo tipico fra due misure e i buchi nei dati (piu' di 5 volte l'intervallo tipico, minimo 10 minuti)."""
    if len(serie) < 2:
        return {"intervallo_s": None, "buchi": 0, "minuti_senza_dati": 0, "buchi_maggiori": []}
    d = [b[0] - a[0] for a, b in itertools.pairwise(serie)]
    med = sorted(d)[len(d) // 2]
    lim = max(5 * med, 600)
    br = [(b[0] - a[0], a[0]) for a, b in itertools.pairwise(serie) if b[0] - a[0] > lim]
    br.sort(reverse=True)
    return {"intervallo_s": med, "buchi": len(br), "minuti_senza_dati": round(sum(x for x, _ in br) / 60),
            "buchi_maggiori": [{"da": _ore(t), "minuti": round(x / 60)} for x, t in br[:10]]}


def _segmenti_on(serie, soglia=0.5, vuoto_max=900):
    """[(inizio, fine)] dei tratti in cui la serie e' >= soglia. Un buco nei dati piu' lungo di vuoto_max chiude il tratto."""
    seg, ini, ult = [], None, None
    for ts, v in serie:
        if ini is not None and ts - ult > vuoto_max:
            seg.append((ini, ult))
            ini = None
        if v >= soglia:
            if ini is None:
                ini = ts
        elif ini is not None:
            seg.append((ini, ts))
            ini = None
        ult = ts
    if ini is not None:
        seg.append((ini, ult))
    return seg


SOGLIE_ESTERNA = [-5, 0, 5, 10, 15, 20]
CLASSI_ORDINE = ([f"< {SOGLIE_ESTERNA[0]} °C"] + [f"{a} .. {b} °C" for a, b in itertools.pairwise(SOGLIE_ESTERNA)]
                 + [f">= {SOGLIE_ESTERNA[-1]} °C", "?"])


def _classe_esterna(t):
    return "?" if t is None else CLASSI_ORDINE[bisect.bisect_right(SOGLIE_ESTERNA, t)]


def _raggruppa(elementi, chiave):
    """{chiave(elemento): [elementi]}, nell'ordine in cui arrivano."""
    gruppi = {}
    for x in elementi:
        gruppi.setdefault(chiave(x), []).append(x)
    return gruppi


def _tipico(righe, campo):
    """La mediana di un campo fra le righe (None se nessuna ce l'ha)."""
    return (_stat([r[campo] for r in righe]) or {}).get("mediana")


def _cicli_smarther(S):
    """Ogni periodo di richiesta calore dello Smarther con quello che e' successo in casa: da qui si vede l'isteresi vera."""
    ric, casa, est, setp = S.get("casa.richiesta_calore", []), S.get("casa.temperatura", []), S.get("ciclo.esterna", []), S.get("casa.setpoint", [])
    seg = _segmenti_on(ric)
    cicli = []
    for k, (t0, t1) in enumerate(seg):
        prossimo = seg[k + 1][0] if k + 1 < len(seg) else None
        chiuso = t1 < (ric[-1][0] - 60) if ric else False
        sp = pp.stato_a(setp, t0, 7200)
        c0, c1 = pp.stato_a(casa, t0, 900), pp.stato_a(casa, t1, 900)
        finestra = _fra(casa, t1, min(t1 + 5400, prossimo or t1 + 5400))
        picco = max(finestra) if finestra else None
        off_val = _fra(casa, t1, prossimo) if prossimo else []
        minimo = min(off_val) if off_val else None
        e = _fra(est, t0, prossimo or t1)
        cicli.append({"inizio": _ore(t0), "ts": t0, "on_min": round((t1 - t0) / 60, 1),
                      "off_min": round((prossimo - t1) / 60, 1) if prossimo else None,
                      "setpoint": sp, "casa_inizio": c0, "casa_fine_on": c1, "casa_picco_dopo": picco, "casa_minimo_off": minimo,
                      "sopra_setpoint": _arr(picco - sp, 2) if picco is not None and sp is not None else None,
                      "sotto_setpoint_alla_partenza": _arr(c0 - sp, 2) if c0 is not None and sp is not None else None,
                      "escursione": _arr(picco - minimo, 2) if picco is not None and minimo is not None else None,
                      "esterna_media": pp._media(e), "chiuso": bool(prossimo) or chiuso})
    complet = [c for c in cicli if c["off_min"] is not None]
    giorni = _raggruppa(cicli, lambda c: _giorno(c["ts"]))
    classi = _raggruppa(complet, lambda c: _classe_esterna(c["esterna_media"]))
    riassunto = {
        "n_periodi": len(cicli), "n_completi": len(complet),
        "durata_on_min": _stat([c["on_min"] for c in complet]), "pausa_min": _stat([c["off_min"] for c in complet]),
        "periodo_totale_min": _stat([c["on_min"] + c["off_min"] for c in complet]),
        "sopra_setpoint_dopo_lo_spegnimento": _stat([c["sopra_setpoint"] for c in complet]),
        "sotto_setpoint_alla_ripartenza": _stat([c["sotto_setpoint_alla_partenza"] for c in complet]),
        "escursione_casa": _stat([c["escursione"] for c in complet]),
        "per_giorno": {g: {"cicli": len(v), "on_min_totale": round(sum(c["on_min"] for c in v)), "on_min_mediano": _tipico(v, "on_min")}
                       for g, v in sorted(giorni.items())},
        "per_temperatura_esterna": {k: {"cicli": len(classi[k]), "on_min_mediano": _tipico(classi[k], "on_min"),
                                        "pausa_min_mediana": _tipico(classi[k], "off_min"),
                                        "sopra_setpoint_mediano": _tipico(classi[k], "sopra_setpoint")}
                                    for k in CLASSI_ORDINE if k in classi},
    }
    return {"nota": "Un 'periodo' = lo Smarther chiede calore (casa.richiesta_calore). sopra_setpoint = quanto la casa sale oltre il target dopo che lo "
                    "Smarther smette (entro 90 min); sotto_setpoint_alla_partenza = quanto era scesa sotto il target quando ha richiesto di nuovo "
                    "(e' l'isteresi che si vede davvero). Il sensore dello Smarther va a passi di 0,1 °C.",
            "riassunto": riassunto, "cicli": cicli[-600:]}


def _cicli_compressore(S):
    freq, est, man = S.get("ciclo.freq_compressore", []), S.get("ciclo.esterna", []), S.get("ciclo.mandata", [])
    seg = _segmenti_on(freq, 1, 600)
    cicli = []
    for k, (t0, t1) in enumerate(seg):
        prossimo = seg[k + 1][0] if k + 1 < len(seg) else None
        f = _fra(freq, t0, t1)
        e, m = _fra(est, t0, t1), _fra(man, t0, t1)
        cicli.append({"inizio": _ore(t0), "ts": t0, "on_min": round((t1 - t0) / 60, 1),
                      "off_min": round((prossimo - t1) / 60, 1) if prossimo else None,
                      "freq_media": pp._media(f), "freq_max": max(f, default=None),
                      "esterna_media": pp._media(e), "mandata_media": pp._media(m)})
    giorni = _raggruppa(cicli, lambda c: _giorno(c["ts"]))
    completi = [c for c in cicli if c["off_min"] is not None]
    return {"nota": "Un 'avvio' = il compressore passa da 0 Hz a piu' di 0. Molti avvii corti (sotto i 10 minuti) = la PdC fa 'short cycling'.",
            "riassunto": {"avvii": len(cicli), "avvii_sotto_10_min": sum(1 for c in cicli if c["on_min"] < 10),
                          "durata_on_min": _stat([c["on_min"] for c in completi]), "pausa_min": _stat([c["off_min"] for c in completi]),
                          "per_giorno": {g: {"avvii": len(v), "on_min_totale": round(sum(c["on_min"] for c in v))} for g, v in sorted(giorni.items())}},
            "cicli": cicli[-600:]}


def _profilo_per_esterna(S, modo_a):
    """Per ogni fascia di temperatura esterna: com'e' la PdC mentre scalda la casa (solo i campioni del compressore acceso)."""
    est, serie = S.get("ciclo.esterna", []), {k: S.get(s, []) for k, s in {'mandata': 'ciclo.mandata',
 'ritorno': 'ciclo.ritorno',
 'portata': 'ciclo.portata',
 'potenza_w': 'pot.watt',
 'vel_pompa': 'ciclo.vel_pompa'}.items()}
    acc = {}
    for ts, f in S.get("ciclo.freq_compressore", []):
        d = acc.setdefault(_classe_esterna(pp.stato_a(est, ts, 300)), {"tot": 0, "on": 0, "valori": {}})
        d["tot"] += 1
        if f > 0 and modo_a(ts) in (None, "casa"):
            d["on"] += 1
            v = {k: pp.stato_a(s, ts, 300) for k, s in serie.items()}
            v["freq_hz"] = f
            v["salto_mandata_ritorno"] = None if None in (v["mandata"], v["ritorno"]) else v["mandata"] - v["ritorno"]
            for k, x in v.items():
                if x is not None:
                    d["valori"].setdefault(k, []).append(x)
    colonne = ("freq_hz", "mandata", "ritorno", "salto_mandata_ritorno", "portata", "potenza_w", "vel_pompa")
    out = {k: {"campioni": d["tot"], "compressore_acceso_pct": round(100 * d["on"] / d["tot"], 1),
               **{c: _stat(d["valori"].get(c, [])) for c in colonne}}
           for k in CLASSI_ORDINE if (d := acc.get(k))}
    return {"nota": "Solo i campioni a compressore acceso in riscaldamento casa (valvola 'room'), divisi per temperatura esterna.", "fasce": out}


def _profilo_orario(S):
    """Media per ora del giorno (0-23): com'e' una giornata tipica."""
    out = {}
    for nome, serie in {'esterna': 'ciclo.esterna',
 'casa': 'casa.temperatura',
 'umidita_casa': 'casa.umidita',
 'umidita_esterna': 'esterna.umidita',
 'radiazione_w_m2': 'esterna.radsolare',
 'potenza_w': 'pot.watt',
 'richiesta_calore_pct': 'casa.richiesta_calore',
 'compressore_hz': 'ciclo.freq_compressore',
 'mandata': 'ciclo.mandata',
 'acqua_calda': 'acs.temperatura'}.items():
        acc = {h: [] for h in range(24)}
        for ts, v in S.get(serie, []):
            acc[time.localtime(ts).tm_hour].append(100 * v if nome == "richiesta_calore_pct" else v)
        out[nome] = [pp._media(acc[h], 2) for h in range(24)]
    return {"nota": "Lista di 24 valori: ora 0, 1, ... 23 (ora locale).", **out}


def _acqua_aria(S, serie_t, serie_u):
    """{giorno: media dell'acqua nell'aria in g/m3}: per ogni misura di umidita' si usa la temperatura piu' vicina (entro 15 minuti)."""
    T = S.get(serie_t) or []
    tt = [x[0] for x in T]
    somma = {}
    for ts, u in S.get(serie_u) or []:
        k = bisect.bisect_left(tt, ts)
        vicini = [T[j] for j in (k - 1, k) if 0 <= j < len(T) and abs(T[j][0] - ts) <= 900]
        if not vicini:
            continue
        t = min(vicini, key=lambda x: abs(x[0] - ts))[1]
        somma.setdefault(_giorno(ts), []).append(6.112 * math.exp(17.62 * t / (243.12 + t)) * u * 2.1674 / (273.15 + t))
    return {g: pp._media(v, 2) for g, v in somma.items()}


def _giornaliero(S, kwh_giorno):
    giorni = {}
    for nome, serie in {'esterna': 'ciclo.esterna',
 'casa': 'casa.temperatura',
 'umidita_casa': 'casa.umidita',
 'umidita_esterna': 'esterna.umidita',
 'setpoint': 'casa.setpoint',
 'mandata': 'ciclo.mandata',
 'ritorno': 'ciclo.ritorno',
 'acqua_calda': 'acs.temperatura',
 'potenza_w': 'pot.watt',
 'freq_hz': 'ciclo.freq_compressore'}.items():
        for ts, v in S.get(serie, []):
            giorni.setdefault(_giorno(ts), {}).setdefault(nome, []).append(v)
    acqua = {nome: _acqua_aria(S, st, su) for nome, (st, su) in (("acqua_aria_casa_g_m3", ("casa.temperatura", "casa.umidita")),
                                                                    ("acqua_aria_esterna_g_m3", ("ciclo.esterna", "esterna.umidita")))}
    radiazione = {}      # {giorno: {ora: [valori]}}: fino a ieri c'e' un valore orario (Stima Open-Meteo), da quando c'e' la stazione uno ogni 10 minuti (misura)
    for ts, v in S.get("esterna.radsolare", []):
        radiazione.setdefault(_giorno(ts), {}).setdefault(time.localtime(ts).tm_hour, []).append(v)
    out = {}
    for g in sorted(giorni):
        d = {}
        for nome, vals in giorni[g].items():
            if nome == "freq_hz":
                att = [v for v in vals if v > 0]
                d["compressore_acceso_pct"] = round(100 * len(att) / len(vals), 1)
                d["freq_media_acceso"] = pp._media(att)
            else:
                d[nome] = {"min": _arr(min(vals), 1), "media": pp._media(vals, 2), "max": _arr(max(vals), 1)}
        for nome, per_giorno in acqua.items():
            if per_giorno.get(g) is not None:
                d[nome] = per_giorno[g]
        rad = radiazione.get(g, {})
        if len(rad) >= 20:      # giorno quasi completo: media di ogni ora, poi somma dei W/m2 orari = Wh/m2
            d["radiazione_kwh_m2"] = round(sum(sum(v) / len(v) for v in rad.values()) / 1000, 2)
        d["energia_kwh_contatore"] = kwh_giorno.get(g)
        d["campioni"] = sum(len(v) for v in giorni[g].values())
        out[g] = d
    return out


def _griglia(S, t_fine, giorni, passo_fine=300, passo_lungo=1800, giorni_fine=14):
    """Tutte le serie ridotte a medie: passo 5 min negli ultimi 14 giorni, 30 min prima (come liste di numeri, null = nessun dato)."""
    out = {}
    for serie, dati in S.items():
        if not dati:
            continue
        pezzi = []
        limite = t_fine - giorni_fine * 86400
        for passo, a, b in ((passo_lungo, t_fine - giorni * 86400, limite), (passo_fine, limite, t_fine)):
            if b <= a:
                continue
            a0 = a - a % passo
            n = (b - a0) // passo + 1
            somma, cont = [0.0] * n, [0] * n
            for ts, v in dati:
                if a0 <= ts < a0 + n * passo:
                    i = (ts - a0) // passo
                    somma[i] += v
                    cont[i] += 1
            pezzi.append({"passo_s": passo, "da": a0, "da_testo": _ore(a0), "valori": [round(somma[i] / cont[i], 2) if cont[i] else None for i in range(n)]})
        out[serie] = pezzi
    return out


def _grezzi(S, t_fine, giorni):
    out = {}
    da = t_fine - giorni * 86400
    for serie, dati in S.items():
        r = [(t, v) for t, v in dati if t >= da]
        if r:
            out[serie] = {"t0": r[0][0], "dt": [0] + [y[0] - x[0] for x, y in itertools.pairwise(r)], "v": [round(v, 3) for _, v in r]}
    return {"nota": "Misure vere, non mediate: t0 = istante della prima misura (secondi Unix); dt[i] = secondi trascorsi dalla misura precedente (dt[0] = 0); "
                    "v[i] = valore. Il tempo della misura i e' t0 + somma(dt[0..i]).", "serie": out}


def _finestre_ricircolo(testo, dal_ts, ora):
    """[(inizio, fine)] delle finestre a ricircolo spento ('13:30-17:00,21:30-08:00'), giorno per giorno, da dal_ts a ora. Fine < inizio = passa la mezzanotte."""
    fasce = []
    for pezzo in str(testo).split(","):
        a, b = pezzo.strip().split("-")
        fasce.append((divmod(pp._minuti(a), 60), divmod(pp._minuti(b), 60)))
    lt = time.localtime(dal_ts)
    out = []
    for k in range(-1, int((ora - dal_ts) // 86400) + 2):
        for (h0, m0), (h1, m1) in fasce:
            w0 = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + k, h0, m0, 0, 0, 0, -1)))
            w1 = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + k, h1, m1, 0, 0, 0, -1)))
            if w1 <= w0:
                w1 += 86400
            if w1 > dal_ts and w0 < ora:                         # se il timer e' stato impostato a meta' finestra, si parte da li'
                out.append((max(w0, dal_ts), w1))
    return sorted(set(out))


def _raffreddamento_acs(S, stati, ora, finestre_testo, dal_ts):
    """Quanto scende la temperatura dell'acqua calda a ricircolo spento, finestra per finestra, e dopo quanto riparte la PdC."""
    temp = S.get("acs.temperatura", [])
    if len(temp) < 10:
        return None
    val = sorted((t, v) for sr, t, v in stati if sr == "pdc.valvola")
    cicli = pp.intervalli_on(val, ora, "tank")               # valvola sul bollitore = ciclo acqua calda
    righe = []
    for w0, w1 in _finestre_ricircolo(finestre_testo, dal_ts, ora):
        w1c = min(w1, ora)
        g0 = w0
        for i, f in cicli:                                       # se un ciclo acqua calda finisce dentro la finestra: i primi 20 minuti l'acqua si rimescola
            if i <= w0 < f + 1200:
                g0 = max(g0, f + 1200)
        rip = next((i for i, f in cicli if g0 < i < w1c), None)  # prima ripartenza della PdC per l'acqua calda
        g1 = rip or w1c
        riga = {"finestra": f"{_ore(w0)} -> {_ore(w1)}", "completa": w1 <= ora}
        if g1 - g0 < 1800:
            riga["nota"] = "troppo corta per misurare"
            righe.append(riga)
            continue
        v0, v1 = pp.stato_a(temp, g0, 1800), pp.stato_a(temp, g1, 1800)
        dentro = [(t, v) for t, v in temp if g0 <= t <= g1]
        if v0 is None or v1 is None or not dentro:
            riga["nota"] = "mancano i dati"
            righe.append(riga)
            continue
        ore = (g1 - g0) / 3600
        sale = max(v for _, v in dentro) - v0
        salti = sum(1 for (ta, va), (tb, vb) in itertools.pairwise(dentro) if va - vb >= 1.5 and tb - ta <= 900)
        riga.update({"da": _ore(g0), "a": _ore(g1), "ore_misurate": round(ore, 2), "temp_inizio": v0, "temp_fine": v1,
                     "gradi_persi": round(v0 - v1, 1), "gradi_ora": round((v0 - v1) / ore, 2),
                     "la_pdc_e_ripartita": bool(rip), "ore_prima_della_ripartenza": round((rip - w0) / 3600, 2) if rip else None,
                     "prelievo_probabile": salti > 0 or sale > 0.5,
                     "andamento_ogni_30_min": [[_ore(t)[-5:], pp.stato_a(temp, t, 1800)] for t in range(g0, g1 + 1, 1800)]})
        righe.append(riga)
    buone = [r["gradi_ora"] for r in righe if "gradi_ora" in r and not r["prelievo_probabile"] and r["ore_misurate"] >= 1]
    lunghe = [r["gradi_ora"] for r in righe if "gradi_ora" in r and not r["prelievo_probabile"] and r["ore_misurate"] >= 5]
    return {"nota": "Finestre a ricircolo spento (timer del ricircolo). Si misura dall'inizio della finestra fino a quando la PdC riparte per l'acqua calda (valvola sul bollitore) "
                    "o fino alla fine della finestra. 'prelievo_probabile' = salita della temperatura o crolli improvvisi (acqua fredda che entra): in quel caso il valore non e' pulito.",
            "finestre_usate": finestre_testo, "timer_attivo_dal": _ore(dal_ts),
            "mediana_gradi_ora_finestre_pulite": _arr(_stat(buone)["mediana"], 2) if buone else None,
            "mediana_gradi_ora_finestre_pulite_oltre_5_ore": _arr(_stat(lunghe)["mediana"], 2) if lunghe else None,
            "finestre": righe}


def _an_configurazione():
    j = _config_letta()
    if not j:
        return None
    trovati = {}

    def giu(o, p=""):
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ANALISI_CONFIG_OK and not isinstance(v, (dict, list)):
                    trovati[p + k] = v
                else:
                    giu(v, p + k + ".")
    giu(j)
    return trovati


def _an_distribuzioni(S):
    casa = [v for _, v in S.get("casa.temperatura", [])]
    isto = {}
    for v in casa:
        k = f"{round(v, 1):.1f}"
        isto[k] = isto.get(k, 0) + 1
    fr = {}
    for _, v in S.get("ciclo.freq_compressore", []):
        k = int(v // 10 * 10)
        fr[str(k)] = fr.get(str(k), 0) + 1
    return {"temperatura_casa_campioni_per_valore": dict(sorted(isto.items())),
            "setpoint_smarther_valori": sorted({v for _, v in S.get("casa.setpoint", [])}),
            "freq_compressore_campioni_per_fascia_10hz": dict(sorted(fr.items(), key=lambda x: int(x[0])))}


def _an_curva(S, stati, fsv):
    t1, t2, m1, m2 = (float(fsv[c]) for c in ("2011", "2012", "2021", "2022"))
    punti = []
    valv = [(t, v) for sr, t, v in stati if sr == "pdc.valvola"]
    valv_ts = [t for t, _ in valv]
    for ts, m in S.get("ciclo.mandata", []):
        e = pp.stato_a(S.get("ciclo.esterna", []), ts, 300)
        f = pp.stato_a(S.get("ciclo.freq_compressore", []), ts, 300)
        i = bisect.bisect_right(valv_ts, ts) - 1
        if i < 0 or valv[i][1] != "room" or ts - valv[i][0] < 600:        # solo riscaldamento casa, non subito dopo l'acqua calda
            continue
        if e is not None and f and f > 0:
            punti.append((e, m))
    diff = [m - pp.mandata_calcolata((t1, m1, t2, m2), e) for e, m in punti]
    return {"nota": "Mandata misurata (compressore acceso, valvola sul riscaldamento casa, da almeno 10 minuti) meno la mandata che la curva climatica prevede per quella temperatura esterna.",
            "curva": {"esterna_bassa": t1, "mandata_bassa": m1, "esterna_alta": t2, "mandata_alta": m2},
            "differenza_misurata_meno_curva": _stat(diff)}


def _an_ripartenza(db, ultimo, ora):
    diag = {}
    eta = _ripartenza(db, {r[0]: r for r in ultimo}, ora, diag)
    return {"stima": _ore(eta) if eta else None, "diag": diag}


def _an_cambi(stati):
    per = {}
    for serie, ts, v in stati:
        if serie.startswith(("fsv.", "info.")):
            continue
        per.setdefault(serie, []).append([_ore(ts), v])
    return {"nota": "Ogni cambio di stato (stati testuali: modo, valvola, sbrinamento, acceso/spento...). Le ultime 400 righe per serie.",
            "serie": {k: v[-400:] for k, v in sorted(per.items())}}


def _an_leggi(db, da, ora, giorni_ciclo):
    """Tutto quello che serve dal database, in una sola connessione."""
    with db._c() as c:
        nomi = [r[0] for r in c.execute("SELECT DISTINCT serie FROM misure").fetchall()]
        S = {n: c.execute("SELECT ts, valore FROM misure WHERE serie=? AND ts BETWEEN ? AND ? ORDER BY ts", (n, da, ora)).fetchall() for n in nomi}
        primo_ts = c.execute("SELECT MIN(ts) FROM misure").fetchone()[0]
        ultimo = c.execute("SELECT serie, ts, num, txt FROM ultimo ORDER BY serie").fetchall()
        stati = c.execute("SELECT serie, ts, valore FROM stati WHERE ts>=? ORDER BY serie, ts", (da - 86400,)).fetchall()
        eventi = c.execute("SELECT ts, codice, livello, testo, chiuso_ts FROM eventi WHERE ts>=? ORDER BY ts", (da,)).fetchall()
        ciclo_raw = c.execute("SELECT tipo, ts, hex FROM ciclo WHERE ts>=? ORDER BY ts", (ora - giorni_ciclo * 86400,)).fetchall() if giorni_ciclo > 0 else []
    return S, primo_ts, ultimo, stati, eventi, ciclo_raw


def _an_intestazione(ora, giorni, primo_ts):
    return {"formato": "pdc-analisi", "versione_formato": ANALISI_VERSIONE, "creato": _ore(ora), "creato_ts": ora,
            "fuso_orario_utc_offset_ore": time.localtime(ora).tm_gmtoff / 3600, "periodo_giorni": giorni,
            "primo_dato_nel_database": _ore(primo_ts) if primo_ts else None,
            "versione_pannello": pp.VERSIONE, "python": platform.python_version(),
            "come_leggerlo": "Tutte le ore sono locali (AAAA-MM-GG ore:minuti). Temperature in °C, potenze in W, energia in kWh, "
                                "frequenza compressore in Hz, portata in l/min. 'ts' = secondi Unix. Il calore prodotto e il COP sono STIME "
                                "(portata x salto termico); l'energia elettrica viene dal contatore della PdC (a scatti). Nessun token, password, "
                                "indirizzo o identificativo e' incluso."}


def _an_impianto(ultimo):
    ult = {}
    fsv = {}
    for serie, ts, n, t in ultimo:
        if serie in ANALISI_ESCLUDI:
            continue
        if serie.startswith("fsv."):
            fsv[serie[4:]] = t if t is not None else n
        else:
            ult[serie] = {"ts": _ore(ts), "num": n, "txt": t}
    return {"nota": "FSV = parametri installatore della PdC (letti da SmartThings). info.* = dati del dispositivo.", "fsv": fsv, "ultimo_valore_per_serie": ult}


def _an_scrivi(out, uscita, ora):
    nome = f"analisi_{datetime.fromtimestamp(ora):%d-%m-%Y_%H%M}.json"
    if uscita:                                              # lo usa il plugin «analisi»: scrive dove gli viene detto
        path, nome = Path(uscita), uscita
    else:
        cart = HERE / "diagnostica"
        cart.mkdir(exist_ok=True)
        path, nome = cart / nome, "diagnostica/" + nome
    testo = json.dumps(sanitize(out), ensure_ascii=False, separators=(",", ":"), default=str)
    path.write_text(testo, encoding="utf-8")
    kb = path.stat().st_size // 1024 + 1
    say(f"\nFatto. File salvato: {nome}  ({kb} KB)")
    if out.get("errori"):
        say("  Alcune sezioni non sono riuscite (l'errore e' scritto nel file): mandalo comunque.")
    if kb > 8000:
        say("  Il file e' grande: se la chat non lo accetta, rilancia con meno giorni, per esempio:  python pdc_strumenti.py analisi --giorni 14 --grezzi 0")


def _an_qualita(S):
    return {"nota": "Per ogni serie: quante misure, e i buchi (periodi senza dati piu' lunghi di 5 volte l'intervallo tipico, minimo 10 min).",
            "serie": {n: {"misure": len(v), "prima": _ore(v[0][0]), "ultima": _ore(v[-1][0]), "statistiche": _stat([x for _, x in v]), **_buchi(v)}
                      for n, v in sorted(S.items())}}


def _kwh_per_giorno(S):
    """{giorno: kWh} dal contatore della PdC: massimo meno minimo del giorno."""
    giorni = _raggruppa(S.get("en.totale_wh", []), lambda r: _giorno(r[0]))
    return {g: round((max(v for _, v in r) - min(v for _, v in r)) / 1000, 3) for g, r in giorni.items()}


def _an_eventi(eventi):
    codici = [e[1] for e in eventi]
    return {"nota": "Allarmi/avvisi del pannello nel periodo (ultimi 300).",
            "per_codice": {k: codici.count(k) for k in sorted(set(codici))},
            "elenco": [{"quando": _ore(e[0]), "codice": e[1], "livello": e[2], "testo": e[3], "chiuso": _ore(e[4]) if e[4] else None}
                       for e in eventi[-300:]]}


ANALISI_TOL = 150      # secondi: la stessa tolleranza dei modi usata per tutta l'analisi


def _an_modi(out, db, da, ora, S):
    """Funzione modo_a(ts): cosa faceva la pompa in quell'istante (se il calcolo dei modi fallisce, solo «casa» a compressore acceso)."""
    mod = None
    try:
        mod = pp.calcola_modi(db, da, ora, ANALISI_TOL, ora)["segmenti"]
    except Exception as e:
        out.setdefault("errori", {})["calcola_modi"] = str(e)
    inizi = [s[0] for s in mod] if mod else []

    def modo_a(ts):
        if not mod:
            return "casa" if pp.stato_a(S.get("ciclo.freq_compressore", []), ts, 600) else None
        i = bisect.bisect_right(inizi, ts) - 1
        return mod[i][2] if i >= 0 and mod[i][0] <= ts < mod[i][1] else None
    return modo_a


def _an_misure(out, S, stati, modo_a):
    """Le sezioni ricavate dalle misure: qualita', giorni, ore, cicli, distribuzioni, curva."""
    _sezione(out, "qualita_dati", lambda: _an_qualita(S))
    # --- giornaliero
    _sezione(out, "giornaliero", lambda: {"nota": "Per ogni giorno locale: minimo/media/massimo delle misure principali, energia dal contatore, % di tempo con compressore acceso.",
                                          "giorni": _giornaliero(S, _kwh_per_giorno(S))})
    _sezione(out, "profilo_orario", lambda: _profilo_orario(S))
    _sezione(out, "smarther_cicli", lambda: _cicli_smarther(S))
    _sezione(out, "compressore_cicli", lambda: _cicli_compressore(S))
    _sezione(out, "profilo_per_temperatura_esterna", lambda: _profilo_per_esterna(S, modo_a))

    _sezione(out, "distribuzioni", lambda: _an_distribuzioni(S))

    _sezione(out, "curva_climatica", lambda: _an_curva(S, stati, out["impianto"]["fsv"]))



def _an_calcoli(out, db, args, periodo, S, stati, ultimo):
    """Le sezioni che usano gli stessi calcoli del pannello. periodo = (da, ora)."""
    da, ora = periodo
    _sezione(out, "efficienza_pannello", lambda: pp.calcola_efficienza(db, da, ora, ANALISI_TOL, ora))
    bollitore = _config_letta().get("bollitore") or {}
    _sezione(out, "bollitore_pannello", lambda: pp.calcola_bollitore(db, da, ora, ora, int(bollitore.get("litri") or pp.LITRI_BOLLITORE)))
    spento = args.ricircolo_off or bollitore.get("ricircolo_spento")
    dal = args.ricircolo_dal or bollitore.get("ricircolo_dal")
    if spento and dal:
        say(f"  Raffreddamento acqua calda: fasce a ricircolo spento «{spento}», valide dal {dal}")
        _sezione(out, "raffreddamento_acs", lambda: _raffreddamento_acs(
            S, stati, ora, spento, int(time.mktime(time.strptime(dal, "%d-%m-%Y %H:%M")))))
    else:
        say("  Raffreddamento acqua calda saltato: mancano le fasce a ricircolo spento (config.json -> bollitore)")
    _sezione(out, "sbrinamenti", lambda: pp.elenco_sbrinamenti(db, da, ora, ora))

    _sezione(out, "ripartenza_prevista", lambda: _an_ripartenza(db, ultimo, ora))


def _an_serie(out, S, stati, eventi, ciclo_raw, args, fine):
    """Cambi di stato, eventi e serie nel tempo. fine = (ora, giorni)."""
    ora, giorni = fine
    # --- cambi di stato, eventi
    _sezione(out, "cambi_di_stato", lambda: _an_cambi(stati))
    _sezione(out, "eventi_e_allarmi", lambda: _an_eventi(eventi))
    # --- serie nel tempo
    _sezione(out, "serie_mediate", lambda: {"nota": "Medie a passo fisso. Ogni serie e' una lista di pezzi {passo_s, da, valori[]}: il valore i e' la media tra da+i*passo_s e da+(i+1)*passo_s.",
                                             "serie": _griglia(S, ora, giorni)})
    if int(args.grezzi) > 0:
        _sezione(out, "misure_grezze", lambda: _grezzi(S, ora, int(args.grezzi)))
    if ciclo_raw:
        _sezione(out, "ciclo_grezzo", lambda: {
            "nota": "I campioni grezzi del ciclo (SmartThings ehsCycleData), uno ogni 5 minuti per tipo: tipo 'outdoor' (28 byte) e 'indoor' (31 byte), "
                    "ogni byte in esadecimale (2 caratteri). Servono per cercare byte non ancora decodificati (per esempio il target di mandata).",
            "campioni": [{"tipo": t, "ts": ts, "ora": _ore(ts), "hex": h} for t, ts, h in ciclo_raw]})


def cmd_analisi(cfg, args):
    """Un solo file con tutto quello che il database sa: impostazioni, statistiche, cicli, sbrinamenti, serie nel tempo. Per l'analisi di Claude."""
    db_path = _trova_db(args.db)
    db, _ = _db_leggibile(db_path)
    ora = int(time.time())
    giorni = max(1, min(120, int(args.giorni)))
    da = ora - giorni * 86400
    say(f"Analisi completa - {datetime.fromtimestamp(ora):%d/%m/%Y %H:%M}")
    say(f"Database: {db_path}  ({db_path.stat().st_size // (1024 * 1024)} MB), ultimi {giorni} giorni")

    S, primo_ts, ultimo, stati, eventi, ciclo_raw = _an_leggi(db, da, ora, int(args.ciclo))
    S = {k: v for k, v in S.items() if v}
    if not S:
        die("Nel database non ci sono misure in questo periodo.")
    say(f"  {sum(len(v) for v in S.values())} misure in {len(S)} serie, dal {_ore(min(v[0][0] for v in S.values()))}")

    out = {"file": _an_intestazione(ora, giorni, primo_ts)}
    modo_a = _an_modi(out, db, da, ora, S)
    # --- impostazioni e stato attuale
    out["impianto"] = _an_impianto(ultimo)
    _sezione(out, "configurazione_pannello", _an_configurazione)
    _an_misure(out, S, stati, modo_a)
    _an_calcoli(out, db, args, (da, ora), S, stati, ultimo)
    _an_serie(out, S, stati, eventi, ciclo_raw, args, (ora, giorni))
    out["sezioni"] = [k for k in out if k not in ("file", "errori")]
    _an_scrivi(out, args.uscita, ora)


# i comandi propri di ogni fonte dei dati (sorgenti/fonti/<nome>/strumenti.py, inseriti qui sotto da costruisci.py)
COMANDI_FONTI = []

# --- strumenti della fonte SmartThings (comandi «st-») ---
REDIRECT_URI = "https://httpbin.org/get"
def _st_token():
    return pp.TokenST(pp.Config(CONFIG_PATH), None)


def st_get(path):
    try:
        code, js = _st_token().chiama("GET", path)
    except (pp.ErroreAPI, pp.ErroreConfig) as e:
        die(f"{e}\nPer OAuth lancia:  python pdc_strumenti.py st-oauth")
    if code == 401:
        die("SmartThings: 401 non autorizzato. Il token e' scaduto o sbagliato "
            "(i token personali PAT durano solo 24 ore: generane uno nuovo).")
    if code == 403:
        die("SmartThings: 403 vietato. Al token mancano i permessi (devono esserci almeno 'Devices: List, See').")
    if code == 429:
        die("SmartThings: 429 troppe richieste. Aspetta un minuto e riprova.")
    if code >= 400:
        die(f"SmartThings: errore HTTP {code}: {js}")
    return js


def find_ehs(cfg):
    items = st_get("/devices").get("items", [])
    return items, [d for d in items if pp.e_pompa(d)]


def _device_id(cfg, args):
    """Il dispositivo su cui lavorare: --device, oppure quello in config.json, oppure l'unica pdc trovata sull'account."""
    device_id = args.device or cfg["smartthings"].get("device_id")
    if not device_id:
        _, ehs = find_ehs(cfg)
        if len(ehs) != 1:
            die("Non riesco a capire quale sia la pdc: lancia 'st-devices' oppure usa --device <id>.")
        device_id = ehs[0]["deviceId"]
    return device_id


def cmd_st_devices(cfg, args):
    items, ehs = find_ehs(cfg)
    say(f"\nDispositivi trovati: {len(items)}")
    for d in items:
        mark = "  <-- pompa di calore Samsung EHS" if d in ehs else ""
        say(f"  {d.get('deviceId')}   {d.get('label') or d.get('name')}{mark}")
    if len(ehs) == 1 and not cfg["smartthings"].get("device_id"):
        cfg["smartthings"]["device_id"] = ehs[0]["deviceId"]
        save_cfg(("smartthings",), {"device_id": cfg["smartthings"]["device_id"]})
        say(f"\nHo salvato il device_id della pdc in {CONFIG_PATH.name}.")
    elif not ehs:
        say("\nNessuna pdc riconosciuta automaticamente: copia a mano il deviceId giusto in config.json.")


def cmd_st_dump(cfg, args):
    device_id = _device_id(cfg, args)
    say(f"\nLeggo lo stato completo del dispositivo {device_id} ...")
    status = st_get(f"/devices/{device_id}/status")
    device = st_get(f"/devices/{device_id}")
    say("")
    write_dump("dump_smartthings_status.json", status)
    write_dump("dump_smartthings_device.json", device)
    comps = status.get("components", {})
    say("\nRiepilogo di quello che espone la tua pdc:")
    for comp, caps in comps.items():
        n = sum(len(a) for a in caps.values())
        say(f"  componente '{comp}': {len(caps)} capability, {n} valori")
    say("\nFatto. Allega a Claude questi due file (NON config.json):")
    say("  dump_smartthings_status.json\n  dump_smartthings_device.json")


def cmd_st_capacita(cfg, args):
    """Chiede a SmartThings la definizione di ogni funzione della pdc (comandi e argomenti): serve a capire COME si
    comandano cose come i programmi dell'acqua calda, il boost o gli FSV. Non cambia niente sulla pompa."""
    device_id = _device_id(cfg, args)
    say(f"\nLeggo l'elenco delle funzioni del dispositivo {device_id} ...")
    device = st_get(f"/devices/{device_id}")
    trovate = {}
    for comp in device.get("components", []):
        for c in comp.get("capabilities", []):
            trovate.setdefault((c.get("id"), c.get("version", 1)), []).append(comp.get("id"))
    out = {}
    for (cid, ver), comps in sorted(trovate.items()):
        try:
            d = st_get(f"/capabilities/{cid}/{ver}")
        except (Exception, SystemExit) as e:  # st_get chiude con die(): una funzione che non si lascia leggere non ferma le altre
            out[cid] = {"componenti": comps, "errore": str(e)[:200]}
            continue
        out[cid] = {"versione": ver, "componenti": comps,
                    "attributi": sorted((d.get("attributes") or {}).keys()),
                    "comandi": {n: [{"nome": a.get("name"), "schema": a.get("schema")} for a in (c.get("arguments") or [])]
                                for n, c in (d.get("commands") or {}).items()}}
        say(f"  {cid}: {len(out[cid]['comandi'])} comandi")
    say("")
    write_dump("dump_smartthings_capacita.json", out)
    say("\nFatto. Allega a Claude questo file (NON config.json):\n  dump_smartthings_capacita.json")


def extract_code(text):
    text = text.strip()
    # pagina httpbin incollata per intero:  "code": "XXXX"
    m = re.search(r'"code"\s*:\s*"([^"]+)"', text)
    if m:
        return m.group(1)
    # indirizzo di ritorno:  ...?code=XXXX&...
    m = re.search(r"[?&]code=([^&\s\"']+)", text)
    if m:
        return m.group(1)
    return text.strip('"\' ')


def _chiedi_segreto(nome):
    """Chiede un segreto senza mostrarlo sullo schermo (se il terminale non lo permette, lo chiede in chiaro)."""
    try:
        say(f"({nome}: mentre incolli non si vede nulla, e' normale. Poi premi Invio.)")
        return getpass.getpass(f"{nome}: ").strip()
    except (EOFError, KeyboardInterrupt):
        raise
    except Exception:
        return input(f"{nome}: ").strip()


def cmd_st_oauth(cfg, args):
    oa = cfg["smartthings"]["oauth"]
    say("\n=== Autorizzazione OAuth SmartThings ===")
    say("Prima devi aver creato l'app OAuth con la SmartThings CLI (vedi la guida, punto 2).")
    cid = oa.get("client_id") or input("Client ID: ").strip()
    secret = oa.get("client_secret") or _chiedi_segreto("Client Secret")
    if not cid or not secret:
        die("Servono Client ID e Client Secret.")
    url = f"{pp.ST_BASE}/oauth/authorize?" + urlencode({
        "client_id": cid, "response_type": "code",
        "redirect_uri": REDIRECT_URI, "scope": "r:devices:* x:devices:*"})
    say("\n1) Apri questo indirizzo nel browser (meglio Chrome), accedi con l'account Samsung e consenti:\n")
    say(url)
    say("\n2) Ti ritrovi su una pagina bianca con del testo (httpbin.org). Cerca la riga  \"code\": \"XXXXXX\".")
    say("   Chiedo lettura (r:devices:*) e comando (x:devices:*, serve per accendere/spegnere dal pannello).")
    say("   Se compare un errore sui permessi, l'app OAuth non ha ancora lo scope di comando: vedi la guida del pannello,")
    say("   paragrafo 'Accendere e spegnere dal pannello'. Per la sola lettura puoi togliere ' x:devices:*' dall'indirizzo.")
    raw = input("\n3) Incolla qui il codice (o tutto il testo/indirizzo della pagina): ")
    code_value = extract_code(raw)
    if not code_value:
        die("Non ho trovato nessun codice.")
    code, js = http(
        "POST", f"{pp.ST_BASE}/oauth/token",
        {"Authorization": pp._basic(cid, secret), "Content-Type": "application/x-www-form-urlencoded",
         "Accept": "application/json"},
        {"grant_type": "authorization_code", "code": code_value,
         "redirect_uri": REDIRECT_URI, "client_id": cid},
    )
    if code != 200 or "access_token" not in js:
        die(f"Scambio del codice fallito (HTTP {code}): {js}\n"
            "Il codice dura pochissimo e si usa una volta sola: rifai il passo 1 e incolla subito.")
    save_cfg(("smartthings", "oauth"), {"client_id": cid, "client_secret": secret})
    _st_token().salva_token(js, 86400, ("smartthings", "oauth"))     # subito: il refresh token e' monouso
    say("\nFatto! Token OAuth salvati in config.json.")
    say(f"  scadenza access token: tra circa {int(js.get('expires_in', 0)) // 3600} ore (si rinnova da solo)")
    say("  Il refresh token e' monouso: non lanciare due programmi con lo stesso config.json contemporaneamente.")


def _comandi_st(sub):
    sub.add_parser("st-devices", help="elenca i dispositivi SmartThings e trova la pdc")
    sub.add_parser("st-oauth", help="procedura guidata per il token OAuth")
    d = sub.add_parser("st-capacita", help="salva i comandi che SmartThings espone per la pdc (non cambia nulla)")
    d.add_argument("--device", help="id del dispositivo (se non e' in config.json)")
    d = sub.add_parser("st-dump", help="salva lo stato completo della pdc")
    d.add_argument("--device", help="device id (altrimenti da config.json o auto)")
    return {"st-devices": cmd_st_devices, "st-oauth": cmd_st_oauth, "st-dump": cmd_st_dump, "st-capacita": cmd_st_capacita}


COMANDI_FONTI.append(_comandi_st)


def main():
    for s in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Strumenti di appoggio per il pannello pdc")
    sub = ap.add_subparsers(dest="cmd")
    delle_fonti = {}
    for registra in COMANDI_FONTI:
        delle_fonti.update(registra(sub))
    sub.add_parser("nt-dump", help="salva i dati Netatmo/Smarther")
    g = sub.add_parser("rip-diag", help="diagnostica della ripartenza prevista dello Smarther (legge il database, pannello anche acceso)")
    g.add_argument("--db", help="percorso del database (di solito lo trova da solo)")
    g.add_argument("--ultime", type=int, default=15, help="quante pause mostrare, le ultime (default 15)")
    g.add_argument("--salva", action="store_true", help="salva anche il rapporto in diagnostica/rip_diag.json")
    b = sub.add_parser("sbrinamenti", help="elenca gli sbrinamenti trovati nel database (legge il database, pannello anche acceso)")
    b.add_argument("--db", help="percorso del database (di solito lo trova da solo)")
    b.add_argument("--giorni", type=int, default=7, help="quanti giorni guardare (default 7)")
    b.add_argument("--salva", action="store_true", help="salva anche il rapporto in diagnostica/sbrinamenti.json")
    an = sub.add_parser("analisi", help="UN file con tutti i dati per l'analisi (legge il database, pannello anche acceso)")
    an.add_argument("--db", help="percorso del database (di solito lo trova da solo)")
    an.add_argument("--giorni", type=int, default=45, help="quanti giorni di storico includere (default 45, massimo 120)")
    an.add_argument("--ciclo", type=int, default=7, help="quanti giorni di campioni GREZZI del ciclo (byte del compressore) includere (default 7, 0 = nessuno)")
    an.add_argument("--grezzi", type=int, default=1, help="quanti giorni di misure GREZZE (non mediate) includere, gli ultimi (default 1, 0 = nessuna)")
    an.add_argument("--ricircolo-off", help="fasce a ricircolo SPENTO, tipo 13:00-17:00,22:00-07:00 (di solito da config.json -> bollitore)")
    an.add_argument("--uscita", help="scrive il file in questo percorso invece che in diagnostica/ (lo usa il plugin «analisi»)")
    an.add_argument("--ricircolo-dal", help="da quando valgono quelle fasce, 'GG-MM-AAAA HH:MM' (di solito da config.json -> bollitore)")
    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return
    if args.cmd in ("rip-diag", "sbrinamenti", "analisi"):        # non serve config.json e non ne crea
        {"rip-diag": cmd_rip_diag, "sbrinamenti": cmd_sbrinamenti, "analisi": cmd_analisi}[args.cmd](None, args)
        return
    cfg = load_cfg()
    {"nt-dump": cmd_nt_dump, **delle_fonti}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
