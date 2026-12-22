# ==========================================================================
# WEB, la casa: ripartenza del riscaldamento, finestre aperte
# ==========================================================================

import bisect
import collections
import json
import math
from contextlib import closing

from p1_nucleo import colonna
from p2_web import api_post
from p2_web_calcoli import q_cambi, q_serie, q_valore_a, stato_a

# --------------------------------------------------------------------------
# Stima: quando riparte il riscaldamento (dalla discesa della temperatura in casa)
# --------------------------------------------------------------------------
# Idea: a riscaldamento fermo la casa si raffredda come un corpo caldo in una stanza fredda, T(t) = E + (T0 - E) * exp(-k t),
# con E la temperatura esterna. Dallo storico ricavo k (quanto "tiene" la casa), di quanto sale ancora la temperatura dopo che lo
# Smarther smette di chiedere (inerzia del pavimento) e a quanti gradi sotto il target riparte. Poi dalla temperatura di adesso
# calcolo quando arrivera' a quella soglia. Si ricalcola dallo storico (ultimi 45 giorni, pesando di piu' i piu' recenti).
RIP_PASSO = 300           # secondi per cella
RIP_GIORNI = 45           # finestra dello storico
RIP_MEZZAVITA = 14.0      # giorni: dopo tanto un campione pesa la meta'
RIP_MIN_CAMPIONI = 5      # senza almeno cosi' tante discese vere la stima non compare
RIP_TRATTO = 18           # celle (90 minuti) dell'ultimo tratto su cui si misura k
RIP_MAX_ORE = 12          # oltre questo orizzonte la stima non e' credibile


def _med_pesata(vals, pesi):
    """Mediana pesata: robusta, non si fa spostare da una discesa strana."""
    coppie = sorted(zip(vals, pesi, strict=True))
    meta = sum(p for _, p in coppie) / 2.0
    acc = 0.0
    for v, p in coppie:
        acc += p
        if acc >= meta:
            return v
    return coppie[-1][0]


def _tratti_richiesta(R):
    """Le celle di R (dict cella -> richiesta) in tratti di celle CONSECUTIVE con la stessa richiesta: [[prima, ultima, acceso]].
    Un buco nei dati (cella mancante) chiude il tratto."""
    tratti = []
    for b in sorted(R):
        acceso = R[b] >= 0.5
        if tratti and tratti[-1][1] == b - 1 and tratti[-1][2] == acceso:
            tratti[-1][1] = b
        else:
            tratti.append([b, b, acceso])
    return tratti


def ripartenza_campioni(T, R, E, S, ok, diag=None):
    """Cerca nelle celle (dict cella -> valore) le discese a riscaldamento fermo e ne ricava i campioni.
    T temperatura casa, R richiesta calore (0/1), E esterna, S target, ok(cella) -> True se lo Smarther era in programma.
    Un campione = una pausa della richiesta, tra due accensioni, di almeno un'ora, con dati completi.
    diag (opzionale, per 'pdc_strumenti.py rip-diag'): lista in cui annotare ogni pausa trovata e perche' e' valida o scartata."""
    campioni = []
    tratti = _tratti_richiesta(R)
    for x, (prima, ultima, acceso) in enumerate(tratti):
        # un riscaldamento di almeno 3 celle, subito seguito da una pausa: e' la fine di un ciclo di riscaldamento
        if not acceso or ultima - prima + 1 < 3 or x + 1 >= len(tratti) or tratti[x + 1][2] or tratti[x + 1][0] != ultima + 1:
            continue
        s, k = tratti[x + 1][0], tratti[x + 1][1]        # prima e ultima cella spenta
        # la pausa e' valida solo se poi lo Smarther RIPARTE (cella successiva accesa)
        riparte = x + 2 < len(tratti) and tratti[x + 2][0] == k + 1
        if riparte and k - s + 1 >= 12:
            e = tratti[x + 2][0]
            mot = []
            c = _campione(T, E, S, ok, s, e, mot)
            if c:
                c["cella"] = e
                campioni.append(c)
            if diag is not None:
                diag.append({"da": s * RIP_PASSO, "a": e * RIP_PASSO, "valida": bool(c), "motivo": None if c else (mot[0] if mot else "scartata"),
                             "k": c["k"] if c else None, "sovra": c["sovra"] if c else None, "scarto": c["scarto"] if c else None})
        elif diag is not None:
            if not riparte:
                mot = "la pausa non e' finita (lo Smarther non e' ancora ripartito) o ci sono buchi nei dati"
            else:
                mot = f"pausa troppo corta ({(k - s + 1) * RIP_PASSO // 60} min, ne servono almeno 60)"
            diag.append({"da": s * RIP_PASSO, "a": (k + 1) * RIP_PASSO, "valida": False, "motivo": mot,
                         "k": None, "sovra": None, "scarto": None})
    return campioni


