# Plugin Widget: un indirizzo pubblico, in SOLA LETTURA, con i pochi dati che servono al widget dell'iPhone (app Scriptable).
# Installazione: copia questo file nella cartella "plugin" accanto a pdc_pannello.py, apri Impostazioni -> Integrazioni,
# premi "Ricarica i plugin" e accendi l'interruttore. L'indirizzo da incollare nello script di Scriptable compare in «Indirizzi pubblici».
#
# SICUREZZA:
#  1. l'indirizzo contiene un segreto casuale, generato al primo avvio: senza non si arriva a nulla (404);
#  2. risponde solo a GET e non puo' comandare niente: niente impostazioni, nessun comando. Lo storico e' solo quello di casa
#     (temperatura, umidita', target) delle ultime ore, e solo se lo chiede l'orologio con «?storico=N»;
#  3. se l'indirizzo finisce in mano a qualcuno, scrivi un segreto nuovo (o svuota il campo), ricarica i plugin e aggiorna lo script:
#     il vecchio indirizzo smette di funzionare;
#  4. il pannello limita comunque la frequenza delle richieste;
#  5. in piu' c'e' un TOKEN (campo «Token del widget»): se e' impostato, chi non lo manda nell'intestazione «X-Widget-Token» riceve
#     lo stesso 404 di un indirizzo sbagliato, quindi aprire l'indirizzo da un browser non mostra niente. Il token si scrive anche
#     nello script di Scriptable. (Se il campo e' vuoto il controllo e' spento.)
import hmac
import time

INFO = {
    "titolo": "Widget iPhone",
    "versione": "1.3.1",
    "interfaccia": 1,
    "descrizione": "Indirizzo di sola lettura per il widget dell'iPhone (app Scriptable): casa, termostato, pompa di calore, acqua calda e fuori, "
                   "già pronti da mostrare. Non può comandare niente.",
}
CHANGELOG = [
    {"v": "1.3.1", "data": "2026-12-22T12:00", "titolo": "Riordino del codice", "righe": [
        ["m", "Sotto il cofano", "Stessi dati di prima. Serve il pannello 0.32.0."]]},
    {"v": "1.3.0", "data": "2026-11-14T11:00", "titolo": "Storico per l’orologio", "righe": [
        ["n", "Storico di casa", "Con «?storico=6» (da 1 a 24 ore) la risposta contiene anche temperatura di casa, umidità e target a passi di 5 minuti, per il "
                              "grafico dell’app dell’orologio. Senza il parametro la risposta è identica a prima, quindi il widget dell’iPhone non cambia."]]},
    {"v": "1.2.0", "data": "2026-11-13T19:30", "titolo": "Finestre aperte e «Puoi chiudere»", "righe": [
        ["n", "Riquadro in basso", "Mostra anche «Finestre aperte» e «Puoi chiudere», come la Dashboard (stessa priorità: sta prima della ripartenza). Nel widget "
                              "dell’iPhone senza aggiornare lo script appaiono in grigio."]]},
    {"v": "1.1.1", "data": "2026-11-11T14:35", "titolo": "Ripartenza senza «domani»", "righe": [
        ["m", "Riquadro della ripartenza", "Dice sempre «Riparte alle 00:15», anche quando è dopo mezzanotte: con «domani» la scritta non entrava nel riquadro e l’ora veniva tagliata."]]},
    {"v": "1.1.0", "data": "2026-11-04T18:00", "titolo": "Token del widget", "righe": [
        ["n", "Token", "Campo nuovo in Impostazioni: se lo imposti, senza il token l’indirizzo risponde 404 anche a chi conosce il segreto. Aprirlo da un browser non mostra niente."]]},
    {"v": "1.0.0", "data": "2026-11-04T16:00", "titolo": "Primo rilascio", "righe": [
        ["n", "Widget per Scriptable", "Indirizzo di sola lettura con casa, termostato, pompa di calore, acqua calda e fuori, già pronti da disegnare. Solo GET, nessun comando."]]},
]

