# ==========================================================================
# WEB: server, API, tempo reale (il resto nei file p2_web_*.py)
# ==========================================================================

import contextlib
import gzip
import hashlib
import hmac
import json
import os
import queue
import sys
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from p1_nucleo import FUNZIONI, DATO, VERSIONE, _ore_locali, colonna, log, LITRI_BOLLITORE
from p2_web_accesso import (
    lungh_corpo,
    LimiteLogin,
    Sessioni,
    accesso_configurato,
    accesso_dal_proxy,
    applica_credenziali,
    cookie_sessione,
    da_casa,
    e_https,
    ip_client,
    verifica_password,
)
from p2_web_calcoli import (
    NOMI_MODO_ACS,
    calcola_modi,
    dati_curva,
    el_totale,
    energia_kwh,
    modo_istantaneo,
    q_primo_ts,
    q_serie,
    soglie_umidita,
    tolleranza,
)
from p2_web_casa import fin_eventi, stima_ripartenza, vent_adesso
from p2_web_efficienza import (
    GRUPPI_ANALISI,
    calcola_bollitore,
    calcola_efficienza,
    cornice,
    costo_mese,
    dettaglio_costo,
    dirada_richiesta,
    giorni_tipici,
    prezzo_kwh,
    q_griglia,
    q_potenza_a_gradini,
    target_mandata_punti,
    ultimo_ciclo,
)
from p2_web_icone import AVVIO_LINK, AVVIO_PIXEL, avvio, favicon, icona, impronta_icona
from p2_web_meteo import meteo_info, stazione_info
from p7_dispositivi import elenco_loghi
from p8_plugin import _troppo_veloce, plugin_pubblico

WEB_ASSETS = {}  # @@ASSETS@@  (riempito da costruisci.py: pagine, stile e script)
# impronta di pagina+stile+script: cambia a ogni modifica, anche senza cambiare numero di versione
def _calcola_build(versione, assets):
    """Impronta delle pagine: cambia con la versione e con ogni file web (le pagine aperte si ricaricano da sole)."""
    return hashlib.sha256((versione + "".join(assets[k] for k in sorted(assets))).encode("utf-8")).hexdigest()[:8]


BUILD = _calcola_build(VERSIONE, WEB_ASSETS)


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
            with contextlib.suppress(queue.Full):
                q.put_nowait((evento, dati))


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


def _dash_casa(app, ult, ora, stz, spark):
    ts_, num = colonna(ult, "ts"), colonna(ult, "num")
    richiesta = num("casa.richiesta_calore") == 1.0
    return {"temp": num("casa.temperatura"), "umidita": num("casa.umidita"), "soglie_umidita": soglie_umidita(app), "target": num("casa.setpoint"),
         "riparte": stima_ripartenza(app, ora, (num("casa.temperatura"), ts_("casa.temperatura"), richiesta),
                                     num("ciclo.esterna"), num("casa.setpoint")),
         "vent": vent_adesso(app.db, ora, ult, stz),
         "richiesta": richiesta,
         "ts": ts_("casa.temperatura"), "spark": spark("casa.temperatura"),
         "spark_um": spark("casa.umidita")}


def _dash_sistema(ult):
    num, txt = colonna(ult, "num"), colonna(ult, "testo")
    return {"riscaldamento_acceso": txt("risc.acceso") == "on", "pdc_accesa": txt("pdc.acceso") == "on", "valvola": txt("pdc.valvola"),
            "resistenza": txt("pdc.resistenza"), "sbrinamento": txt("pdc.sbrinamento") == "on", "salute": txt("pdc.salute"),
            "riferimento": txt("pdc.riferimento_temp"), "smarther": txt("casa.raggiungibile"),
            "smarther_modo": txt("casa.modo"), "smarther_setpoint": num("casa.setpoint"),
            "smarther_modo_casa": txt("info.nt.modo_termico")}