def _campione(T, E, S, ok, s, e, motivo=None):
    """Una pausa [s, e): s prima cella spenta, e cella in cui lo Smarther riparte.
    motivo (opzionale): lista in cui annotare perche' la pausa viene scartata (per la diagnostica)."""
    def no(m):
        if motivo is not None:
            motivo.append(m)
    tutte = range(s, e + 1)
    pres = sum(1 for x in tutte if x in T)
    if pres < 0.85 * len(tutte):
        return no(f"dati di temperatura incompleti ({100 * pres // len(tutte)}% delle celle, ne servono almeno 85%)")
    if not all(ok(x) for x in (s, e)):
        return no("lo Smarther non era in modo programma/casa all'inizio o alla fine della pausa")
    t0 = T.get(s - 1, T.get(s))
    if t0 is None:
        return no("manca la temperatura prima dello stop")
    # picco: il massimo nella prima ora e mezza (il pavimento continua a cedere calore dopo lo stop)
    fin = min(e - 1, s + 17)
    cand = [(T[x], x) for x in range(s, fin + 1) if x in T]
    if not cand:
        return no("nessun dato di temperatura nella prima ora e mezza dopo lo stop")
    tpk, pk = max(cand)
    dur_h = (e - pk) * RIP_PASSO / 3600.0
    te = T.get(e)
    if te is None:
        return no("manca la temperatura nel momento della ripartenza")
    if dur_h < 0.75:
        return no(f"discesa troppo breve ({dur_h:.1f} h dal picco, ne servono 0,75)")
    # k si misura sull'ultimo tratto della discesa (al massimo 90 minuti prima della ripartenza): e' quello che conta per
    # prevedere quando riparte, e li' la curva e' piu' vicina a un'esponenziale che subito dopo il picco
    q = max(pk, e - RIP_TRATTO)
    tq = T.get(q)
    if tq is None:
        return no("manca la temperatura all'inizio dell'ultimo tratto di discesa")
    dq_h = (e - q) * RIP_PASSO / 3600.0
    es = [E[x] for x in range(q, e + 1) if x in E]
    if dq_h < 0.5:
        return no(f"ultimo tratto di discesa troppo corto ({int(dq_h * 60)} min, ne servono 30)")
    if len(es) < 0.7 * (e - q + 1):
        return no("dati della temperatura esterna incompleti nell'ultimo tratto")
    em = sum(es) / len(es)
    if tq - em < 3 or te - em < 3:
        return no(f"troppo poca differenza tra casa e esterno (casa {tq:.1f} / {te:.1f}, esterna {em:.1f}: servono almeno 3 gradi)")
    if tq <= te + 0.05:
        return no(f"la temperatura non scende nell'ultimo tratto (da {tq:.1f} a {te:.1f})")
    k = math.log((tq - em) / (te - em)) / dq_h
    if not (0.003 <= k <= 1.0):
        return no(f"coefficiente di raffreddamento fuori dai limiti (k={k:.3f}, ammessi 0,003-1,0)")
    bers = S.get(e)
    return {"k": k, "sovra": max(0.0, tpk - t0), "coda_min": (pk - s) * RIP_PASSO / 60.0,
            "scarto": (bers - te) if bers is not None else None, "te": te}


def ripartenza_fit(campioni, ora, diag=None):
    """Dai campioni ai parametri: k (1/ora), sovraelongazione, durata della coda, soglia di ripartenza."""
    diag = {} if diag is None else diag
    if len(campioni) < RIP_MIN_CAMPIONI:
        diag.setdefault("motivi", []).append(f"storico insufficiente: {len(campioni)} pause valide su {RIP_MIN_CAMPIONI} necessarie")
        return None
    pesi = [0.5 ** (max(0.0, ora - c["cella"] * RIP_PASSO) / 86400.0 / RIP_MEZZAVITA) for c in campioni]
    diag["peso"] = sum(pesi)
    if sum(pesi) < 3.0:
        diag.setdefault("motivi", []).append(f"pause valide troppo vecchie (peso {sum(pesi):.1f}, ne servono almeno 3,0): servono dati piu' recenti")
        return None
    scarti = [(c["scarto"], p) for c, p in zip(campioni, pesi, strict=True) if c["scarto"] is not None]
    return {"k": _med_pesata([c["k"] for c in campioni], pesi),
            "sovra": _med_pesata([c["sovra"] for c in campioni], pesi),
            "coda_min": _med_pesata([c["coda_min"] for c in campioni], pesi),
            "scarto": _med_pesata([v for v, _ in scarti], [p for _, p in scarti]) if scarti else None,
            "soglia": _med_pesata([c["te"] for c in campioni], pesi),
            "n": len(campioni)}