CAMPI = [
    {"chiave": "segreto", "tipo": "segreto"},
    {"chiave": "token", "tipo": "segreto", "et": "Token del widget (consigliato)",
     "aiuto": "Scrivine uno tuo (da 24 a 64 caratteri tra lettere, numeri, trattino e underscore) e incollalo uguale nello script di Scriptable. "
              "Se è impostato, senza il token l’indirizzo risponde 404 anche a chi conosce il segreto: aprirlo da un browser non mostra niente. "
              "Campo vuoto = controllo spento."},
]

_ctx = {}
CASA_VECCHIO = 900        # secondi: oltre, il dato dello Smarther e' «vecchio» (come nella Dashboard)
ESTERNA_VECCHIA = 7200    # secondi: oltre, la sonda della pompa e' ferma (come nella Dashboard)


def hhmm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def gradi(v):
    return f"{_ctx['ctx'].numero(v)}°" if v is not None else "—"


def _token():
    """Il token configurato (valido), o '' se il controllo e' spento."""
    return _ctx["ctx"].chiave("token")


def avvia(ctx):
    _ctx["ctx"] = ctx
    seg = ctx.chiave(genera=True)
    ctx.rotta(seg, richiesta, ("GET",))
    if not _token():
        ctx.stato("in attesa della prima richiesta (senza token: consigliato impostarlo)")


def ferma(ctx):
    _ctx.clear()


STORICO_PASSO = 300       # secondi: un punto ogni 5 minuti
STORICO_SERIE = (("t", "casa.temperatura", 1), ("u", "casa.umidita", 0), ("s", "casa.setpoint", 1))


def storico(ctx, ore, ora=None):
    """Casa, umidita' e target delle ultime `ore` ore: liste di n punti, uno ogni 5 minuti (null dove manca il dato).
    I punti sono medie su 5 minuti; il target (che si salva solo quando cambia) e' portato avanti fino al cambio successivo."""
    ora = int(ora or time.time())
    n = ore * 3600 // STORICO_PASSO
    fine = ora // STORICO_PASSO * STORICO_PASSO            # inizio dell'intervallo in corso (l'ultimo punto)
    da = fine - (n - 1) * STORICO_PASSO
    out = {"passo": STORICO_PASSO, "da": da, "n": n}
    db = ctx._app.db
    for k, serie, dec in STORICO_SERIE:
        if k == "s":    # a gradini: l'ultimo valore noto prima di ogni intervallo (si parte da quello di prima dell'inizio)
            righe = db.tutti("SELECT ts, valore FROM misure WHERE serie=? AND ts>=? AND ts<? ORDER BY ts",
                             serie, da - 86400, fine + STORICO_PASSO)
            v, i, lista = None, 0, []
            for b in range(n):
                limite = da + (b + 1) * STORICO_PASSO
                while i < len(righe) and righe[i][0] < limite:
                    v = righe[i][1]
                    i += 1
                lista.append(None if v is None else round(v, dec))
        else:
            lista = [None] * n
            for b, v in db.tutti("SELECT (ts-?)/?, AVG(valore) FROM misure WHERE serie=? AND ts>=? AND ts<? GROUP BY 1",
                                 da, STORICO_PASSO, serie, da, fine + STORICO_PASSO):
                if 0 <= b < n:
                    lista[b] = round(v, dec) if dec else round(v)
        out[k] = lista
    return out


def _ore(query):
    """«?storico=N»: le ore richieste (0 = nessuno storico)."""
    try:
        v = int((query or {}).get("storico", [0])[0])
    except (TypeError, ValueError, IndexError):
        v = 0
    return max(0, min(24, v))


