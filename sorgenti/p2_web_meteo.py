# ==========================================================================
# WEB, meteo (Open-Meteo) e stazione meteo vicina
# ==========================================================================

# --------------------------------------------------------------------------
# Meteo del giorno (Open-Meteo, due modelli): una riga nella card «Esterna»
# --------------------------------------------------------------------------

import re
import threading
import time
from urllib.parse import urlencode, urlparse

from p1_nucleo import Giro, ErroreAPI, Rec, http_json, leggi_decimale, log, hhmm

METEO_PREDEFINITO = {"latitudine": "", "longitudine": ""}              # vuote = meteo spento; si scrivono in config.json (sezione "meteo")
METEO_URL = "https://api.open-meteo.com/v1/forecast"
METEO_AGENTE = "pdc-pannello"
METEO_MODELLI = ("italia_meteo_arpae_icon_2i", "ecmwf_ifs025")         # ICON-2I (2 km, modello italiano) + ECMWF come seconda opinione
METEO_VARIABILI = ("temperature_2m", "precipitation", "cloud_cover", "weather_code", "is_day")
METEO_SOGLIA_MM = 0.2          # da questa pioggia oraria (mm) in su si considera che piova
METEO_OGNI = 1800              # secondi fra una lettura e l'altra
METEO_VECCHIO = 3 * 3600       # dati più vecchi di così non si mostrano più
_METEO_NEVE = {71, 73, 75, 77, 85, 86}
_METEO_TEMPORALE = {95, 96, 99}


def meteo_config(app):
    """(latitudine, longitudine) da config.json -> 'meteo'; None se svuotate (il meteo sparisce)."""
    c = dict(METEO_PREDEFINITO)
    try:
        c.update(app.cfg.leggi().get("meteo") or {})
        return float(c["latitudine"]), float(c["longitudine"])
    except (TypeError, ValueError, KeyError):
        return None


def meteo_scarica(lat, lon, modo=0):
    """Legge Open-Meteo. modo: 0 = due modelli, 1 = solo ICON-2I, 2 = modello automatico. -> (dati, modo_riuscito)
    Se Open-Meteo rifiuta la richiesta (per esempio il nome di un modello) si passa al modo successivo."""
    ultimo = None
    for m in range(modo, 3):
        modelli = METEO_MODELLI if m == 0 else METEO_MODELLI[:1] if m == 1 else ()
        par = {"latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}", "hourly": ",".join(METEO_VARIABILI),
               "timezone": "Europe/Rome", "timeformat": "unixtime", "forecast_days": 2}
        if modelli:
            par["models"] = ",".join(modelli)
        # se la rete non c'è http_json solleva ErroreAPI: inutile provare gli altri modi, si esce
        code, js = http_json("GET", METEO_URL + "?" + urlencode(par), {"User-Agent": METEO_AGENTE, "Accept": "application/json"}, timeout=15)
        if code != 200 or not isinstance(js, dict) or "hourly" not in js:
            ultimo = f"HTTP {code} {str(js)[:120]}"
            continue
        try:
            dati = meteo_leggi(js, modelli)
        except (KeyError, TypeError, ValueError) as e:
            ultimo = f"risposta inattesa ({e})"
            continue
        if dati["m"]:
            return dati, m
        ultimo = "nessun modello con dati"
    raise ErroreAPI("richiesta", 0, f"Open-Meteo: {ultimo}")


def meteo_leggi(js, modelli):
    """Risposta di Open-Meteo -> {'t': [epoch], 'off': secondi, 'm': {modello: {variabile: [valori]}}}. Con più modelli i nomi hanno il suffisso _<modello>."""
    h, tempi = js["hourly"], js["hourly"]["time"]
    out = {}
    for nome in (modelli or ("auto",)):
        d = {}
        for v in METEO_VARIABILI:
            chiave = next((k for k in ((f"{v}_{nome}", v) if modelli else (v,)) if k in h), None)
            d[v] = list(h[chiave]) if chiave else [None] * len(tempi)
        if any(x is not None for x in d["precipitation"]) and any(x is not None for x in d["temperature_2m"]):
            out[nome] = d
    return {"t": [int(t) for t in tempi], "off": int(js.get("utc_offset_seconds", 3600)), "m": out}