def ripartenza_eta(fit, ora, t_casa, esterna, target, fine, diag=None):
    """Quando la temperatura in casa arrivera' alla soglia di ripartenza: ora in secondi, oppure None.
    fine = (secondi da quando lo Smarther ha smesso di chiedere, temperatura in quel momento), None dove non si sa."""
    spenta_da, t_alla_fine = fine
    diag = {} if diag is None else diag
    if not fit or t_casa is None or esterna is None:
        return None
    soglia = (target - fit["scarto"]) if (fit["scarto"] is not None and target is not None) else fit["soglia"]
    t_rif, t_ora = t_casa, ora
    if spenta_da is not None and t_alla_fine is not None and spenta_da < fit["coda_min"] * 60:
        # il pavimento sta ancora cedendo calore: la temperatura salira' ancora fino al picco tipico
        t_rif = max(t_casa, t_alla_fine + fit["sovra"])
        t_ora = ora + (fit["coda_min"] * 60 - spenta_da)
    diag.update({"soglia": soglia, "t_rif": t_rif})
    if soglia - esterna < 1 or t_rif - esterna < 1:
        diag["motivo"] = f"casa o soglia troppo vicine alla temperatura esterna ({t_rif:.1f} / {soglia:.1f} / esterna {esterna:.1f})"
        return None
    if t_rif <= soglia:
        diag["motivo"] = f"la casa e' gia' sotto la soglia di ripartenza ({t_rif:.1f} contro {soglia:.1f}): lo Smarther dovrebbe ripartire subito"
        return None
    ore = math.log((t_rif - esterna) / (soglia - esterna)) / fit["k"]
    eta = t_ora + ore * 3600
    if eta - ora > RIP_MAX_ORE * 3600:
        diag["motivo"] = f"la ripartenza e' troppo lontana ({(eta - ora) / 3600:.1f} ore, oltre il limite di {int(RIP_MAX_ORE)})"
        return None
    return max(eta, ora)


def _celle_sql(db, serie, da, a, funz):
    """{cella: valore} con una sola query: media (o massimo) per cella di 5 minuti."""
    righe = db.tutti(f"SELECT ts/{RIP_PASSO} AS b, {funz}(valore) FROM misure WHERE serie=? AND ts BETWEEN ? AND ? "
                     "GROUP BY b", serie, int(da), int(a))
    return {b: v for b, v in righe if v is not None}


# indicazione «puoi chiudere»
VENT_DOPO = 2700       # secondi: l'indicazione resta ancora 45 minuti dopo la fine della finestra rilevata (il calo di temperatura finisce prima di quando si chiude davvero)
VENT_FERMA = 600       # secondi di umidita' ferma vicino al minimo: se poi risale, le finestre sono chiuse
VENT_TOLLERANZA = 1    # punti di umidita': entro questo scarto e' «ferma», ed e' «vicino al minimo»
VENT_RISALITA = 2      # punti di umidita' sopra il minimo: e' risalita
VENT_PASSO = 600       # secondi: l'intervallo su cui si misura quanta acqua se ne va dall'aria
VENT_CERCA = 14400     # secondi all'indietro in cui si cerca l'ultima apertura
VENT_PRIMA = 3600      # secondi di dati letti prima dell'apertura, per avere il valore di partenza
VENT_MIN = 900         # secondi dall'inizio: prima non si dice «chiudi» (i sensori non vedono niente nei primi 8-10 minuti)
VENT_RESA = 0.4        # g/m3 tolti in 10 minuti, almeno, nel momento migliore dell'apertura: sotto, non c'e' un massimo di cui fidarsi
VENT_RALLENTA = 0.4    # «chiudi» quando l'acqua tolta negli ultimi 10 minuti scende sotto questa parte del suo massimo (a quel punto se ne va circa l'80% dell'umidita' che si puo' togliere)
VENT_RIPRENDE = 2      # dopo «chiudi» si torna a «Finestre aperte» solo con un ritmo di tante volte il massimo di prima (un'altra finestra)
VENT_CALO = 2          # punti di umidita' persi dall'apertura: sotto, non c'e' niente da dire
VENT_CALDO = 0.2       # °C: se la temperatura di casa risale di tanto dal suo minimo dall'apertura, le finestre sono chiuse
VENT_CHIUSO = 300      # secondi di temperatura risalita senza ricadute, prima di dire «chiuse»: con le finestre aperte fa sbalzi brevi
VENT_MARGINE = 0.4    # g/m3: se in casa l'acqua nell'aria e' a questo punto da quella esterna, ventilare non asciuga piu'


