

# ==========================================================================
# PEZZO 2 - WEB: server, accesso con password, API, tempo reale, modo demo
# ==========================================================================

import bisect
import collections
import gzip
import struct
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

WEB_ASSETS = {}  # @@ASSETS@@  (riempito da costruisci.py: pagine, stile e script)
# impronta di pagina+stile+script: cambia a ogni modifica, anche senza cambiare numero di versione
def _calcola_build(versione, assets):
    """Impronta delle pagine: cambia con la versione e con ogni file web (le pagine aperte si ricaricano da sole)."""
    return hashlib.sha256((versione + "".join(assets[k] for k in sorted(assets))).encode("utf-8")).hexdigest()[:8]


BUILD = _calcola_build(VERSIONE, WEB_ASSETS)


# --------------------------------------------------------------------------
# Password, sessioni, blocco anti-tentativi
# --------------------------------------------------------------------------

PBKDF2_ITER = 600_000      # l'hash salva le iterazioni usate: le password gia' impostate (200k) restano valide


def hash_password(pw):
    sale = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), sale, PBKDF2_ITER)
    return f"pbkdf2${PBKDF2_ITER}${sale.hex()}${h.hex()}"


def verifica_password(pw, memorizzato):
    try:
        _, it, sale, h = memorizzato.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(sale), int(it))
        return hmac.compare_digest(calc.hex(), h)
    except (ValueError, AttributeError):
        return False


def applica_credenziali(app):
    """Se in config.json c'e' una password in chiaro la trasforma in hash e la cancella."""
    acc = app.cfg.leggi()["accesso"]
    if not acc.get("password"):
        return
    if len(acc["password"]) < PASSWORD_MIN:
        log.error("accesso.password troppo corta (minimo %d caratteri): ignorata", PASSWORD_MIN)
        return
    h = hash_password(acc["password"])

    def f(raw):
        a = raw.setdefault("accesso", {})
        a["password_hash"], a["password"] = h, ""
    app.cfg.aggiorna(f)
    log.info("Password dell'interfaccia web salvata (hash) e cancellata in chiaro da config.json")


def accesso_configurato(app):
    if app.demo:
        return True
    acc = app.cfg.leggi()["accesso"]
    return bool(acc.get("utente") and acc.get("password_hash"))


def cookie_sessione(token, giorni, https):
    """Il cookie di accesso (unico punto: login e rinnovo)."""
    ck = f"pdc_sid={token}; Path=/; Max-Age={int(giorni) * 86400}; HttpOnly; SameSite=Lax"
    return ck + "; Secure" if https else ck


