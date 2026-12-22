# ==========================================================================
# WEB, calcoli sui dati: interrogazioni, modi, energia, curva
# ==========================================================================

# --------------------------------------------------------------------------
# Interrogazioni sui dati
# --------------------------------------------------------------------------

import bisect
import time
from contextlib import closing

from p1_nucleo import FUNZIONI, DATO, TEMPLATE, ritardata, tempo


def soglie_umidita(app):
    """[giallo, rosso]: le soglie dell'umidita' (Impostazioni > Avvisi > Umidita'), uniche per Telegram, Dashboard e grafico."""
    c = app.cfg.leggi().get("umidita") or {}
    try:
        g, r = float(c["giallo"]), float(c["rosso"])
    except (KeyError, TypeError, ValueError):
        g, r = TEMPLATE["umidita"]["giallo"], TEMPLATE["umidita"]["rosso"]
    return [g, max(g, r)]


def q_serie(db, serie, da, a):
    return db.tutti("SELECT ts, valore FROM misure WHERE serie=? AND ts BETWEEN ? AND ? ORDER BY ts", serie, int(da), int(a))


def q_primo_ts(db, serie="ciclo.freq_compressore"):
    """Quando e' il primo dato di una serie (di predefinito il compressore: serve a sapere se il periodo di confronto e' coperto)."""
    r = db.uno("SELECT MIN(ts) FROM misure WHERE serie=?", serie)
    return r[0] if r and r[0] is not None else None


def q_valore_a(db, serie, t):
    r = db.uno("SELECT valore FROM misure WHERE serie=? AND ts<=? ORDER BY ts DESC LIMIT 1", serie, int(t))
    return r[0] if r else None


