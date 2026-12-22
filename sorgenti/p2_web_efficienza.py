# Analisi (grafici storici) ed Efficienza (COP, energia, costi, cicli, bollitore)
from statistics import median
import bisect
import math
import time
from datetime import datetime, timedelta

from p8_controlli import NOME_COMANDO
from p1_nucleo import FUNZIONI, DATO, FONTI, NOMI, _ore_locali, log, ritardata, tempo
from p2_web_calcoli import (
    PARTI_EL,
    _fsv,
    calcola_modi,
    el_totale,
    energia_kwh,
    intervalli_on,
    mandata_calcolata,
    q_cambi,
    q_primo_ts,
    q_serie,
    q_valore_a,
    stato_a,
    tolleranza,
    zona_curva,
)
import itertools


def ultimo_ciclo(db, ora):
    """Ultima CORSA del compressore conclusa (ultimi 3 giorni): {inizio, fine, modo, kwh} oppure None.
    Una corsa va dall'accensione allo spegnimento del compressore: i tratti attaccati (l'inizio di uno e' la fine del precedente, quindi il
    compressore non si e' mai fermato: es. riscaldamento -> acqua calda -> riscaldamento) sono UN solo ciclo. `modo` e' 'casa', 'acs' oppure
    'casa+acs' / 'acs+casa' (nell'ordine in cui sono avvenuti); durata e kWh sono quelli dell'intera corsa, acqua calda compresa (kWh dal
    contatore, en.totale_wh, e si danno solo se la differenza e' leggibile)."""
    try:
        cicli = cicli_compressore(db, ora - 3 * 86400, ora, ora)
    except Exception:
        return None
    if not cicli:
        return None
    k = len(cicli) - 1
    while k > 0 and cicli[k][0] == cicli[k - 1][1]:      # compressore mai fermo tra un tratto e l'altro
        k -= 1
    corsa = cicli[k:]
    i, f = corsa[0][0], corsa[-1][1]
    modi = []
    for _, _, m in corsa:
        if m not in modi:
            modi.append(m)
    kwh = energia_kwh(db, i, f)
    return {"inizio": i, "fine": f, "modo": "+".join(modi), "kwh": kwh if kwh and kwh > 0 else None}


def prezzo_kwh(app):
    """Prezzo dell'energia (euro/kWh) da config.json; 0 se non impostato."""
    try:
        return max(0.0, float(app.cfg.leggi().get("tariffa", {}).get("prezzo_kwh") or 0))
    except (TypeError, ValueError):
        return 0.0


def _ripartisci(tot, euro):
    """Divide `euro` tra riscaldamento, acqua calda e standby con le proporzioni dei kWh stimati in `tot` (di calcola_efficienza). None se non si puo'."""
    if not tot:
        return None
    parti = {k: max(0.0, tot.get("el_" + k) or 0.0) for k in PARTI_EL}
    somma = sum(parti.values())
    return {k: round(euro * v / somma, 2) for k, v in parti.items()} if somma > 0 else None


def _tot_efficienza(app, da, a, ora):
    """I totali di calcola_efficienza(da, a), tenuti in memoria 5 minuti per periodo (si chiedono a ogni aggiornamento della Dashboard e
    per il costo del mese). None se il calcolo fallisce: il costo diviso per uso allora non si mostra, e l'errore resta nel registro."""
    cache = app.__dict__.setdefault("det_cache", {})
    # chiave grossolana: nella vista «ultime 24 ore» la pagina manda inizio e fine presi dal suo orologio, diversi a ogni aggiornamento;
    # con la chiave esatta la cache non scattava mai. Le proporzioni tra riscaldamento, acqua e standby non cambiano in 5 minuti.
    chiave = (round(da / 300), round((a - da) / 3600))
    voce = cache.get(chiave)
    if voce and ora - voce["ts"] < 300:
        return voce["tot"]
    try:
        tot = calcola_efficienza(app.db, da, a, tolleranza(app), ora)["tot"]
    except Exception:
        log.exception("calcolo dei totali di efficienza non riuscito")
        tot = None
    if len(cache) > 8:
        del cache[min(cache, key=lambda k: cache[k]["ts"])]      # via solo la voce piu' vecchia
    cache[chiave] = {"ts": ora, "tot": tot}
    return tot


def dettaglio_costo(app, da, a, kwh, prezzo, ora):
    """Costo del periodo diviso in riscaldamento, acqua calda e standby (euro), stesse proporzioni di Efficienza applicate
    al totale del contatore. None se manca il prezzo o i dati. Calcolo tenuto in memoria 5 minuti per periodo."""
    if prezzo <= 0 or not kwh or kwh <= 0:
        return None
    return _ripartisci(_tot_efficienza(app, da, a, ora), kwh * prezzo)