def _rallenta(H, T, da, ora):
    """True se l'acqua tolta all'aria di casa (g/m3) negli ultimi VENT_PASSO secondi e' scesa sotto VENT_RALLENTA del massimo di questa apertura:
    la soglia si adatta da sola alla casa e al tempo. H e T sono liste (ts, valore) di umidita' e temperatura di casa."""
    if ora - da < VENT_MIN or not T or not H:
        return False
    acqua = _acqua_di(T, H)
    picco, chiudi = 0, False
    for t, _ in T:
        if not da + VENT_PASSO <= t <= ora:
            continue
        prima, adesso = acqua(t - VENT_PASSO), acqua(t)
        if prima is None or adesso is None:
            continue
        x = prima - adesso
        # il massimo e' quello visto fin li'; dopo «chiudi» lo smuove solo una ripresa netta, non uno sbalzo
        if x > picco * (VENT_RIPRENDE if chiudi else 1):
            picco, chiudi = x, False
        chiudi = chiudi or (picco >= VENT_RESA and x <= VENT_RALLENTA * picco)
    return chiudi


def _acqua_di(T, H):
    """Funzione t -> g/m3 di acqua nell'aria di casa all'istante t (ultime letture fino a t), o None se mancano."""
    def acqua(t):
        temp, um = stato_a(T, t), stato_a(H, t)
        return None if temp is None or um is None else umidita_assoluta(temp, um)
    return acqua


def _stata_ferma(serie, minimo, ora):
    """True se l'umidita', vicino al suo minimo, e' rimasta entro VENT_TOLLERANZA per almeno VENT_FERMA secondi. serie = [(ts, %), ...]."""
    for i, (inizio, v) in enumerate(serie):     # si prova a far partire il tratto da ogni campione
        basso = alto = v
        fine = inizio
        for t, u in serie[i + 1:]:
            if max(alto, u) - min(basso, u) > VENT_TOLLERANZA:
                break
            basso, alto, fine = min(basso, u), max(alto, u), t
        else:
            fine = ora                          # il tratto arriva fino a adesso
        if basso <= minimo + VENT_TOLLERANZA and fine - inizio >= VENT_FERMA:
            return True
    return False


def vent_stato(db, ora, um_est=None, t_est=None, t_casa=None):
    """Durante o poco dopo una finestra aperta: {'s': 'corso'|'chiudi', 'um': % di adesso, 'calo': punti persi, 'da': inizio dell'apertura}, altrimenti None."""
    fin = [f for f in fin_eventi(db, ora - VENT_CERCA, ora)[0] if f["da"] <= ora]
    if not fin or ora - fin[-1]["a"] > VENT_DOPO:
        return None
    da = fin[-1]["da"]
    H = q_serie(db, "casa.umidita", da - VENT_PRIMA, ora)
    prima = [x for x in H if x[0] <= da]
    camp = [x for x in H if x[0] > da]
    if not prima or not camp:
        return None
    v0 = prima[-1][1]
    serie = [(da, v0)] + camp
    minimo = min(v for _, v in serie)
    ora_v = serie[-1][1]
    if v0 - minimo < VENT_CALO:                                # niente calo: non c'e' niente da dire
        return None
    Tq = q_serie(db, "casa.temperatura", da - VENT_PRIMA, ora)
    T = [x[1] for x in Tq if x[0] >= da]
    # i campioni degli ultimi VENT_CHIUSO secondi, piu' quello che valeva all'inizio del tratto
    recenti = [v for t, v in Tq if t <= ora - VENT_CHIUSO][-1:] + [v for t, v in Tq if t > ora - VENT_CHIUSO]
    if T and min(recenti) >= min(T) + VENT_CALDO:            # la temperatura e' risalita: finestre chiuse (l'umidita' intanto puo' calare ancora, perche' l'aria si scalda)
        return None
    if ora_v >= minimo + VENT_RISALITA and _stata_ferma(serie, minimo, ora):   # risalita dopo un tratto fermo: finestre chiuse (senza, e' solo l'aria che entra ed esce)
        return None
    pari = (um_est is not None and t_est is not None and t_casa is not None
            and umidita_assoluta(t_casa, ora_v) <= umidita_assoluta(t_est, um_est) + VENT_MARGINE)
    return {"s": "chiudi" if pari or _rallenta(H, Tq, da, ora) else "corso", "um": ora_v, "calo": round(v0 - ora_v), "da": da}