def q_cambi(db, serie, da, a):
    """[(ts, stato)]: lo stato che c'era a 'da' e poi tutti i cambi fino ad 'a'."""
    with closing(db._c()) as c:
        prima = c.execute("SELECT valore FROM stati WHERE serie=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                          (serie, int(da))).fetchone()
        dopo = c.execute("SELECT ts, valore FROM stati WHERE serie=? AND ts>? AND ts<=? ORDER BY ts",
                         (serie, int(da), int(a))).fetchall()
    return ([(int(da), prima[0])] if prima else []) + list(dopo)


def stato_a(serie, t, tempo_max=None):
    """Il valore di [(ts, valore)] ordinata che valeva all'istante t (None se non c'e' o e' piu' vecchio di tempo_max secondi)."""
    i = bisect.bisect_right(serie, t, key=lambda x: x[0]) - 1
    if i < 0 or (tempo_max is not None and t - serie[i][0] > tempo_max):
        return None
    return serie[i][1]


MODI = ("casa", "acs", "sbr", "riposo", "nodati")
PARTI_EL = ("casa", "acs", "sbr", "riposo")     # come si divide l'energia elettrica: riscaldamento, acqua calda, sbrinamento, standby


def el_totale(g):
    """Energia elettrica totale (kWh) di un giorno o di un periodo di calcola_efficienza: somma delle sue parti."""
    return sum(g["el_" + k] for k in PARTI_EL)


def campioni_freq(db, da, a, soglia=5.0):
    """{ts: Hz} del compressore, senza i campioni 'fantasma': ogni tanto una fonte in ritardo consegna un campione di ciclo con Hz>0
    e mandata alta mentre l'acqua dell'impianto (INDOOR, in tempo reale) dice che la pdc e' ferma da minuti. Il campione con
    Hz>0 si scarta se la sua mandata e' lontana piu' di 'soglia' gradi da TUTTE le letture dell'acqua nei 2 minuti prima e dopo.
    Una sola lettura non basta: quando la valvola cambia, l'acqua crolla di 15 gradi in pochi secondi."""
    freq = dict(q_serie(db, "ciclo.freq_compressore", da, a))
    if not any(v > 0 for v in freq.values()):
        return freq
    mandata = dict(q_serie(db, "ciclo.mandata", da, a))
    acqua = q_serie(db, "risc.acqua", da - 180, a + 180)
    if not acqua or not mandata:
        return freq
    at = [t for t, _ in acqua]
    storia = db.storia_fonte()
    for ts, hz in list(freq.items()):
        if hz <= 0 or ts not in mandata or not ritardata(storia, ts):
            continue
        vicine = [v for _, v in acqua[bisect.bisect_left(at, ts - 120):bisect.bisect_right(at, ts + 120)]]
        if vicine and all(abs(mandata[ts] - v) > soglia for v in vicine):
            freq[ts] = 0.0
    return freq


MODI_ESTENSIONE = 6 * 3600     # quanto si guarda oltre i bordi della finestra per trovare inizio e fine veri del primo e dell'ultimo tratto


def _celle_modi(db, finestra, tolleranza, ora, passo, sbr, estendi):
    """Il modo di ogni cella di `passo` secondi: [(inizio, fine, modo)]."""
    da, a = finestra
    inizio = da - da % passo
    freq = campioni_freq(db, inizio, a)
    freq_ts = sorted(freq)
    battiti = [ts for ts, _ in q_serie(db, "acs.temperatura", inizio - tolleranza, a)]
    cambi = q_cambi(db, "pdc.valvola", inizio, a)
    cella, celle = inizio, []
    noto = None  # (fine cella, modo) dell'ultimo campione vero del compressore
    in_ritardo = ritardata(db.storia_fonte(), ora)
    while cella < a:
        fine = cella + passo
        j = bisect.bisect_left(freq_ts, cella)
        campione = freq_ts[j] if j < len(freq_ts) and freq_ts[j] < fine else None
        k = bisect.bisect_left(battiti, cella - tolleranza)
        presente = campione is not None or (k < len(battiti) and battiti[k] < fine)
        if not presente:
            modo = "nodati"
        elif campione is not None and freq[campione] > 0:
            modo = "casa" if stato_a(cambi, campione) in (None, "room") else "acs"
        elif (campione is None and cella >= ora - 600 and noto and noto[1] in ("casa", "acs")
              and cella - noto[0] <= 600 and in_ritardo):
            # ultimi minuti: il campione del compressore puo' arrivare con parecchi minuti di
            # ritardo, quindi non e' ancora presente. Si tiene lo stato dell'ultimo campione VERO
            # (non quello di celle gia' dedotte), purche' recente.
            modo = noto[1]
        else:
            modo = "riposo"
        if campione is not None:
            noto = (min(fine, a), modo)
        if not estendi and modo in ("casa", "acs") and sum(max(0, min(fine, y) - max(cella, x)) for x, y in sbr) * 2 > passo:
            modo = "sbr"      # lo sbrinamento non e' ne' riscaldamento ne' acqua calda: la sua energia non entra nei COP
        celle.append((cella, min(fine, a), modo))
        cella = fine
    return celle


def _segmenti_uniti(celle, da):
    """Celle vicine con lo stesso modo -> un segmento solo, tagliato all'inizio della finestra."""
    segmenti = []
    for c0, c1, m in celle:
        if segmenti and segmenti[-1][2] == m:
            segmenti[-1][1] = c1
        elif c1 > da:
            segmenti.append([max(c0, da), c1, m])
    return segmenti


def _orari_veri(segmenti, sbr, finestra, ora, intorno):
    """Inizio e fine veri di ogni tratto: diversi solo per il primo e l'ultimo, tagliati dalla finestra (si guarda oltre con intorno(da, a))."""
    da, a = finestra
    reali = [[s0, s1] for s0, s1, _ in segmenti]
    s0, s1, m = segmenti[0]
    if s0 <= da and m not in ("nodati", "sbr"):
        prima = intorno(da - MODI_ESTENSIONE, s1)
        if prima and prima[-1][2] == m:
            reali[0][0] = prima[-1][0]
    s0, s1, m = segmenti[-1]
    if s1 >= a and a < ora and m not in ("nodati", "sbr"):
        dopo = intorno(s0, min(a + MODI_ESTENSIONE, ora))
        if dopo and dopo[0][2] == m:
            reali[-1][1] = dopo[0][1]
    for i, (s0, s1, m) in enumerate(segmenti):    # uno sbrinamento tagliato dalla finestra: nel tooltip gli orari interi
        if m == "sbr":
            reali[i] = next(([x, y] for x, y in sbr if x < s1 and y > s0), [s0, s1])
    return reali


def gruppi_riscaldamento(segmenti, reali):
    """Per ogni tratto del grafico «Modo di funzionamento»: None oppure [inizio, fine, minuti_riscaldamento, minuti_acqua_calda]
    quando il tratto e' un riscaldamento che fa parte di una corsa con piu' tratti di riscaldamento separati da acqua calda
    (compressore mai fermo). Inizio e fine sono quelli del primo e dell'ultimo tratto: cosi' il tooltip del secondo tratto mostra le info totali."""
    gr = [None] * len(segmenti)
    k = 0
    while k < len(segmenti):
        if segmenti[k][2] not in ("casa", "acs"):
            k += 1
            continue
        j = k
        while j + 1 < len(segmenti) and segmenti[j + 1][2] in ("casa", "acs", "sbr") and segmenti[j + 1][0] == segmenti[j][1]:
            j += 1
        casa = [x for x in range(k, j + 1) if segmenti[x][2] == "casa"]
        if len(casa) >= 2:
            g = [reali[casa[0]][0], reali[casa[-1]][1],
                 round(sum(reali[x][1] - reali[x][0] for x in casa) / 60),
                 round(sum(reali[x][1] - reali[x][0] for x in range(casa[0], casa[-1] + 1) if segmenti[x][2] == "acs") / 60)]
            for x in casa:
                gr[x] = g
        k = j + 1
    return gr


def calcola_modi(db, da, a, tolleranza=150, ora=None, passo=None, estendi=True):
    """Cosa stava facendo la pdc, a intervalli di 5 minuti.
    casa = riscaldamento casa, acs = acqua calda, sbr = sbrinamento, riposo, nodati.
    Il compressore (Hz) dice SE lavora, la valvola deviatrice dice PER COSA; Lo sbrinamento: nei calcoli (estendi=False) vale la cella intera se e'
    acceso per piu' di meta'; per il grafico (estendi=True)
    il tratto «sbr» ha gli orari veri, anche se dura meno di una cella."""
    ora = int(ora or time.time())
    a = min(int(a), ora)
    da = int(da)
    passo = passo or tempo(db, "passo", da, a)
    if a <= da:
        return {"segmenti": [], "minuti": dict.fromkeys(MODI, 0), "reali": [], "gruppi": []}
    sbr = intervalli_on(q_cambi(db, "pdc.sbrinamento", da - da % passo - 3600, a), a)
    celle = _celle_modi(db, (da, a), tolleranza, ora, passo, sbr, estendi)
    if estendi:
        celle = _ritaglia_sbrinamenti(celle, sbr)
    segmenti = _segmenti_uniti(celle, da)
    minuti = dict.fromkeys(MODI, 0)
    for s0, s1, m in segmenti:
        minuti[m] += round((s1 - s0) / 60)
    if segmenti and estendi:
        def intorno(x, y):
            return calcola_modi(db, x, y, tolleranza, ora, passo, False)["segmenti"]
        reali = _orari_veri(segmenti, sbr, (da, a), ora, intorno)
    else:
        reali = [[s0, s1] for s0, s1, _ in segmenti]
    return {"segmenti": segmenti, "minuti": minuti, "reali": reali, "gruppi": gruppi_riscaldamento(segmenti, reali)}


def _ritaglia_sbrinamenti(celle, sbr):
    """Spezza le celle (inizio, fine, modo) sugli orari veri degli sbrinamenti: la parte coperta diventa «sbr»."""
    for x, y in sbr:
        nuove = []
        for c0, c1, m in celle:
            i, f = max(c0, x), min(c1, y)
            if i >= f:
                nuove.append((c0, c1, m))
                continue
            nuove += [p for p in ((c0, i, m), (i, f, "sbr"), (f, c1, m)) if p[0] < p[1]]
        celle = nuove
    return celle


def tolleranza(app):
    """Secondi senza dati oltre i quali una cella conta come «nessun dato»: una volta e mezza l'intervallo di lettura, minimo 150."""
    return max(150, int(app.intervallo_pdc() * 1.5))


def intervalli_on(cambi, fine, acceso="on"):
    """[(inizio, fine)] dei tratti in cui lo stato vale `acceso`, dalla lista di cambi [(ts, valore)] di q_cambi; l'ultimo tratto aperto finisce a `fine`."""
    out, ini = [], None
    for t, v in cambi:
        if v == acceso and ini is None:
            ini = t
        elif v != acceso and ini is not None:
            out.append((ini, t))
            ini = None
    return out + [(ini, fine)] if ini is not None else out


def modo_corrente(db, ora, tolleranza=150):
    r = calcola_modi(db, ora - 3600, ora, tolleranza, ora, estendi=False)["segmenti"]
    m = r[-1][2] if r else "nodati"
    return "casa" if m == "sbr" else m      # per avvisi e Dashboard lo sbrinamento resta riscaldamento: ha il suo indicatore


def energia_kwh(db, da, a):
    e1 = q_valore_a(db, "en.totale_wh", a)
    if e1 is None:
        return None
    e0 = q_valore_a(db, "en.totale_wh", da)
    if e0 is None:
        r = db.uno("SELECT valore FROM misure WHERE serie='en.totale_wh' ORDER BY ts LIMIT 1")
        e0 = r[0] if r else e1
    return round(max(0.0, e1 - e0) / 1000, 3)


def mandata_calcolata(curva, esterna):
    """Curva climatica della pdc (FSV 2011/2012/2021/2022): retta tra due punti, piatta fuori."""
    t1, m1, t2, m2 = curva
    if esterna <= t1:
        return m1
    if esterna >= t2:
        return m2
    return round(m1 + (m2 - m1) * (esterna - t1) / (t2 - t1), 1)


def _fsv(ult, codice):
    r = ult.get(f"fsv.{codice}")
    try:
        return float(r.testo) if r and r.testo is not None else None
    except ValueError:
        return None


def zona_curva(ult):
    """Quale curva climatica sta usando la pompa: (1 o 2, da dove lo so). Il codice 2041 la sceglie (1 = zona 1,
    pavimento; 2 = zona 2, ventilconvettori), ma non tutte le fonti lo comunicano: senza, si assume
    la zona 1, che e' quella di default."""
    z = _fsv(ult, "2041")
    if z in (1.0, 2.0):
        return int(z), "2041"
    return 1, ("4061 = 0: la zona 2 non e' attiva" if _fsv(ult, "4061") == 0 else "ipotesi: 2041 non e' comunicato")


def dati_curva(db, ult, da, a, esterna_ora):
    zona, fonte = zona_curva(ult)
    c2, c3 = ("2021", "2022") if zona == 1 else ("2031", "2032")
    t1, t2, m1, m2 = (_fsv(ult, c) for c in ("2011", "2012", c2, c3))
    if None in (t1, t2, m1, m2) or t2 <= t1:
        return None
    es = dict(q_serie(db, "ciclo.esterna", da, a))
    ma = dict(q_serie(db, "ciclo.mandata", da, a))
    fr = dict(q_serie(db, "ciclo.freq_compressore", da, a))
    cambi = q_cambi(db, "pdc.valvola", da, a)
    punti = [[es[t], ma[t], t] for t in sorted(es)     # [esterna, mandata, istante]: l'istante serve al tooltip
             if t in ma and fr.get(t, 0) > 0 and stato_a(cambi, t) in (None, "room")]
    if len(punti) > 300:
        passo = len(punti) / 300
        punti = [punti[int(i * passo)] for i in range(300)]
    curva = (t1, m1, t2, m2)
    r = ult.get("risc.mandata_obiettivo")      # la pompa dice a che mandata punta: meglio della formula
    vera = r.num if r and r.num is not None and time.time() - r.ts <= tempo(db, "buco", da, a) else None
    attesa = vera if vera is not None else mandata_calcolata(curva, esterna_ora) if esterna_ora is not None else None
    return {"basso": {"esterna": t1, "mandata": m1}, "alto": {"esterna": t2, "mandata": m2},
            "zona": zona, "zona_fonte": fonte, "punti": punti, "lungo": a - da > 86400,
            "ora": {"esterna": esterna_ora, "mandata": attesa, "vera": vera is not None}}


NOMI_MODO_ACS = DATO("testi.nomi_modo_acs")


def modo_istantaneo(db, ora, tol, valvola):
    """Cosa fa la pdc ADESSO. Con una fonte in ritardo i campioni del compressore arrivano dopo minuti (e piu' di rado quando
    la pdc e' ferma), l'acqua dell'impianto (INDOOR) invece e' in tempo reale: la si usa per anticipare i cambi di stato,
    ma solo guardando cosa fa l'acqua IN QUESTO MOMENTO (sale o scende), mai cosa e' successo 15 minuti fa."""
    modo = modo_corrente(db, ora, tol)
    if valvola is None or not ritardata(db.storia_fonte(), ora):
        return modo
    acqua = q_serie(db, "risc.acqua", ora - 900, ora)
    if len(acqua) < 3:
        return modo
    if modo in ("riposo", "nodati"):
        # parte un ciclo che il compressore non mostra ancora: l'acqua sta salendo e non ha ancora toccato il massimo
        rec = [v for t, v in acqua if t >= ora - 420]
        if len(rec) >= 2 and rec[-1] - rec[0] >= 1.5 and rec[-1] >= max(v for _, v in acqua) - 0.3:
            return "casa" if valvola == "room" else "acs"
    elif modo in ("casa", "acs"):
        # il compressore si e' fermato ma il campione di stop non e' ancora arrivato: l'acqua scende dal suo massimo recente.
        # Se pero' c'e' un campione recente con il compressore in marcia, vale quello.
        # Attenzione: con la pdc in marcia l'acqua fa un "dente di sega" di 2-3 gradi (si vede nel grafico), quindi un calo
        # piccolo NON basta. Servono un crollo netto (5+ gradi, su due letture di fila) oppure un calo di 2+ gradi
        # insieme al termostato Smarther che ha smesso di chiedere calore (con la valvola sul riscaldamento).
        marcia = any(v > 0 for v in campioni_freq(db, ora - 240, ora).values())
        rec = [v for t, v in acqua if t >= ora - 600]
        cambio_valvola = len(q_cambi(db, "pdc.valvola", ora - 600, ora)) > 1   # il crollo dopo un cambio acs->casa e' normale
        if not marcia and not cambio_valvola and len(rec) >= 3:
            crollo = max(rec) - max(rec[-2:]) >= 5.0
            rich = [v for t, v in q_serie(db, "casa.richiesta_calore", ora - 300, ora)]
            spento = valvola == "room" and bool(rich) and rich[-1] == 0 and max(rec) - rec[-1] >= 2.0
            if crollo or spento:
                return "riposo"
    return modo


# --------------------------------------------------------------------------
# Analisi (grafici storici) ed Efficienza (COP, energia, cicli)
# --------------------------------------------------------------------------

def info_accesso(app):
    """Come si autentica la fonte dei dati (None se non ha un accesso)."""
    if app.demo:
        return {"tipo": "demo", "testo": "Demo"}
    f = FUNZIONI[app.fonte_id].get("accesso")
    return f(app) if f else None