def _chip_casa(c, ora):
    """Il riquadro in basso mostra UNA cosa (come la riga di avviso della Dashboard)."""
    if c["temp"] is None:
        return {"testo": "Smarther non collegato", "tipo": "bad"}
    if c.get("ts") and ora - c["ts"] > CASA_VECCHIO:
        return {"testo": "Dato delle " + hhmm(c["ts"]), "tipo": "warn"}
    if c.get("vent"):
        chiudi = c["vent"].get("s") == "chiudi"
        return {"testo": "Puoi chiudere" if chiudi else "Finestre aperte", "tipo": "chiudi" if chiudi else "finestre"}
    if c.get("richiesta"):
        return {"testo": "Il termostato chiama", "tipo": "chiama"}
    if c.get("riparte"):
        return {"testo": "Riparte alle " + hhmm(c["riparte"]), "tipo": "riparte"}      # senza «domani»: dall'ora si capisce, e la scritta entra nel riquadro
    return {"testo": "Non chiama", "tipo": "fermo"}


STATI_PDC = {"casa": ("riscaldamento", "Riscaldamento"), "acs": ("acqua", "Acqua calda"), "riposo": ("riposo", "A riposo")}


def _stato_pompa(d):
    """-> (stato, testo, dettaglio) della pompa di calore."""
    s, a = d["sistema"], d["acs"]
    if not s.get("pdc_accesa"):
        stato, testo = "spenta", "Spenta"
    elif s.get("sbrinamento") or d["riscaldamento"]["stato"] == "sbrinamento":
        stato, testo = "sbrinamento", "Sbrinamento"
    else:
        stato, testo = STATI_PDC.get(d.get("modo"), ("nodati", "Nessun dato"))
    if a["temp"] is None:
        return stato, testo, ""
    if stato == "acqua" and a.get("target") is not None:
        return stato, testo, f"Acqua {gradi(a['temp'])} → {gradi(a['target'])}"
    return stato, testo, f"Acqua calda {gradi(a['temp'])}"


def _piede(d, ora):
    """In fondo a destra: ora dell'ultimo aggiornamento, o l'avviso se la sonda della pompa e' ferma."""
    e = d["esterna"]
    if e.get("ts") and ora - e["ts"] > ESTERNA_VECCHIA:
        return {"testo": "Dato PdC delle " + hhmm(e["ts"]), "tipo": "warn"}
    return {"testo": "Aggiornato alle " + hhmm(d.get("ultimo_ok") or d["casa"].get("ts") or ora), "tipo": "normale"}


def riepilogo(d, ora=None):
    """Dalla Dashboard al riepilogo per il widget: testi gia' pronti, lo script di Scriptable deve solo disegnarli."""
    ora = ora or time.time()
    c, e = d["casa"], d["esterna"]
    n = _ctx["ctx"].numero

    def percento(x):
        return f"{n(x['umidita'], 0)}%" if x.get("umidita") is not None else None

    stato, testo, dettaglio = _stato_pompa(d)
    return {
        "versione": 1, "ora": int(ora),
        "casa": {"temp": gradi(c["temp"]), "target": gradi(c.get("target")),
                 "umidita": percento(c) or "—", "chip": _chip_casa(c, ora)},
        "pdc": {"stato": stato, "testo": testo, "dettaglio": dettaglio},
        "fuori": {"temp": gradi(e["temp"]), "umidita": percento(e)},
        "piede": _piede(d, ora),
    }


def richiesta(rich):
    ctx = _ctx["ctx"]
    tok = _token()
    if tok:
        dato = str(rich.intestazioni.get("x-widget-token", ""))
        if not hmac.compare_digest(dato.encode(), tok.encode()):      # come un indirizzo sbagliato
            return None
    try:
        r = riepilogo(ctx.dashboard())
    except Exception:
        ctx.log.exception("widget: errore nel riepilogo")
        return 500, {"errore": "errore interno"}
    ore = _ore(rich.query)
    if ore and not ctx.demo:
        try:
            r["storico"] = storico(ctx, ore)
        except Exception:
            ctx.log.exception("widget: errore nello storico")      # il riepilogo parte lo stesso, senza storico
            r["storico"] = None
    ctx.stato("ultima richiesta alle " + time.strftime("%H:%M") + (f" (con storico {ore} h)" if ore else ""))
    return r