def vent_adesso(db, ora, ult, stz):
    """vent_stato con i dati di fuori e di casa presi dalle ultime letture (ult = db.ultimi_dict(), stz = stazione_info)."""
    num = colonna(ult, "num")
    return vent_stato(db, ora, (stz or {}).get("umidita"), num("ciclo.esterna"), num("casa.temperatura"))


def _rip_blocco(ora, t_casa, ts_casa, richiesta, esterna):
    """Perche' adesso la stima non si fa, oppure None."""
    if richiesta:
        return "lo Smarther sta chiedendo calore adesso: la stima si fa solo a richiesta spenta"
    if t_casa is None:
        return "manca la temperatura della casa"
    if esterna is None:
        return "manca la temperatura esterna"
    if ts_casa is None or ora - ts_casa > 900:
        return f"il dato della casa e' vecchio ({'mai ricevuto' if ts_casa is None else f'{int((ora - ts_casa) // 60)} min'}): serve piu' recente di 15 minuti"
    return None


def _rip_fit(app, ora, diag):
    """I parametri della casa dallo storico, ricalcolati al massimo ogni 10 minuti (sempre, con `diag`)."""
    db = app.db
    cache = None if diag is not None else app.__dict__.get("rip_cache")
    if not cache or ora - cache["ts"] > 600:
        da = ora - RIP_GIORNI * 86400
        T = _celle_sql(db, "casa.temperatura", da, ora, "AVG")
        R = _celle_sql(db, "casa.richiesta_calore", da, ora, "MAX")
        E = _celle_sql(db, "ciclo.esterna", da, ora, "AVG")
        S = _celle_sql(db, "casa.setpoint", da, ora, "AVG")
        cambi = q_cambi(db, "casa.modo", da, ora)

        def ok(b):
            m = stato_a(cambi, b * RIP_PASSO)
            return m in (None, "schedule", "home")
        pause = [] if diag is not None else None
        campioni = ripartenza_campioni(T, R, E, S, ok, pause)
        fit = ripartenza_fit(campioni, ora, diag)
        if diag is not None:
            diag.update({"pause": pause, "fit": fit, "celle": {"temperatura": len(T), "richiesta": len(R), "esterna": len(E), "target": len(S)}})
        else:
            cache = app.__dict__["rip_cache"] = {"ts": ora, "fit": fit}
    return diag["fit"] if diag is not None and "fit" in diag else cache["fit"]


def _rip_stabile(app, ora, nuova, ciclo):
    # Orario stabile: il sensore da' la casa a passi di 0.1 gradi e, con la casa che scende piano, un passo vale anche mezz'ora o piu'.
    # Si tiene l'orario gia' mostrato finche' la nuova stima non si sposta di piu' di una soglia (il 40% del tempo che manca, tra 5 e 30 minuti:
    # piu' la ripartenza e' vicina, piu' l'orario segue la realta'). Si riparte da zero a ogni nuova pausa o dopo 30 minuti senza stima.
    m = app.__dict__.get("rip_mostrata")
    if m and m["ciclo"] == ciclo and ora - m["ts"] <= 1800 and m["eta"] > ora - 600:
        soglia = min(1800, max(300, 0.4 * (m["eta"] - ora)))
        if abs(nuova - m["eta"]) <= soglia:
            nuova = m["eta"]
    app.rip_mostrata = {"ciclo": ciclo, "eta": nuova, "ts": ora}
    return nuova