def _dash_impianto(ult, num, txt, modo, ora, spark, target):
    """Le schede Riscaldamento e Acqua calda."""
    sbrina = txt("pdc.sbrinamento") == "on"
    pdc_acc, risc_acc = txt("pdc.acceso") == "on", txt("risc.acceso") == "on"
    ritorno_ts = colonna(ult, "ts")("ciclo.ritorno")
    ritorno = num("ciclo.ritorno") if ritorno_ts is not None and ora - ritorno_ts < 1200 else None
    acqua = num("risc.acqua")
    risc = {
        "stato": "spento" if not risc_acc else "sbrinamento" if sbrina else "attivo" if modo == "casa" else "riposo",
        "temp": acqua, "target": target, "ritorno": ritorno,
        "delta": round(acqua - ritorno, 1) if acqua is not None and ritorno is not None else None,
        "spark": spark("risc.acqua")}
    acs = {
        "stato": "spento" if not pdc_acc else "attivo" if modo == "acs" else "standby",
        "temp": num("acs.temperatura"), "target": num("acs.setpoint"),
        "modo": NOMI_MODO_ACS.get(txt("pdc.modo"), txt("pdc.modo")),
        "spark": spark("acs.temperatura")}
    return risc, acs


def _dash_energia(app, da, a, ora, num, spark):
    kwh_per, prezzo = energia_kwh(app.db, da, a), prezzo_kwh(app)
    return {"kwh": kwh_per, "potenza_w": num("pot.watt"), "prezzo_kwh": prezzo,
            "dettaglio": dettaglio_costo(app, da, a, kwh_per, prezzo, ora),
            "spark": spark("pot.watt")}


@api("/api/dashboard")
def api_dashboard(app, q):
    ora = int(time.time())
    da, a = finestra(q, ora)
    db = app.db
    ult = db.ultimi_dict()
    tol = tolleranza(app)

    ts_, num, txt = colonna(ult, "ts"), colonna(ult, "num"), colonna(ult, "testo")

    def spark(serie):
        return q_griglia(db, serie, da, a, 60)[0]

    modo = modo_istantaneo(db, ora, tol, txt("pdc.valvola"))
    esterne = [v for _, v in q_serie(db, "ciclo.esterna", da, a)]
    curva = dati_curva(db, ult, da, a, num("ciclo.esterna"))
    stz = stazione_info(app)
    # target dalla curva climatica: il setpoint salvato (25) e' quello della modalita' a temperatura fissa
    risc, acs = _dash_impianto(ult, num, txt, modo, ora, spark, ((curva or {}).get("ora") or {}).get("mandata"))
    out = cornice(app, ora)
    out.update({
        "da": da, "a": a,
        "modo": modo,
        "refresh": FUNZIONI[app.fonte_id]["refresh"](app) if "refresh" in FUNZIONI[app.fonte_id] else {"attivo": False, "stato": "spento"},
        "meteo": meteo_info(app),
        "riscaldamento": risc,
        "acs": acs,
        "esterna": {"temp": num("ciclo.esterna"), "ts": ts_("ciclo.esterna"), "min": min(esterne, default=None), "max": max(esterne, default=None),
                    "umidita": (stz or {}).get("umidita"), "umidita_attiva": stz is not None,
                    "spark": spark("ciclo.esterna")},
        "energia": _dash_energia(app, da, a, ora, num, spark),
        "casa": _dash_casa(app, ult, ora, stz, spark),
        "prestazioni": {k: num(f"ciclo.{k}") for k in ("freq_compressore", "freq_target", "vel_pompa", "portata",
                                                       "scarico")},
        "prestazioni_ts": ts_("ciclo.freq_compressore"),
        "ultimo_ciclo": ultimo_ciclo(db, ora),
        "sistema": _dash_sistema(ult),
        "loghi": elenco_loghi(app), "loghi_bianchi": bool(app.cfg.leggi().get("dispositivi", {}).get("loghi_bianchi")),
        "modi": calcola_modi(db, da, a, tol, ora),
        "curva": curva,
    })
    return out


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
            u, asse, area = extra or (unita, 0, 0)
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
    out.update(calcola_efficienza(app.db, da, ora, tol, ora, per_ora=giorni == 1))   # un giorno solo: le righe sono le ore
    out.update({"da": da, "a": ora, "n_giorni": giorni, "prezzo_kwh": prezzo_kwh(app),
                "energia_contatore": energia_kwh(app.db, da, ora), "mese": costo_mese(app, ora)})
    litri = int((app.cfg.leggi().get("bollitore") or {}).get("litri") or LITRI_BOLLITORE)
    out["bollitore"] = calcola_bollitore(app.db, da, ora, ora, litri)
    if q.get("confronta", ["0"])[0] == "1":
        if giorni > 1:      # il «tipico» e' di un giorno intero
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
    import csv
    import io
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