def costo_mese(app, ora):
    """Costo del mese in corso, stima a fine mese e confronto col mese scorso (None se manca il prezzo o i dati).
    La stima e' lineare (consumo medio per giorno trascorso x giorni del mese): vale solo come ordine di grandezza."""
    prezzo = prezzo_kwh(app)
    if prezzo <= 0:
        return None
    db = app.db
    adesso = datetime.fromtimestamp(ora)
    inizio = adesso.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prec = (inizio - timedelta(days=1)).replace(day=1)
    fine = (inizio + timedelta(days=32)).replace(day=1)
    primo = q_primo_ts(db, "en.totale_wh")
    if primo is None:
        return None
    t_in, t_prec = inizio.timestamp(), prec.timestamp()
    kwh = energia_kwh(db, max(t_in, primo), ora)
    if kwh is None:
        return None
    trascorso = (ora - max(t_in, primo)) / 86400
    durata = (fine - inizio).total_seconds() / 86400
    stima = None
    if primo <= t_in and trascorso >= 1.0:
        stima = kwh / trascorso * durata
    scorso = energia_kwh(db, t_prec, t_in) if primo <= t_prec + 3600 else None
    # divisione tra riscaldamento, acqua calda e standby: stesse proporzioni della stima di Efficienza, applicate al
    # totale del contatore, cosi' la somma torna sempre con il costo del mese. Calcolo tenuto in memoria 5 minuti.
    det = _tot_efficienza(app, max(t_in, primo), ora, ora)
    return {"kwh": kwh, "euro": round(kwh * prezzo, 2), "dettaglio": _ripartisci(det, kwh * prezzo),
            "stima_euro": None if stima is None else round(stima * prezzo, 2),
            "scorso_euro": None if scorso is None else round(scorso * prezzo, 2),
            "mese": inizio.month, "mese_scorso": prec.month}


def cornice(app, ora):
    """Parti comuni a tutte le risposte: stato collegamenti e avvisi (per il pallino in alto e il banner)."""
    ult = app.db.ultimi_dict()
    servizi = [{"nome": NOMI[s.sigla], "ultimo_ok": s.stato["ultimo_ok"], "messaggio": s.stato["messaggio"]}
               for s in app.servizi]
    r = ult.get("acs.temperatura")
    return {"ora": ora, "demo": app.demo, "intervallo": app.intervallo_pdc(), "servizi": servizi,
            "fonte": {"nome": app.fonte["nome"], "comanda": "comandi" in FUNZIONI[app.fonte_id], "comandi": NOME_COMANDO,
                      "avvisi": {**DATO("avvisi.titoli_brevi"), **{c: t for f in FONTI.values() for c, t in f.get("avvisi_brevi", {}).items()}},
                      "modi_smarther": DATO("smarther.modi_brevi")},
            "ultimo_ok": max([s["ultimo_ok"] or 0 for s in servizi] + [r.ts if r else 0]),
            "eventi": [{"ts": e[0], "codice": e[1], "livello": e[2], "testo": e[3]}
                       for e in app.db.eventi_aperti()]}


# gruppi di grafici della pagina Analisi: (id, titolo, unita, [(serie, etichetta, colore, tratteggio[, unita, asse destro, area])])
# «circuito»: un solo grafico a gradini, compressore (area) e pompa a sinistra, portata a destra
GRUPPI_ANALISI = DATO("analisi.gruppi")


