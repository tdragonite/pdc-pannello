#!/usr/bin/env python3
"""
Pannello locale per pompa di calore Samsung EHS + Smarther (Netatmo).

Cosa fa:
  - legge la pompa dalla fonte scelta (sorgenti/fonti) e lo Smarther da Netatmo e salva tutto in SQLite (dati/pdc.db)
  - decodifica i dati "ehsCycleData" (mandata, ritorno, esterna, portata, Hz, pompa)
  - serve il pannello web (Dashboard, Analisi, Efficienza, Dispositivi, Impostazioni, Changelog)
  - avvisi Telegram, plugin (Alexa, widget), backup e compattazione notturni
  - configurazione in config.json (stesso file di pdc_strumenti.py)

Solo libreria standard di Python (3.11 o piu' recente). Tutto vive nella cartella dello script.

Comandi:
    python pdc_pannello.py                      avvia raccolta dati + interfaccia web (porta 7000)
    python pdc_pannello.py imposta-password     sceglie utente e password per l'interfaccia web
    python pdc_pannello.py telegram-prova       manda un messaggio di prova su Telegram
    python pdc_pannello.py compatta             compatta subito lo storico vecchio
    python pdc_pannello.py --demo               prova l'interfaccia con dati finti, senza pdc
    python pdc_pannello.py --una-volta          una sola lettura, poi mostra i valori
    python pdc_pannello.py stato                mostra gli ultimi valori salvati
    python pdc_pannello.py ridecodifica         rifa' la decodifica dei dati ciclo gia' salvati
    python pdc_pannello.py esporta-diagnostica  crea diagnostica.json (da allegare in chat se serve)
"""

VERSIONE = "0.32.6"
PASSWORD_MIN = 10        # lunghezza minima della password del pannello

import contextlib
import copy
import json
import logging
import logging.handlers
import os
import socket
import sqlite3
import sys
import threading
import time
import traceback
from collections import namedtuple
from contextlib import closing, contextmanager
from datetime import datetime, UTC
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from p1_nucleo_netatmo import ServizioNT, TokenNT
from p2_web import Diffusione
from p3_avvisi import ALLARMI_DEFAULT, AVVISI_DEFAULT, TELEGRAM_DEFAULT

if sys.version_info < (3, 11):
    sys.exit(f"Serve Python 3.11 o piu' recente (hai la {sys.version.split()[0]}): scaricalo da python.org e rilancia il pannello.")

AQUI = Path(__file__).resolve().parent

log = logging.getLogger("pdc")

# Le fonti dei dati della pompa: ognuna si descrive da sola in sorgenti/fonti/<nome>/ (conf.json e, se serve, fonte.py);
# costruisci.py le mette qui dentro. Il pannello chiede, non sa chi sono. Chiavi usate (tutte facoltative tranne "nome"):
# nome, tempi (passo dei calcoli, durata di un campione, buco massimo, intervallo), attese (le serie che deve mandare:
# il registro dice se qualcuna e' ferma), predefinita, ritardata (dati in ritardo: servono le correzioni), sigla, config, avvisi, avvisi_brevi,
# spiegano_silenzio, avviso_scadenza, impostazioni, dispositivi. In FUNZIONI, dal programma: prepara, lettore, righe_stato, comandi, accesso, refresh,
# ridecodifica, diagnostica
FONTI = {}        # i dati di ogni fonte (conf.json)
FUNZIONI = {}     # cio' che ogni fonte sa fare, scritto dal suo programma


def DATO(chiave):
    """Segnaposto: costruisci.py mette al suo posto il dato di sorgenti/dati/<file>.json («file.chiave»)."""
    raise RuntimeError(f"pannello non costruito: {chiave}")

# le serie che vengono dalla pompa: quelle piu' vecchie dell'ultimo cambio di fonte non sono «di adesso»
SERIE_POMPA = ("acs.", "risc.", "pot.", "en.", "ciclo.", "pdc.", "info.pdc.", "fsv.", "bus.")


Riga = namedtuple("Riga", "serie ts num testo")     # l'ultimo valore di una serie