MANIFEST = DATO("testi.manifest")

_GZ_CACHE = {}
TIPI_COMPRIMIBILI = {"text/html", "text/css", "text/javascript", "text/csv", "text/plain", "application/json",
                     "application/manifest+json", "image/svg+xml"}
CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


# --------------------------------------------------------------------------
# Server HTTP
# --------------------------------------------------------------------------


LOGHI_NOMI = DATO("testi.loghi_nomi")
LOGHI_TIPI = DATO("testi.loghi_tipi")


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

    def leggi_corpo(self, n):
        """Legge il corpo. La connessione si riusa solo se e' stato letto per intero, altrimenti il resto sarebbe
        preso per la richiesta successiva (keep-alive dietro un proxy)."""
        dati = self.rfile.read(n) if n else b""
        self._chiudi = "Transfer-Encoding" in self.headers or self.headers.get("Content-Length", "0").strip() != str(len(dati))
        return dati

    def _json(self, obj, codice=200):
        self._invia(codice, json.dumps(obj, separators=(",", ":"), ensure_ascii=False),
                    "application/json; charset=utf-8")

    def _vai(self, dove, extra=None):
        self._invia(303, b"", extra=[("Location", dove)] + list(extra or []))

    def _pagina(self, nome, **sost):
        t = WEB_ASSETS[nome]
        for k, v in sost.items():
            t = t.replace("{{" + k + "}}", v)
        return t.replace("{{avvio}}", AVVIO_LINK).replace("{{versione}}", VERSIONE.split()[0]).replace("{{build}}", BUILD).replace("{{icona}}", impronta_icona())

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
        nt = app.servizio("nt")
        ok = (nt is not None and self.command == "POST"
              and hmac.compare_digest(p[4:].encode(), (nt.wh._cfg().get("webhook_segreto") or "-").encode()))
        if not ok:
            if _troppo_veloce("-", ip_client(self)):
                return self._json({"errore": "troppe richieste"}, 429)
            return self._testo(404, "Non trovato")
        n, errore = lungh_corpo(self, 65536)
        if errore:
            return self._testo(errore, "richiesta non valida")
        corpo = self.leggi_corpo(n)
        codice = nt.wh.ricevi(corpo, self.headers.get("X-Netatmo-secret", ""))
        return self._testo(codice, "ok" if codice == 200 else "errore")

    def _risorsa(self, p, q):
        """File che servono anche a chi non e' entrato: CSS, JS, icone e manifest. -> True se ha risposto."""
        pubbliche = {"/app.css": "text/css; charset=utf-8", "/app.js": "text/javascript; charset=utf-8",
                    "/sw.js": "text/javascript; charset=utf-8"}
        if p in pubbliche and p[1:] in WEB_ASSETS:
            etag = f'"{BUILD}-{p[1:]}"'     # il browser chiede «e' cambiato?» e di solito riceve solo un 304 (conta da fuori casa)
            # con ?v= uguale alla versione in corso il file non cambia mai: il browser lo tiene senza nemmeno chiedere (un giro in meno)
            fisso = q.get("v") == [BUILD]
            extra = [("Cache-Control", "public, max-age=31536000, immutable" if fisso else "no-cache"), ("ETag", etag)]
            if self.headers.get("If-None-Match") == etag:
                self._invia(304, b"", pubbliche[p], extra)
            else:
                self._invia(200, WEB_ASSETS[p[1:]], pubbliche[p], extra, gz_chiave=p)
        elif p == "/icona.png":
            self._invia(200, icona(), "image/png", [("Cache-Control", "max-age=86400")])
        elif p.startswith("/avvio/") and p.endswith(".png") and p[7:-4] in AVVIO_PIXEL:
            self._invia(200, avvio(p[7:-4]), "image/png", [("Cache-Control", "max-age=86400")])
        elif p == "/favicon.png":
            self._invia(200, favicon(), "image/png", [("Cache-Control", "max-age=86400")])
        elif p == "/manifest.webmanifest":
            self._invia(200, json.dumps(MANIFEST), "application/manifest+json")
        else:
            return False
        return True

    def _riservata(self, app, p, q):
        """Pagine e API per chi e' entrato."""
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
        self._testo(404, "Non trovato")

    def _smista(self):
        app = self.server.app
        # Una richiesta con un corpo (POST) che poi nessuno legge lascerebbe quel corpo in coda sulla connessione, e verrebbe scambiato per la
        # richiesta successiva (dietro un reverse proxy le connessioni sono condivise tra piu' visitatori): solo leggi_corpo rimette False.
        self._chiudi = self.headers.get("Content-Length", "0").strip() not in ("", "0") or bool(self.headers.get("Transfer-Encoding"))
        try:
            u = urlparse(self.path)
            p, q = u.path, parse_qs(u.query)
            if not accesso_configurato(app):
                return self._invia(503, self._pagina("setup.html"))
            if self._risorsa(p, q):
                return None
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
            self._riservata(app, p, q)
        except (ConnectionError, TimeoutError):     # il browser se n'e' andato a meta' (pipe rotta, reset, abort 10053 di Windows)
            pass
        except Exception:
            log.exception("errore nella richiesta web %s", "/nt/..." if self.path.startswith("/nt/") else self.path)   # il segreto del webhook non va nel log
            with contextlib.suppress(Exception):
                self._json({"errore": "errore interno"}, 500)

    def _logo(self, app, nome):
        """File dalla cartella dati/loghi. Solo nomi e estensioni previsti: niente percorsi liberi."""
        marca, _, est = nome.partition(".")
        f = app.base / "dati" / "loghi" / nome
        if marca not in LOGHI_NOMI or est not in LOGHI_TIPI or not f.is_file() or f.stat().st_size > 2_000_000:
            return self._testo(404, "Non trovato")
        # un SVG aperto da solo potrebbe eseguire script: lo si blocca (come immagine in pagina non succede comunque)
        extra = [("Cache-Control", "max-age=3600")]
        if est == "svg":
            extra.append(("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox"))
        self._invia(200, f.read_bytes(), LOGHI_TIPI[est], extra)

    def _testo(self, codice, messaggio, extra=()):
        return self._invia(codice, messaggio, "text/plain; charset=utf-8", extra)

    def _altra_origine(self):
        """True se la richiesta dichiara di venire da un sito diverso da questo."""
        origine = self.headers.get("Origin")
        return bool(origine) and urlparse(origine).netloc != self.headers.get("Host", "")

    def _post_api(self, app, p):
        # difesa da richieste fatte da altri siti: intestazione speciale + stessa origine
        if self.headers.get("X-Pdc") != "1" or self._altra_origine():
            return self._json({"errore": "richiesta non consentita"}, 403)
        n, errore = lungh_corpo(self, 200_000)
        if errore:
            return self._json({"errore": "richiesta non valida" if errore == 400 else "richiesta troppo grande"}, errore)
        try:
            corpo = json.loads(self.leggi_corpo(n).decode("utf-8") or "{}")
            if not isinstance(corpo, dict):
                raise ValueError
        except ValueError:
            return self._json({"errore": "JSON non valido"}, 400)
        return self._json(API_POST[p](app, corpo, self))

    def _login(self, app):
        ip = ip_client(self)
        if self.headers.get("Origin") != "null" and self._altra_origine():
            return self._testo(403, "Richiesta non consentita")
        if app.limite.bloccato(ip, da_casa(self)):
            return self._invia(429, self._pagina("login.html", errore="Troppi tentativi. Riprova tra 15 minuti."))
        lungh = self.headers.get("Content-Length", "0").strip()
        n = min(int(lungh), 4096) if lungh.isdigit() else 0
        dati = parse_qs(self.leggi_corpo(n).decode("utf-8", "replace"))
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
            return self._testo(503, "Troppe pagine aperte", [("Retry-After", "30")])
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
        except OSError:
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
        if isinstance(e, OSError):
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

