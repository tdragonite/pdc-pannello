# Impostazioni installatore (FSV) e regolazioni: lettura, valori ammessi, cronologia
import math
import time

from p1_nucleo import DATO, leggi_decimale
from p2_web_calcoli import _fsv

# --------------------------------------------------------------------------
# Impostazioni installatore (FSV): quello che la pompa comunica, in sola lettura
# --------------------------------------------------------------------------
# Codice: (nome, unita', valore di riferimento, minimo, massimo). Le etichette sono mie, in italiano; il significato
# dei codici viene dal manuale Samsung EHS Mono (riassunto nella guida FSV di Dwellsee). Il valore di riferimento e'
# quello "di fabbrica" di quel manuale: puo' variare da modello a modello, quindi e' solo un'indicazione.
FSV_MENU = DATO("fsv.menu")
FSV_CATALOGO = DATO("fsv.catalogo")
# Spiegazioni brevi sotto il nome (dal manuale Samsung EHS Mono / Gen 6 e dalla guida FSV di Dwellsee)
FSV_NOTE = DATO("fsv.note")
_FSV_SINO = set(DATO("fsv.sino"))
_FSV_VALORI = {c: {int(k): t for k, t in v.items()} for c, v in DATO("fsv.valori").items()}
_FSV_VALORI["2092"] = _FSV_VALORI["2091"]      # il termostato della zona 2 ha le stesse voci della zona 1
_FSV_MOLT = DATO("fsv.molt")


def _num_it(x):
    if isinstance(x, float) and x == int(x):
        x = int(x)
    return str(x).replace(".", ",")


def _fsv_numero(txt):
    try:
        return leggi_decimale(txt)
    except (TypeError, ValueError):
        return None


def _fsv_t(codice, grezzo, unita):
    """_fsv_testo per un valore grezzo (il numero lo ricava da solo)."""
    return _fsv_testo(codice, _fsv_numero(grezzo), grezzo, unita)


def _fsv_testo(codice, n, grezzo, unita):
    """Il valore come lo leggerebbe una persona: testo dove il codice e' una scelta, unita' dove c'e'."""
    if n is None:
        return str(grezzo)
    k = int(n) if n == int(n) else None
    if codice in _FSV_VALORI and k in _FSV_VALORI[codice]:
        return f"{_num_it(n)}\u00a0· {_FSV_VALORI[codice][k]}"      # prima il numero: non resta mai solo a capo
    if codice in _FSV_SINO and k in (0, 1):
        return f"{k}\u00a0· {'Sì' if k else 'No'}"
    if unita in _FSV_MOLT:
        m, u = _FSV_MOLT[unita]
        return f"{_num_it(n)} ({_num_it(n * m)} {u})"
    return f"{_num_it(n)} {unita}".strip()


def fsv_opzioni(cod):
    """Se il codice e' una scelta (non un numero libero): [[valore, testo], ...]; altrimenti None."""
    if cod in _FSV_VALORI:
        return [[k, t] for k, t in sorted(_FSV_VALORI[cod].items())]
    if cod in _FSV_SINO:
        return [[0, "No"], [1, "Sì"]]
    return None


def fsv_valore_valido(cod, valore):
    """-> (numero, errore). Si accetta solo cio' che il manuale prevede per quel codice: niente codici ignoti,
    niente valori fuori dai limiti, niente decimali (le impostazioni installatore vanno a passi di 1)."""
    cat = FSV_CATALOGO.get(cod)
    if not cat or cat[3] is None:
        return None, "Questo codice non e' nell'elenco del manuale: da qui non lo modifico."
    try:
        n = leggi_decimale(valore)
    except (TypeError, ValueError):
        return None, "Il valore non e' un numero."
    if not math.isfinite(n):
        return None, "Il valore non e' un numero."
    if n != int(n):
        return None, "Queste impostazioni vanno a numeri interi."
    n = int(n)
    opz = fsv_opzioni(cod)
    if opz is not None and n not in [o[0] for o in opz]:
        return None, "Valore non previsto per questo codice."
    if not (cat[3] <= n <= cat[4]):
        return None, f"Fuori dai limiti del manuale (da {_num_it(cat[3])} a {_num_it(cat[4])})."
    return n, None


def campi_registro(v, n):
    """Le voci dei registri «a|b|c…»: sempre n campi (quelli mancanti vuoti)."""
    return (v.split("|") + [""] * n)[:n]


def _richieste(app, prefisso):
    """{chiave: [(ts, prima, dopo, ip)]} delle modifiche mandate dal pannello; quelle rifiutate non sono modifiche (stanno nel registro dei comandi)."""
    out = {}
    for serie, ts, v in app.db.tutti("SELECT serie, ts, valore FROM stati WHERE serie LIKE ? ORDER BY ts", prefisso + "%"):
        prima, dopo, ip, esito = campi_registro(v, 4)
        if esito.startswith("inviato"):
            out.setdefault(serie[len(prefisso):], []).append((ts, prima, dopo, ip))
    return out