class Sessioni:
    def __init__(self, db):
        self.db = db

    @staticmethod
    def _h(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def crea(self, giorni):
        token = secrets.token_urlsafe(32)
        with self.db.lock, closing(self.db._c()) as c, c:
            c.execute("DELETE FROM sessioni WHERE scade < ?", (int(time.time()),))
            c.execute("INSERT INTO sessioni VALUES(?,?)", (self._h(token), int(time.time() + giorni * 86400)))
        return token

    def valida(self, token):
        if not token:
            return False
        r = self.db.uno("SELECT scade FROM sessioni WHERE h=?", self._h(token))
        return bool(r and r[0] > time.time())

    def elimina_altre(self, token):
        with self.db.lock, closing(self.db._c()) as c, c:
            c.execute("DELETE FROM sessioni WHERE h<>?", (self._h(token or ""),))

    def elimina(self, token):
        if not token:
            return
        with self.db.lock, closing(self.db._c()) as c, c:
            c.execute("DELETE FROM sessioni WHERE h=?", (self._h(token),))


class LimiteLogin:
    """Dopo 5 errori in 15 minuti da uno stesso indirizzo (o 40 in totale) blocca i tentativi."""
    FINESTRA, MAX_IP, MAX_TOT = 900, 5, 40

    def __init__(self):
        self.falliti = {}
        self.lock = threading.Lock()

    def _pulisci(self, ip=None):
        lim = time.time() - self.FINESTRA
        for k in ([ip] if ip else list(self.falliti)):
            self.falliti[k] = [t for t in self.falliti.get(k, []) if t > lim]
            if not self.falliti[k]:
                del self.falliti[k]

    def bloccato(self, ip, locale=False):
        """locale=True (richiesta da casa): vale solo il limite del singolo indirizzo, non il tetto totale, cosi' chi sbaglia
        password da fuori non puo' chiudere fuori anche chi e' in casa."""
        with self.lock:
            self._pulisci()
            return (len(self.falliti.get(ip, [])) >= self.MAX_IP
                    or (not locale and sum(len(v) for v in self.falliti.values()) >= self.MAX_TOT))

    def fallito(self, ip):
        with self.lock:
            self.falliti.setdefault(ip, []).append(time.time())

    def ok(self, ip):
        with self.lock:
            self.falliti.pop(ip, None)


class Diffusione:
    """Manda un avviso a tutte le pagine aperte (Server-Sent Events)."""

    def __init__(self):
        self.code = set()
        self.lock = threading.Lock()

    MAX_FLUSSI = 20  # ogni pagina aperta tiene occupato un thread: oltre questo numero si rifiuta

    def iscrivi(self):
        q = queue.Queue(maxsize=50)
        with self.lock:
            if len(self.code) >= self.MAX_FLUSSI:
                return None
            self.code.add(q)
        return q

    def rimuovi(self, q):
        with self.lock:
            self.code.discard(q)

    def invia(self, evento, dati):
        with self.lock:
            code = list(self.code)
        for q in code:
            try:
                q.put_nowait((evento, dati))
            except queue.Full:
                pass


# --------------------------------------------------------------------------
# Interrogazioni sui dati
# --------------------------------------------------------------------------

def soglie_umidita(app):
    """[giallo, rosso]: le soglie dell'umidita' (Impostazioni > Avvisi > Umidita'), uniche per Telegram, Dashboard e grafico."""
    c = app.cfg.leggi().get("umidita") or {}
    try:
        g, r = float(c.get("giallo", 60)), float(c.get("rosso", 70))
    except (TypeError, ValueError):
        g, r = 60.0, 70.0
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


def stato_a(cambi, t):
    ts = [c[0] for c in cambi]
    i = bisect.bisect_right(ts, t) - 1
    return cambi[i][1] if i >= 0 else None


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


def calcola_modi(db, da, a, tolleranza=150, ora=None, passo=None, estendi=True):
    """Cosa stava facendo la pdc, a intervalli di 5 minuti.
    casa = riscaldamento casa, acs = acqua calda, sbr = sbrinamento, riposo, nodati.
    Il compressore (Hz) dice SE lavora, la valvola deviatrice dice PER COSA; Lo sbrinamento: nei calcoli (estendi=False) vale la cella intera se e' acceso per piu' di meta'; per il grafico (estendi=True)
    il tratto «sbr» ha gli orari veri, anche se dura meno di una cella."""
    ora = int(ora or time.time())
    a = min(int(a), ora)
    da = int(da)
    passo = passo or tempo(db, "passo", da, a)
    if a <= da:
        return {"segmenti": [], "minuti": {m: 0 for m in MODI}, "reali": [], "gruppi": []}
    inizio = da - da % passo
    freq = campioni_freq(db, inizio, a)
    freq_ts = sorted(freq)
    battiti = [ts for ts, _ in q_serie(db, "acs.temperatura", inizio - tolleranza, a)]
    cambi = q_cambi(db, "pdc.valvola", inizio, a)
    sbr = _intervalli_on(q_cambi(db, "pdc.sbrinamento", inizio - 3600, a), a)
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
    if estendi:
        celle = _ritaglia_sbrinamenti(celle, sbr)
    segmenti = []
    for c0, c1, m in celle:
        if segmenti and segmenti[-1][2] == m:
            segmenti[-1][1] = c1
        else:
            if c1 > da:
                segmenti.append([max(c0, da), c1, m])
    minuti = {m: 0 for m in MODI}
    for s0, s1, m in segmenti:
        minuti[m] += round((s1 - s0) / 60)
    reali = [[s0, s1] for s0, s1, _ in segmenti]    # inizio e fine veri di ogni tratto (diversi solo per il primo e l'ultimo, tagliati dalla finestra)
    if segmenti and estendi:
        s0, s1, m = segmenti[0]
        if s0 <= da and m not in ("nodati", "sbr"):
            prima = calcola_modi(db, da - MODI_ESTENSIONE, s1, tolleranza, ora, passo, False)["segmenti"]
            if prima and prima[-1][2] == m:
                reali[0][0] = prima[-1][0]
        s0, s1, m = segmenti[-1]
        if s1 >= a and a < ora and m not in ("nodati", "sbr"):
            dopo = calcola_modi(db, s0, min(a + MODI_ESTENSIONE, ora), tolleranza, ora, passo, False)["segmenti"]
            if dopo and dopo[0][2] == m:
                reali[-1][1] = dopo[0][1]
        for i, (s0, s1, m) in enumerate(segmenti):    # uno sbrinamento tagliato dalla finestra: nel tooltip gli orari interi
            if m == "sbr":
                reali[i] = next(([x, y] for x, y in sbr if x < s1 and y > s0), [s0, s1])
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


def _intervalli_on(cambi, fine):
    """[(inizio, fine)] dei tratti in cui un interruttore e' «on», dalla lista di cambi [(ts, valore)] di q_cambi; l'ultimo tratto aperto arriva a `fine`."""
    out, ini = [], None
    for t, v in cambi:
        if v == "on" and ini is None:
            ini = t
        elif v != "on" and ini is not None:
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
        return float(r[3]) if r and r[3] is not None else None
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
    vera = r[2] if r and r[2] is not None and time.time() - r[1] <= tempo(db, "buco", da, a) else None
    attesa = vera if vera is not None else mandata_calcolata(curva, esterna_ora) if esterna_ora is not None else None
    return {"basso": {"esterna": t1, "mandata": m1}, "alto": {"esterna": t2, "mandata": m2},
            "zona": zona, "zona_fonte": fonte, "punti": punti, "lungo": a - da > 86400,
            "ora": {"esterna": esterna_ora, "mandata": attesa, "vera": vera is not None}}


# --------------------------------------------------------------------------
# API (le parti successive aggiungono qui le loro funzioni con @api)
# --------------------------------------------------------------------------

API = globals().get("API") or {}   # stesso dizionario anche se la parte viene ricaricata a caldo


def api(percorso):
    def deco(f):
        API[percorso] = f
        return f
    return deco


API_POST = globals().get("API_POST") or {}


def api_post(percorso):
    def deco(f):
        API_POST[percorso] = f
        return f
    return deco


def finestra(q, ora):
    try:
        a = int(float(q.get("a", [ora])[0]))
        da = int(float(q.get("da", [a - 86400])[0]))
    except (ValueError, OverflowError):
        a, da = ora, ora - 86400
    a = min(a, ora)
    da = max(da, a - 90 * 86400)
    if da >= a:
        da = a - 3600
    return da, a


def q_int(q, nome, predefinito, minimo, massimo):
    """Numero intero dai parametri dell'indirizzo (?nome=...), tenuto tra minimo e massimo; se manca o non e' un numero vale il predefinito."""
    try:
        v = int(q.get(nome, [predefinito])[0])
    except (TypeError, ValueError):
        v = predefinito
    return max(minimo, min(massimo, v))


NOMI_MODO_ACS = {"std": "Standard", "eco": "Eco", "power": "Potenza", "force": "Forzato"}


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
# Meteo del giorno (Open-Meteo, due modelli): una riga nella card «Esterna»
# --------------------------------------------------------------------------

METEO_PREDEFINITO = {"latitudine": "", "longitudine": ""}              # vuote = meteo spento; si scrivono in config.json (sezione "meteo")
METEO_URL = "https://api.open-meteo.com/v1/forecast"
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
        code, js = http_json("GET", METEO_URL + "?" + urlencode(par), {"User-Agent": "pdc-pannello", "Accept": "application/json"}, timeout=15)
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

    def mm(nome, i):
        v = modelli[nome]["precipitation"][i]
        return v if v is not None else 0.0

    n = len(nomi)
    def livello(i):
        k = sum(1 for nome in nomi if mm(nome, i) >= METEO_SOGLIA_MM)
        return 0 if k == 0 else 2 if k == n else 1

    liv = [livello(i) for i in finestra]
    gruppi = _ore_intervalli(liv)
    ora_h = lambda i: (loc[i] % 86400) // 3600
    notte = giorno_idx == oggi and prim["is_day"][finestra[0]] == 0 if finestra else False
    testo, lvl = "asciutto", "nessuna"
    if gruppi:
        a, b, mx = gruppi[0]
        lvl = "certa" if mx == 2 else "possibile"
        ia, ib = ora_h(finestra[a]), ora_h(finestra[b - 1]) + 1
        in_corso = giorno_idx == oggi and a == 0
        fino_sera = ib >= 24
        if in_corso:
            quando = "per il resto della giornata" if fino_sera else f"fino alle {ib}"
        else:
            quando = f"dalle {ia}" if fino_sera else f"alle {ia}" if ib - ia <= 1 else f"{ia}–{ib}"
        testo = ("pioggia " if lvl == "certa" else "possibile pioggia ") + quando
        icona = _icona_blocco(prim, [finestra[j] for j in range(a, b)], mx, notte)
    else:
        diurne = [i for i in (finestra or del_giorno) if 8 <= ora_h(i) <= 19] or (finestra or del_giorno)
        icona = _icona_blocco(prim, diurne, 0, notte)
    # dettaglio a blocchi di 3 ore (per il riquadro al tocco): ora d'inizio, temperatura, pioggia del blocco e icona
    nomi_liv = ("nessuna", "possibile", "certa")
    dettaglio = []
    # il dettaglio sono sempre 3 righe da 3 ore a partire da adesso (a sera tarda le ultime due cadono dopo mezzanotte), sotto la scritta «Oggi»
    fin_det = [i for i in range(len(loc)) if loc[i] // 3600 >= adesso // 3600][:9]
    liv_det = [livello(i) for i in fin_det]
    for j in range(0, len(fin_det), 3):
        blocco = list(range(j, min(j + 3, len(fin_det))))
        idx = [fin_det[k] for k in blocco]
        p = max(liv_det[k] for k in blocco)
        mm_blocco = sum(max(mm(nome, i) for nome in nomi) for i in idx)
        dettaglio.append({"h": ora_h(idx[0]), "t": prim["temperature_2m"][idx[0]], "mm": round(mm_blocco, 1),
                          "p": nomi_liv[p], "i": _icona_blocco(prim, idx, p)})
    return {"giorno": "Oggi", "tmin": min(temps), "tmax": max(temps),
            "icona": icona, "testo": testo, "livello": lvl, "ore": dettaglio, "modelli": n}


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


def stazione_leggi(js):
    """JSON della stazione -> (umidità %, epoch dell'ultimo dato o None). ValueError se manca o non ha senso."""
    if not isinstance(js, dict):
        raise ValueError("risposta inattesa")
    if "humidity" not in js:        # risposta vuota, pagina d'errore o JSON diverso dal solito: si dice cosa e' arrivato
        arrivato = "risposta vuota" if not js else "testo non JSON: " + str(js["raw"])[:60] if "raw" in js else "campi: " + ", ".join(sorted(map(str, js)))[:60]
        raise ValueError(f"la risposta del sito non contiene l'umidità ({arrivato})")
    grezza = js["humidity"]
    try:
        um = float(str(grezza).replace(",", "."))
    except ValueError:
        raise ValueError("la stazione non sta mandando l'umidità" if grezza in (None, "", "--") else f"umidità non leggibile ({str(grezza)[:20]})") from None
    if not 0 <= um <= 100:
        raise ValueError("umidità fuori scala")
    ult = js.get("lastReceived")
    ts = int(ult / 1000) if isinstance(ult, (int, float)) and not isinstance(ult, bool) and ult > 1e11 else None   # millisecondi
    return round(um, 1), ts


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
        w = float(str(grezza).replace(",", "."))
    except ValueError:
        raise ValueError(f"radiazione non leggibile ({str(grezza)[:20]})") from None
    if not 0 <= w <= RADIAZIONE_MAX:
        raise ValueError("radiazione fuori scala")
    ult = js.get("lastReceived")
    ts = int(ult / 1000) if isinstance(ult, (int, float)) and not isinstance(ult, bool) and ult > 1e11 else None
    return round(w, 1), ts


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
        code, js = http_json("GET", u, {"User-Agent": "pdc-pannello", "Accept": "application/json"}, timeout=STAZIONE_ATTESA)
        if code != 200:
            raise ValueError(f"HTTP {code}")
        w, ts = radiazione_leggi(js)
        if ora - (ts or ora) > STAZIONE_VECCHIO:              # la stazione non aggiorna: non si salva un valore vecchio come fosse di adesso
            return
        rec = Rec()
        rec.agg_num("esterna.radsolare", ts or ora, w)
        app.db.salva(rec, ora)
    except Exception as e:  # noqa: BLE001 - un extra: non deve mai fermare nient'altro
        log.debug("Stazione meteo: radiazione non salvata (%s)", e)


def _stazione_lavoro(app, url):
    """Una lettura della stazione (la chiama il thread di fondo «esterni»). Il «dato vecchio» si giudica sul dato appena letto."""
    st = _stazione_stato(app, url)
    try:
        code, js = http_json("GET", url, {"User-Agent": "pdc-pannello", "Accept": "application/json"}, timeout=STAZIONE_ATTESA)
        if code != 200:
            raise ValueError(f"HTTP {code}")
        um, ts = stazione_leggi(js)
        ora = int(time.time())
        if st["url"] == url:                                  # nel frattempo l'indirizzo e' cambiato: scarto
            vecchio = ora - (ts or ora) > STAZIONE_VECCHIO
            if vecchio and not st["vecchio"]:
                log.warning("Stazione meteo: il sito risponde ma l'ultimo dato della stazione è delle %s, non lo mostro", time.strftime("%H:%M", time.localtime(ts)))
            elif not vecchio and (st["falliti"] or st["vecchio"]):
                log.info("Stazione meteo: di nuovo disponibile")
            st.update(um=um, ts=ts or ora, errore=None, falliti=0, vecchio=vecchio, prossimo=ora + STAZIONE_OGNI)
            if not vecchio:                                   # lo storico serve per confrontare l'umidita' di fuori con quella di casa
                try:
                    rec = Rec()
                    rec.agg_num("esterna.umidita", ts or ora, um)
                    app.db.salva(rec, ora)
                except Exception as e:                        # noqa: BLE001 - non deve mai fermare la lettura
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


class Esterni(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True, name="esterni")
        self.app, self.fermo = app, threading.Event()

    def run(self):
        self.fermo.wait(3)                # lascia partire il resto
        while not self.fermo.is_set():
            try:
                attesa = esterni_giro(self.app)
            except Exception:
                log.exception("errore nella lettura dei dati esterni (stazione, meteo)")
                attesa = 60
            self.fermo.wait(attesa)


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


def ripartenza_campioni(T, R, E, S, ok, fine, diag=None):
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
                mot = "pausa troppo corta (%d min, ne servono almeno 60)" % ((k - s + 1) * RIP_PASSO // 60)
            diag.append({"da": s * RIP_PASSO, "a": (k + 1) * RIP_PASSO, "valida": False, "motivo": mot,
                         "k": None, "sovra": None, "scarto": None})
    return campioni


def _campione(T, E, S, ok, s, e, motivo=None):
    """Una pausa [s, e): s prima cella spenta, e cella in cui lo Smarther riparte.
    motivo (opzionale): lista in cui annotare perche' la pausa viene scartata (per la diagnostica)."""
    def no(m):
        if motivo is not None:
            motivo.append(m)
        return None
    tutte = range(s, e + 1)
    pres = sum(1 for x in tutte if x in T)
    if pres < 0.85 * len(tutte):
        return no("dati di temperatura incompleti (%d%% delle celle, ne servono almeno 85%%)" % (100 * pres // len(tutte)))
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
        return no("discesa troppo breve (%.1f h dal picco, ne servono 0,75)" % dur_h)
    # k si misura sull'ultimo tratto della discesa (al massimo 90 minuti prima della ripartenza): e' quello che conta per
    # prevedere quando riparte, e li' la curva e' piu' vicina a un'esponenziale che subito dopo il picco
    q = max(pk, e - RIP_TRATTO)
    tq = T.get(q)
    if tq is None:
        return no("manca la temperatura all'inizio dell'ultimo tratto di discesa")
    dq_h = (e - q) * RIP_PASSO / 3600.0
    es = [E[x] for x in range(q, e + 1) if x in E]
    if dq_h < 0.5:
        return no("ultimo tratto di discesa troppo corto (%d min, ne servono 30)" % (dq_h * 60))
    if len(es) < 0.7 * (e - q + 1):
        return no("dati della temperatura esterna incompleti nell'ultimo tratto")
    em = sum(es) / len(es)
    if tq - em < 3 or te - em < 3:
        return no("troppo poca differenza tra casa e esterno (casa %.1f / %.1f, esterna %.1f: servono almeno 3 gradi)" % (tq, te, em))
    if tq <= te + 0.05:
        return no("la temperatura non scende nell'ultimo tratto (da %.1f a %.1f)" % (tq, te))
    k = math.log((tq - em) / (te - em)) / dq_h
    if not (0.003 <= k <= 1.0):
        return no("coefficiente di raffreddamento fuori dai limiti (k=%.3f, ammessi 0,003-1,0)" % k)
    bers = S.get(e)
    return {"k": k, "sovra": max(0.0, tpk - t0), "coda_min": (pk - s) * RIP_PASSO / 60.0,
            "scarto": (bers - te) if bers is not None else None, "te": te}


def ripartenza_fit(campioni, ora, diag=None):
    """Dai campioni ai parametri: k (1/ora), sovraelongazione, durata della coda, soglia di ripartenza."""
    if len(campioni) < RIP_MIN_CAMPIONI:
        if diag is not None:
            diag.setdefault("motivi", []).append("storico insufficiente: %d pause valide su %d necessarie" % (len(campioni), RIP_MIN_CAMPIONI))
        return None
    pesi = [0.5 ** (max(0.0, ora - c["cella"] * RIP_PASSO) / 86400.0 / RIP_MEZZAVITA) for c in campioni]
    if diag is not None:
        diag["peso"] = sum(pesi)
    if sum(pesi) < 3.0:
        if diag is not None:
            diag.setdefault("motivi", []).append("pause valide troppo vecchie (peso %.1f, ne servono almeno 3,0): servono dati piu' recenti" % sum(pesi))
        return None
    scarti = [(c["scarto"], p) for c, p in zip(campioni, pesi, strict=True) if c["scarto"] is not None]
    assoluti = [(c["te"], p) for c, p in zip(campioni, pesi, strict=True)]
    return {"k": _med_pesata([c["k"] for c in campioni], pesi),
            "sovra": _med_pesata([c["sovra"] for c in campioni], pesi),
            "coda_min": _med_pesata([c["coda_min"] for c in campioni], pesi),
            "scarto": _med_pesata([v for v, _ in scarti], [p for _, p in scarti]) if scarti else None,
            "soglia": _med_pesata([v for v, _ in assoluti], [p for _, p in assoluti]),
            "n": len(campioni)}


def ripartenza_eta(fit, ora, t_casa, esterna, target, spenta_da, t_alla_fine, diag=None):
    """Quando la temperatura in casa arrivera' alla soglia di ripartenza: ora in secondi, oppure None.
    spenta_da = secondi da quando lo Smarther ha smesso di chiedere; t_alla_fine = temperatura in quel momento."""
    if not fit or t_casa is None or esterna is None:
        return None
    soglia = (target - fit["scarto"]) if (fit["scarto"] is not None and target is not None) else fit["soglia"]
    t_rif, t_ora = t_casa, ora
    if spenta_da is not None and t_alla_fine is not None and spenta_da < fit["coda_min"] * 60:
        # il pavimento sta ancora cedendo calore: la temperatura salira' ancora fino al picco tipico
        t_rif = max(t_casa, t_alla_fine + fit["sovra"])
        t_ora = ora + (fit["coda_min"] * 60 - spenta_da)
    if diag is not None:
        diag.update({"soglia": soglia, "t_rif": t_rif})
    if soglia - esterna < 1 or t_rif - esterna < 1:
        if diag is not None:
            diag["motivo"] = "casa o soglia troppo vicine alla temperatura esterna (%.1f / %.1f / esterna %.1f)" % (t_rif, soglia, esterna)
        return None
    if t_rif <= soglia:
        if diag is not None:
            diag["motivo"] = "la casa e' gia' sotto la soglia di ripartenza (%.1f contro %.1f): lo Smarther dovrebbe ripartire subito" % (t_rif, soglia)
        return None
    ore = math.log((t_rif - esterna) / (soglia - esterna)) / fit["k"]
    eta = t_ora + ore * 3600
    if eta - ora > RIP_MAX_ORE * 3600:
        if diag is not None:
            diag["motivo"] = "la ripartenza e' troppo lontana (%.1f ore, oltre il limite di %d)" % ((eta - ora) / 3600.0, RIP_MAX_ORE)
        return None
    return max(eta, ora)


def _celle_sql(db, serie, da, a, funz):
    """{cella: valore} con una sola query: media (o massimo) per cella di 5 minuti."""
    righe = db.tutti(f"SELECT ts/{RIP_PASSO} AS b, {funz}(valore) FROM misure WHERE serie=? AND ts BETWEEN ? AND ? "
                     "GROUP BY b", serie, int(da), int(a))
    return {b: v for b, v in righe if v is not None}


# VENT-INIZIO  (indicazione «puoi chiudere»: si toglie con tutto cio' che e' marcato VENT, vedi docs/ventilazione-rimozione.md)
VENT_DOPO = 2700       # secondi: l'indicazione resta ancora 45 minuti dopo la fine della finestra rilevata (il calo di temperatura finisce prima di quando si chiude davvero)
VENT_FERMA = 600       # secondi di umidita' ferma (a meno di 1 punto dal minimo): se poi risale, le finestre sono chiuse (10 minuti)
VENT_MIN = 900         # secondi dall'inizio: prima non si dice «chiudi» (i sensori non vedono niente nei primi 8-10 minuti)
VENT_RESA = 0.4        # g/m3 tolti in 10 minuti, almeno, nel momento migliore dell'apertura: sotto, non c'e' un massimo di cui fidarsi
VENT_RALLENTA = 0.4    # «chiudi» quando l'acqua tolta negli ultimi 10 minuti scende sotto questa parte del suo massimo (misurato il 17-12-2026 sulle 43 aperture: 80% dell'umidita' togliibile)
VENT_CALO = 2          # punti di umidita' persi dall'apertura: sotto, non c'e' niente da dire
VENT_CALDO = 0.2       # °C: se la temperatura di casa risale di tanto dal suo minimo dall'apertura, le finestre sono chiuse
VENT_MARGINE = 0.4    # g/m3: se in casa l'acqua nell'aria e' a questo punto da quella esterna, ventilare non asciuga piu'


def _rallenta(H, T, da, ora):
    """True se l'acqua tolta all'aria di casa (g/m3) negli ultimi 10 minuti e' scesa sotto VENT_RALLENTA del massimo di questa apertura:
    la soglia si adatta da sola alla casa e al tempo. H e T sono liste (ts, valore) di umidita' e temperatura di casa."""
    if ora - da < VENT_MIN or not T or not H:
        return False
    Ts, Hs = [x[0] for x in T], [x[0] for x in H]
    def acqua(t):
        i, k = bisect.bisect_right(Ts, t) - 1, bisect.bisect_right(Hs, t) - 1
        return umidita_assoluta(T[i][1], H[k][1]) if i >= 0 and k >= 0 else None
    tolta = [a - b for t, _ in T if da + 600 <= t <= ora for a, b in [(acqua(t - 600), acqua(t))] if a is not None and b is not None]
    if not tolta or max(tolta) < VENT_RESA:
        return False
    picco = max(tolta)
    return any(x <= VENT_RALLENTA * picco for x in tolta[tolta.index(picco):])     # una volta rallentata resta «chiudi»: il badge non balla


def vent_stato(db, ora, um_est=None, t_est=None, t_casa=None):
    """Durante o poco dopo una finestra aperta: {'s': 'corso'|'chiudi', 'um': % di adesso, 'calo': punti persi, 'min': minuti di umidita' ferma}, altrimenti None."""
    fin = [f for f in fin_eventi(db, ora - 4 * 3600, ora)[0] if f["da"] <= ora]
    if not fin or ora - fin[-1]["a"] > VENT_DOPO:
        return None
    da = fin[-1]["da"]
    H = q_serie(db, "casa.umidita", da - 3600, ora)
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
    Tq = q_serie(db, "casa.temperatura", da - 120, ora)
    T = [x[1] for x in Tq if x[0] >= da]
    if len(T) > 1 and T[-1] >= min(T) + VENT_CALDO:            # la temperatura e' risalita: finestre chiuse (l'umidita' intanto puo' calare ancora, perche' l'aria si scalda)
        return None
    ferma, n = 0, len(serie)
    for i in range(n):                                         # il tratto fermo (meno di 1 punto di differenza) piu' lungo, vicino al minimo: raggiunti i 10 minuti non si torna piu' a «Finestre aperte»
        lo = hi = serie[i][1]
        j = i
        while j + 1 < n and max(hi, serie[j + 1][1]) - min(lo, serie[j + 1][1]) <= 1:
            j += 1
            lo, hi = min(lo, serie[j][1]), max(hi, serie[j][1])
        if lo <= minimo + 1:
            ferma = max(ferma, (ora if j == n - 1 else serie[j][0]) - serie[i][0])
    if ora_v >= minimo + 2 and ferma >= VENT_FERMA:            # l'umidita' e' risalita dopo il «Puoi chiudere»: finestre chiuse (prima e' solo rumore: l'aria che entra e esce)
        return None
    pari = (um_est is not None and t_est is not None and t_casa is not None
            and umidita_assoluta(t_casa, ora_v) <= umidita_assoluta(t_est, um_est) + VENT_MARGINE)
    return {"s": "chiudi" if pari or _rallenta(H, Tq, da, ora) else "corso", "um": ora_v, "calo": round(v0 - ora_v), "da": da}
# VENT-FINE


def stima_ripartenza(app, ora, t_casa, ts_casa, richiesta, esterna, target, diag=None):
    """Orario (in secondi, arrotondato al quarto d'ora) in cui il riscaldamento dovrebbe ripartire, oppure None.
    Si calcola solo a richiesta spenta, con dato fresco e con abbastanza discese vere nello storico.
    diag (opzionale, un dict): se c'e', si riempie con le pause trovate, i parametri e il primo motivo per cui la stima manca;
    in quel caso non si usa la cache. Serve a 'pdc_strumenti.py rip-diag'."""
    def no(m):
        if diag is not None:
            diag.setdefault("motivi", []).append(m)
            diag.setdefault("motivo", m)
        return None
    blocco = None
    if richiesta:
        blocco = "lo Smarther sta chiedendo calore adesso: la stima si fa solo a richiesta spenta"
    elif t_casa is None:
        blocco = "manca la temperatura della casa"
    elif esterna is None:
        blocco = "manca la temperatura esterna"
    elif ts_casa is None or ora - ts_casa > 900:
        blocco = "il dato della casa e' vecchio (%s): serve piu' recente di 15 minuti" % ("mai ricevuto" if ts_casa is None else "%d min" % ((ora - ts_casa) // 60))
    if blocco:
        no(blocco)
        if diag is None:
            return None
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
        campioni = ripartenza_campioni(T, R, E, S, ok, ora // RIP_PASSO, pause)
        fit = ripartenza_fit(campioni, ora, diag)
        if diag is not None:
            diag.update({"pause": pause, "fit": fit, "celle": {"temperatura": len(T), "richiesta": len(R), "esterna": len(E), "target": len(S)}})
        else:
            cache = app.__dict__["rip_cache"] = {"ts": ora, "fit": fit}
    fit = diag["fit"] if diag is not None and "fit" in diag else cache["fit"]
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
    eta = ripartenza_eta(fit, ora, t_casa, esterna, target, spenta_da, t_fine, ed)
    if diag is not None:
        diag["eta_dettagli"] = {**ed, "spenta_da": spenta_da, "t_fine": t_fine}
    if eta is None:
        return no((ed or {}).get("motivo") or "stima non calcolabile")
    q15 = 900
    nuova = int(round(eta / q15) * q15)
    if diag is not None:
        return nuova
    # Orario stabile: il sensore da' la casa a passi di 0.1 gradi e, con la casa che scende piano, un passo vale anche mezz'ora o piu'.
    # Si tiene l'orario gia' mostrato finche' la nuova stima non si sposta di piu' di una soglia (il 40% del tempo che manca, tra 5 e 30 minuti:
    # piu' la ripartenza e' vicina, piu' l'orario segue la realta'). Si riparte da zero a ogni nuova pausa o dopo 30 minuti senza stima.
    ciclo = r[0] if r else None
    m = app.__dict__.get("rip_mostrata")
    if m and m["ciclo"] == ciclo and ora - m["ts"] <= 1800 and m["eta"] > ora - 600:
        soglia = min(1800, max(300, 0.4 * (m["eta"] - ora)))
        if abs(nuova - m["eta"]) <= soglia:
            nuova = m["eta"]
    app.rip_mostrata = {"ciclo": ciclo, "eta": nuova, "ts": ora}
    return nuova


@api("/api/dashboard")
def api_dashboard(app, q):
    ora = int(time.time())
    da, a = finestra(q, ora)
    db = app.db
    ult = db.ultimi_dict()
    tol = tolleranza(app)

    def num(s):
        r = ult.get(s)
        return r[2] if r else None

    def txt(s):
        r = ult.get(s)
        return r[3] if r else None

    def ts_(s):
        r = ult.get(s)
        return r[1] if r else None

    valvola = txt("pdc.valvola")
    modo = modo_istantaneo(db, ora, tol, valvola)
    sbrina = txt("pdc.sbrinamento") == "on"
    es_min = es_max = None
    es_serie = q_serie(db, "ciclo.esterna", da, a)
    if es_serie:
        vals = [v for _, v in es_serie]
        es_min, es_max = min(vals), max(vals)
    ritorno_fresco = ts_("ciclo.ritorno") is not None and ora - ts_("ciclo.ritorno") < 1200
    acqua = num("risc.acqua")
    ritorno = num("ciclo.ritorno") if ritorno_fresco else None
    pdc_acc, risc_acc = txt("pdc.acceso") == "on", txt("risc.acceso") == "on"
    stato_risc = ("spento" if not risc_acc else "sbrinamento" if sbrina else "attivo" if modo == "casa" else "riposo")
    stato_acs = "spento" if not pdc_acc else ("attivo" if modo == "acs" else "standby")
    curva = dati_curva(db, ult, da, a, num("ciclo.esterna"))
    stz = stazione_info(app)
    kwh_per, prezzo = energia_kwh(db, da, a), prezzo_kwh(app)
    out = cornice(app, ora)
    out.update({
        "da": da, "a": a,
        "modo": modo,
        "refresh": app.fonte["refresh"](app) if "refresh" in app.fonte else {"attivo": False, "stato": "spento"},
        "meteo": meteo_info(app),
        "riscaldamento": {
            "stato": stato_risc, "temp": acqua,
            "target": ((curva or {}).get("ora") or {}).get("mandata"),   # dalla curva climatica: il setpoint salvato (25) e' quello della modalita' a temperatura fissa
            "ritorno": ritorno,
            "delta": round(acqua - ritorno, 1) if acqua is not None and ritorno is not None else None,
            "spark": q_griglia(db, "risc.acqua", da, a, 60)[0]},
        "acs": {
            "stato": stato_acs, "temp": num("acs.temperatura"), "target": num("acs.setpoint"),
            "modo": NOMI_MODO_ACS.get(txt("pdc.modo"), txt("pdc.modo")),
            "spark": q_griglia(db, "acs.temperatura", da, a, 60)[0]},
        "esterna": {"temp": num("ciclo.esterna"), "ts": ts_("ciclo.esterna"), "min": es_min, "max": es_max,
                    "umidita": (stz or {}).get("umidita"), "umidita_attiva": stz is not None,
                    "spark": q_griglia(db, "ciclo.esterna", da, a, 60)[0]},
        "energia": {"kwh": kwh_per, "potenza_w": num("pot.watt"), "prezzo_kwh": prezzo,
                    "dettaglio": dettaglio_costo(app, da, a, kwh_per, prezzo, ora),
                    "spark": q_griglia(db, "pot.watt", da, a, 60)[0]},
        "casa": {"temp": num("casa.temperatura"), "umidita": num("casa.umidita"), "soglie_umidita": soglie_umidita(app), "target": num("casa.setpoint"),
                 "riparte": stima_ripartenza(app, ora, num("casa.temperatura"), ts_("casa.temperatura"),
                                             num("casa.richiesta_calore") == 1.0, num("ciclo.esterna"), num("casa.setpoint")),
                 "vent": vent_stato(db, ora, (stz or {}).get("umidita"), num("ciclo.esterna"), num("casa.temperatura")),   # VENT
                 "richiesta": num("casa.richiesta_calore") == 1.0,
                 "ts": ts_("casa.temperatura"), "spark": q_griglia(db, "casa.temperatura", da, a, 60)[0],
                 "spark_um": q_griglia(db, "casa.umidita", da, a, 60)[0]},
        "prestazioni": {k: num(f"ciclo.{k}") for k in ("freq_compressore", "freq_target", "vel_pompa", "portata",
                                                       "scarico")},
        "prestazioni_ts": ts_("ciclo.freq_compressore"),
        "ultimo_ciclo": ultimo_ciclo(db, ora),
        "ritardo_ciclo": ritardo_ciclo(db, ora),
        "sistema": {"riscaldamento_acceso": risc_acc, "pdc_accesa": pdc_acc, "valvola": txt("pdc.valvola"),
                    "resistenza": txt("pdc.resistenza"), "sbrinamento": sbrina, "salute": txt("pdc.salute"),
                    "riferimento": txt("pdc.riferimento_temp"), "smarther": txt("casa.raggiungibile"),
                    "smarther_modo": txt("casa.modo"), "smarther_setpoint": num("casa.setpoint"),
                    "smarther_modo_casa": txt("info.nt.modo_termico")},
        "loghi": elenco_loghi(app), "loghi_bianchi": bool(app.cfg.leggi().get("dispositivi", {}).get("loghi_bianchi")),
        "modi": calcola_modi(db, da, a, tol, ora),
        "curva": curva,
    })
    return out


# --------------------------------------------------------------------------
# Pezzo 3: Analisi (grafici storici) ed Efficienza (COP, energia, cicli)
# --------------------------------------------------------------------------

def info_accesso(app):
    """Come si autentica la fonte dei dati (None se non ha un accesso)."""
    if app.demo:
        return {"tipo": "demo", "testo": "Demo"}
    f = app.fonte.get("accesso")
    return f(app) if f else None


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


def ritardo_ciclo(db, ora):
    """Ritardo con cui arrivano i campioni del compressore, ultime 24 h: {n, tipico_min, max_min} (None se pochi dati)."""
    v = sorted(x for _, x in q_serie(db, "diag.ritardo_ciclo", ora - 86400, ora))
    if len(v) < 5 or not ritardata(db.storia_fonte(), ora):
        return None
    return {"n": len(v), "tipico_min": round(v[len(v) // 2] / 60, 1), "max_min": round(v[-1] / 60, 1)}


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
        del cache[min(cache, key=lambda k: cache[k]["ts"])]      # via la voce piu' vecchia, non tutte (prima si svuotava l'intera cache)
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
            "fonte": {"nome": app.fonte["nome"], "comanda": "comandi" in app.fonte,
                      "avvisi": {c: t for f in FONTI.values() for c, t in f.get("avvisi_brevi", {}).items()}},
            "ultimo_ok": max([s["ultimo_ok"] or 0 for s in servizi] + [r[1] if r else 0]),
            "eventi": [{"ts": e[0], "codice": e[1], "livello": e[2], "testo": e[3]}
                       for e in app.db.eventi_recenti(30) if e[4] is None]}


# gruppi di grafici della pagina Analisi: (id, titolo, unita, [(serie, etichetta, colore, tratteggio)])
GRUPPI_ANALISI = [
    ("temp", "Temperature", "°C", [
        ("ciclo.esterna", "Esterna", "est", 0), ("risc.acqua", "Mandata", "casa", 0),
        ("ciclo.ritorno", "Ritorno", "ritorno", 0), ("acs.temperatura", "Acqua calda", "acs", 0),
        ("risc.setpoint", "Target mandata", "casa", 1)]),
    ("casa", "Temperatura ambiente · Smarther", "°C", [
        ("casa.temperatura", "Temperatura", "amb", 0), ("casa.setpoint", "Target", "amb", 1)]),
    ("umid", "Umidità · Smarther", "%", [("casa.umidita", "Umidità", "umid", 0)]),
    # un solo grafico a gradini per le tre grandezze del circuito: compressore (area) e pompa a sinistra, portata a destra
    ("circuito", "Compressore, portata e pompa", "", [
        ("ciclo.freq_compressore", "Compressore", "amb", 0, "Hz", 0, 1),
        ("ciclo.freq_target", "Target", "amb", 1, "Hz", 0, 0),
        ("ciclo.vel_pompa", "Pompa", "en", 0, "%", 0, 0),
        ("ciclo.portata", "Portata", "est", 0, "L/min", 1, 0)]),
    ("pot", "Potenza elettrica", "W", [("pot.watt", "Potenza", "en", 0)]),
    ("gas", "Gas refrigerante", "°C", [
        ("ciclo.scarico", "Scarico", "casa", 0), ("ciclo.evaporazione", "Evaporazione", "acs", 0),
        ("ciclo.aspirazione", "Aspirazione", "est", 0)]),
]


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


# ---------- Finestre aperte (riconosciute dai dati) ----------
FIN_BASE = {"calo": 0.5, "ah": None}     # calo minimo in gradi; variazione minima (negativa) dell'umidita' assoluta, None = non richiesta


def fin_soglie(db):
    try:
        v = json.loads(db.meta_get("fin_soglie") or "{}")
    except ValueError:
        v = {}
    return {"calo": float(v.get("calo", FIN_BASE["calo"])), "ah": v.get("ah", FIN_BASE["ah"]), "n": int(v.get("n", 0))}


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


def fin_rileva(db, da, a, soglie=None):
    """Finestre aperte probabili: la temperatura di casa scende piu' in fretta e piu' in basso di come farebbe da sola.
    Lavora su tutto lo storico (e' retroattivo): un solo passaggio sui campioni."""
    s = soglie or fin_soglie(db)
    T = q_serie(db, "casa.temperatura", da - 3600, a)
    U = q_serie(db, "casa.umidita", da - 3600, a)
    Uts = [x[0] for x in U]
    n, ev, i, p, coda = len(T), [], 0, 0, collections.deque()     # coda: massimi degli ultimi 25 minuti, dal piu' vecchio
    inneschi = max(0.3, s["calo"] * 0.8)
    while i < n:
        while p <= i:
            while coda and coda[-1][1] < T[p][1]:
                coda.pop()
            coda.append(T[p])
            p += 1
        t, v = T[i]
        while coda[0][0] < t - 1500:
            coda.popleft()
        pic = coda[0]
        if pic[1] - v >= inneschi:
            vmin, tmin, j = v, t, i
            while j + 1 < n:
                j += 1
                tj, vj = T[j]
                if vj < vmin:
                    vmin, tmin = vj, tj
                if vj - vmin >= 0.25 or tj - pic[0] > 10800:
                    break
            calo = pic[1] - vmin
            if calo >= s["calo"] and tmin - pic[0] <= 10800:
                dah = _ah_vicina(U, Uts, (tmin, vmin), pic)
                if s["ah"] is None or dah is None or dah <= s["ah"]:
                    ev.append({"da": pic[0], "a": tmin + 300, "calo": round(calo, 1), "ah": dah})
            i = j + 1
        else:
            i += 1
    uniti = []
    for e in ev:        # due cali separati da meno di 20 minuti (un rimbalzo in mezzo) sono la stessa apertura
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


def fin_calibra(db):
    """Dopo almeno 10 risposte (con almeno 2 si' e 2 no) sceglie le soglie che sbagliano meno sulle risposte date."""
    righe = db.tutti("SELECT calo, ah, stato FROM finestre WHERE calo IS NOT NULL")
    si = [r for r in righe if r[2] == "si"]
    no = [r for r in righe if r[2] == "no"]
    if len(righe) < 10 or len(si) < 2 or len(no) < 2:
        return
    def passa(r, c, h):
        return r[0] >= c - 1e-9 and (h is None or r[1] is None or r[1] <= h)
    migliori = None
    for c in [round(0.3 + 0.1 * k, 1) for k in range(13)]:
        for h in (None, 0.0, -0.3, -0.6, -1.0, -1.5):
            giusti = sum(passa(r, c, h) for r in si) + sum(not passa(r, c, h) for r in no)
            chiave = (-giusti, abs(c - FIN_BASE["calo"]), 0 if h is None else 1)
            if migliori is None or chiave < migliori[0]:
                migliori = (chiave, c, h)
    db.meta_set("fin_soglie", json.dumps({"calo": migliori[1], "ah": migliori[2], "n": len(righe)}))


def _num_fin(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _fin_salva(app, da, a, calo, ah, stato, manuale):
    """Registra la risposta su una finestra (tolte quelle che si sovrappongono) e ricalibra le soglie."""
    with app.db.lock, closing(app.db._c()) as c, c:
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
    with app.db.lock, closing(app.db._c()) as c, c:
        c.execute("DELETE FROM finestre WHERE da=?", (int(da),))
    fin_calibra(app.db)
    return {"ok": True}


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


@api("/api/analisi")
def api_analisi(app, q):
    ora = int(time.time())
    da, a = finestra(q, ora)
    n = q_int(q, "n", 240, 60, 600)
    tol = tolleranza(app)
    out = cornice(app, ora)
    grafici, dim = [], max(1, (a - da) // n)
    for gid, titolo, unita, serie in GRUPPI_ANALISI:
        linee = []
        for nome, et, col, tr, *extra in serie:
            u, asse, area = extra if extra else (unita, 0, 0)
            pts, dim = q_griglia(app.db, nome, da, a, n)
            if nome == "risc.setpoint":
                pts = target_mandata_punti(app.db, pts, da, a, n)
            if nome == "pot.watt" and (a - da) <= 3 * 86400:
                gr = q_potenza_a_gradini(app.db, da, a)
                if gr:
                    pts = gr
            if pts:
                linee.append({"id": nome, "nome": et, "col": col, "tratti": tr, "punti": pts, "u": u, "asse": asse, "area": area})
        grafici.append({"id": gid, "titolo": titolo, "unita": unita, "gradini": gid == "circuito", "linee": linee})
    # richiesta di calore della casa: intervalli in cui lo Smarther chiede caldo (fascia sul grafico casa)
    richiesta = dirada_richiesta(q_serie(app.db, "casa.richiesta_calore", da, a))
    out.update({"da": da, "a": a, "passo": dim, "grafici": grafici, "richiesta": richiesta, "soglie_umidita": soglie_umidita(app),
                "modi": calcola_modi(app.db, da, a, tol, ora)})
    out["finestre"], out["finestre_info"] = fin_eventi(app.db, da, a)
    return out


def _celle(db, serie, da, a, passo):
    righe = db.tutti("SELECT (ts-?)/? AS b, AVG(valore) FROM misure WHERE serie=? AND ts>=? AND ts<?"
                     " GROUP BY b", da, passo, serie, da, a)
    return dict(righe)


KW_PER_LMIN_K = 0.0698      # 4,186 kJ/(kg*K) / 60 : acqua, 1 L ~ 1 kg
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


def _mediana(v):
    v = sorted(v)
    n = len(v)
    return None if not n else (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0)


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
        for (ta, va), (tb, vb) in zip(pts, pts[1:], strict=False):
            if tb - ta <= 900 and (va - vb >= 1.0 or vb - va >= 0.3):
                if ta - ini >= 3600:
                    out.append((ini, ta))
                ini = tb + 600
        if g1 - ini >= 3600:
            out.append((ini, g1))
    return out


def _perdita_tratto(temp, tts, t_at, g0, g1, tol):
    """Quanto perde l'acqua del bollitore tra g0 e g1: (gradi persi, ore), oppure None se manca la temperatura a uno dei due estremi
    (t_at con tolleranza `tol`), se nel tratto e' salita di oltre mezzo grado, o se la perdita non e' tra 0 e 3 gradi all'ora."""
    v0, v1 = t_at(g0, tol), t_at(g1, tol)
    if v0 is None or v1 is None:
        return None
    dentro = temp[bisect.bisect_left(tts, g0):bisect.bisect_right(tts, g1)]
    h = (g1 - g0) / 3600.0
    if (dentro and max(v for _, v in dentro) > v0 + 0.5) or not 0 <= (v0 - v1) / h <= 3:
        return None
    return v0 - v1, h


def perdita_giorno(temp, tts, cicli, t_at, da, a, litri, ore_da=6, ore_a=23):
    """Perdita a riposo di giorno (6-23): i gradi persi per ora nei tratti tranquilli, tutti insieme (somma dei gradi / somma delle ore).
    None se in tutto ci sono meno di 2 ore tranquille."""
    lt = time.localtime(da)
    gradi = ore = 0.0
    n = 0
    for k in range(0, (a - da) // 86400 + 3):
        w0 = max(da, _ore_locali(lt, ore=ore_da, giorni=k - 1))
        w1 = min(a, _ore_locali(lt, ore=ore_a, giorni=k - 1))
        if w1 - w0 < 3600:
            continue
        for g0, g1 in _tratti_calmi(temp, tts, cicli, w0, w1):
            p = _perdita_tratto(temp, tts, t_at, g0, g1, 900)
            if p:
                gradi += p[0]
                ore += p[1]
                n += 1
    if ore < 2:
        return None
    r = gradi / ore
    return {"gradi_ora": round(r, 2), "watt": round(r * litri * 1.163), "ore": round(ore, 1), "tratti": n}


def calcola_bollitore(db, da, a, ora, litri=300):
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

    def t_at(t, tol=1800):
        i = bisect.bisect_right(tts, t) - 1
        return temp[i][1] if i >= 0 and t - tts[i] <= tol else None
    cicli = [(i, f) for i, f, m in cicli_compressore(db, da - 86400, a, ora) if m == "acs"]
    sal = []
    for i, f in cicli:
        if i < da or f - i < 600:
            continue
        t0 = t_at(i)
        vals = [v for ts_, v in temp if i <= ts_ <= f + 300]
        if t0 is None or not vals or max(vals) - t0 < 2:
            continue
        sal.append((f - i, max(vals) - t0))
    perd = []
    lt = time.localtime(da)
    for k in range(0, (a - da) // 86400 + 3):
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
        p = _perdita_tratto(temp, tts, t_at, g0, g1, 1800)
        if p:
            perd.append(p[0] / p[1])
    out = {"perdita": None, "salita": None, "giorno": perdita_giorno(temp, tts, cicli, t_at, da, a, litri), "litri": litri}
    if len(perd) >= 2:
        r = _mediana(perd)
        out["perdita"] = {"gradi_ora": round(r, 2), "watt": round(r * litri * 1.163), "notti": len(perd)}
    if len(sal) >= 2:
        rate = _mediana([g / (d / 3600.0) for d, g in sal])
        out["salita"] = {"gradi_ora": round(rate, 1), "min_per_10": round(600.0 / rate) if rate > 0 else None,
                         "minuti": round(_mediana([d for d, _ in sal]) / 60), "gradi": round(_mediana([g for _, g in sal]), 1),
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
    lista, inizio = [], None
    for ts, v in cambi[1 if cambi and cambi[0][0] == da else 0:]:      # il primo e' lo stato che c'era a 'da' (se c'era)
        if v == "on" and inizio is None:
            inizio = ts
        elif v != "on" and inizio is not None:
            lista.append((inizio, ts))
            inizio = None
    if inizio is not None:
        lista.append((inizio, None))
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


def calcola_efficienza(db, da, a, tol, ora, passo=None):
    """Per ogni giorno locale: energia elettrica e calore prodotto stimato (portata x salto termico)
    separati tra riscaldamento casa e acqua calda, COP, cicli. Il calore e' una STIMA."""
    da = int(da)
    a = min(int(a), int(ora))
    passo = passo or tempo(db, "passo", da, a)
    modi = calcola_modi(db, da, a, tol, ora, passo, estendi=False)
    modo_cella = {}
    for s0, s1, m in modi["segmenti"]:
        t = s0 - (s0 - da) % passo
        while t < s1:
            modo_cella[(t - da) // passo] = m
            t += passo
    freq, portata = _celle(db, "ciclo.freq_compressore", da, a, passo), _celle(db, "ciclo.portata", da, a, passo)
    mand, rit = _celle(db, "ciclo.mandata", da, a, passo), _celle(db, "ciclo.ritorno", da, a, passo)
    pot, est = _celle(db, "pot.watt", da, a, passo), _celle(db, "ciclo.esterna", da, a, passo)
    calore_vero = _celle_contatore(db, "en.calore_wh", da, a, passo)    # dove manca, il calore si stima
    celle_calore = {"misurato": 0, "stimato": 0}
    storia = db.storia_fonte()      # con una fonte in ritardo il contatore va a scatti: non si divide fra le fette
    el_vera = {i: wh / 1000.0 for i, wh in _celle_contatore(db, "en.totale_wh", da, a, passo).items()
               if not ritardata(storia, da + i * passo)}
    giorni, bins = {}, {"casa": {}, "acs": {}}
    coperte = {"casa": 0, "acs": 0}
    totali_celle = {"casa": 0, "acs": 0}
    ore_h = passo / 3600.0
    for i in sorted(modo_cella):
        m = modo_cella[i]
        t = da + i * passo
        lt = time.localtime(t)
        chiave = time.strftime("%Y-%m-%d", lt)
        g = giorni.setdefault(chiave, {
            "giorno": chiave, "ts": _ore_locali(lt),
            "el": dict.fromkeys(PARTI_EL, 0.0), "calore": {"casa": 0.0, "acs": 0.0},
            "el_cop": {"casa": 0.0, "acs": 0.0}, "min": {"casa": 0, "acs": 0}, "est": [], "nodati_min": 0,
            "dt": {"casa": [0.0, 0], "acs": [0.0, 0]}})
        if m == "nodati":
            g["nodati_min"] += passo // 60
            continue
        if i in est:
            g["est"].append(est[i])
        kwh_el = el_vera[i] if i in el_vera else pot[i] / 1000.0 * ore_h if i in pot else None
        if kwh_el is not None:
            g["el"][m] += kwh_el
        if m in ("casa", "acs"):
            g["min"][m] += passo // 60
            totali_celle[m] += 1
            vero = calore_vero.get(i)
            stimabile = i in portata and i in mand and i in rit and freq.get(i, 0) > 0
            if kwh_el is not None and (vero is not None or stimabile):
                if vero is not None:
                    kwh_th = vero / 1000.0
                    celle_calore["misurato"] += 1
                else:
                    kwh_th = max(0.0, KW_PER_LMIN_K * portata[i] * (mand[i] - rit[i])) * ore_h
                    celle_calore["stimato"] += 1
                    g["dt"][m][0] += max(0.0, mand[i] - rit[i])      # salto termico medio: serve a dire quanto e' (im)preciso il COP
                    g["dt"][m][1] += 1
                g["calore"][m] += kwh_th
                g["el_cop"][m] += kwh_el
                coperte[m] += 1
                if i in est and kwh_el > 0:
                    b = int(math.floor(est[i] / 2.0)) * 2
                    d = bins[m].setdefault(b, [0.0, 0.0, 0])
                    d[0] += kwh_th
                    d[1] += kwh_el
                    d[2] += 1
    righe = []
    for k in sorted(giorni):
        g = giorni[k]
        el_cop = g["el_cop"]["casa"] + g["el_cop"]["acs"]
        cal = g["calore"]["casa"] + g["calore"]["acs"]
        righe.append({
            "giorno": k, "ts": g["ts"],
            "el_casa": round(g["el"]["casa"], 2), "el_acs": round(g["el"]["acs"], 2),
            "el_sbr": round(g["el"]["sbr"], 2), "el_riposo": round(g["el"]["riposo"], 2),
            "calore_casa": round(g["calore"]["casa"], 2), "calore_acs": round(g["calore"]["acs"], 2),
            "cop_casa": _cop(g["calore"]["casa"], g["el_cop"]["casa"]),
            "cop_acs": _cop(g["calore"]["acs"], g["el_cop"]["acs"]),
            "cop": _cop(cal, el_cop, 0.1),
            "min_casa": g["min"]["casa"], "min_acs": g["min"]["acs"],
            "dt_casa": _dt_medio(g["dt"]["casa"]), "dt_acs": _dt_medio(g["dt"]["acs"]),
            "esterna": _media(g["est"]),
            "nodati_min": g["nodati_min"]})
    tot = {"el": dict.fromkeys(PARTI_EL, 0.0), "calore": {"casa": 0.0, "acs": 0.0},
           "el_cop": {"casa": 0.0, "acs": 0.0}}
    for g in giorni.values():
        for k in ("el", "calore", "el_cop"):
            for m in tot[k]:
                tot[k][m] += g[k].get(m, 0.0)
    el_c = tot["el_cop"]["casa"] + tot["el_cop"]["acs"]
    cal_c = tot["calore"]["casa"] + tot["calore"]["acs"]
    # cicli: un "ciclo" e' un tratto continuo in un modo
    cicli = {}
    runs = unisci_riprese(cicli_compressore(db, da, a, ora))     # le riprese del riscaldamento dopo l'acqua calda non sono nuovi avvii
    for m in ("casa", "acs"):
        durate = [x[3] / 60 for x in runs if x[2] == m]
        cicli[m] = {"n": len(durate), "media_min": _media(durate),
                    "brevi": sum(1 for d in durate if d < 10), "max_min": round(max(durate), 1) if durate else None}
    sbr = elenco_sbrinamenti(db, da, a, ora)
    curva_cop = {}
    for m in ("casa", "acs"):
        curva_cop[m] = [{"da": b, "a": b + 2, "cop": round(d[0] / d[1], 2), "ore": round(d[2] * ore_h, 1)}
                        for b, d in sorted(bins[m].items()) if d[2] * passo >= 1800 and d[1] > 0]     # almeno mezz'ora di dati
    return {
        "giorni": righe, "bins": curva_cop, "cicli": cicli, "sbrinamenti": sbr["n"], "sbr": sbr, "cop_dt_min": COP_DT_MIN,
        "calore": "stimato" if not celle_calore["misurato"] else "in parte" if celle_calore["stimato"] else "misurato",
        "tot": {"el_casa": round(tot["el"]["casa"], 1), "el_acs": round(tot["el"]["acs"], 1),
                "el_sbr": round(tot["el"]["sbr"], 1), "el_riposo": round(tot["el"]["riposo"], 1),
                "calore_casa": round(tot["calore"]["casa"], 1), "calore_acs": round(tot["calore"]["acs"], 1),
                "cop_casa": _cop(tot["calore"]["casa"], tot["el_cop"]["casa"]),
                "cop_acs": _cop(tot["calore"]["acs"], tot["el_cop"]["acs"]),
                "cop": _cop(cal_c, el_c, 0.1),
                "dt_casa": _dt_medio([sum(g["dt"]["casa"][0] for g in giorni.values()), sum(g["dt"]["casa"][1] for g in giorni.values())]),
                "dt_acs": _dt_medio([sum(g["dt"]["acs"][0] for g in giorni.values()), sum(g["dt"]["acs"][1] for g in giorni.values())]),
                "ore_casa": round(modi["minuti"]["casa"] / 60, 1), "ore_acs": round(modi["minuti"]["acs"] / 60, 1)},
        "copertura": {m: round(100.0 * coperte[m] / totali_celle[m]) if totali_celle[m] else None
                      for m in coperte},
    }


# Giorni "tipici": con il pulsante Confronta, per ogni giorno completo si cerca nello storico (ultimi 90 giorni) un gruppo di giorni
# con la stessa temperatura esterna media (entro 2 gradi) e se ne prende la mediana: e' il consumo / il COP "normale" per
# quel freddo. Un giorno molto sopra il normale e' segnalato. Servono almeno 3 giorni simili, altrimenti niente (nessun valore inventato).
TIP_STORICO_GIORNI = 90
TIP_DELTA_GRADI = 2.0
TIP_MIN_SIMILI = 3
TIP_SOPRA = 1.25          # oltre il 25% sopra il tipico ...
TIP_SOPRA_MIN_KWH = 1.5   # ... e almeno cosi' tanti kWh in piu': segnala un giorno anomalo


def giorni_tipici(app, giorni_sel, ora, oggi0, tol):
    """{giorno: {el, cop_casa, cop_acs, n, sopra}} per i giorni del periodo che hanno abbastanza giorni simili nello storico."""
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
        el = _mediana([el_totale(r) for r in simili])
        cc = [r["cop_casa"] for r in simili if r["cop_casa"] is not None]
        ca = [r["cop_acs"] for r in simili if r["cop_acs"] is not None]
        out[g["giorno"]] = {"el": round(el, 2), "n": len(simili), "esterna": g["esterna"],
                            "cop_casa": round(_mediana(cc), 2) if len(cc) >= TIP_MIN_SIMILI else None,
                            "cop_acs": round(_mediana(ca), 2) if len(ca) >= TIP_MIN_SIMILI else None,
                            "sopra": bool(el_totale(g) > el * TIP_SOPRA and el_totale(g) - el >= TIP_SOPRA_MIN_KWH)}
    return out


@api("/api/efficienza")
def api_efficienza(app, q):
    ora = int(time.time())
    giorni = q_int(q, "giorni", 7, 1, 90)
    lt = time.localtime(ora)
    oggi0 = _ore_locali(lt)
    da = oggi0 - (giorni - 1) * 86400
    # i confini dei giorni cadono su mezzanotte locale: la griglia da 5 minuti parte da li'
    tol = tolleranza(app)
    out = cornice(app, ora)
    out.update(calcola_efficienza(app.db, da, ora, tol, ora))
    out.update({"da": da, "a": ora, "n_giorni": giorni, "prezzo_kwh": prezzo_kwh(app),
                "energia_contatore": energia_kwh(app.db, da, ora), "mese": costo_mese(app, ora)})
    litri = int((app.cfg.leggi().get("bollitore") or {}).get("litri") or 300)
    out["bollitore"] = calcola_bollitore(app.db, da, ora, ora, litri)
    if q.get("confronta", ["0"])[0] == "1":
        out["tipici"] = giorni_tipici(app, out["giorni"], ora, oggi0, tol)
        # periodo di pari durata subito prima: da - (ora - da) ... da
        durata = ora - da
        prec = calcola_efficienza(app.db, da - durata, da, tol, ora)
        primo = q_primo_ts(app.db)
        out["prec"] = {"da": da - durata, "a": da, "tot": prec["tot"], "copertura": prec["copertura"],
                       "cicli": prec["cicli"], "bollitore": calcola_bollitore(app.db, da - durata, da, ora, litri),
                       "nodati_min": sum(g["nodati_min"] for g in prec["giorni"]),
                       "dati_da": primo,
                       "completo": primo is not None and primo <= da - durata + 3600}
    return out


def csv_esporta(app, q):
    """CSV per Excel italiano (punto e virgola, virgola decimale, UTF-8 con BOM). tipo=giorni (riepilogo) o misure (dati grezzi)."""
    import io, csv
    ora = int(time.time())
    tipo = (q.get("tipo", ["giorni"])[0] or "giorni")
    num_it = lambda v: "" if v is None else (str(round(v, 3)).replace(".", ",") if isinstance(v, float) else str(v))
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    lt = time.localtime(ora)
    oggi0 = _ore_locali(lt)
    if tipo == "misure":
        giorni = q_int(q, "giorni", 7, 1, 7)
        da = oggi0 - (giorni - 1) * 86400
        w.writerow(["serie", "data_ora", "valore"])
        with closing(app.db._c()) as c:
            for serie, ts, val in c.execute("SELECT serie, ts, valore FROM misure WHERE ts BETWEEN ? AND ? "
                                            "ORDER BY serie, ts", (da, ora)):
                w.writerow([serie, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), num_it(float(val))])
        nome = f"pdc-misure-{time.strftime('%d-%m-%Y', lt)}.csv"
    else:
        giorni = q_int(q, "giorni", 28, 1, 90)
        da = oggi0 - (giorni - 1) * 86400
        tol = tolleranza(app)
        e = calcola_efficienza(app.db, da, ora, tol, ora)
        prezzo = prezzo_kwh(app)
        w.writerow(["giorno", "energia_casa_kWh", "energia_acqua_kWh", "energia_sbrinamento_kWh", "energia_standby_kWh", "calore_casa_kWh",
                    "calore_acqua_kWh", "COP", "COP_casa", "COP_acqua", "ore_casa", "ore_acqua", "esterna_media_C"]
                   + (["costo_euro"] if prezzo > 0 else []))
        for g in e["giorni"]:
            riga = [g["giorno"], num_it(g["el_casa"]), num_it(g["el_acs"]), num_it(g["el_sbr"]), num_it(g["el_riposo"]),
                    num_it(g["calore_casa"]), num_it(g["calore_acs"]), num_it(g["cop"]), num_it(g["cop_casa"]),
                    num_it(g["cop_acs"]), num_it(round(g["min_casa"] / 60, 2)), num_it(round(g["min_acs"] / 60, 2)),
                    num_it(g["esterna"])]
            if prezzo > 0:
                riga.append(num_it(round(el_totale(g) * prezzo, 2)))
            w.writerow(riga)
        nome = f"pdc-giorni-{time.strftime('%d-%m-%Y', lt)}.csv"
    return ("\ufeff" + out.getvalue()).encode("utf-8"), nome


# --------------------------------------------------------------------------
# Icona dell'app (PNG disegnato a mano: serve a iPhone per la schermata Home)
# --------------------------------------------------------------------------

def _liscio(d, bordo):
    """1 dentro, 0 fuori, con bordo morbido (d = distanza dal bordo in pixel)."""
    return max(0.0, min(1.0, 0.5 - d / bordo))


def _png(n, tipo_colore, righe, alto=None):
    """PNG n x alto (quadrato se manca alto) a 8 bit da righe gia' pronte (ciascuna col byte di filtro iniziale); tipo_colore 2 = RGB, 6 = RGBA."""
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, alto or n, 8, tipo_colore, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(righe), 9)) + chunk(b"IEND", b""))


_PUNTO = (52, 211, 176)      # turchese del punto al centro


def _simbolo(x, y, n, r_anello, spessore, r_punto, bordo):
    """Il simbolo (anello sfumato con un punto turchese al centro) nel pixel (x, y) di un quadrato di lato n.
    -> (colore RGB dell'anello, opacita' dell'anello, opacita' del punto)."""
    dx, dy = x + .5 - n / 2, y + .5 - n / 2
    d = math.hypot(dx, dy)
    k = dx / n + .5
    return ([255 - 60 * k, 107 + 90 * k, 87 - 20 * k],
            _liscio(abs(d - n * r_anello) - n * spessore, bordo), _liscio(d - n * r_punto, bordo))


def _simbolo_trasparente(x, y, n):
    """Il simbolo senza sfondo (favicon e schermate di avvio). -> (colore RGB, opacita')."""
    col, a, p = _simbolo(x, y, n, .37, .075, .13, 1.1)
    if p:
        col = [col[i] * (1 - p) + _PUNTO[i] * p for i in range(3)]
        a = max(a, p)
    return col, a


def png_icona(n=180):
    righe = []
    for y in range(n):
        r = bytearray([0])
        t = y / n
        for x in range(n):
            col = [11 + 12 * t, 15 + 14 * t, 23 + 30 * t]
            c2, anello, punto = _simbolo(x, y, n, .27, .055, .095, 1.4)
            col = [col[i] * (1 - anello) + c2[i] * anello for i in range(3)]
            col = [col[i] * (1 - punto) + _PUNTO[i] * punto for i in range(3)]
            r += bytes(int(max(0, min(255, v))) for v in col)
        righe.append(bytes(r))
    return _png(n, 2, righe)


def png_favicon(n=64):
    """Icona della scheda del browser: solo il simbolo (anello e punto), sfondo trasparente e piu' grande di quella della Home."""
    righe = []
    for y in range(n):
        r = bytearray([0])
        for x in range(n):
            col, a = _simbolo_trasparente(x, y, n)
            r += bytes(int(max(0, min(255, v))) for v in col) + bytes([int(a * 255)])
        righe.append(bytes(r))
    return _png(n, 6, righe)


# Schermate di avvio per l'iPhone (apple-touch-startup-image): senza, all'apertura dalla Home si vede un lampo bianco.
# Fondo scuro come la pagina e solo anello e punto al centro; i formati sono i pixel reali dei vari iPhone.
AVVIO_FORMATI = [  # (larghezza pt, altezza pt, densita')
    (440, 956, 3), (430, 932, 3), (428, 926, 3), (420, 912, 3), (414, 896, 3), (414, 896, 2), (414, 736, 3),
    (402, 874, 3), (393, 852, 3), (390, 844, 3), (375, 812, 3), (375, 667, 2)]
AVVIO_PIXEL = {f"{w * d}x{h * d}": (w * d, h * d) for w, h, d in AVVIO_FORMATI}


def png_avvio(w, h):
    fondo = bytes((11, 15, 23))
    vuota = b"\x00" + fondo * w
    n = round(w * .28)          # lato del riquadro con anello e punto
    x0, y0 = (w - n) // 2, (h - n) // 2
    righe = [vuota] * h
    for y in range(n):
        r = bytearray(b"\x00" + fondo * x0)
        for x in range(n):
            col, a = _simbolo_trasparente(x, y, n)
            r += bytes(int(max(0, min(255, fondo[i] * (1 - a) + col[i] * a))) for i in range(3))
        r += fondo * (w - x0 - n)
        righe[y0 + y] = bytes(r)
    return _png(w, 2, righe, h)


_AVVIO = {}


def avvio(chiave):
    if chiave not in _AVVIO:
        _AVVIO[chiave] = png_avvio(*AVVIO_PIXEL[chiave])
    return _AVVIO[chiave]


_ICONA = []
_FAVICON = []


def icona():
    if not _ICONA:
        _ICONA.append(png_icona())
    return _ICONA[0]


def favicon():
    if not _FAVICON:
        _FAVICON.append(png_favicon())
    return _FAVICON[0]


MANIFEST = {"name": "Pompa di calore", "short_name": "PDC", "start_url": "/", "display": "standalone",
            "background_color": "#0b0f17", "theme_color": "#0b0f17", "lang": "it",
            "icons": [{"src": "/icona.png", "sizes": "180x180", "type": "image/png"}]}

_GZ_CACHE = {}
TIPI_COMPRIMIBILI = {"text/html", "text/css", "text/javascript", "text/csv", "text/plain", "application/json",
                     "application/manifest+json", "image/svg+xml"}
CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


# --------------------------------------------------------------------------
# Server HTTP
# --------------------------------------------------------------------------

def ip_client(h):
    ip = h.client_address[0]
    if ip in ("127.0.0.1", "::1"):  # dietro il reverse proxy (con Cloudflare davanti): l'indirizzo vero sta nell'intestazione
        return h.headers.get("CF-Connecting-IP") or ip
    return ip


def da_casa(h):
    """True solo se la richiesta arriva «da casa» (qui: dal tunnel SSH): niente intestazioni di un proxy (le mettono
    sempre Caddy e Cloudflare) e indirizzo privato o locale. Serve per le modifiche delicate, che da fuori non si fanno.
    Ne esiste una copia in plugin_esempio/analisi.py (_da_casa): un plugin non vede le funzioni del pannello. Se cambi una, cambia anche l'altra."""
    # conta la PRESENZA dell'intestazione, anche vuota: un proxy puo' mandarne una senza valore
    if any(h.headers.get(x) is not None for x in ("CF-Connecting-IP", "CF-Ray", "X-Forwarded-For", "X-Forwarded-Host",
                                                   "X-Forwarded-Proto", "Cf-Visitor", INTESTAZIONE_PROXY)):
        return False
    try:
        ip = ipaddress.ip_address(h.client_address[0].split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


INTESTAZIONE_PROXY = "X-Pdc-Accesso"


def accesso_dal_proxy(h):
    """True se il reverse proxy dice che il visitatore ha gia' fatto il suo login: serve l'intestazione X-Pdc-Accesso uguale
    ad accesso.chiave_proxy di config.json (almeno 32 caratteri; vuota = funzione spenta) e la richiesta deve arrivare da
    questa stessa macchina. Il proxy DEVE sovrascrivere o cancellare sempre l'intestazione mandata dal visitatore.
    Vale solo come login: da_casa() resta falso (il proxy aggiunge X-Forwarded-For), quindi i comandi di casa restano chiusi."""
    chiave = str(h.server.app.cfg.leggi()["accesso"].get("chiave_proxy") or "")
    if len(chiave) < 32:
        return False
    try:
        if not ipaddress.ip_address(h.client_address[0].split("%")[0]).is_loopback:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(str(h.headers.get(INTESTAZIONE_PROXY) or "").encode(), chiave.encode())


def e_https(h):
    return (h.headers.get("X-Forwarded-Proto", "") == "https"
            or '"https"' in h.headers.get("Cf-Visitor", ""))


class Gestore(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, fmt, *args):
        log.debug("web %s - %s", self.address_string(), fmt % args)

    # ---- risposte ----
    def _invia(self, codice, corpo, tipo="text/html; charset=utf-8", extra=None, gz_chiave=None):
        dati = corpo if isinstance(corpo, bytes) else corpo.encode("utf-8")
        compresso = False
        # testo, JSON, CSV e SVG si comprimono (da 5 a 10 volte più piccoli): conta soprattutto da fuori casa e da telefono
        if (len(dati) > 1024 and tipo.split(";")[0] in TIPI_COMPRIMIBILI and "gzip" in self.headers.get("Accept-Encoding", "")
                and codice == 200):
            if gz_chiave:       # file fissi (app.js, app.css): si comprimono una volta per versione, non a ogni richiesta
                k = (gz_chiave, BUILD)
                if k not in _GZ_CACHE:
                    for vecchia in [x for x in _GZ_CACHE if x[1] != BUILD]:      # le versioni vecchie non servono piu'
                        del _GZ_CACHE[vecchia]
                    _GZ_CACHE[k] = gzip.compress(dati, 6, mtime=0)
                dati, compresso = _GZ_CACHE[k], True
            else:
                dati, compresso = gzip.compress(dati, 5, mtime=0), True
        self.send_response(codice)
        self.send_header("Content-Type", tipo)
        if compresso:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(dati)))
        extra = list(extra or [])
        sost = {k: v for k, v in extra if k in ("Cache-Control", "Content-Security-Policy")}
        self.send_header("Cache-Control", sost.get("Cache-Control", "no-store"))
        self.send_header("X-Pdc-Build", BUILD)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if e_https(self):
            self.send_header("Strict-Transport-Security", "max-age=15552000")
        self.send_header("Content-Security-Policy", sost.get("Content-Security-Policy", CSP))
        if getattr(self, "_chiudi", False):      # corpo della richiesta non letto: la connessione non si riusa
            self.send_header("Connection", "close")
        for k, v in extra:
            if k not in sost:
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(dati)

    def _rifiuta_json(self, obj, codice):
        """Errore dato prima di leggere il corpo della richiesta: poi si chiude la connessione, altrimenti il corpo
        rimasto in coda sarebbe letto come richiesta successiva (HTTP/1.1 keep-alive)."""
        self._chiudi = True
        self._json(obj, codice)

    def _json(self, obj, codice=200):
        self._invia(codice, json.dumps(obj, separators=(",", ":"), ensure_ascii=False),
                    "application/json; charset=utf-8")

    def _vai(self, dove, extra=None):
        self._invia(303, b"", extra=[("Location", dove)] + list(extra or []))

    def _pagina(self, nome, **sost):
        t = WEB_ASSETS[nome]
        for k, v in sost.items():
            t = t.replace("{{" + k + "}}", v)
        return t.replace("{{versione}}", VERSIONE.split()[0]).replace("{{build}}", BUILD)

    def _dati_iniziali(self, app):
        """La Dashboard gia' pronta dentro la pagina: il browser la disegna subito, senza il giro in piu' per i dati.
        Vale per la finestra salvata dal browser (cookie pdc_r: 6 o 24 ore); se il browser ne usa un'altra, la ignora."""
        if self.command == "HEAD":
            return "null"
        r = "6h" if self._cookie("pdc_r") == "6h" else "24h"
        ora = int(time.time())
        try:
            q = {"da": [str(ora - (6 if r == "6h" else 24) * 3600)], "a": [str(ora)], "_casa": ["1" if da_casa(self) else "0"]}
            dati = API["/api/dashboard"](app, q)
        except Exception:
            log.exception("dati iniziali della Dashboard")
            return "null"
        return json.dumps({"r": r, "dati": dati}, separators=(",", ":"), ensure_ascii=False).replace("<", "\\u003c")

    def _cookie(self, nome):
        for parte in self.headers.get("Cookie", "").split(";"):
            k, _, v = parte.strip().partition("=")
            if k == nome:
                return v
        return None

    # ---- smistamento ----
    def do_HEAD(self):
        self._smista()

    def do_GET(self):
        self._smista()

    def do_POST(self):
        self._smista()

    def _webhook_nt(self, app, p):
        """POST di Netatmo con un evento dello Smarther. Risponde subito; i tentativi con indirizzo sbagliato hanno un limite."""
        self._chiudi = True
        nt = next((s for s in app.servizi if getattr(s, "sigla", "") == "nt"), None)
        ok = (nt is not None and self.command == "POST"
              and hmac.compare_digest(p[4:].encode(), (nt.wh._cfg().get("webhook_segreto") or "-").encode()))
        if not ok:
            if _troppo_veloce("-", ip_client(self)):
                return self._json({"errore": "troppe richieste"}, 429)
            return self._invia(404, "Non trovato", "text/plain; charset=utf-8")
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > 65536:
            return self._invia(400 if n < 0 else 413, "richiesta non valida", "text/plain; charset=utf-8")
        self._chiudi = False
        corpo = self.rfile.read(n) if n else b""
        codice = nt.wh.ricevi(corpo, self.headers.get("X-Netatmo-secret", ""))
        return self._invia(codice, "ok" if codice == 200 else "errore", "text/plain; charset=utf-8")

    def _smista(self):
        app = self.server.app
        # Una richiesta con un corpo (POST) che poi nessuno legge lascerebbe quel corpo in coda sulla connessione, e verrebbe scambiato per la
        # richiesta successiva (dietro un reverse proxy le connessioni sono condivise tra piu' visitatori): chi legge il corpo per intero rimette False.
        self._chiudi = self.headers.get("Content-Length", "0").strip() not in ("", "0") or bool(self.headers.get("Transfer-Encoding"))
        try:
            u = urlparse(self.path)
            p, q = u.path, parse_qs(u.query)
            if not accesso_configurato(app):
                return self._invia(503, self._pagina("setup.html"))
            pubbliche = {"/app.css": "text/css; charset=utf-8", "/app.js": "text/javascript; charset=utf-8"}
            if p in pubbliche and p[1:] in WEB_ASSETS:
                etag = f'"{BUILD}-{p[1:]}"'     # il browser chiede «e' cambiato?» e di solito riceve solo un 304 (conta da fuori casa)
                # con ?v= uguale alla versione in corso il file non cambia mai: il browser lo tiene senza nemmeno chiedere (un giro in meno)
                fisso = q.get("v") == [BUILD]
                extra = [("Cache-Control", "public, max-age=31536000, immutable" if fisso else "no-cache"), ("ETag", etag)]
                if self.headers.get("If-None-Match") == etag:
                    return self._invia(304, b"", pubbliche[p], extra)
                return self._invia(200, WEB_ASSETS[p[1:]], pubbliche[p], extra, gz_chiave=p)
            if p == "/icona.png":
                return self._invia(200, icona(), "image/png", [("Cache-Control", "max-age=86400")])
            if p.startswith("/avvio/") and p.endswith(".png") and p[7:-4] in AVVIO_PIXEL:
                return self._invia(200, avvio(p[7:-4]), "image/png", [("Cache-Control", "max-age=86400")])
            if p == "/favicon.png":
                return self._invia(200, favicon(), "image/png", [("Cache-Control", "max-age=86400")])
            if p == "/manifest.webmanifest":
                return self._invia(200, json.dumps(MANIFEST), "application/manifest+json")
            dal_proxy = accesso_dal_proxy(self)
            if p == "/login":
                if dal_proxy:
                    return self._vai("/")
                if self.command == "POST":
                    return self._login(app)
                if not app.demo and app.sessioni.valida(self._cookie("pdc_sid")):
                    return self._vai("/")   # gia' dentro (es. icona della Home salvata sulla pagina di login)
                return self._invia(200, self._pagina("login.html", errore=""))
            if p.startswith("/nt/"):          # webhook di Netatmo (pubblico: lo autentica il segreto nell'indirizzo + la firma del messaggio)
                return self._webhook_nt(app, p)
            if p.startswith("/plugin/"):      # rotte pubbliche dei plugin (l'autenticazione e' del plugin)
                return plugin_pubblico(app, self, p, q)
            autenticato = app.demo or dal_proxy or app.sessioni.valida(self._cookie("pdc_sid"))
            if p == "/logout" and self.command == "POST":
                if dal_proxy:           # il login e' del proxy: «Esci» chiude quello (indirizzo del portale AuthCrunch/caddy-security)
                    return self._vai("/auth/logout")
                app.sessioni.elimina(self._cookie("pdc_sid"))
                return self._vai("/login", [("Set-Cookie", "pdc_sid=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")])
            if not autenticato:
                if p.startswith("/api/"):
                    return self._json({"errore": "non autenticato"}, 401)
                return self._vai("/login")
            if p == "/":
                return self._invia(200, self._pagina("index.html", dati0=self._dati_iniziali(app)))
            if p.startswith("/loghi/") and self.command in ("GET", "HEAD"):
                return self._logo(app, p[7:])
            if p == "/api/flusso":
                return self._flusso(app)
            if p == "/api/esporta.csv" and self.command in ("GET", "HEAD"):
                dati, nome = csv_esporta(app, q)
                return self._invia(200, dati, "text/csv; charset=utf-8",
                                   [("Content-Disposition", f'attachment; filename="{nome}"')])
            if p in API and self.command in ("GET", "HEAD"):
                q["_casa"] = ["1" if da_casa(self) else "0"]
                return self._json(API[p](app, q))
            if p in API_POST and self.command == "POST":
                return self._post_api(app, p)
            self._invia(404, "Non trovato", "text/plain; charset=utf-8")
        except (ConnectionError, TimeoutError):     # il browser se n'e' andato a meta' (pipe rotta, reset, abort 10053 di Windows)
            pass
        except Exception:
            log.exception("errore nella richiesta web %s", "/nt/..." if self.path.startswith("/nt/") else self.path)   # il segreto del webhook non va nel log
            try:
                self._json({"errore": "errore interno"}, 500)
            except Exception:
                pass

    def _logo(self, app, nome):
        """File dalla cartella dati/loghi. Solo nomi e estensioni previsti: niente percorsi liberi."""
        m = re.fullmatch(r"(smarther|samsung|netatmo|bticino)\.(svg|png|webp|jpe?g)", nome)
        f = app.base / "dati" / "loghi" / nome
        if not m or not f.is_file() or f.stat().st_size > 2_000_000:
            return self._invia(404, "Non trovato", "text/plain; charset=utf-8")
        tipo = {"svg": "image/svg+xml", "png": "image/png", "webp": "image/webp", "jpg": "image/jpeg",
                "jpeg": "image/jpeg"}[m.group(2)]
        # un SVG aperto da solo potrebbe eseguire script: lo si blocca (come immagine in pagina non succede comunque)
        extra = [("Cache-Control", "max-age=3600")]
        if m.group(2) == "svg":
            extra.append(("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox"))
        self._invia(200, f.read_bytes(), tipo, extra)

    def _post_api(self, app, p):
        # difesa da richieste fatte da altri siti: intestazione speciale + stessa origine
        origine = self.headers.get("Origin")
        if self.headers.get("X-Pdc") != "1" or (origine and urlparse(origine).netloc != self.headers.get("Host", "")):
            return self._rifiuta_json({"errore": "richiesta non consentita"}, 403)
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n < 0 or n > 200_000:
            return self._rifiuta_json({"errore": "richiesta non valida" if n < 0 else "richiesta troppo grande"}, 400 if n < 0 else 413)
        try:
            grezzo = self.rfile.read(n)
            self._chiudi = False                # corpo letto per intero: la connessione si puo' riusare
            corpo = json.loads(grezzo.decode("utf-8") or "{}")
            if not isinstance(corpo, dict):
                raise ValueError
        except ValueError:
            return self._json({"errore": "JSON non valido"}, 400)
        return self._json(API_POST[p](app, corpo, self))

    def _login(self, app):
        ip = ip_client(self)
        origine = self.headers.get("Origin")
        self._chiudi = True      # in tutti i casi di rifiuto (e se il corpo supera il limite) il corpo non viene letto per intero
        if origine and origine != "null" and urlparse(origine).netloc != self.headers.get("Host", ""):
            return self._invia(403, "Richiesta non consentita", "text/plain; charset=utf-8")
        if app.limite.bloccato(ip, da_casa(self)):
            return self._invia(429, self._pagina("login.html", errore="Troppi tentativi. Riprova tra 15 minuti."))
        try:
            n = max(0, min(int(self.headers.get("Content-Length", "0")), 4096))
        except ValueError:
            n = 0
        lungh = self.headers.get("Content-Length", "0").strip()
        self._chiudi = not lungh.isdigit() or int(lungh) > n        # corpo piu' lungo del limite: resta in coda, quindi si chiude
        dati = parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
        utente, pw = dati.get("utente", [""])[0], dati.get("password", [""])[0]
        acc = app.cfg.leggi()["accesso"]
        ok_u = hmac.compare_digest(utente.encode(), (acc.get("utente") or "").encode())
        ok_p = verifica_password(pw, acc.get("password_hash") or "")  # sempre calcolata: stesso tempo
        if app.demo or (ok_u and ok_p):
            app.limite.ok(ip)
            giorni = int(app.cfg.leggi()["generale"]["sessione_giorni"])
            tok = app.sessioni.crea(giorni)
            ck = cookie_sessione(tok, giorni, e_https(self))
            log.info("accesso web eseguito da %s", ip)
            return self._vai("/", [("Set-Cookie", ck)])
        app.limite.fallito(ip)
        log.warning("accesso web FALLITO da %s", ip)
        time.sleep(1.0)
        self._invia(401, self._pagina("login.html", errore="Utente o password non corretti."))

    def _flusso(self, app):
        coda = app.diffusione.iscrivi()
        if coda is None:
            return self._invia(503, "Troppe pagine aperte", "text/plain; charset=utf-8", [("Retry-After", "30")])
        self.send_response(200)
        for k, v in (("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-cache"),
                     ("Connection", "keep-alive"), ("X-Accel-Buffering", "no")):
            self.send_header(k, v)
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(b"retry: 4000\n\nevent: ciao\ndata: {}\n\n")
            self.wfile.flush()
            while True:
                try:
                    ev, dati = coda.get(timeout=15)
                    if ev == "chiudi":
                        break
                    msg = f"event: {ev}\ndata: {json.dumps(dati)}\n\n"
                except queue.Empty:
                    msg = "event: ping\ndata: {}\n\n"
                self.wfile.write(msg.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            app.diffusione.rimuovi(coda)


class ServerWeb(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # su Windows consentirebbe a un altro programma di rubare la porta

    def __init__(self, indirizzo, app):
        super().__init__(indirizzo, Gestore)
        self.app = app

    def handle_error(self, request, client_address):
        """Connessioni chiuse a meta' (browser che chiude la scheda, telefono che cambia rete) non sono errori."""
        e = sys.exc_info()[1]
        if isinstance(e, (OSError, TimeoutError)):
            log.debug("connessione web interrotta da %s: %s", client_address[0], e)
        else:
            log.exception("errore nel server web (%s)", client_address[0])


def avvia_web(app, host=None, porta=None):
    """Avvia il server web in un thread. Restituisce (server, thread)."""
    applica_credenziali(app)
    app.sessioni = Sessioni(app.db)
    app.limite = LimiteLogin()
    g = app.cfg.leggi()["generale"]
    srv = ServerWeb((host or g["host"], int(porta if porta is not None else g["porta"])), app)
    app.bus.append(lambda cambiati: app.diffusione.invia("dati", {"n": len(cambiati), "ts": int(time.time())}))
    app.eventi.ascoltatori.append(lambda tipo, cod, liv, testo: app.diffusione.invia(
        "anomalia", {"tipo": tipo, "codice": cod}))
    app.server_web = srv
    th = threading.Thread(target=srv.serve_forever, daemon=True, name="web")
    th.start()
    return srv, th


# --------------------------------------------------------------------------
# Modo DEMO: dati finti ma realistici, per provare l'interfaccia senza la pdc
# --------------------------------------------------------------------------

FSV_DEMO = {"1031": 70, "1032": 25, "1051": 55, "1052": 40, "2011": -5, "2012": 19, "2021": 37, "2022": 26,
            "2031": 50, "2032": 35, "2091": 1, "2092": 1, "2093": 4, "3011": 1, "3071": 0, "4011": 0,
            "4012": 0, "4021": 0, "4042": 10, "4061": 0}


class Simulatore:
    def __init__(self, ts0):
        self.T, self.Td, self.dem, self.dhw = 21.0, 48.0, False, False
        self.mandata, self.ritorno, self.wh, self.ts = 27.0, 20.0, 4_930_000.0, ts0

    @staticmethod
    def esterna(ts):
        giorno = ts / 86400
        ora = (ts % 86400) / 3600
        return 5.5 + 3.5 * math.sin(giorno * 0.9) + 4.0 * math.sin(2 * math.pi * (ora - 9) / 24) \
            + 0.4 * math.sin(ts / 997.0)

    def passo(self, ts):
        dt = max(1, ts - self.ts)
        self.ts = ts
        out = self.esterna(ts)
        ora = (ts % 86400) / 3600
        prelievo = 1.6 if (6 <= ora < 8 or 18 <= ora < 21) else 0.1
        self.Td -= (0.08 + prelievo) * dt / 3600
        if self.Td < 44:
            self.dhw = True
        if self.Td >= 50:
            self.dhw = False
        if self.T < 20.9:
            self.dem = True
        if self.T >= 21.1:
            self.dem = False
        modo = "acs" if self.dhw else ("casa" if self.dem else "riposo")
        curva = mandata_calcolata((-5, 37, 19, 26), out)
        if modo == "acs":
            hz, pot, portata, pompa = 52 + 6 * math.sin(ts / 300), 0.7 + 0.02 * 55, 17.0, 100
            bersaglio_m, bersaglio_r = min(58, self.Td + 9), min(58, self.Td + 9) - 5
            self.Td += 8.5 * dt / 3600
        elif modo == "casa":
            hz = max(25, min(60, 28 + (21 - out) * 1.6))
            pot, portata, pompa = 0.45 + 0.016 * hz, 14.0, 70
            bersaglio_m, bersaglio_r = curva + 1, curva - 3.5
        else:
            hz, pot, portata, pompa = 0, 0.03 + 0.02 * abs(math.sin(ts / 700)), 0.0, 0
            bersaglio_m, bersaglio_r = self.T + 4, out + 4
        k = min(1.0, dt / (240 if modo != "riposo" else 900))
        self.mandata += (bersaglio_m - self.mandata) * k
        self.ritorno += (bersaglio_r - self.ritorno) * k
        self.T += (-(self.T - out) * 5.0e-6 + (2.8e-4 if modo == "casa" else 0)) * dt
        self.wh += pot * 1000 * dt / 3600
        return {"modo": modo, "out": out, "hz": round(hz), "pot_w": pot * 1000, "portata": portata,
                "pompa": pompa}

    def record(self, ts, s, cicli=True):
        rec = Rec()
        n = lambda serie, v, lento=False, t=None: rec.num.append((serie, t or ts, round(float(v), 3), lento))
        n("acs.temperatura", self.Td)
        n("acs.setpoint", 50, True)
        n("risc.acqua", self.mandata + (0 if s["modo"] != "riposo" else -1))
        n("risc.setpoint", 25, True)
        n("pot.watt", s["pot_w"])
        n("en.totale_wh", self.wh)
        n("casa.temperatura", self.T + 0.15 * math.sin(ts / 3000))
        n("casa.umidita", 52 + 6 * math.sin(ts / 7000) + 0.4 * (10 - s["out"]))
        n("casa.setpoint", 21, True)
        n("casa.richiesta_calore", 1.0 if self.dem else 0.0)
        n("casa.wifi", 51, True)
        if cicli:
            n("ciclo.esterna", s["out"])
            n("ciclo.freq_compressore", s["hz"])
            n("ciclo.freq_target", s["hz"])
            n("ciclo.mandata", self.mandata)
            n("ciclo.ritorno", self.ritorno)
            n("ciclo.portata", s["portata"])
            n("ciclo.vel_pompa", s["pompa"])
            if s["hz"]:
                n("ciclo.scarico", 55 + s["hz"] * 0.6)
        rec.stati.update({"pdc.acceso": "on", "risc.acceso": "on", "pdc.modo": "std", "risc.modo": "heat",
                          "pdc.valvola": "tank" if s["modo"] == "acs" else "room", "pdc.sbrinamento": "off",
                          "pdc.resistenza": "off", "pdc.salute": "online", "pdc.riferimento_temp": "water",
                          "casa.modo": "home", "casa.raggiungibile": "si",
                          "info.pdc.firmware": "20260320.1", "info.pdc.modello": "SAC_EHS_MONO|220614|61007400001600000400000000000000",
                          "info.pdc.nome": "Heat Pump", "info.pdc.binary": "SAC_EHS_MONO", "info.pdc.descrizione": "EHS",
                          "info.pdc.anno": "22", "info.pdc.piattaforma": "Tizen 4.0", "info.pdc.driver": "26050101",
                          "info.pdc.vid": "DA-SAC-EHS-000001-SUB", "info.pdc.aggiornamento": "false",
                          "info.pdc.id_ocf": "00000000-0000-0000-0000-000000000000",
                          "info.pdc.tipo": "Samsung OCF Air Conditioner", "info.pdc.registrata": "1766153559",
                          "info.pdc.versioni": '[["Software","DB91-02102A 2026-03-20","Version"],["Firmware","DB91-02100A 2020-07-10","Version"],["Firmware","DB91-02103B 2022-06-14",""],["Firmware","DB91-02450A 2022-07-06","EHS MONO LOWTEMP"]]',
                          "info.nt.firmware": "40", "info.nt.tipo": "BNS", "info.nt.id": "70:ee:50:00:00:01",
                          "info.nt.nome": "Smarther Thermostat", "info.nt.stanza": "Entrata", "info.nt.casa": "La mia abitazione",
                          "info.nt.installato": "1759245643", "info.nt.modo_termico": "schedule",
                          "info.nt.programma": '{"nome": "Casa", "fasce": [[0, 20.0]]}'})
        return rec


def riempi_demo(db, giorni=30, passo=300):
    ora = int(time.time())
    inizio = ora - giorni * 86400
    sim = Simulatore(inizio)
    righe, stati, prec = [], [], {}
    for ts in range(inizio - inizio % passo, ora - passo, passo):
        rec = sim.record(ts, sim.passo(ts))
        righe += [(s, t, v) for s, t, v, _ in rec.num]
        for s, v in rec.stati.items():
            if prec.get(s) != v:
                stati.append((s, ts, v))
                prec[s] = v
    with db.lock, closing(db._c()) as c, c:
        c.executemany("INSERT OR REPLACE INTO misure VALUES(?,?,?)", righe)
        c.executemany("INSERT OR REPLACE INTO stati VALUES(?,?,?)", stati)
    fine = Rec()
    fine.stati = {f"fsv.{k}": str(v) for k, v in FSV_DEMO.items()}
    db.salva(fine, inizio)
    # l'ultimo valore di ogni serie
    ultimo = sim.record(ora - passo, sim.passo(ora - passo))
    db.salva(ultimo, ora - passo)
    return sim


class RaccoltaDemo(threading.Thread):
    """Ogni 20 secondi un nuovo punto finto, per vedere il tempo reale in azione."""

    def __init__(self, app, sim):
        super().__init__(daemon=True, name="demo")
        self.app, self.sim, self.fermo = app, sim, threading.Event()

    def run(self):
        while not self.fermo.wait(20):
            ts = int(time.time())
            rec = self.sim.record(ts, self.sim.passo(ts))
            self.app.notifica(self.app.db.salva(rec, ts))