def _ore_intervalli(livelli):
    """[(inizio, fine_esclusa, livello_massimo)] dei gruppi di ore consecutive con livello > 0."""
    gr, cur = [], None
    for i, lv in enumerate(livelli):
        if lv > 0:
            if cur is None:
                cur = [i, i + 1, lv]
            else:
                cur[1], cur[2] = i + 1, max(cur[2], lv)
        elif cur is not None:
            gr.append(tuple(cur)); cur = None
    if cur is not None:
        gr.append(tuple(cur))
    return gr


def _icona_blocco(prim, idx, p, notte=None):
    """Icona di un blocco di ore (p: 0 asciutto, 1 pioggia possibile, 2 pioggia certa). notte: se non e' detto si guarda l'ora a meta' blocco."""
    cod = [prim["weather_code"][i] for i in idx if prim["weather_code"][i] is not None]
    if notte is None:
        notte = prim["is_day"][idx[len(idx) // 2]] == 0
    temp = [prim["temperature_2m"][i] for i in idx if prim["temperature_2m"][i] is not None]
    if p and any(c in _METEO_TEMPORALE for c in cod):
        return "temporale"
    if p and (any(c in _METEO_NEVE for c in cod) or (temp and min(temp) <= 0.5)):
        return "neve"
    if p == 2:
        return "pioggia"
    if p == 1:
        return "luna-pioggia" if notte else "sole-pioggia"
    if cod and sum(1 for c in cod if c in (45, 48)) * 2 > len(cod):
        return "nebbia"
    nuv = [prim["cloud_cover"][i] for i in idx if prim["cloud_cover"][i] is not None]
    media = sum(nuv) / len(nuv) if nuv else 50
    if media < 20:
        return "luna" if notte else "sole"
    if media < 60:
        return "luna-nuvola" if notte else "sole-nuvola"
    return "nuvola"


def _mm(modelli, nome, i):
    v = modelli[nome]["precipitation"][i]
    return v if v is not None else 0.0


def _livello(modelli, i):
    """0 = asciutto, 1 = pioggia possibile (solo alcuni modelli), 2 = certa (tutti)."""
    k = sum(1 for nome in modelli if _mm(modelli, nome, i) >= METEO_SOGLIA_MM)
    return 0 if k == 0 else 2 if k == len(modelli) else 1


def _quando_piove(da_h, a_h, in_corso):
    """(per esteso, in breve per la riga della Dashboard)."""
    fino_sera = a_h >= 24
    if in_corso:
        return ("per il resto della giornata", "tutto il giorno") if fino_sera else (f"fino alle {a_h}",) * 2
    if fino_sera:
        return (f"dalle {da_h}",) * 2
    return (f"alle {da_h}",) * 2 if a_h - da_h <= 1 else (f"{da_h}–{a_h}", f"dalle {da_h} alle {a_h}")


def _dettaglio_ore(modelli, loc, adesso, ora_h):
    """Tre righe da 3 ore a partire da adesso (a sera tarda le ultime due cadono dopo mezzanotte), per il riquadro al tocco."""
    prim = modelli[next(iter(modelli))]
    ore = [i for i in range(len(loc)) if loc[i] // 3600 >= adesso // 3600][:9]
    dettaglio = []
    for j in range(0, len(ore), 3):
        idx = ore[j:j + 3]
        p = max(_livello(modelli, i) for i in idx)
        mm = sum(max(_mm(modelli, nome, i) for nome in modelli) for i in idx)
        dettaglio.append({"h": ora_h(idx[0]), "t": prim["temperature_2m"][idx[0]], "mm": round(mm, 1),
                          "p": ("nessuna", "possibile", "certa")[p], "i": _icona_blocco(prim, idx, p)})
    return dettaglio


def meteo_riassumi(raw, ora):
    """Dati grezzi -> {giorno, tmin, tmax, icona, testo, livello, ore[...]}. Funzione pura (si prova con dati finti).
    Pioggia 'certa' = tutti i modelli la prevedono nell'ora; 'possibile' = solo alcuni. Con un modello solo, se la prevede è 'certa'."""
    tempi, off, modelli = raw["t"], raw["off"], raw["m"]
    if not tempi or not modelli:
        return None
    nomi = list(modelli)
    prim = modelli[nomi[0]]
    loc = [t + off for t in tempi]
    adesso = ora + off
    oggi = adesso // 86400
    giorno_idx = oggi + 1 if (adesso % 86400) // 3600 >= 20 else oggi          # dalle 20 la forchetta e la pioggia guardano al giorno dopo (ma la scritta resta «Oggi»)
    del_giorno = [i for i, l in enumerate(loc) if l // 86400 == giorno_idx]
    if not del_giorno:
        return None
    finestra = [i for i in del_giorno if giorno_idx != oggi or loc[i] // 3600 >= adesso // 3600]
    temps = [prim["temperature_2m"][i] for i in del_giorno if prim["temperature_2m"][i] is not None]
    if not temps:
        return None

    liv = [_livello(modelli, i) for i in finestra]
    gruppi = _ore_intervalli(liv)

    def ora_h(i):
        return (loc[i] % 86400) // 3600

    notte = giorno_idx == oggi and prim["is_day"][finestra[0]] == 0 if finestra else False
    testo, breve, lvl = "asciutto", "", "nessuna"
    if gruppi:
        a, b, mx = gruppi[0]
        lvl = "certa" if mx == 2 else "possibile"
        quando, breve = _quando_piove(ora_h(finestra[a]), ora_h(finestra[b - 1]) + 1, giorno_idx == oggi and a == 0)
        testo = ("pioggia " if lvl == "certa" else "possibile pioggia ") + quando
        icona = _icona_blocco(prim, [finestra[j] for j in range(a, b)], mx, notte)
    else:
        diurne = [i for i in (finestra or del_giorno) if 8 <= ora_h(i) <= 19] or (finestra or del_giorno)
        icona = _icona_blocco(prim, diurne, 0, notte)
    return {"giorno": "Oggi", "tmin": min(temps), "tmax": max(temps),
            "icona": icona, "testo": testo, "breve": breve, "livello": lvl, "ore": _dettaglio_ore(modelli, loc, adesso, ora_h), "modelli": len(nomi)}


def _meteo_stato(app):
    return app.__dict__.setdefault("meteo_st", {"raw": None, "ts": 0, "prossimo": 0, "modo": 0, "falliti": 0})


def _meteo_lavoro(app, lat, lon):
    """Una lettura di Open-Meteo (la chiama il thread di fondo «esterni»)."""
    st = _meteo_stato(app)
    try:
        dati, modo = meteo_scarica(lat, lon, st["modo"])
        st.update(raw=dati, ts=int(time.time()), modo=modo, falliti=0, prossimo=int(time.time()) + METEO_OGNI)
        if modo:
            log.info("Meteo: Open-Meteo non ha dato due modelli, uso la modalità %d", modo)
    except Exception as e:
        st["falliti"] += 1
        st["prossimo"] = int(time.time()) + min(300 * st["falliti"], METEO_OGNI)
        (log.warning if st["falliti"] == 1 else log.debug)("Meteo: lettura non riuscita (%s)", e)


def meteo_demo(ora):
    """Previsione finta per la modalità demo: dalle 17 pioggia (i due modelli concordano), poi asciutto."""
    off = 3600
    inizio = (ora + off) // 86400 * 86400 - off
    tempi = [inizio + h * 3600 for h in range(48)]
    def serie(f):
        return [f(h % 24) for h in range(48)]
    base = {"temperature_2m": serie(lambda h: round(9 + 8 * max(0.0, 1 - abs(h - 15) / 9), 1)),
            "cloud_cover": serie(lambda h: 30 if h < 14 else 85), "weather_code": serie(lambda h: 3 if h < 17 else 63),
            "is_day": serie(lambda h: 1 if 7 <= h <= 18 else 0)}
    a = dict(base, precipitation=serie(lambda h: 0.0 if h < 17 or h > 20 else 1.2))
    b = dict(base, precipitation=serie(lambda h: 0.0 if h < 18 or h > 21 else 0.8))
    return {"t": tempi, "off": off, "m": {METEO_MODELLI[0]: a, METEO_MODELLI[1]: b}}


def meteo_info(app):
    """Riassunto del meteo per la Dashboard, o None. Legge solo l'ultima lettura di Open-Meteo, fatta dal thread di fondo."""
    ora = int(time.time())
    if app.demo:                      # nella demo si vede sempre, anche senza coordinate
        r = meteo_riassumi(meteo_demo(ora), ora)
        return dict(r, agg=ora, modelli_nomi=list(METEO_MODELLI)) if r else None
    cfg = meteo_config(app)
    if not cfg:
        return None
    st = _meteo_stato(app)
    esterni_assicura(app)
    if not st["raw"] or ora - st["ts"] > METEO_VECCHIO:
        return None
    r = meteo_riassumi(st["raw"], ora)
    return dict(r, agg=st["ts"], modelli_nomi=list(st["raw"]["m"])) if r else None


# --------------------------------------------------------------------------
# Umidità esterna da una stazione meteo vicina (WeatherLink, dati grezzi): un solo valore nella card «Esterna»
# --------------------------------------------------------------------------

STAZIONE_OGNI = 600            # secondi fra una lettura e l'altra
STAZIONE_VECCHIO = 3600        # se la stazione non manda dati da più di così il valore non si mostra
STAZIONE_ATTESA = 5            # secondi di attesa massima della rete


def stazione_url_valido(u):
    """Solo https verso weatherlink.com (o un suo sottodominio), senza utente né password: l'indirizzo lo scrive una persona."""
    try:
        p = urlparse(u)
        h = (p.hostname or "").lower()
    except ValueError:
        return False
    return p.scheme == "https" and not p.username and not p.password and (h == "weatherlink.com" or h.endswith(".weatherlink.com"))


def stazione_url(app):
    """Indirizzo dei dati da config.json -> 'stazione'; '' se vuoto o non valido (la funzione resta spenta)."""
    u = str((app.cfg.leggi().get("stazione") or {}).get("url") or "").strip()
    return u if stazione_url_valido(u) else ""


def _ultimo_dato(js):
    """Quando la stazione ha mandato l'ultimo dato (lastReceived, in millisecondi): epoch in secondi, o None."""
    ult = js.get("lastReceived")
    return int(ult / 1000) if isinstance(ult, (int, float)) and not isinstance(ult, bool) and ult > 1e11 else None


def _stazione_scarica(url):
    """Il JSON della stazione; ValueError se il sito non risponde 200."""
    code, js = http_json("GET", url, {"User-Agent": METEO_AGENTE, "Accept": "application/json"}, timeout=STAZIONE_ATTESA)
    if code != 200:
        raise ValueError(f"HTTP {code}")
    return js


def _stazione_salva(app, serie, valore, ts, ora):
    rec = Rec()
    rec.agg_num(serie, ts or ora, valore)
    app.db.salva(rec, ora)


def stazione_leggi(js):
    """JSON della stazione -> (umidità %, epoch dell'ultimo dato o None). ValueError se manca o non ha senso."""
    if not isinstance(js, dict):
        raise ValueError("risposta inattesa")
    if "humidity" not in js:        # risposta vuota, pagina d'errore o JSON diverso dal solito: si dice cosa e' arrivato
        arrivato = "risposta vuota" if not js else "testo non JSON: " + str(js["raw"])[:60] if "raw" in js else "campi: " + ", ".join(sorted(map(str, js)))[:60]
        raise ValueError(f"la risposta del sito non contiene l'umidità ({arrivato})")
    grezza = js["humidity"]
    try:
        um = leggi_decimale(grezza)
    except ValueError:
        raise ValueError("la stazione non sta mandando l'umidità" if grezza in (None, "", "--") else f"umidità non leggibile ({str(grezza)[:20]})") from None
    if not 0 <= um <= 100:
        raise ValueError("umidità fuori scala")
    return round(um, 1), _ultimo_dato(js)


RADIAZIONE_MAX = 1500          # W/m²: oltre e' un dato rotto, non si salva


def stazione_url_radiazione(url):
    """Indirizzo dei dati attuali della stessa stazione (quello che legge la pagina «Station Summary»): .../getData/<codice> -> .../summaryData/<codice>. '' se l'indirizzo non e' di quel tipo."""
    try:
        p = urlparse(url)
    except ValueError:
        return ""
    m = re.match(r"^/embeddablePage/getData/([0-9A-Za-z]+)/?$", p.path or "")
    return f"{p.scheme}://{p.netloc}/embeddablePage/summaryData/{m.group(1)}" if m else ""


def radiazione_leggi(js):
    """JSON di summaryData -> (W/m², epoch dell'ultimo dato o None). ValueError se la stazione non manda la radiazione o il valore non ha senso."""
    if not isinstance(js, dict) or not isinstance(js.get("currConditionValues"), list):
        raise ValueError("risposta inattesa")
    voce = next((x for x in js["currConditionValues"] if isinstance(x, dict) and x.get("sensorDataName") == "Solar Rad"), None)
    if voce is None:
        raise ValueError("la stazione non manda la radiazione solare")
    grezza = voce.get("convertedValue", voce.get("value"))
    try:
        w = leggi_decimale(grezza)
    except ValueError:
        raise ValueError(f"radiazione non leggibile ({str(grezza)[:20]})") from None
    if not 0 <= w <= RADIAZIONE_MAX:
        raise ValueError("radiazione fuori scala")
    return round(w, 1), _ultimo_dato(js)


def _stazione_stato(app, url):
    st = app.__dict__.setdefault("stazione_st", {"url": "", "um": None, "ts": 0, "errore": None, "falliti": 0, "prossimo": 0, "vecchio": False})
    if st["url"] != url:
        st.update(url=url, um=None, ts=0, errore=None, falliti=0, prossimo=0, vecchio=False)
    return st


def _stazione_radiazione(app, url, ora):
    """Radiazione solare della stazione (serie esterna.radsolare, W/m²): dai dati di prima fino a ieri c'e' la stima oraria di Open-Meteo, da qui in poi la misura.
    Un errore qui non tocca la lettura dell'umidita'."""
    u = stazione_url_radiazione(url)
    if not u:
        return
    try:
        w, ts = radiazione_leggi(_stazione_scarica(u))
        if ora - (ts or ora) > STAZIONE_VECCHIO:              # la stazione non aggiorna: non si salva un valore vecchio come fosse di adesso
            return
        _stazione_salva(app, "esterna.radsolare", w, ts, ora)
    except Exception as e:
        log.debug("Stazione meteo: radiazione non salvata (%s)", e)


def _stazione_lavoro(app, url):
    """Una lettura della stazione (la chiama il thread di fondo «esterni»). Il «dato vecchio» si giudica sul dato appena letto."""
    st = _stazione_stato(app, url)
    try:
        um, ts = stazione_leggi(_stazione_scarica(url))
        ora = int(time.time())
        if st["url"] == url:                                  # nel frattempo l'indirizzo e' cambiato: scarto
            vecchio = ora - (ts or ora) > STAZIONE_VECCHIO
            if vecchio and not st["vecchio"]:
                log.warning("Stazione meteo: il sito risponde ma l'ultimo dato della stazione è delle %s, non lo mostro", hhmm(ts))
            elif not vecchio and (st["falliti"] or st["vecchio"]):
                log.info("Stazione meteo: di nuovo disponibile")
            st.update(um=um, ts=ts or ora, errore=None, falliti=0, vecchio=vecchio, prossimo=ora + STAZIONE_OGNI)
            if not vecchio:                                   # lo storico serve per confrontare l'umidita' di fuori con quella di casa
                try:
                    _stazione_salva(app, "esterna.umidita", um, ts, ora)
                except Exception as e:
                    log.debug("Stazione meteo: umidita' non salvata (%s)", e)
                _stazione_radiazione(app, url, ora)
    except Exception as e:
        st["falliti"] += 1
        st["errore"] = str(e)[:120]
        st["prossimo"] = int(time.time()) + min(300 * st["falliti"], STAZIONE_OGNI)
        (log.warning if st["falliti"] == 1 else log.debug)("Stazione meteo: lettura non riuscita (%s)", e)


def stazione_info(app):
    """None se la funzione è spenta, altrimenti {'umidita': % o None, 'ts': ultimo dato della stazione, 'errore': testo o None}.
    Legge solo l'ultima lettura, fatta dal thread di fondo; il valore più vecchio di un'ora non si mostra."""
    ora = int(time.time())
    if app.demo:                                              # nella demo si vede sempre, come il meteo
        return {"umidita": 78.0, "ts": ora - 120, "errore": None}
    url = stazione_url(app)
    if not url:
        return None
    st = _stazione_stato(app, url)
    esterni_assicura(app)
    vecchio = st["um"] is not None and ora - st["ts"] > STAZIONE_VECCHIO
    um = None if vecchio else st["um"]
    return {"umidita": um, "ts": st["ts"] or None, "errore": st["errore"]}


# --------------------------------------------------------------------------
# Un solo thread di fondo per i dati esterni: stazione meteo vicina e previsione Open-Meteo restano sempre freschi,
# anche quando nessuno ha la pagina aperta (prima la lettura partiva solo con la Dashboard, e Alexa o il widget trovavano il buco)
# --------------------------------------------------------------------------

_lock_esterni = threading.Lock()


def esterni_giro(app):
    """Un giro: fa le letture scadute. -> fra quanti secondi guardare di nuovo (tra 15 e 60)."""
    if app.demo:
        return 60
    prossimi = []
    url = stazione_url(app)
    if url:
        st = _stazione_stato(app, url)
        if time.time() >= st["prossimo"]:
            _stazione_lavoro(app, url)
        prossimi.append(st["prossimo"])
    cfg = meteo_config(app)
    if cfg:
        st = _meteo_stato(app)
        if time.time() >= st["prossimo"]:
            _meteo_lavoro(app, *cfg)
        prossimi.append(st["prossimo"])
    return max(15, min(60, min(prossimi) - int(time.time()))) if prossimi else 60


class Esterni(Giro):
    partenza_s = 3      # lascia partire il resto

    def __init__(self, app):
        super().__init__("esterni", app)

    def lavoro(self):
        return esterni_giro(self.app)


def esterni_assicura(app):
    """Avvia il thread se non c'e'. All'avvio lo fa il programma; dopo un aggiornamento a caldo (che non riavvia i thread) basta la prima richiesta."""
    if app.demo:
        return
    t = app.__dict__.get("esterni")
    if t is not None and t.is_alive():
        return
    with _lock_esterni:
        t = app.__dict__.get("esterni")
        if t is None or not t.is_alive():
            t = app.__dict__["esterni"] = Esterni(app)
            t.start()