ATTESA_LETTURA_S = 7200            # entro quanto una richiesta non ancora riletta e' «in attesa»
ABBINA_RICHIESTA_S = 2 * 86400     # entro quanto un valore letto e' attribuito a una richiesta del pannello


def _cronologia_fsv(storia, richieste, nomi, unita, adesso):
    """Elenco dei cambi: quelli letti dalla pompa (prima -> dopo) e le richieste fatte dal pannello. Una richiesta
    seguita dalla lettura del valore chiesto diventa una sola voce 'dal pannello'; se la lettura non e' ancora
    arrivata resta 'in attesa'. Dal piu' recente."""
    voci, usate = [], set()
    for cod, st in storia.items():
        for i in range(1, len(st)):
            if st[i][1] == st[i - 1][1]:
                continue
            ts, dopo, prima = st[i][0], st[i][1], st[i - 1][1]
            fonte, ip, chiesta = "letto", "", None
            for k, (rts, _rprima, rdopo, rip) in enumerate(richieste.get(cod, [])):
                if (cod, k) not in usate and rts <= ts <= rts + ABBINA_RICHIESTA_S and _fsv_numero(rdopo) == _fsv_numero(dopo):
                    usate.add((cod, k))
                    fonte, ip, chiesta = "pannello", rip, rts
                    break
            voci.append({"ts": ts, "id": cod, "nome": nomi.get(cod, "Codice non in elenco"),
                         "prima": _fsv_t(cod, prima, unita.get(cod, "")),
                         "dopo": _fsv_t(cod, dopo, unita.get(cod, "")),
                         "fonte": fonte, "ip": ip, "chiesta": chiesta})
    for cod, lista in richieste.items():
        for k, (rts, rprima, rdopo, rip) in enumerate(lista):
            if (cod, k) in usate:
                continue
            attuale = storia.get(cod, [(0, "")])[-1][1]
            fatto = _fsv_numero(attuale) == _fsv_numero(rdopo)
            voci.append({"ts": rts, "id": cod, "nome": nomi.get(cod, "Codice non in elenco"),
                         "prima": _fsv_t(cod, rprima, unita.get(cod, "")),
                         "dopo": _fsv_t(cod, rdopo, unita.get(cod, "")),
                         "fonte": "pannello", "ip": rip, "chiesta": rts,
                         "stato": "gia' uguale" if fatto else ("in attesa" if adesso - rts < ATTESA_LETTURA_S else "non confermata")})
    voci.sort(key=lambda v: -v["ts"])
    return voci[:60]


def impostazioni_installatore(app, ult, cron_regolazioni=None):
    """Tutti i parametri FSV letti dalla pompa, raggruppati per menu, con la cronologia dei cambi.
    Le modifiche partono da /api/fsv (p8_controlli.py); qui si legge soltanto.
    cron_regolazioni: la cronologia delle regolazioni, se chi chiama l'ha gia' calcolata (altrimenti si legge qui)."""
    codici = sorted(k[4:] for k in ult if k.startswith("fsv."))
    righe = app.db.tutti("SELECT serie, ts, valore FROM stati WHERE serie LIKE 'fsv.%' ORDER BY serie, ts")
    storia = {}
    for serie, ts, v in righe:
        storia.setdefault(serie[4:], []).append((ts, v))
    richieste = _richieste(app, "fsvmod.")
    gruppi, letto, nomi, unita = {}, 0, {}, {}
    adesso = int(time.time())
    for cod in codici:
        r = ult["fsv." + cod]
        grezzo = r.testo if r.testo not in (None, "") else (_num_it(r.num) if r.num is not None else "")
        n = _fsv_numero(grezzo) if grezzo != "" else None
        cat = FSV_CATALOGO.get(cod)
        nome, un, rif, lo, hi = cat or ("Codice non in elenco", "", None, None, None)
        nomi[cod], unita[cod] = nome, un
        riga = {"id": cod, "nome": nome, "nota": FSV_NOTE.get(cod), "v": _fsv_testo(cod, n, grezzo, un), "noto": bool(cat),
                "rif": _fsv_testo(cod, float(rif), rif, un) if rif is not None else None,
                "diverso": bool(rif is not None and n is not None and abs(n - rif) > 1e-9),
                "limiti": f"da {_num_it(lo)} a {_num_it(hi)} {un}".strip().replace(" ", "\u00a0") if lo is not None else None,
                "fuori": bool(lo is not None and n is not None and not (lo - 1e-9 <= n <= hi + 1e-9)),
                "cambio": None, "n": n, "lo": lo, "hi": hi, "unita": un, "opzioni": fsv_opzioni(cod),
                "modificabile": bool(cat and lo is not None and n is not None), "attesa": None}
        st = storia.get(cod, [])
        if len(st) >= 2:
            riga["cambio"] = {"ts": st[-1][0], "prima": _fsv_t(cod, st[-2][1], un)}
        rq = richieste.get(cod, [])
        if rq:   # chiesto dal pannello ma la pompa non l'ha ancora riletto
            rts, _, rdopo, _ = rq[-1]
            if n is not None and _fsv_numero(rdopo) != n and (not st or st[-1][0] <= rts) and adesso - rts < 172800:
                riga["attesa"] = {"ts": rts, "dopo": _fsv_t(cod, rdopo, un),
                                  "vecchia": adesso - rts >= 7200}
        letto = max(letto, r.ts or 0)
        menu = cod[:2] if cat else "altri"
        gruppi.setdefault(menu, []).append(riga)
    out = []
    for m in sorted(gruppi, key=lambda x: (x == "altri", x)):
        out.append({"id": m, "titolo": FSV_MENU.get(m, "Altri codici letti dalla pompa"), "righe": gruppi[m]})
    tutte = [r for g in out for r in g["righe"]]
    return {"gruppi": out, "totale": len(tutte), "diversi": sum(1 for r in tutte if r["diverso"]),
            "cambiati": sum(1 for r in tutte if r["cambio"]), "fuori": sum(1 for r in tutte if r["fuori"]),
            "letto": letto,
            "cronologia": sorted(_cronologia_fsv(storia, richieste, nomi, unita, adesso)
                                 + (regolazioni_dati(app, ult, adesso)[1] if cron_regolazioni is None else cron_regolazioni),
                                 key=lambda v: -v["ts"])[:60]}