def fonte_predefinita():
    return next((i for i, f in FONTI.items() if f.get("predefinita")), next(iter(FONTI)))


def fonte_in(storia, t):
    """La fonte in uso all'istante t, dalla storia [[istante, fonte]]; prima della storia c'era solo quella predefinita."""
    return next((f for quando, f in reversed(storia) if quando <= t), None) or fonte_predefinita()


def tempo(db, chiave, da, a):
    """Un tempo dei calcoli per la finestra [da, a]: quello della fonte PIU' LENTA fra quelle presenti nel periodo."""
    storia = db.storia_fonte()
    presenti = {fonte_in(storia, da)} | {f for quando, f in storia if da < quando <= a}
    return max(FONTI[f]["tempi"][chiave] for f in presenti if f in FONTI)


def ritardata(storia, t):
    return bool(FONTI.get(fonte_in(storia, t), {}).get("ritardata"))


# ==========================================================================
# ERRORI
# ==========================================================================

def riservato(percorso):
    """File leggibile solo dal proprietario (su Linux/Mac; su Windows non fa nulla): contiene password e token."""
    try:
        if os.name != "nt":
            os.chmod(percorso, 0o600)
    except OSError:
        pass


class ErroreConfig(Exception):
    """Manca qualcosa in config.json (l'utente lo puo' sistemare a programma acceso)."""


class ErroreAPI(Exception):
    """tipo: rete | auth | pagamento | limite | server | richiesta"""

    def __init__(self, tipo, http, messaggio):
        super().__init__(messaggio)
        self.tipo, self.http, self.messaggio = tipo, http, messaggio


def classifica(servizio, code, js):
    try:
        testo = json.dumps(js, ensure_ascii=False)[:300]
    except (TypeError, ValueError):
        testo = str(js)[:300]
    low = testo.lower()
    if code == 402 or (code in (401, 403) and any(w in low for w in
                                                  ("payment", "subscription", "billing", "quota"))):
        return ErroreAPI("pagamento", code, f"{servizio}: l'accesso alle API sembra richiedere un "
                                            f"abbonamento (HTTP {code}) {testo}")
    if code == 429 or "usage reached" in low or "too many" in low:
        return ErroreAPI("limite", code, f"{servizio}: troppe richieste (HTTP {code})")
    if code in (401, 403):
        return ErroreAPI("auth", code, f"{servizio}: accesso rifiutato (HTTP {code}): token scaduto "
                                       f"o permessi mancanti")
    if code >= 500:
        return ErroreAPI("server", code, f"{servizio}: errore del server (HTTP {code})")
    return ErroreAPI("richiesta", code, f"{servizio}: richiesta rifiutata (HTTP {code}) {testo}")


SQL_MISURA = "INSERT OR REPLACE INTO misure VALUES(?,?,?)"
SQL_STATO = "INSERT OR REPLACE INTO stati VALUES(?,?,?)"


def http_json(metodo, url, headers=None, dati=None, timeout=30):
    """Unico punto di accesso alla rete (i test lo sostituiscono). -> (codice_http, json)"""
    body = urlencode(dati).encode() if isinstance(dati, dict) else dati
    req = Request(url, data=body, method=metodo, headers=headers or {})
    try:
        with urlopen(req, timeout=timeout) as r:
            raw, code = r.read().decode("utf-8", "replace"), r.status
    except HTTPError as e:
        raw, code = e.read().decode("utf-8", "replace"), e.code
    except (URLError, OSError) as e:  # include timeout e connessione rifiutata
        motivo = getattr(e, "reason", e)
        raise ErroreAPI("rete", 0, f"rete non raggiungibile: {motivo}") from e
    try:
        return code, (json.loads(raw) if raw.strip() else {})
    except ValueError:
        return code, {"raw": raw[:300]}