def q_griglia(db, serie, da, a, n):
    """Media per intervalli uguali: [[ts_centro, valore]]. Massimo ~n punti."""
    da, a = int(da), int(a)
    dim = max(1, (a - da) // n)
    righe = db.tutti("SELECT (ts-?)/? AS b, AVG(valore) FROM misure WHERE serie=? AND ts>=? AND ts<=? "
                     "GROUP BY b ORDER BY b", da, dim, serie, da, a)
    return [[da + b * dim + dim // 2, round(v, 2)] for b, v in righe], dim


def q_potenza_a_gradini(db, da, a):
    """Potenza elettrica come 'gradini': ogni rapporto di consumo vale per la sua finestra (inizio-fine) ed e' una media,
    non un istante. Cosi' la linea e' continua e dice la verita' (prima: un punto ogni ~15 min, spezzato in tanti pezzetti)."""
    righe = db.tutti("SELECT p.ts, p.valore, f.valore FROM misure p LEFT JOIN misure f ON f.serie='en.finestra_s' AND f.ts=p.ts "
                     "WHERE p.serie='pot.watt' AND p.ts BETWEEN ? AND ? ORDER BY p.ts", int(da), int(a) + 3 * 3600)
    pts, ult = [], int(da)
    for ts, w, fin in righe:
        t0 = ts - int(fin) if fin and 60 <= fin <= 3 * 3600 else ts
        t0 = max(t0, ult, int(da))
        t1 = min(ts, int(a))
        if t1 < t0:
            continue
        w = round(w, 1)
        pts.append([t0, w])
        if t1 > t0:
            pts.append([t1, w])
        ult = t1
    return pts


def dirada_richiesta(punti, passo_max=600):
    """Tiene solo i campioni che servono al grafico: quelli dove la richiesta cambia (e quello subito prima), e uno ogni 10 minuti
    dentro un periodo uguale (la pagina ne ha bisogno per non spezzare le fasce). Su 30 giorni passa da ~800 KB a poche decine."""
    out, ult = [], None
    for i, (t, v) in enumerate(punti):
        cambia = i == 0 or i == len(punti) - 1 or v != punti[i - 1][1] or v != punti[i + 1][1]
        if cambia or t - ult >= passo_max:
            out.append([t, v]); ult = t
    return out


def target_mandata_punti(db, vecchi, da, a, n):
    """Linea «Target mandata» di Analisi. Il setpoint salvato (risc.setpoint, sempre 25: e' quello della modalita' a temperatura
    fissa) resta com'era per i giorni gia' registrati; dal momento in cui il pannello e' passato a questa versione la linea
    segue la curva climatica, con i valori FSV che c'erano in quell'istante (un cambio di curva si vede come un gradino)."""
    dal = db.meta_get("target_curva_dal")
    if dal is None:
        dal = int(time.time())
        db.meta_set("target_curva_dal", dal)
    dal = int(dal)
    prima = [p for p in vecchi if p[0] < dal]
    if a <= dal:
        return prima
    ult = db.ultimi_dict()
    zona, _ = zona_curva(ult)
    codici = ("2011", "2012") + (("2021", "2022") if zona == 1 else ("2031", "2032"))
    da2 = max(int(da), dal)
    cambi = {c: q_cambi(db, f"fsv.{c}", da2, a) for c in codici}
    adesso = {c: _fsv(ult, c) for c in codici}
    nuovi = []
    for t, est in q_griglia(db, "ciclo.esterna", da2, a, n)[0]:
        v = []
        for c in codici:
            s = stato_a(cambi[c], t)
            try:
                v.append(float(s) if s is not None else adesso[c])
            except ValueError:
                v.append(adesso[c])
        if None in v or v[1] <= v[0]:
            continue
        nuovi.append([t, mandata_calcolata((v[0], v[2], v[1], v[3]), est)])
    veri = dict(q_griglia(db, "risc.mandata_obiettivo", da2, a, n)[0])      # dove c'e' il dato della pompa, vince
    return prima + sorted([t, v] for t, v in {**dict(nuovi), **veri}.items())


def _celle(db, serie, da, a, passo):
    righe = db.tutti("SELECT (ts-?)/? AS b, AVG(valore) FROM misure WHERE serie=? AND ts>=? AND ts<?"
                     " GROUP BY b", da, passo, serie, da, a)
    return dict(righe)


KW_PER_LMIN_K = 0.0698      # 4,186 kJ/(kg*K) / 60 : acqua, 1 L ~ 1 kg
WH_PER_LITRO_K = 1.163      # Wh per scaldare di 1 grado un litro d'acqua
def _celle_contatore(db, serie, da, a, passo):
    """{cella: aumento} di un contatore che cresce, solo dove la lettura prima e' vicina (oltre il "buco" della fonte
    non si sa a quale fetta di tempo dare l'aumento)."""
    buco = tempo(db, "buco", da, a)
    out, prima = {}, None
    for b, ts, v in db.tutti("SELECT (ts-?)/? AS b, MAX(ts), MAX(valore) FROM misure WHERE serie=? AND ts>=? AND ts<? "
                             "GROUP BY b ORDER BY b", da - buco, passo, serie, da - buco, a):
        cella = b - buco // passo
        if prima and cella >= 0 and ts - prima[0] <= buco:
            out[cella] = max(0.0, v - prima[1])
        prima = (ts, v)
    return out


def cicli_compressore(db, da, a, ora):
    """Cicli del compressore letti direttamente dai campioni (risoluzione ~2 minuti, non 5):
    [(inizio, fine, modo)] con modo casa/acs secondo la valvola all'inizio. Esclude il ciclo ancora in corso."""
    da, a = int(da), min(int(a), int(ora))
    gap, dura = tempo(db, "buco", da, a), tempo(db, "campione", da, a)
    camp = q_serie(db, "ciclo.freq_compressore", da - gap, a)
    cambi = q_cambi(db, "pdc.valvola", da - gap, a)
    cicli, inizio, ultimo = [], None, None

    def chiudi(fine):
        if inizio >= da:
            cicli.append((inizio, fine, "casa" if stato_a(cambi, inizio) in (None, "room") else "acs"))
    for ts, hz in camp:
        if hz > 0:
            if inizio is not None and ts - ultimo > gap:      # buco nei dati: il ciclo era finito
                chiudi(ultimo + dura)
                inizio = None
            if inizio is not None and (stato_a(cambi, ts) in (None, "room")) != (stato_a(cambi, inizio) in (None, "room")):
                chiudi(ts)                                   # la valvola ha cambiato destinazione: altro ciclo
                inizio = None
            if inizio is None:
                inizio = ts
            ultimo = ts
        elif inizio is not None:
            chiudi(ts)
            inizio = None
    if inizio is not None and int(ora) - ultimo > gap:
        chiudi(ultimo + dura)
    return cicli


def unisci_riprese(cicli):
    """[(inizio, fine, modo)] -> [[inizio, fine, modo, secondi_effettivi, riprese]].
    Quando l'acqua calda parte a compressore acceso e, finita, il riscaldamento riprende senza che il compressore si sia mai fermato, quel
    secondo tratto di riscaldamento e' una RIPRESA, non un nuovo avvio: lo si unisce al riscaldamento precedente della stessa corsa
    (inizio del primo, fine dell'ultimo; i secondi effettivi sono la somma dei soli tratti di riscaldamento, l'acqua calda in mezzo non conta)."""
    out, ult_fine, ult_casa = [], None, None
    for i, f, m in cicli:
        if ult_fine is None or i != ult_fine:          # il compressore e' ripartito da fermo (o c'e' un buco nei dati)
            ult_casa = None
        if m == "casa" and ult_casa is not None:
            out[ult_casa][1] = f
            out[ult_casa][3] += f - i
            out[ult_casa][4] += 1
        else:
            out.append([i, f, m, f - i, 0])
            if m == "casa":
                ult_casa = len(out) - 1
        ult_fine = f
    return out


def _intervalli_liberi(occupati, w0, w1):
    """[(inizio, fine)] dei tratti tra w0 e w1 non coperti dagli intervalli `occupati` (ordinati per inizio)."""
    liberi, cur = [], w0
    for i, f in occupati:
        if i > cur:
            liberi.append((cur, i))
        cur = max(cur, f)
    if cur < w1:
        liberi.append((cur, w1))
    return liberi


def _tratti_calmi(temp, tts, cicli, w0, w1):
    """[(inizio, fine)] dei tratti tranquilli tra w0 e w1, lunghi almeno 1 ora: senza riscaldo dell'acqua (piu' 20 minuti di rimescolamento dopo)
    e senza prelievi (calo di 1 grado o piu' in 15 minuti) ne' rimescolamenti (salita di 0,3 gradi o piu'). Dopo un evento si aspettano 10 minuti."""
    out = []
    for g0, g1 in _intervalli_liberi(sorted((i, f + 1200) for i, f in cicli if f + 1200 > w0 and i < w1), w0, w1):
        pts = temp[bisect.bisect_left(tts, g0):bisect.bisect_right(tts, g1)]
        ini = g0
        for (ta, va), (tb, vb) in itertools.pairwise(pts):
            if tb - ta <= 900 and (va - vb >= 1.0 or vb - va >= 0.3):
                if ta - ini >= 3600:
                    out.append((ini, ta))
                ini = tb + 600
        if g1 - ini >= 3600:
            out.append((ini, g1))
    return out


def _perdita_tratto(temp, tts, g0, g1, tol):
    """Quanto perde l'acqua del bollitore tra g0 e g1: (gradi persi, ore), oppure None se manca la temperatura a uno dei due estremi
    (entro `tol` secondi), se nel tratto e' salita di oltre mezzo grado, o se la perdita non e' tra 0 e 3 gradi all'ora."""
    v0, v1 = stato_a(temp, g0, tol), stato_a(temp, g1, tol)
    if v0 is None or v1 is None:
        return None
    dentro = temp[bisect.bisect_left(tts, g0):bisect.bisect_right(tts, g1)]
    h = (g1 - g0) / 3600.0
    if (dentro and max(v for _, v in dentro) > v0 + 0.5) or not 0 <= (v0 - v1) / h <= 3:
        return None
    return v0 - v1, h


def perdita_giorno(temp, tts, cicli, da, a, litri):
    """Perdita a riposo di giorno (6-23): i gradi persi per ora nei tratti tranquilli, tutti insieme (somma dei gradi / somma delle ore).
    None se in tutto ci sono meno di 2 ore tranquille."""
    lt = time.localtime(da)
    gradi = ore = 0.0
    n = 0
    for k in range((a - da) // 86400 + 3):
        w0 = max(da, _ore_locali(lt, ore=6, giorni=k - 1))
        w1 = min(a, _ore_locali(lt, ore=23, giorni=k - 1))
        if w1 - w0 < 3600:
            continue
        for g0, g1 in _tratti_calmi(temp, tts, cicli, w0, w1):
            p = _perdita_tratto(temp, tts, g0, g1, 900)
            if p:
                gradi += p[0]
                ore += p[1]
                n += 1
    if ore < 2:
        return None
    r = gradi / ore
    return {"gradi_ora": round(r, 2), "watt": round(r * litri * WH_PER_LITRO_K), "ore": round(ore, 1), "tratti": n}


def calcola_bollitore(db, da, a, ora, litri):
    """Salute del bollitore (stime dalla sonda dell'acqua calda):
    - perdita a riposo: di notte (23-06), nel tratto piu' lungo (>=3 h) senza riscaldo dell'acqua, di quanto scende la temperatura (gradi/ora);
    - perdita di giorno (6-23): come sopra ma sui tratti tranquilli di almeno 1 ora, senza prelievi (vedi perdita_giorno);
    - salita: nei cicli di riscaldo dell'acqua, di quanto sale la temperatura e in quanto tempo.
    None se i dati non bastano."""
    da, a = int(da), min(int(a), int(ora))
    temp = q_serie(db, "acs.temperatura", da - 7200, a)
    if len(temp) < 10:
        return None
    tts = [t for t, _ in temp]

    cicli = [(i, f) for i, f, m in cicli_compressore(db, da - 86400, a, ora) if m == "acs"]
    sal = []
    for i, f in cicli:
        if i < da or f - i < 600:
            continue
        t0 = stato_a(temp, i, 1800)
        vals = [v for ts_, v in temp if i <= ts_ <= f + 300]
        if t0 is None or not vals or max(vals) - t0 < 2:
            continue
        sal.append((f - i, max(vals) - t0))
    perd = []
    lt = time.localtime(da)
    for k in range((a - da) // 86400 + 3):
        w0 = _ore_locali(lt, ore=23, giorni=k - 1)
        w1 = _ore_locali(lt, ore=6, giorni=k)
        if w0 < da or w1 > a:
            continue
        liberi = _intervalli_liberi(sorted((max(i, w0), min(f + 300, w1)) for i, f in cicli if f + 300 > w0 and i < w1), w0, w1)
        if not liberi:
            continue
        g0, g1 = max(liberi, key=lambda x: x[1] - x[0])
        g0 += 1200          # i primi 20 minuti dopo il riscaldo l'acqua si rimescola
        if g1 - g0 < 2.5 * 3600:
            continue
        p = _perdita_tratto(temp, tts, g0, g1, 1800)
        if p:
            perd.append(p[0] / p[1])
    out = {"perdita": None, "salita": None, "giorno": perdita_giorno(temp, tts, cicli, da, a, litri), "litri": litri}
    if len(perd) >= 2:
        r = median(perd)
        out["perdita"] = {"gradi_ora": round(r, 2), "watt": round(r * litri * WH_PER_LITRO_K), "notti": len(perd)}
    if len(sal) >= 2:
        rate = median([g / (d / 3600.0) for d, g in sal])
        out["salita"] = {"gradi_ora": round(rate, 1), "min_per_10": round(600.0 / rate) if rate > 0 else None,
                         "minuti": round(median([d for d, _ in sal]) / 60), "gradi": round(median([g for _, g in sal]), 1),
                         "cicli": len(sal)}
    return out if (out["perdita"] or out["salita"] or out["giorno"]) else None


SBR_MAX_ELENCO = 50


def elenco_sbrinamenti(db, da, a, ora):
    """Sbrinamenti nel periodo, dalle transizioni on/off di pdc.sbrinamento.
    Inizio = passaggio a "on" dopo 'da'; fine = il "off" successivo (None se ancora in corso).
    kWh = differenza del contatore tra inizio e fine (approssimata: il contatore e' a scatti); None se non leggibile.
    Esterna = media dei campioni di ciclo.esterna attorno allo sbrinamento. Piu' recenti per primi."""
    da, a = int(da), min(int(a), int(ora))
    cambi = q_cambi(db, "pdc.sbrinamento", da, a)
    lista = intervalli_on(cambi[1 if cambi and cambi[0][0] == da else 0:], None)      # il primo e' lo stato che c'era a 'da' (se c'era)
    out = []
    for i, f in lista:
        fine = f if f is not None else int(ora)
        e0, e1 = q_valore_a(db, "en.totale_wh", i), q_valore_a(db, "en.totale_wh", fine)
        kwh = round(max(0.0, e1 - e0) / 1000, 2) if e0 is not None and e1 is not None else None
        est = [v for _, v in q_serie(db, "ciclo.esterna", i - 900, fine + 900)]
        out.append({"ts": i, "fine": f, "min": round((fine - i) / 60), "kwh": kwh,
                    "esterna": _media(est), "incorso": f is None})
    out.reverse()
    chiusi = [s for s in out if not s["incorso"]]
    kw = [s["kwh"] for s in out if s["kwh"] is not None]
    est = [s["esterna"] for s in out if s["esterna"] is not None]
    return {"n": len(out), "kwh": round(sum(kw), 2) if kw else None,
            "media_min": _media([s["min"] for s in chiusi]),
            "esterna": _media(est),
            "elenco": out[:SBR_MAX_ELENCO]}


COP_DT_MIN = 5.0       # sotto questo salto termico medio (mandata - ritorno) il COP e' solo approssimato: sensori a gradini di 1 °C, errore fino al ±20%
COP_MIN_SECONDI = 1800   # sotto mezz'ora di lavoro il COP di una fascia o di un'ora non dice niente


def _dt_medio(s):
    """[somma dei salti termici, celle] -> salto medio in °C, o None."""
    return round(s[0] / s[1], 1) if s[1] else None


def _media(valori, decimali=1):
    """Media arrotondata, oppure None se non c'e' nessun valore."""
    return round(sum(valori) / len(valori), decimali) if valori else None


def _cop(calore, el, minimo=0.05):
    """COP = calore prodotto / energia elettrica; None se l'energia e' troppo poca perche' il rapporto abbia senso."""
    return round(calore / el, 2) if el > minimo else None


def cop_approssimato(dt_casa, dt_acs):
    """True se il COP (del solo riscaldamento, dell'acqua o totale) poggia su un salto termico medio sotto COP_DT_MIN."""
    return any(x is not None and x < COP_DT_MIN for x in (dt_casa, dt_acs))


def _riga_giorno(g, min_lavoro=0):
    el_cop = g["el_cop"]["casa"] + g["el_cop"]["acs"]
    cal = g["calore"]["casa"] + g["calore"]["acs"]
    return {
        "giorno": g["giorno"], "ts": g["ts"],
        "el_casa": round(g["el"]["casa"], 2), "el_acs": round(g["el"]["acs"], 2),
        "el_sbr": round(g["el"]["sbr"], 2), "el_riposo": round(g["el"]["riposo"], 2),
        "calore_casa": round(g["calore"]["casa"], 2), "calore_acs": round(g["calore"]["acs"], 2),
        "cop_casa": _cop(g["calore"]["casa"], g["el_cop"]["casa"]),
        "cop_acs": _cop(g["calore"]["acs"], g["el_cop"]["acs"]),
        "cop": _cop(cal, el_cop, 0.1) if g["min"]["casa"] + g["min"]["acs"] >= min_lavoro else None,
        "min_casa": g["min"]["casa"], "min_acs": g["min"]["acs"],
        "dt_casa": _dt_medio(g["dt"]["casa"]), "dt_acs": _dt_medio(g["dt"]["acs"]),
        "esterna": _media(g["est"]),
        "nodati_min": g["nodati_min"]}


def _totali_periodo(giorni, minuti):
    tot = {"el": dict.fromkeys(PARTI_EL, 0.0), "calore": {"casa": 0.0, "acs": 0.0},
           "el_cop": {"casa": 0.0, "acs": 0.0}}
    for g in giorni.values():
        for k in ("el", "calore", "el_cop"):
            for m in tot[k]:
                tot[k][m] += g[k].get(m, 0.0)
    el_c = tot["el_cop"]["casa"] + tot["el_cop"]["acs"]
    cal_c = tot["calore"]["casa"] + tot["calore"]["acs"]
    dt = lambda m: _dt_medio([sum(g["dt"][m][k] for g in giorni.values()) for k in (0, 1)])
    return {"el_casa": round(tot["el"]["casa"], 1), "el_acs": round(tot["el"]["acs"], 1),
        "el_sbr": round(tot["el"]["sbr"], 1), "el_riposo": round(tot["el"]["riposo"], 1),
        "calore_casa": round(tot["calore"]["casa"], 1), "calore_acs": round(tot["calore"]["acs"], 1),
        "cop_casa": _cop(tot["calore"]["casa"], tot["el_cop"]["casa"]),
        "cop_acs": _cop(tot["calore"]["acs"], tot["el_cop"]["acs"]),
        "cop": _cop(cal_c, el_c, 0.1),
        "dt_casa": dt("casa"),
        "dt_acs": dt("acs"),
        "ore_casa": round(minuti["casa"] / 60, 1), "ore_acs": round(minuti["acs"] / 60, 1)}


def _cicli_per_modo(db, da, a, ora):
    # cicli: un "ciclo" e' un tratto continuo in un modo
    cicli = {}
    runs = unisci_riprese(cicli_compressore(db, da, a, ora))     # le riprese del riscaldamento dopo l'acqua calda non sono nuovi avvii
    for m in ("casa", "acs"):
        durate = [x[3] / 60 for x in runs if x[2] == m]
        cicli[m] = {"n": len(durate), "media_min": _media(durate),
                    "brevi": sum(1 for d in durate if d < 10), "max_min": round(max(durate), 1) if durate else None}
    return cicli


def _curva_cop(bins, passo):
    curva_cop = {}
    for m in ("casa", "acs"):
        curva_cop[m] = [{"da": b, "a": b + 2, "cop": round(d[0] / d[1], 2), "ore": round(d[2] * passo / 3600.0, 1)}
                        for b, d in sorted(bins[m].items()) if d[2] * passo >= COP_MIN_SECONDI and d[1] > 0]
    return curva_cop


def _modo_per_cella(segmenti, da, passo):
    """{numero della cella: modo}."""
    modo_cella = {}
    for s0, s1, m in segmenti:
        t = s0 - (s0 - da) % passo
        while t < s1:
            modo_cella[(t - da) // passo] = m
            t += passo
    return modo_cella


def _giorno_vuoto(chiave, lt):
    return {
    "giorno": chiave, "ts": _ore_locali(lt),
    "el": dict.fromkeys(PARTI_EL, 0.0), "calore": {"casa": 0.0, "acs": 0.0},
    "el_cop": {"casa": 0.0, "acs": 0.0}, "min": {"casa": 0, "acs": 0}, "est": [], "nodati_min": 0,
    "dt": {"casa": [0.0, 0], "acs": [0.0, 0]}}


FASCIA_GRADI = 2.0      # larghezza delle fasce della curva del COP


def _somma_fascia(fasce, esterna, kwh_th, kwh_el):
    """Curva del COP: calore, energia e numero di celle per fasce di temperatura esterna."""
    d = fasce.setdefault(math.floor(esterna / FASCIA_GRADI) * int(FASCIA_GRADI), [0.0, 0.0, 0])
    d[0] += kwh_th
    d[1] += kwh_el
    d[2] += 1


def _serie_celle(db, da, a, passo):
    """Le serie del periodo, cella per cella."""
    s = {nome: _celle(db, serie, da, a, passo) for nome, serie in (
        ("freq", "ciclo.freq_compressore"), ("portata", "ciclo.portata"), ("mandata", "ciclo.mandata"),
        ("ritorno", "ciclo.ritorno"), ("watt", "pot.watt"), ("esterna", "ciclo.esterna"))}
    s["calore"] = _celle_contatore(db, "en.calore_wh", da, a, passo)    # dove manca, il calore si stima
    storia = db.storia_fonte()      # con una fonte in ritardo il contatore va a scatti: non si divide fra le fette
    s["kwh"] = {i: wh / 1000.0 for i, wh in _celle_contatore(db, "en.totale_wh", da, a, passo).items()
                if not ritardata(storia, da + i * passo)}
    return s


def _calore_cella(s, i, ore_h):
    """Calore della cella -> (kWh, salto termico usato per stimarlo, None se misurato); (None, None) se non si puo' sapere."""
    vero = s["calore"].get(i)
    if vero is not None:
        return vero / 1000.0, None
    if not (i in s["portata"] and i in s["mandata"] and i in s["ritorno"] and s["freq"].get(i, 0) > 0):
        return None, None
    salto = max(0.0, s["mandata"][i] - s["ritorno"][i])
    return max(0.0, KW_PER_LMIN_K * s["portata"][i] * (s["mandata"][i] - s["ritorno"][i])) * ore_h, salto


def calcola_efficienza(db, da, a, tol, ora, passo=None, per_ora=False):
    """Per ogni giorno locale (o per ogni ora, con per_ora): energia elettrica e calore prodotto stimato (portata x salto termico)
    separati tra riscaldamento casa e acqua calda, COP, cicli. Il calore e' una STIMA."""
    da, a = int(da), min(int(a), int(ora))
    passo = passo or tempo(db, "passo", da, a)
    modi = calcola_modi(db, da, a, tol, ora, passo, estendi=False)
    modo_cella = _modo_per_cella(modi["segmenti"], da, passo)
    s = _serie_celle(db, da, a, passo)
    celle_calore = {"misurato": 0, "stimato": 0}
    giorni, bins = {}, {"casa": {}, "acs": {}}
    coperte, totali_celle = {"casa": 0, "acs": 0}, {"casa": 0, "acs": 0}
    ore_h = passo / 3600.0
    for i in sorted(modo_cella):
        m = modo_cella[i]
        lt = time.localtime(da + i * passo)
        chiave = time.strftime("%Y-%m-%d %H" if per_ora else "%Y-%m-%d", lt)
        g = giorni.get(chiave) or giorni.setdefault(chiave, _giorno_vuoto(chiave, lt))
        if m == "nodati":
            g["nodati_min"] += passo // 60
            continue
        if i in s["esterna"]:
            g["est"].append(s["esterna"][i])
        kwh_el = s["kwh"][i] if i in s["kwh"] else s["watt"][i] / 1000.0 * ore_h if i in s["watt"] else None
        if kwh_el is not None:
            g["el"][m] += kwh_el
        if m not in ("casa", "acs"):
            continue
        g["min"][m] += passo // 60
        totali_celle[m] += 1
        kwh_th, salto = _calore_cella(s, i, ore_h) if kwh_el is not None else (None, None)
        if kwh_th is None:
            continue
        celle_calore["misurato" if salto is None else "stimato"] += 1
        if salto is not None:
            g["dt"][m][0] += salto      # salto termico medio: serve a dire quanto e' (im)preciso il COP
            g["dt"][m][1] += 1
        g["calore"][m] += kwh_th
        g["el_cop"][m] += kwh_el
        coperte[m] += 1
        if i in s["esterna"] and kwh_el > 0:
            _somma_fascia(bins[m], s["esterna"][i], kwh_th, kwh_el)
    sbr = elenco_sbrinamenti(db, da, a, ora)
    return {
        "giorni": [_riga_giorno(giorni[k], COP_MIN_SECONDI // 60 if per_ora else 0) for k in sorted(giorni)], "bins": _curva_cop(bins, passo),
        "cicli": _cicli_per_modo(db, da, a, ora), "sbrinamenti": sbr["n"], "sbr": sbr, "cop_dt_min": COP_DT_MIN, "kw_per_lmin_k": KW_PER_LMIN_K,
        "calore": "stimato" if not celle_calore["misurato"] else "in parte" if celle_calore["stimato"] else "misurato",
        "tot": _totali_periodo(giorni, modi["minuti"]),
        "copertura": {m: round(100.0 * coperte[m] / totali_celle[m]) if totali_celle[m] else None
                      for m in coperte},
    }


# Giorni "tipici": con il pulsante Confronta, per ogni giorno completo si cerca nello storico (ultimi 90 giorni) un gruppo di giorni
# con la stessa temperatura esterna media (entro 2 gradi) e se ne prende la mediana: e' il consumo "normale" per
# quel freddo. Un giorno molto sopra il normale e' segnalato. Servono almeno 3 giorni simili, altrimenti niente (nessun valore inventato).
TIP_STORICO_GIORNI = 90
TIP_DELTA_GRADI = 2.0
TIP_MIN_SIMILI = 3
TIP_SOPRA = 1.25          # oltre il 25% sopra il tipico ...
TIP_SOPRA_MIN_KWH = 1.5   # ... e almeno cosi' tanti kWh in piu': segnala un giorno anomalo


def giorni_tipici(app, giorni_sel, ora, oggi0, tol):
    """{giorno: {el, esterna, n, sopra}} per i giorni del periodo che hanno abbastanza giorni simili nello storico."""
    cache = app.__dict__.get("tip_cache")
    if not cache or cache["giorno"] != oggi0 or ora - cache["ts"] > 1800:
        da = oggi0 - TIP_STORICO_GIORNI * 86400
        rif = calcola_efficienza(app.db, da, ora, tol, ora)["giorni"]
        cache = app.__dict__["tip_cache"] = {"giorno": oggi0, "ts": ora, "rif": rif}
    pieni = lambda g: g["esterna"] is not None and g["nodati_min"] <= 120 and g["ts"] < oggi0 and el_totale(g) > 0.5
    rif = [g for g in cache["rif"] if pieni(g)]
    out = {}
    for g in giorni_sel:
        if not pieni(g):
            continue
        simili = [r for r in rif if r["giorno"] != g["giorno"] and abs(r["esterna"] - g["esterna"]) <= TIP_DELTA_GRADI]
        if len(simili) < TIP_MIN_SIMILI:
            continue
        el = median([el_totale(r) for r in simili])
        out[g["giorno"]] = {"el": round(el, 2), "n": len(simili), "esterna": g["esterna"],
                            "sopra": bool(el_totale(g) > el * TIP_SOPRA and el_totale(g) - el >= TIP_SOPRA_MIN_KWH)}
    return out