# --------------------------------------------------------------------------
# Regolazioni: temperatura e modo dell'acqua calda, modo della pompa
# --------------------------------------------------------------------------
REGOLAZIONI = DATO("regolazioni.cose")     # come le scrive la fonte sta nel suo conf.json
REG_MODI = DATO("regolazioni.modi")     # valore, nome, avviso da mostrare nella conferma


def reg_limiti_acs(ult):
    """Limiti del setpoint dell'acqua calda: sono gli FSV 1052 (minimo) e 1051 (massimo); senza, quelli di fabbrica."""
    lo, hi = _fsv(ult, "1052"), _fsv(ult, "1051")
    return int(FSV_CATALOGO["1052"][2] if lo is None else lo), int(FSV_CATALOGO["1051"][2] if hi is None else hi)


def reg_testo(cosa, v):
    d = REGOLAZIONI[cosa]
    if v is None or v == "":
        return "—"
    if d["tipo"] == "num":
        try:
            return f"{_num_it(round(float(v), 1))} {d['unita']}".strip()
        except (TypeError, ValueError):
            return str(v)
    return next((n for k, n, _ in REG_MODI.get(cosa, []) if k == v), str(v))


def _reg_uguali(cosa, a, b):
    if REGOLAZIONI[cosa]["tipo"] == "num":
        x, y = _fsv_numero(a), _fsv_numero(b)
        return x is not None and y is not None and abs(x - y) < 1e-9
    return str(a) == str(b)


def reg_attuale(ult, cosa):
    """Il valore di adesso di una regolazione (None se la pompa non l'ha comunicato)."""
    d = REGOLAZIONI[cosa]
    r = ult.get(d["serie"])
    return (r.num if d["tipo"] == "num" else r.testo) if r else None


def regolazioni_dati(app, ult, adesso):
    """Valori attuali, scelte possibili e modifiche in attesa. -> ({cosa: {...}}, cronologia)"""
    richieste = _richieste(app, "regmod.")
    out, cronologia = {}, []
    lo, hi = reg_limiti_acs(ult)
    for cosa, d in REGOLAZIONI.items():
        cur = reg_attuale(ult, cosa)
        riga = {"cosa": cosa, "nome": d["nome"], "gruppo": d["gruppo"], "valore": cur, "testo": reg_testo(cosa, cur),
                "unita": d["unita"], "attesa": None,
                "opzioni": [[k, n, av] for k, n, av in REG_MODI[cosa]] if cosa in REG_MODI else None,
                "lo": lo if cosa == "acs_setpoint" else None, "hi": hi if cosa == "acs_setpoint" else None,
                "modificabile": cur is not None}
        rq = richieste.get(cosa, [])
        if rq and cur is not None:
            rts, _, rdopo, _ = rq[-1]
            if not _reg_uguali(cosa, rdopo, cur) and adesso - rts < ATTESA_LETTURA_S:
                riga["attesa"] = {"ts": rts, "dopo": reg_testo(cosa, rdopo)}
        for rts, rprima, rdopo, rip in rq:
            cronologia.append({"ts": rts, "id": d["gruppo"], "nome": d["nome"], "prima": reg_testo(cosa, rprima),
                               "dopo": reg_testo(cosa, rdopo), "fonte": "pannello", "ip": rip, "chiesta": rts})
        out[cosa] = riga
    return out, cronologia