def stima_ripartenza(app, ora, casa, esterna, target, diag=None):
    """Orario (in secondi, arrotondato al quarto d'ora) in cui il riscaldamento dovrebbe ripartire, oppure None.
    casa = (temperatura, ora della lettura, richiesta di calore). Si calcola solo a richiesta spenta, con dato fresco e con abbastanza discese vere nello storico.
    diag (opzionale, un dict): se c'e', si riempie con le pause trovate, i parametri e il primo motivo per cui la stima manca;
    in quel caso non si usa la cache. Serve a 'pdc_strumenti.py rip-diag'."""
    def no(m):
        if diag is not None:
            diag.setdefault("motivi", []).append(m)
            diag.setdefault("motivo", m)
    t_casa, ts_casa, richiesta = casa
    blocco = _rip_blocco(ora, t_casa, ts_casa, richiesta, esterna)
    if blocco:
        no(blocco)
        if diag is None:
            return None
    db = app.db
    fit = _rip_fit(app, ora, diag)
    if not fit:
        return None
    if blocco:
        return None
    # da quando lo Smarther ha smesso di chiedere, e a che temperatura eravamo
    r = db.uno("SELECT MAX(ts) FROM misure WHERE serie='casa.richiesta_calore' AND valore>=0.5 AND ts>?", int(ora - 6 * 3600))
    spenta_da = t_fine = None
    if r and r[0] is not None:
        spenta_da = max(0, ora - r[0])
        t_fine = q_valore_a(db, "casa.temperatura", r[0])
    ed = {} if diag is not None else None
    eta = ripartenza_eta(fit, ora, t_casa, esterna, target, (spenta_da, t_fine), ed)
    if diag is not None:
        diag["eta_dettagli"] = {**ed, "spenta_da": spenta_da, "t_fine": t_fine}
    if eta is None:
        return no((ed or {}).get("motivo") or "stima non calcolabile")
    q15 = 900
    nuova = int(round(eta / q15) * q15)
    if diag is not None:
        return nuova
    return _rip_stabile(app, ora, nuova, r[0] if r else None)


# ---------- Finestre aperte (riconosciute dai dati) ----------
# calo: gradi persi dalla casa; ah: variazione minima (negativa) dell'umidita' assoluta insieme al calo, None = non richiesta;
# crollo: g/m3 di acqua persi dall'aria in VENT_PASSO secondi, che bastano anche senza calo di temperatura (None = regola spenta)
FIN_BASE = {"calo": 0.5, "ah": None, "crollo": 0.8}
FIN_CROLLI = (0.6, 0.8, 1.0, 1.2, 1.5, 2.0, None)     # soglie di «crollo» tra cui sceglie la taratura
FIN_PESO_NO = 3     # nella taratura del crollo un «no» preso pesa come tanti «si'» presi


def fin_soglie(db):
    v = db.meta_json("fin_soglie", {})
    return {"calo": float(v.get("calo", FIN_BASE["calo"])), "ah": v.get("ah", FIN_BASE["ah"]),
            "crollo": v.get("crollo", FIN_BASE["crollo"]), "n": int(v.get("n", 0))}


def umidita_assoluta(t, u):
    """g/m3 a partire da temperatura (gradi) e umidita' relativa (%)."""
    return 6.112 * math.exp(17.62 * t / (243.12 + t)) * u * 2.1674 / (273.15 + t)


def _ah_vicina(U, Uts, tt, ini_ts):
    """Variazione dell'umidita' assoluta tra l'inizio e il punto piu' freddo, o None se mancano i dati."""
    def umid(x):
        k = bisect.bisect_left(Uts, x - 150)
        return U[k][1] if k < len(U) else None
    u0, u1 = umid(ini_ts[0]), umid(tt[0])
    return None if u0 is None or u1 is None else round(umidita_assoluta(tt[1], u1) - umidita_assoluta(ini_ts[1], u0), 1)


def _picchi(serie, durata):
    """Per ogni campione (ts, valore), il campione col valore massimo negli ultimi `durata` secondi."""
    coda = collections.deque()     # massimi, dal piu' vecchio
    for x in serie:
        while coda and coda[-1][1] < x[1]:
            coda.pop()
        coda.append(x)
        while coda[0][0] < x[0] - durata:
            coda.popleft()
        yield coda[0]


def _cali_acqua(T, H):
    """Per ogni istante: (ts, inizio, g/m3 persi dall'aria di casa dal massimo degli ultimi VENT_PASSO secondi)."""
    acqua = _acqua_di(T, H)
    W = [(t, w) for t, _ in H if (w := acqua(t)) is not None]
    for (t, w), (inizio, alto) in zip(W, _picchi(W, VENT_PASSO), strict=True):
        yield t, inizio, alto - w