def iso_a_epoch(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return int(d.timestamp())


# ==========================================================================
# CONFIGURAZIONE
# ==========================================================================

# config.json com'e' alla nascita; le sezioni vuote le riempiono le parti Telegram e avvisi
TEMPLATE = DATO("config.predefinito")
LITRI_BOLLITORE = TEMPLATE["bollitore"]["litri"]       # se in config.json non sono scritti


def aggiungi_default_pezzi():
    """I valori predefiniti di Telegram e allarmi sono definiti nella loro parte del file; quelli delle fonti nel loro conf."""
    TEMPLATE["generale"]["fonte"] = fonte_predefinita()
    for f in FONTI.values():
        for k, v in f.get("config", {}).items():
            TEMPLATE.setdefault(k, {}).update(copy.deepcopy(v))
    TEMPLATE["telegram"] = copy.deepcopy(TELEGRAM_DEFAULT)
    TEMPLATE["avvisi"] = copy.deepcopy(AVVISI_DEFAULT)
    TEMPLATE["allarmi"] = copy.deepcopy(ALLARMI_DEFAULT)


def indirizzo_pubblico(cfg):
    """L'indirizzo da internet scritto in config.json (generale.indirizzo_pubblico), senza barra finale; '' se manca o non e' https."""
    u = str((cfg.get("generale") or {}).get("indirizzo_pubblico") or "").strip().rstrip("/")
    return u if u.startswith("https://") else ""


def unisci(base, extra):
    out = dict(base)
    for k, v in extra.items():
        out[k] = unisci(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def _leggi_percorso(cfg, chiave):
    cur = cfg
    for p in chiave.split("."):
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            return None
    return cur


def _scrivi_percorso(raw, chiave, valore):
    parti = chiave.split(".")
    cur = raw
    for p in parti[:-1]:
        if not isinstance(cur.get(p), dict):
            cur[p] = {}
        cur = cur[p]
    cur[parti[-1]] = valore


class Config:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def esiste(self):
        return self.path.exists()

    def _scrivi(self, raw):
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())  # se la luce va via subito dopo, il file nuovo e' davvero sul disco (contiene il refresh token)
        riservato(tmp)
        for _ in range(5):  # su Windows il file puo' essere momentaneamente occupato
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                time.sleep(0.3)
        raise ErroreConfig(f"Non riesco a scrivere {self.path.name}: e' aperto in un altro programma?")

    def completa(self):
        """Aggiunge al file le impostazioni nuove che mancano (coi valori predefiniti) senza toccare le tue."""
        def rec(raw, base):
            mod = False
            for k, v in base.items():
                if k not in raw:
                    raw[k] = copy.deepcopy(v)
                    mod = True
                elif isinstance(v, dict) and isinstance(raw[k], dict):
                    mod = rec(raw[k], v) or mod
            return mod
        with self.lock:
            raw = self._raw()
            if rec(raw, TEMPLATE):
                self._scrivi(raw)
                return True
        return False

    def crea_modello(self):
        with self.lock:
            self._scrivi(copy.deepcopy(TEMPLATE))

    def _raw(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            raise ErroreConfig(f"Manca {self.path.name}") from None
        except ValueError as e:
            raise ErroreConfig(f"{self.path.name} non e' un JSON valido ({e}). Controlla virgole e virgolette.") from e

    def leggi(self):
        with self.lock:
            return unisci(copy.deepcopy(TEMPLATE), self._raw())

    def aggiorna(self, fn):
        """Rilegge il file com'e' ORA (con le modifiche dell'utente), applica fn e riscrive."""
        with self.lock:
            raw = self._raw()
            fn(raw)
            self._scrivi(raw)


# ==========================================================================
# DATABASE
# ==========================================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS misure(serie TEXT NOT NULL, ts INTEGER NOT NULL, valore REAL NOT NULL,
    PRIMARY KEY(serie, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS stati(serie TEXT NOT NULL, ts INTEGER NOT NULL, valore TEXT NOT NULL,
    PRIMARY KEY(serie, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ultimo(serie TEXT PRIMARY KEY, ts INTEGER NOT NULL, num REAL, txt TEXT);
CREATE TABLE IF NOT EXISTS ciclo(tipo TEXT NOT NULL, ts INTEGER NOT NULL, hex TEXT NOT NULL,
    PRIMARY KEY(tipo, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS eventi(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
    codice TEXT NOT NULL, livello TEXT NOT NULL, testo TEXT NOT NULL, chiuso_ts INTEGER);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS finestre(da INTEGER PRIMARY KEY, a INTEGER NOT NULL, calo REAL, ah REAL,
    stato TEXT NOT NULL, manuale INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessioni(h TEXT PRIMARY KEY, scade INTEGER NOT NULL);
"""


class Rec:
    """Cio' che una lettura ha prodotto, pronto da salvare."""

    def __init__(self):
        self.num = []      # (serie, ts, valore, lento)
        self.stati = {}    # serie -> testo
        self.ciclo = []    # (tipo, ts, hex)
        self.problemi = []  # problemi di decodifica

    def agg_num(self, serie, ts, val, lento=False):
        """Aggiunge un valore numerico (se lo e': i dati mancanti o strani si saltano)."""
        val = _num(val)
        if val is not None:
            self.num.append((serie, ts, val, lento))

    def agg_stato(self, serie, val):
        """Aggiunge uno stato testuale (i dati mancanti o vuoti si saltano)."""
        if val is not None and val != "":
            self.stati[serie] = str(val).lower() if isinstance(val, bool) else str(val)


class ErroreDB(ErroreConfig):
    """Il file del database non si apre (danneggiato, non e' un database, disco con problemi)."""


class DB:
    HEARTBEAT = 900  # le grandezze "lente" (setpoint...) si risalvano se invariate dopo 15 min

    def __init__(self, path):
        self._storia = None
        self.path = str(path)
        self.lock = threading.RLock()
        try:
            with closing(self._c()) as c:
                c.execute("PRAGMA journal_mode=WAL")
                c.executescript(SCHEMA)
        except sqlite3.DatabaseError as e:
            raise ErroreDB(f"Il database ({self.path}) non si apre: {e}. Probabilmente e' danneggiato (blackout, disco pieno?). "
                           "Con il pannello fermo puoi rimettere l'ultima copia con:  python pdc_pannello.py ripristina") from e

    def _c(self):
        return sqlite3.connect(self.path, timeout=30)

    @contextmanager
    def scrivi(self):
        """Connessione per scrivere: una alla volta, conferma all'uscita (annulla se c'è un errore)."""
        with self.lock, closing(self._c()) as c, c:
            yield c

    def copia_in(self, dest):
        """Copia coerente del database, compresi i dati ancora nel file -wal."""
        with closing(self._c()) as src, closing(sqlite3.connect(str(dest))) as dst:
            src.backup(dst)

    def tutti(self, sql, *args):
        """Una query di lettura: tutte le righe (la connessione si apre e si chiude da sola)."""
        with closing(self._c()) as c:
            return c.execute(sql, args).fetchall()

    def uno(self, sql, *args):
        """Una query di lettura: la prima riga, oppure None."""
        with closing(self._c()) as c:
            return c.execute(sql, args).fetchone()

    @staticmethod
    def _upsert_ultimo(c, serie, ts, num, txt):
        c.execute("INSERT INTO ultimo(serie,ts,num,txt) VALUES(?,?,?,?) "
                  "ON CONFLICT(serie) DO UPDATE SET ts=excluded.ts, num=excluded.num, txt=excluded.txt "
                  "WHERE excluded.ts >= ultimo.ts", (serie, ts, num, txt))

    def salva(self, rec, ts_lettura):
        """Salva una lettura. Restituisce l'elenco delle serie che hanno cambiato valore."""
        cambiati = []
        with self.scrivi() as c:
            # la pompa rimanda a volte lo stesso istante con la portata corrotta: vale il primo arrivato
            c.executemany("INSERT OR IGNORE INTO ciclo VALUES(?,?,?)", rec.ciclo)
            for serie, ts, val, lento in rec.num:
                if lento:
                    r = c.execute("SELECT ts, num FROM ultimo WHERE serie=?", (serie,)).fetchone()
                    if r and r[1] == val and ts - r[0] < self.HEARTBEAT:
                        continue
                c.execute(SQL_MISURA, (serie, ts, val))
                self._upsert_ultimo(c, serie, ts, val, None)
                cambiati.append(serie)
            for serie, txt in rec.stati.items():
                r = c.execute("SELECT txt, ts FROM ultimo WHERE serie=?", (serie,)).fetchone()
                if r and r[1] > ts_lettura:      # lettura arretrata: conta lo stato che c'era allora, non quello di adesso
                    r = c.execute("SELECT valore FROM stati WHERE serie=? AND ts<=? ORDER BY ts DESC LIMIT 1", (serie, ts_lettura)).fetchone()
                if r is None or r[0] != txt:
                    c.execute(SQL_STATO, (serie, ts_lettura, txt))
                    cambiati.append(serie)
                self._upsert_ultimo(c, serie, ts_lettura, None, txt)
        return cambiati

    def ultimi(self):
        dal = self.cambio_fonte()
        fissi = {s for f in FONTI.values() for s in f.get("dispositivi", {}).get("fissi", [])}    # dati della macchina: non invecchiano
        righe = self.tutti("SELECT serie, ts, num, txt FROM ultimo ORDER BY serie")
        return [Riga(*r) for r in righe if r[1] >= dal or r[0] in fissi or not r[0].startswith(SERIE_POMPA)]

    def storia_fonte(self):
        """[[istante, fonte]]. Cambia solo all'avvio (annota_fonte), quindi si legge una volta."""
        if self._storia is None:
            self._storia = self.meta_json("fonte_storia", [])
        return self._storia

    def cambio_fonte(self):
        """Istante dell'ultimo cambio di fonte (0 se non si e' mai cambiato)."""
        storia = self.storia_fonte()
        return storia[-1][0] if len(storia) > 1 else 0

    def annota_fonte(self, fonte):
        """Aggiunge alla storia la fonte in uso, se e' cambiata."""
        storia = self.storia_fonte()
        if not storia or storia[-1][1] != fonte:
            log.info("Fonte dei dati: %s", f"cambiata da {storia[-1][1]} a {fonte}" if storia else fonte)
            self._storia = storia + [[int(time.time()), fonte]]
            self.meta_set("fonte_storia", json.dumps(self._storia))

    def ultimi_dict(self):
        """{serie: Riga}: l'ultimo valore di ogni serie."""
        return {r[0]: r for r in self.ultimi()}

    # --- meta ---
    def meta_get(self, k, default=None):
        r = self.uno("SELECT v FROM meta WHERE k=?", k)
        return r[0] if r else default

    def meta_num(self, k):
        """Il numero salvato in meta; 0 se manca o e' rovinato."""
        try:
            return float(self.meta_get(k) or 0)
        except ValueError:
            return 0.0

    def meta_json(self, k, predefinito):
        try:
            return json.loads(self.meta_get(k) or "null") or predefinito
        except ValueError:
            return predefinito

    def meta_set(self, k, v):
        with self.scrivi() as c:
            c.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v)))

    # --- eventi ---
    def evento_aperto(self, codice):
        return self.uno("SELECT 1 FROM eventi WHERE codice=? AND chiuso_ts IS NULL", codice) is not None

    def evento_inserisci(self, codice, livello, testo):
        with self.scrivi() as c:
            c.execute("INSERT INTO eventi(ts,codice,livello,testo) VALUES(?,?,?,?)",
                      (int(time.time()), codice, livello, testo))

    def eventi_chiudi(self, prefisso, esatto):
        """chiude gli eventi aperti; restituisce [(codice, testo)] di quelli chiusi"""
        with self.scrivi() as c:
            dove, valore = ("codice=?", prefisso) if esatto else ("codice LIKE ?", prefisso + "%")
            righe = c.execute(f"SELECT id, codice, testo FROM eventi WHERE {dove} AND chiuso_ts IS NULL", (valore,)).fetchall()
            for i, _, _ in righe:
                c.execute("UPDATE eventi SET chiuso_ts=? WHERE id=?", (int(time.time()), i))
            return [(cod, t) for _, cod, t in righe]

    def eventi_aperti(self):
        return self.tutti("SELECT ts, codice, livello, testo, chiuso_ts FROM eventi WHERE chiuso_ts IS NULL ORDER BY id DESC")

    def eventi_recenti(self, n=50):
        return self.tutti("SELECT ts, codice, livello, testo, chiuso_ts FROM eventi ORDER BY id DESC LIMIT ?", n)


class Eventi:
    """Apre/chiude anomalie. Gli 'ascoltatori' (Telegram, pagina web) si registrano qui."""

    def __init__(self, db):
        self.db = db
        self.ascoltatori = []  # funzioni f(tipo, codice, livello, testo): tipo = 'apertura' | 'ripristino'

    def _emetti(self, tipo, codice, livello, testo):
        for f in list(self.ascoltatori):
            try:
                f(tipo, codice, livello, testo)
            except Exception:
                log.exception("ascoltatore eventi in errore")

    def apri(self, codice, testo, livello="errore"):
        if self.db.evento_aperto(codice):
            return
        self.db.evento_inserisci(codice, livello, testo)
        log.warning("ANOMALIA [%s] %s", codice, testo)
        self._emetti("apertura", codice, livello, testo)

    def chiudi(self, codice, esatto=True):
        for cod, testo in self.db.eventi_chiudi(codice, esatto):
            log.info("RIPRISTINATO [%s]", cod)
            self._emetti("ripristino", cod, "info", testo)

    def chiudi_prefisso(self, prefisso):
        self.chiudi(prefisso, esatto=False)


# ==========================================================================
# TOKEN
# ==========================================================================

def _ore_locali(lt, giorni=0, ore=0):
    """Epoch dell'ora locale `ore` del giorno di `lt` (un time.struct_time locale), spostato di `giorni` giorni: con l'ora legale si
    lascia fare a mktime (giorni=-1, ore=23 vale «ieri alle 23»)."""
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + giorni, ore, 0, 0, 0, 0, -1)))


class _TokenOAuth:
    """Parte comune dei token: un rinnovo OAuth con refresh token. Il refresh token e' MONOUSO: la risposta si salva SUBITO
    in config.json, altrimenti se si perde bisogna rifare l'autorizzazione."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.forza = False

    def invalida(self):
        self.forza = True

    def _rinnova_oauth(self, nome, url, intestazioni, corpo, rifiuto, scadenza_def, percorso):
        """POST al servizio, poi salva access/refresh token e scadenza nella sezione `percorso` di config.json."""
        code, js = http_json("POST", url, intestazioni, corpo)
        if code != 200 or "access_token" not in js:
            e = classifica(nome, code, js)
            if e.tipo in ("richiesta", "auth"):
                raise ErroreAPI("auth", code, rifiuto)
            raise e
        return self.salva_token(js, scadenza_def, percorso)

    def salva_token(self, js, scadenza_def, percorso):
        """Access/refresh token e scadenza di una risposta OAuth, nella sezione `percorso` di config.json."""
        scad = int(time.time()) + int(js.get("expires_in", scadenza_def))

        def salva(raw):
            o = raw
            for k in percorso:
                o = o.setdefault(k, {})
            o["access_token"] = js["access_token"]
            if js.get("refresh_token"):
                o["refresh_token"] = js["refresh_token"]
            o["expires_at"] = scad
        self.cfg.aggiorna(salva)
        self.forza = False
        self.scope = js.get("scope")     # lo mostrano gli strumenti
        return js["access_token"]


# ==========================================================================
# ESTRAZIONE DEI VALORI
# ==========================================================================

def colonna(ult, nome):
    """Funzione serie -> colonna «nome» (ts, num, testo) della sua riga in ultimi_dict(), None se la serie non c'e'."""
    return lambda serie: getattr(ult[serie], nome) if serie in ult else None


def hhmm(ts):
    """Ora locale «HH:MM» di un istante."""
    return time.strftime("%H:%M", time.localtime(ts))


def leggi_decimale(v):
    """Numero scritto con la virgola o col punto; ValueError se non è un numero."""
    return float(str(v).replace(",", "."))


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


# ==========================================================================
# RACCOLTA DATI (un thread per servizio: se uno si rompe l'altro continua)
# ==========================================================================

NOMI = {"nt": "Netatmo"}     # le fonti della pompa aggiungono il loro
SOGLIA_ERRORI = {"auth": 1, "pagamento": 1}  # gli altri errori: 3 di fila prima di segnalare


class Giro(threading.Thread):
    """Un lavoro di sottofondo: aspetta, poi ripete lavoro() finche' non lo si ferma. lavoro() torna i secondi di attesa;
    un errore non ferma il thread."""
    partenza_s = 0     # quanto aspettare prima del primo giro
    riprova_s = 60     # quanto aspettare dopo un errore

    def __init__(self, nome, app):
        super().__init__(daemon=True, name=nome)
        self.app, self.fermo = app, threading.Event()

    def run(self):
        self.fermo.wait(self.partenza_s)
        while not self.fermo.is_set():
            try:
                attesa = self.lavoro()
            except Exception:
                attesa = self.guasto()
            self.aspetta(attesa)

    def lavoro(self):
        raise NotImplementedError

    def guasto(self):
        log.exception("errore nel lavoro «%s»", self.name)
        return self.riprova_s

    def aspetta(self, secondi):
        self.fermo.wait(secondi)


class Raccoglitore(Giro):
    def __init__(self, app, sigla):
        super().__init__(f"raccolta-{sigla}", app)
        self.sigla = sigla
        self.sveglia = threading.Event()  # "rileggi subito" (dopo un comando)
        self.errori = 0
        self.stato = {"ultimo_ok": None, "ultimo_errore": None, "messaggio": None}

    def intervallo(self):
        raise NotImplementedError

    def passo(self):
        raise NotImplementedError

    def esegui_una_volta(self):
        """Una lettura con gestione errori. Restituisce i secondi da aspettare."""
        ev, s = self.app.eventi, self.sigla
        try:
            cambiati = self.passo()
            if self.stato["messaggio"]:
                log.info("%s: di nuovo regolare", NOMI[s])
            self.errori = 0
            self.stato.update(ultimo_ok=int(time.time()), messaggio=None)
            ev.chiudi_prefisso(f"{s}_conn_")
            ev.chiudi(f"{s}_config")
            ev.chiudi(f"{s}_script")
            self.app.notifica(cambiati)
            return self.intervallo()
        except ErroreConfig as e:
            self.stato.update(ultimo_errore=int(time.time()), messaggio=str(e))
            ev.apri(f"{s}_config", str(e), "errore")
            return 60
        except ErroreAPI as e:
            self.errori += 1
            if e.messaggio != self.stato["messaggio"]:      # lo stesso guasto non riempie il registro a ogni tentativo
                log.warning("%s: %s", NOMI[s], e.messaggio)
            self.stato.update(ultimo_errore=int(time.time()), messaggio=e.messaggio)
            if self.errori >= SOGLIA_ERRORI.get(e.tipo, 3):
                if e.tipo == "auth":     # il "token in scadenza" e' superato: chiuso senza notifica, ne' un secondo "rientrato"
                    for f in FONTI.values():
                        if f["sigla"] == s and "avviso_scadenza" in f:
                            self.app.db.eventi_chiudi(f["avviso_scadenza"], True)
                ev.apri(f"{s}_conn_{e.tipo}", e.messaggio, "errore")
            base = self.intervallo()
            if e.tipo in ("auth", "pagamento", "limite"):
                return max(300, base)
            return min(600, base * 2 ** min(self.errori, 3))
        except Exception:
            tb = traceback.format_exc()
            log.error("errore interno in %s:\n%s", NOMI[s], tb)
            riga = tb.strip().splitlines()[-1]
            self.stato.update(ultimo_errore=int(time.time()), messaggio=riga)
            ev.apri(f"{s}_script", f"Errore interno dello script ({NOMI[s]}): {riga}", "errore")
            return 120

    def lavoro(self):
        return self.esegui_una_volta()

    def guasto(self):
        # per esempio disco pieno: perfino segnalare l'errore nel database fallisce. Il thread non deve morire.
        log.exception("errore grave in %s (il database e' scrivibile?); riprovo tra poco", NOMI[self.sigla])
        self.stato.update(ultimo_errore=int(time.time()), messaggio="Errore grave: controlla spazio su disco e registro")
        return 120

    def aspetta(self, secondi):
        fine = time.time() + secondi
        while not self.fermo.is_set() and not self.sveglia.is_set() and time.time() < fine:
            self.fermo.wait(1)
        self.sveglia.clear()


def cartella_log(base):
    p = Path(base) / "log"
    with contextlib.suppress(OSError):
        p.mkdir(parents=True, exist_ok=True)
    return p


class App:
    def __init__(self, base=AQUI, demo=False, tollera_db=False):
        self.base = Path(base)
        self.demo = demo
        self.cfg = Config(self.base / "config.json")
        c = self.cfg.leggi()
        dbp = Path("dati/demo.db" if demo else c["generale"]["database"])
        dbp = dbp if dbp.is_absolute() else self.base / dbp
        with contextlib.suppress(OSError):
            dbp.parent.mkdir(parents=True, exist_ok=True)
        self._lock_sock = None
        try:
            self.db = DB(dbp)
        except ErroreDB:
            if not tollera_db:
                raise
            # solo per il comando 'ripristina': serve proprio quando il database non si apre
            self.db = DB.__new__(DB)     # senza aprirlo: restano percorso e copia_in
            self.db.path = str(dbp)
            self.servizi = []
            return
        self.diffusione = Diffusione()  # tempo reale verso le pagine aperte (definita nella parte web)
        self.eventi = Eventi(self.db)
        self.bus = []  # funzioni f(serie_cambiate): a queste si aggancia il tempo reale
        self.token_nt = TokenNT(self.cfg)
        self.fonte_id = c["generale"]["fonte"]
        if self.fonte_id not in FONTI:
            log.warning("fonte dei dati «%s» sconosciuta: uso %s", self.fonte_id, fonte_predefinita())
            self.fonte_id = fonte_predefinita()
        self.fonte = FONTI[self.fonte_id]
        sa_fare = FUNZIONI[self.fonte_id]
        if "prepara" in sa_fare:
            sa_fare["prepara"](self)
        lettore = sa_fare.get("lettore")
        self.servizi = [] if demo else ([lettore(self)] if lettore else []) + [ServizioNT(self)]
        if not demo:
            self._annota_fonte()

    def _annota_fonte(self):
        """Tiene la storia dei cambi di fonte (dice da dove arrivano i dati di ogni periodo) e chiude gli avvisi rimasti
        aperti dalle fonti spente."""
        self.db.annota_fonte(self.fonte_id)
        for nome, f in FONTI.items():
            if nome != self.fonte_id and "sigla" in f:
                self.eventi.chiudi_prefisso(f["sigla"] + "_")

    def notifica(self, cambiati):
        """Avvisa chi ascolta i dati nuovi (tempo reale delle pagine, ecc.): l'errore di uno non ferma gli altri."""
        for cb in list(self.bus):
            try:
                cb(cambiati)
            except Exception:
                log.exception("errore in un ascoltatore dati")

    def intervallo_pdc(self):
        if self.demo:
            return 300
        tempi = self.fonte["tempi"]
        v = self.cfg.leggi()
        for k in tempi.get("intervallo_config", []):
            v = v[k]
        return max(20, int(v if "intervallo_config" in tempi else tempi["intervallo"]))

    def blocca_istanza(self):
        """Una sola copia alla volta: il refresh token e' monouso, due copie lo brucerebbero."""
        porta = int(self.cfg.leggi()["generale"]["porta_lock"])
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", porta))
            s.listen(1)
        except OSError:
            s.close()
            return False
        self._lock_sock = s
        return True

    def sblocca_istanza(self):
        if self._lock_sock is not None:
            self._lock_sock.close()
            self._lock_sock = None

    def servizio(self, sigla):
        return next((s for s in self.servizi if s.sigla == sigla), None)

    def avvia(self):
        for s in self.servizi:
            s.start()

    def ferma(self):
        for s in self.servizi:
            s.fermo.set()