def _fin_crolli(T, H, soglia):
    """Aperture riconosciute dall'aria che si asciuga di colpo, molto prima che la casa si raffreddi."""
    if soglia is None:
        return []
    Ts = [x[0] for x in T]
    ev = []
    for t, inizio, perso in _cali_acqua(T, H):
        if perso < soglia:
            continue
        temp = [v for _, v in T[bisect.bisect_left(Ts, inizio):bisect.bisect_right(Ts, t)]]
        ev.append({"da": inizio, "a": t + 300, "calo": round(max(temp) - min(temp), 1) if temp else 0.0, "ah": round(-perso, 1)})
    return ev


def _fondo_calo(T, i, inizio):
    """Dal campione i in giu' fino alla risalita (o a 3 ore dall'inizio): (istante e temperatura del minimo, ultimo campione visto)."""
    tmin, vmin, j = T[i][0], T[i][1], i
    while j + 1 < len(T):
        j += 1
        tj, vj = T[j]
        if vj < vmin:
            vmin, tmin = vj, tj
        if vj - vmin >= 0.25 or tj - inizio > 10800:
            break
    return tmin, vmin, j


def fin_rileva(db, da, a, soglie=None):
    """Finestre aperte probabili: la temperatura di casa scende piu' in fretta e piu' in basso di come farebbe da sola,
    oppure l'aria si asciuga di colpo. Lavora su tutto lo storico (e' retroattivo): un solo passaggio sui campioni."""
    s = soglie or fin_soglie(db)
    T = q_serie(db, "casa.temperatura", da - 3600, a)
    U = q_serie(db, "casa.umidita", da - 3600, a)
    Uts = [x[0] for x in U]
    n, ev, i, picchi = len(T), [], 0, list(_picchi(T, 1500))     # massimo degli ultimi 25 minuti
    inneschi = max(0.3, s["calo"] * 0.8)
    while i < n:
        v = T[i][1]
        pic = picchi[i]
        if pic[1] - v >= inneschi:
            tmin, vmin, j = _fondo_calo(T, i, pic[0])
            calo = pic[1] - vmin
            if calo >= s["calo"] and tmin - pic[0] <= 10800:
                dah = _ah_vicina(U, Uts, (tmin, vmin), pic)
                if s["ah"] is None or dah is None or dah <= s["ah"]:
                    ev.append({"da": pic[0], "a": tmin + 300, "calo": round(calo, 1), "ah": dah})
            i = j + 1
        else:
            i += 1
    uniti = []
    for e in sorted(ev + _fin_crolli(T, U, s["crollo"]), key=lambda e: e["da"]):        # due aperture a meno di 20 minuti (un rimbalzo in mezzo) sono la stessa
        if uniti and e["da"] - uniti[-1]["a"] < 1200:
            u = uniti[-1]
            u["a"] = max(u["a"], e["a"])
            if e["calo"] > u["calo"]:
                u["calo"], u["ah"] = e["calo"], e["ah"]
        else:
            uniti.append(dict(e))
    return [e for e in uniti if e["a"] > da and e["da"] < a]


def fin_eventi(db, da, a):
    """Quello che il grafico mostra: le finestre confermate (anche a mano) e quelle ancora da confermare.
    Le risposte «no» spariscono, e con loro i rilevamenti che si sovrappongono."""
    with closing(db._c()) as c:
        reg = c.execute("SELECT da, a, calo, ah, stato, manuale FROM finestre WHERE a > ? AND da < ? ORDER BY da", (int(da), int(a))).fetchall()
        tot = c.execute("SELECT COUNT(*) FROM finestre WHERE manuale=0").fetchone()[0]
    out = [{"da": r[0], "a": r[1], "calo": r[2], "ah": r[3], "stato": "si", "manuale": r[5]} for r in reg if r[4] == "si"]
    for e in fin_rileva(db, da, a):
        if not any(r[0] < e["a"] and r[1] > e["da"] for r in reg):
            out.append({**e, "stato": "da confermare", "manuale": 0})
    out.sort(key=lambda e: e["da"])
    s = fin_soglie(db)
    return out, {"risposte": tot, "tarato": s["n"] >= 10, "n": s["n"]}


def _crollo_massimo(db, da, a):
    """Il crollo di umidita' piu' forte di una finestra gia' giudicata (g/m3), 0 se mancano i dati."""
    T, H = (q_serie(db, k, da - VENT_PASSO, a + VENT_PASSO) for k in ("casa.temperatura", "casa.umidita"))
    return max((perso for t, _, perso in _cali_acqua(T, H) if t >= da), default=0)


def fin_calibra(db):
    """Dopo almeno 10 risposte (con almeno 2 si' e 2 no) sceglie le soglie che vanno meglio sulle risposte date: una per il crollo
    di umidita' (premia i «si'» che prende, punisce i «no») e poi quelle di temperatura (meno errori possibile)."""
    righe = db.tutti("SELECT calo, ah, stato, da, a FROM finestre WHERE calo IS NOT NULL")
    si = [r for r in righe if r[2] == "si"]
    no = [r for r in righe if r[2] == "no"]
    if len(righe) < 10 or len(si) < 2 or len(no) < 2:
        return
    cr = {r: _crollo_massimo(db, r[3], r[4]) for r in righe}
    def prende(r, x):
        return x is not None and cr[r] >= x - 1e-9
    def voto(x):     # a parita', la soglia piu' vicina a quella di partenza
        punti = sum(prende(r, x) for r in si) - FIN_PESO_NO * sum(prende(r, x) for r in no)
        return punti, -abs((x or math.inf) - FIN_BASE["crollo"])     # None (spenta) e' la piu' lontana
    crollo = max(FIN_CROLLI, key=voto)
    # un «si'» con poco calo, visto dal crollo, non deve abbassare la soglia di temperatura
    si = [r for r in si if r[0] >= FIN_BASE["calo"] or not prende(r, crollo)]
    def passa(r, c, h):
        return r[0] >= c - 1e-9 and (h is None or r[1] is None or r[1] <= h)
    migliori = None
    for c in [round(0.3 + 0.1 * k, 1) for k in range(13)]:
        for h in (None, 0.0, -0.3, -0.6, -1.0, -1.5):
            giusti = sum(passa(r, c, h) for r in si) + sum(not passa(r, c, h) for r in no)
            chiave = (-giusti, abs(c - FIN_BASE["calo"]), 0 if h is None else 1)
            if migliori is None or chiave < migliori[0]:
                migliori = (chiave, c, h)
    db.meta_set("fin_soglie", json.dumps({"calo": migliori[1], "ah": migliori[2], "crollo": crollo, "n": len(righe)}))


def _num_fin(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _fin_salva(app, da, a, calo, ah, stato, manuale):
    """Registra la risposta su una finestra (tolte quelle che si sovrappongono) e ricalibra le soglie."""
    with app.db.scrivi() as c:
        c.execute("DELETE FROM finestre WHERE a > ? AND da < ?", (int(da), int(a)))
        c.execute("INSERT INTO finestre(da, a, calo, ah, stato, manuale) VALUES(?,?,?,?,?,?)", (int(da), int(a), calo, ah, stato, manuale))
    fin_calibra(app.db)


@api_post("/api/finestre/giudica")
def api_fin_giudica(app, corpo, h):
    da, a, calo, ah = _num_fin(corpo.get("da")), _num_fin(corpo.get("a")), _num_fin(corpo.get("calo")), _num_fin(corpo.get("ah"))
    stato = corpo.get("stato")
    if da is None or a is None or a <= da or a - da > 86400 or stato not in ("si", "no"):
        return {"ok": False, "errore": "Dati non validi."}
    _fin_salva(app, da, a, calo, ah, stato, 0)
    return {"ok": True}


@api_post("/api/finestre/manuale")
def api_fin_manuale(app, corpo, h):
    da, a = _num_fin(corpo.get("da")), _num_fin(corpo.get("a"))
    if da is None or a is None or a <= da or a - da > 86400:
        return {"ok": False, "errore": "L'intervallo non è valido (max 24 ore)."}
    T = q_serie(app.db, "casa.temperatura", da - 1500, a)
    U = q_serie(app.db, "casa.umidita", da - 1500, a)
    calo = ah = None
    if len(T) >= 2:
        dentro = [x for x in T if x[0] >= da] or T
        pic = max((x for x in T if x[0] <= da + 1500), key=lambda x: (x[1], -x[0]), default=T[0])
        minimo = min(dentro, key=lambda x: x[1])
        calo = round(max(0.0, pic[1] - minimo[1]), 1)
        ah = _ah_vicina(U, [x[0] for x in U], minimo, pic)
    _fin_salva(app, da, a, calo, ah, "si", 1)
    return {"ok": True}


@api_post("/api/finestre/annulla")
def api_fin_annulla(app, corpo, h):
    da = _num_fin(corpo.get("da"))
    if da is None:
        return {"ok": False, "errore": "Dati non validi."}
    with app.db.scrivi() as c:
        c.execute("DELETE FROM finestre WHERE da=?", (int(da),))
    fin_calibra(app.db)
    return {"ok": True}

