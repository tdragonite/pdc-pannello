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

VERSIONE = "0.32.7"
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
TEMPLATE = {'_nota': 'File di configurazione: modificalo con un editor di testo e salva; la maggior parte delle modifiche vale '
          'subito, senza riavviare. Non condividerlo mai (contiene password e token).',
 'generale': {'porta': 7000,
              'indirizzo_pubblico': '',
              'host': '0.0.0.0',
              'porta_lock': 7099,
              'fonte': 'smartthings',
              'intervallo_netatmo_secondi': 120,
              'database': 'dati/pdc.db',
              'sessione_giorni': 30,
              'intervallo_pdc_secondi': 60},
 'bollitore': {'_nota': "Litri del bollitore dell'acqua calda: servono a stimare in watt la perdita di calore (pagina "
                        "Efficienza). Per il comando 'analisi', facoltativi: 'ricircolo_spento' = fasce orarie a "
                        "ricircolo spento (es. '13:00-17:00,22:00-07:00') e 'ricircolo_dal' = da quando valgono "
                        "('GG-MM-AAAA HH:MM').",
               'litri': 300,
               'ricircolo_spento': '',
               'ricircolo_dal': ''},
 'umidita': {'_nota': "Umidita' in casa (dallo Smarther). Sopra 'giallo' compare il giallo in Dashboard e parte "
                      "l'avviso Telegram 'Umidita' alta'; sopra 'rosso' il rosso e l'avviso 'molto alta'. Telegram "
                      "scrive solo se la soglia resta superata per 'minuti'. L'avviso rientra quando scende di "
                      "'rientro_punti' sotto la soglia.",
             'giallo': 60.0,
             'rosso': 70.0,
             'minuti': 30,
             'rientro_punti': 2.0},
 'meteo': {'_nota': 'Posizione per il meteo del giorno nella Dashboard (card Esterna), da Open-Meteo. Scrivi le '
                    "coordinate in gradi decimali; vuote ('') = meteo spento.",
           'latitudine': '',
           'longitudine': ''},
 'stazione': {'_nota': 'Facoltativo. Indirizzo dei DATI di una stazione meteo WeatherLink vicina '
                       '(https://www.weatherlink.com/embeddablePage/getData/<codice>, col codice che sta '
                       "nell’indirizzo della pagina della stazione). Il pannello ne legge ogni 10 minuti l'umidita' "
                       'esterna (la mostra nella card Esterna) e la radiazione solare (la salva per le analisi). Vuoto '
                       '= funzione spenta.',
              'url': ''},
 'tariffa': {'_nota': "Prezzo dell'energia elettrica in euro per kWh (con le tasse, per esempio 0.28). 0 = non "
                      'mostrare i costi.',
             'prezzo_kwh': 0.0},
 'accesso': {'_nota': 'Scrivi utente e password in chiaro qui, al prossimo avvio vengono trasformati in un hash e la '
                      'password in chiaro viene cancellata. Oppure: python pdc_pannello.py imposta-password',
             'utente': '',
             'password': '',
             'password_hash': '',
             'chiave_proxy': ''},
 'netatmo': {'client_id': '',
             'client_secret': '',
             'access_token': '',
             'refresh_token': '',
             'expires_at': 0,
             'home_id': '',
             'room_id': '',
             'webhook_attivo': True,
             'webhook_segreto': ''},
 'dispositivi': {'_nota': 'Facoltativo. IP e MAC si scrivono a mano e servono solo per mostrarli nella pagina '
                          "Dispositivi. I loghi si mettono nella cartella 'dati/loghi' (smarther.svg, samsung.svg, "
                          '...).',
                 'ip_pdc': '',
                 'ip_smarther': '',
                 'mac_pdc': '',
                 'mac_smarther': '',
                 'modello_smarther': '',
                 'loghi_bianchi': False},
 'telegram': {},
 'avvisi': {},
 'allarmi': {},
 'plugin': {}}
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
# Netatmo: token, lettura dello Smarther, webhook e raccolta
import hashlib
import hmac
import re
import secrets


class TokenNT(_TokenOAuth):
    def get(self):
        with self.lock:
            n = self.cfg.leggi()["netatmo"]
            for k in ("client_id", "client_secret", "refresh_token"):
                if not n.get(k):
                    raise ErroreConfig(f"Netatmo: manca '{k}' in config.json (sezione netatmo).")
            if (not self.forza and n.get("access_token")
                    and time.time() < float(n.get("expires_at") or 0) - 120):
                return n["access_token"]
            return self._rinnova_oauth(
                "Netatmo", NT_BASE + "/oauth2/token",
                {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                {"grant_type": "refresh_token", "refresh_token": n["refresh_token"],
                 "client_id": n["client_id"], "client_secret": n["client_secret"]},
                "Netatmo: il rinnovo del token e' stato rifiutato. Se hai rigenerato i token dal portale, "
                "copia in config.json quelli NUOVI.", 10800, ("netatmo",))

    def chiama(self, metodo, percorso, dati=None, come_json=False):
        """Chiamata alle API col token; se è il token a non andare si rinnova e si riprova, una volta sola. -> (codice, risposta)"""
        h = {"Accept": "application/json"}
        if come_json and dati is not None:
            h["Content-Type"] = "application/json"
            dati = json.dumps(dati).encode()
        for tentativo in (1, 2):
            h["Authorization"] = "Bearer " + self.get()
            code, js = http_json(metodo, NT_BASE + percorso, dict(h), dati)
            # il refresh token è monouso: un 403 rinnova solo se Netatmo dice che il problema è il token
            if tentativo == 1 and (code == 401 or (code == 403 and "token" in json.dumps(js).lower())):
                self.invalida()
                continue
            return code, js


NT_BASE = "https://api.netatmo.com"
WH_LETTURA_REALE = 15 * 60     # con i webhook attivi lo Smarther si legge "davvero" solo ogni 15 minuti
WH_ATTESA_CONFERMA = 15        # secondi: dopo due eventi di setpoint non ordinabili si rilegge una volta sola
WH_LENTE = ("casa.setpoint", "casa.wifi")   # grandezze "lente" (si risalvano solo se cambiano, vedi DB.salva)


def _scegli(lista, chiave, valore):
    """L'elemento con quella chiave uguale a `valore` (confronto fra testi), altrimenti il primo; None se la lista e' vuota."""
    return next((x for x in lista if str(x.get(chiave)) == valore), lista[0] if lista else None)


def estrai_netatmo(js, room_id, ts):
    rec = Rec()
    home = (js.get("body") or {}).get("home") or {}
    stanza = _scegli(home.get("rooms") or [], "id", str(room_id))
    modulo = _scegli(home.get("modules") or [], "type", "BNS")

    def n(serie, val):
        rec.agg_num(serie, ts, val, serie in WH_LENTE)

    if stanza:
        n("casa.temperatura", stanza.get("therm_measured_temperature"))
        n("casa.umidita", stanza.get("humidity"))
        n("casa.setpoint", stanza.get("therm_setpoint_temperature"))
        rec.agg_stato("info.nt.stanza_id", stanza.get("id"))
        rec.agg_stato("casa.modo", stanza.get("therm_setpoint_mode"))
        if "reachable" in stanza:
            rec.stati["casa.raggiungibile"] = "si" if stanza["reachable"] else "no"
    if modulo:
        if "boiler_status" in modulo:
            n("casa.richiesta_calore", 1.0 if modulo["boiler_status"] else 0.0)
        n("casa.wifi", modulo.get("wifi_strength"))
        rec.agg_stato("info.nt.firmware", modulo.get("firmware_revision"))
        rec.agg_stato("info.nt.id", modulo.get("id"))
        rec.agg_stato("info.nt.tipo", modulo.get("type"))
    rec.agg_stato("info.nt.casa_id", home.get("id"))
    return rec


def _programma_smarther(home, mod):
    """Programma orario dello Smarther da /api/homesdata: {"nome", "fasce": [[minuti da lunedi' 00:00, temperatura], ...]}.
    Senza programma (o in un formato che non conosco) 'fasce' e' vuoto."""
    schede = [s for s in home.get("schedules") or [] if s.get("type", "therm") == "therm"]
    scheda = next((s for s in schede if s.get("selected")), schede[0] if schede else None)
    if not scheda:
        return {"nome": None, "fasce": []}
    stanza = str(mod.get("room_id")) if mod else None
    zone = {}
    for z in scheda.get("zones") or []:
        r = _scegli(z.get("rooms_temp") or [], "room_id", stanza)
        temp = r.get("temp") if r else None
        if temp is None:
            r = _scegli(z.get("rooms") or [], "id", stanza)
            temp = r.get("therm_setpoint_temperature") if r else None
        zone[z.get("id")] = temp
    fasce = []
    for t in sorted(scheda.get("timetable") or [], key=lambda x: x.get("m_offset", 0)):
        temp = zone.get(t.get("zone_id"))
        if temp is not None:
            fasce.append([int(t.get("m_offset", 0)), float(temp)])
    return {"nome": scheda.get("name"), "fasce": fasce}


def estrai_netatmo_casa(js):
    """Dati descrittivi (cambiano di rado) da /api/homesdata: nome del modulo, stanza, data di installazione."""
    rec = Rec()
    homes = (js.get("body") or {}).get("homes") or []
    if not homes:
        return rec
    home = homes[0]
    mod = _scegli(home.get("modules") or [], "type", "BNS")
    s = rec.agg_stato
    s("info.nt.casa", home.get("name"))
    s("info.nt.modo_termico", home.get("therm_mode"))
    s("info.nt.controllo", home.get("temperature_control_mode"))
    try:
        s("info.nt.programma", json.dumps(_programma_smarther(home, mod), ensure_ascii=False))
    except Exception:
        s("info.nt.programma", '{"errore": true}')   # accessorio: la riga dice 'formato non riconosciuto'
    if mod:
        s("info.nt.nome", mod.get("name"))
        s("info.nt.installato", mod.get("setup_date"))
        stanza = next((r for r in home.get("rooms") or [] if str(r.get("id")) == str(mod.get("room_id"))), None)
        if stanza:
            s("info.nt.stanza", stanza.get("name"))
    return rec


class WebhookNT(Giro):
    """Webhook Netatmo: registra il nostro indirizzo pubblico e controlla ogni due minuti che ci resti.
    Se qualcosa non va (indirizzo mancante, registrazione persa, dati che non tornano) il pannello fa come prima: legge lo Smarther
    a intervalli. Il silenzio di Netatmo NON e' un problema (gli eventi arrivano solo quando qualcosa cambia): a controllare i dati
    resta sempre la lettura vera ogni 15 minuti."""

    def __init__(self, app, servizio):
        super().__init__("webhook-nt", app)
        self.srv = servizio
        self.registrato = False     # trovato nell'elenco di Netatmo all'ultimo controllo
        self.ultimo_ok = 0          # ora dell'ultimo controllo riuscito
        self.sospeso_fino = self.sospeso_dal = 0
        self.motivo = "in avvio"
        self.guasto_dal = None      # da quando non va pur dovendo andare (solo per l'avviso)
        self.ricevuti = self.rifiutati = 0
        self.ult_evento = 0

    # ---- stato
    def attivo(self):
        t = time.time()
        return self.registrato and t >= self.sospeso_fino and t - self.ultimo_ok < 300

    def sospendi(self, secondi, motivo):
        self.sospeso_dal = time.time()
        self.sospeso_fino = self.sospeso_dal + secondi
        self.motivo = motivo
        self.guasto_dal = self.guasto_dal or time.time()
        log.warning("Webhook Netatmo sospesi per %d minuti: %s", secondi // 60, motivo)

    def stato(self):
        return {"attivo": self.attivo(), "motivo": "" if self.attivo() else self.motivo, "ricevuti": self.ricevuti,
                "rifiutati": self.rifiutati, "ultimo_evento": int(self.ult_evento) or None}

    def _cfg(self):
        return self.app.cfg.leggi()["netatmo"]

    def segreto(self):
        s = self._cfg().get("webhook_segreto") or ""
        if len(s) < 20:
            s = secrets.token_urlsafe(24)
            self.app.cfg.aggiorna(lambda raw: raw.setdefault("netatmo", {}).update(webhook_segreto=s))
        return s

    # ---- ricezione (chiamata dal server web)
    def ricevi(self, grezzo, firma):
        """Un messaggio di Netatmo. -> codice HTTP. Non solleva mai eccezioni."""
        try:
            corpo = json.loads(grezzo.decode("utf-8"))
            if not isinstance(corpo, dict):
                return 400
            if corpo.get("push_type") == "webhook_activation":    # messaggio di prova alla registrazione: senza dati
                return 200
            chiave = (self._cfg().get("client_secret") or "").encode()
            atteso = hmac.new(chiave, grezzo, hashlib.sha256).hexdigest()
            if not chiave or not firma or not hmac.compare_digest(atteso, firma.strip().lower()):
                self.rifiutati += 1
                return 401
            self.ricevuti += 1
            self.ult_evento = time.time()
            self.srv.applica_evento(corpo)
            return 200
        except (ValueError, UnicodeDecodeError):
            return 400
        except Exception:
            log.exception("webhook Netatmo: errore nel trattare un messaggio")
            return 200      # il messaggio e' arrivato: non serve che Netatmo lo ripeta

    # ---- registrazione
    def _api(self, metodo, corpo=None):
        code, js = self.app.token_nt.chiama(metodo, "/webhooks/v1/", corpo, come_json=True)
        if code >= 400:
            raise classifica("Netatmo", code, js)
        return js

    def _fuori(self, motivo, guasto=False):
        self.registrato = False
        self.motivo = motivo
        self.guasto_dal = (self.guasto_dal or time.time()) if guasto else None
        self._avviso()

    def _avviso(self):
        ev = self.app.eventi
        if self.guasto_dal and time.time() - self.guasto_dal > 600:
            ev.apri("nt_webhook", "I webhook Netatmo non funzionano (" + self.motivo + "): il pannello legge lo Smarther a intervalli, "
                    "come prima. Niente di grave.", "avviso")
        elif not self.guasto_dal:
            ev.chiudi("nt_webhook")

    def controlla(self):
        n = self._cfg()
        if not n.get("webhook_attivo", True):
            return self._fuori("spenti nelle impostazioni")
        base = indirizzo_pubblico(self.app.cfg.leggi())
        if not base:
            return self._fuori("manca generale.indirizzo_pubblico (https://...) in config.json")
        url = f"{base}/nt/{self.segreto()}"
        testo = json.dumps(self._api("GET"))
        if url not in testo:
            altri = re.findall(r"https?://[^\s\"'\\]+", testo)
            nostri = [u for u in altri if u.startswith(base + "/nt/")]
            if [u for u in altri if u not in nostri]:
                return self._fuori("su Netatmo c'e' gia' un altro webhook (non lo tocco)", guasto=True)
            if nostri:       # il nostro, ma con un segreto vecchio: Netatmo ne ammette uno solo per account
                self._api("DELETE")
            self._api("POST", {"url": url})
            if url not in json.dumps(self._api("GET")):
                return self._fuori("Netatmo non conferma la registrazione", guasto=True)
            log.info("Webhook Netatmo registrato")
        elif not self.registrato:   # primo controllo dopo l'avvio, o ritorno dopo un problema
            log.info("Webhook Netatmo: iscrizione già presente")
        self.registrato, self.ultimo_ok = True, time.time()
        if time.time() >= self.sospeso_fino:
            self.motivo, self.guasto_dal = "", None
        else:
            self.guasto_dal = self.guasto_dal or self.sospeso_dal
        self._avviso()

    partenza_s = 20      # lascia partire prima la lettura normale

    def lavoro(self):
        try:
            self.controlla()
        except ErroreConfig as e:
            self._fuori(str(e))
        except ErroreAPI as e:
            self._fuori("Netatmo non risponde (" + e.messaggio + ")", guasto=True)
        except Exception:
            log.exception("webhook Netatmo: errore nel controllo")
            self._fuori("errore interno", guasto=True)
        return 120           # attivo() vale 300 s dall'ultimo controllo: ogni 2 minuti basta e avanza


class ServizioNT(Raccoglitore):
    def __init__(self, app):
        super().__init__(app, "nt")
        self.ult_info = 0          # ultima lettura della modalita' della casa (homesdata)
        self.mem = None            # lo Smarther "in memoria": {"num": {serie: valore}, "stati": {serie: testo}}, dopo una lettura vera
        self.mem_lock = threading.Lock()
        self.ult_reale = 0         # ora dell'ultima lettura vera di homestatus
        self.seq = {"room": None, "mod": None}   # ultimo numero di sequenza visto negli eventi
        self.setp_chiave = (None, 0)             # (sequenza, orario d'inizio) dell'ultimo evento di setpoint applicato
        self.forza_reale = False
        self.divergenze = 0
        self._timer = None
        self.wh = WebhookNT(app, self)
        self.wh.fermo = self.fermo

    def start(self):
        super().start()
        if not self.app.demo:
            self.wh.start()

    def intervallo(self):
        return max(60, int(self.app.cfg.leggi()["generale"]["intervallo_netatmo_secondi"]))

    def _get(self, path, params=None):
        code, js = self.app.token_nt.chiama("GET", path + ("?" + urlencode(params) if params else ""))
        if code >= 400 or (isinstance(js, dict) and "error" in js):
            raise classifica("Netatmo", max(code, 400), js)
        return js

    def passo(self):
        cfg = self.app.cfg.leggi()["netatmo"]
        ts = int(time.time())
        # webhook attivi e lettura vera recente: si salva lo stato tenuto in memoria (aggiornato dagli eventi), senza chiamare Netatmo
        if (self.mem is not None and not self.forza_reale and self.wh.attivo() and ts - self.ult_reale < WH_LETTURA_REALE):
            return self._salva_da_memoria(ts)
        forzata, self.forza_reale = self.forza_reale, False
        home = cfg.get("home_id")
        if not home:
            homes = (self._get("/api/homesdata").get("body") or {}).get("homes") or []
            if not homes:
                raise ErroreConfig("Netatmo: nessuna casa trovata: al token mancano gli scope dello Smarther.")
            home = homes[0]["id"]
            self.app.cfg.aggiorna(lambda raw: raw.setdefault("netatmo", {}).update(home_id=home))
        js = self._get("/api/homestatus", {"home_id": home})
        ts = int(time.time())
        in_wh = self.wh.attivo()
        if ts - self.ult_info > (WH_LETTURA_REALE - 60 if in_wh else 120):  # la modalita' della casa (hg = spento) sta solo in homesdata
            self.ult_info = ts
            try:
                self.app.db.salva(estrai_netatmo_casa(self._get("/api/homesdata")), ts)
            except ErroreAPI:
                pass  # accessorio: se fallisce non e' un problema
        rec = estrai_netatmo(js, cfg.get("room_id"), ts)
        if not rec.num and not rec.stati:
            raise ErroreAPI("richiesta", 200, "Netatmo: risposta senza dati dello Smarther")
        cambiati = self.app.db.salva(rec, ts)
        self._sincronizza(rec, js, ts, in_wh and not forzata)   # la lettura di conferma non conta come 'divergenza'
        return cambiati

    # ---- stato in memoria
    def _sincronizza(self, rec, js, ts, in_wh):
        """Dopo una lettura vera: confronta con la memoria (se i webhook erano attivi) e la rimette a zero."""
        nuovo = {"num": {s: v for s, _t, v, _l in rec.num}, "stati": dict(rec.stati)}
        with self.mem_lock:
            if in_wh and self.mem is not None and time.time() - self.wh.ult_evento > 30:
                mem = self.mem["num"]
                diverso = [s for s, v in nuovo["num"].items() if s != "casa.wifi"
                           and (mem.get(s) is None or abs(mem[s] - v) > (0.5 if s == "casa.umidita" else 0.05))]
                if self.mem["stati"].get("casa.modo") != nuovo["stati"].get("casa.modo"):
                    diverso.append("casa.modo")
                self.divergenze = self.divergenze + 1 if diverso else 0
                if diverso:
                    log.warning("Webhook Netatmo: la lettura vera non coincide con gli eventi (%s)", ", ".join(diverso))
                if self.divergenze >= 2:
                    self.divergenze = 0
                    self.wh.sospendi(3600, "i dati dei webhook non coincidevano con la lettura vera")
            self.mem, self.ult_reale = nuovo, ts
            home = (js.get("body") or {}).get("home") or {}
            st = next((r.get("therm_setpoint_start_time") for r in home.get("rooms") or []
                       if str(r.get("id")) == str(nuovo["stati"].get("info.nt.stanza_id"))), None)
            if isinstance(st, int) and (self.setp_chiave[1] or 0) < st:
                self.setp_chiave = (self.setp_chiave[0], st)

    def _salva_da_memoria(self, ts):
        rec = Rec()
        with self.mem_lock:
            for s, v in self.mem["num"].items():
                rec.agg_num(s, ts, v, s in WH_LENTE)
            for k in ("casa.modo", "casa.raggiungibile"):
                if k in self.mem["stati"]:
                    rec.stati[k] = self.mem["stati"][k]
        return self.app.db.salva(rec, ts)

    @staticmethod
    def _ordine(seq, inizio, cur):
        """Confronta un evento di setpoint con l'ultimo applicato: 'nuovo', 'vecchio', 'uguale' o 'conflitto'
        (sequenza e orario d'inizio che non si accordano). cur = (sequenza, orario d'inizio)."""
        cs, ci = cur
        if seq is not None and cs is not None and seq != cs:
            if seq > cs:
                return "nuovo"
            return "conflitto" if (inizio is not None and ci is not None and inizio > ci) else "vecchio"
        if inizio is None or ci is None:
            return "uguale" if seq is not None and seq == cs else "nuovo"
        return "nuovo" if inizio > ci else "vecchio" if inizio < ci else "uguale"

    def _evento_stanza(self, r, cambia, rec):
        """La stanza dello Smarther in un evento. -> True se due setpoint non si possono ordinare."""
        stati, num, ambiguo = self.mem["stati"], self.mem["num"], False
        seq = r.get("sequence_id") if isinstance(r.get("sequence_id"), int) else None
        vecchio = seq is not None and self.seq["room"] is not None and seq < self.seq["room"]
        if not vecchio:
            cambia("casa.temperatura", r.get("therm_measured_temperature"))
            cambia("casa.umidita", r.get("humidity"))
        if "therm_setpoint_temperature" in r or "therm_setpoint_mode" in r:
            inizio = r.get("therm_setpoint_start_time")
            inizio = inizio if isinstance(inizio, int) else None
            ordine = self._ordine(seq, inizio, self.setp_chiave) if (seq is not None or inizio is not None) else "nuovo"
            if ordine != "vecchio":
                nuovo_sp = _num(r.get("therm_setpoint_temperature"))
                if ordine == "conflitto" or (ordine == "uguale" and nuovo_sp is not None and num.get("casa.setpoint") not in (None, nuovo_sp)):
                    ambiguo = True
                cambia("casa.setpoint", nuovo_sp)
                modo = r.get("therm_setpoint_mode")
                if modo and stati.get("casa.modo") != str(modo):
                    stati["casa.modo"] = rec.stati["casa.modo"] = str(modo)
                if ordine != "uguale" or self.setp_chiave == (None, 0):
                    self.setp_chiave = (seq if seq is not None else self.setp_chiave[0], inizio if inizio is not None else self.setp_chiave[1])
        if seq is not None and (self.seq["room"] is None or seq > self.seq["room"]):
            self.seq["room"] = seq
        return ambiguo

    def _evento_modulo(self, m, cambia):
        seq = m.get("sequence_id") if isinstance(m.get("sequence_id"), int) else None
        if seq is not None and self.seq["mod"] is not None and seq < self.seq["mod"]:
            return
        if "boiler_status" in m:
            cambia("casa.richiesta_calore", 1.0 if m["boiler_status"] else 0.0)
        cambia("casa.wifi", m.get("wifi_strength"))
        if seq is not None:
            self.seq["mod"] = seq

    def applica_evento(self, corpo, ts=None):
        """Un evento dei webhook: aggiorna la memoria, scrive subito sul database i valori cambiati e avvisa le pagine aperte.
        Eventi piu' vecchi di quello gia' visto (arrivano a volte alla rovescia) si ignorano. Due eventi di setpoint che non
        si riescono a ordinare (stessa sequenza e stesso secondo d'inizio, valori diversi: due tocchi rapidi sull'app)
        si applicano nell'ordine d'arrivo e, una volta sola, poco dopo si rilegge Netatmo per sapere chi ha ragione."""
        ts = ts or int(time.time())
        home = (corpo.get("extra_params") or {}).get("home")
        if not isinstance(home, dict):
            return []
        rec, ambiguo = Rec(), False
        with self.mem_lock:
            if self.mem is None:
                return []           # nessuna lettura vera ancora: si parte da quella
            num, stati = self.mem["num"], self.mem["stati"]
            rid, mid = stati.get("info.nt.stanza_id"), stati.get("info.nt.id")

            def cambia(serie, val):
                val = _num(val)
                if val is not None and num.get(serie) != val:
                    num[serie] = val
                    rec.agg_num(serie, ts, val, serie in WH_LENTE)

            for r in home.get("rooms") or []:
                if isinstance(r, dict) and (not rid or str(r.get("id")) == str(rid)):
                    ambiguo |= self._evento_stanza(r, cambia, rec)
            for m in home.get("modules") or []:
                if isinstance(m, dict) and (m.get("id") == mid if mid else m.get("type") == "BNS"):
                    self._evento_modulo(m, cambia)
        cambiati = self.app.db.salva(rec, ts) if (rec.num or rec.stati) else []
        if cambiati:
            self.app.notifica(cambiati)
        if ambiguo:
            self._pianifica_lettura(WH_ATTESA_CONFERMA)
        return cambiati

    def _pianifica_lettura(self, secondi):
        with self.mem_lock:
            if self._timer is not None:
                return          # una lettura e' gia' in programma: basta quella
            self._timer = threading.Timer(secondi, self._lettura_forzata)
            self._timer.daemon = True
            self._timer.start()

    def _lettura_forzata(self):
        self._timer = None
        self.forza_reale = True
        self.sveglia.set()
#@@PARTE fonte_esp32@@
FONTI['esp32'] = {'nome': 'ESP32',
 'ritardata': False,
 'sigla': 'esp',
 'etichetta_lettura': 'server MQTT',
 'attese': ['acs.temperatura',
            'risc.acqua',
            'pot.watt',
            'en.totale_wh',
            'ciclo.freq_compressore',
            'ciclo.mandata',
            'ciclo.ritorno',
            'ciclo.portata',
            'ciclo.esterna',
            'en.calore_wh',
            'risc.mandata_obiettivo'],
 '_nota_tempi': 'Da confermare coi dati veri.',
 'tempi': {'passo': 60, 'campione': 10, 'buco': 300, 'intervallo': 60},
 '_nota_codici': 'Codice NASA -> serie del pannello (valore = grezzo, con segno a 16 bit se «segno», per «scala»; '
                 'sopra «massimo» si scarta). Le serie bus.* si salvano per lo storico, il pannello non le usa ancora. '
                 "Da confermare coi dati veri: scale, 0x8416 (o 0x8414) per l'energia, 0x427F (o 0x4247) per la "
                 'mandata obiettivo.',
 'indirizzi': ['00', '10', '20'],
 'battito': 'FFFD',
 'muto_dopo': 300,
 'memoria_minima': 20000,
 'argomenti': {'stato': 'pdc/stato', 'dati': 'pdc/dati', 'testi': 'pdc/testi/#'},
 '_nota_testi': "Codici a struttura: testo della pompa. Formato mai visto: se non e' testo leggibile resta in "
                'esadecimale.',
 'testi': {'0607': 'info.pdc.seriale',
           '0608': 'info.pdc.micom',
           '060C': 'info.pdc.eeprom',
           '061A': 'info.pdc.prodotto',
           '061F': 'info.pdc.nome_modello'},
 'comando': 'mosquitto_sub',
 'attesa_avvio': 2,
 'codici': {'4237': {'serie': ['acs.temperatura', 'ciclo.acs_ciclo'], 'scala': 0.1, 'segno': True},
            '4235': {'serie': 'acs.setpoint', 'scala': 0.1, 'segno': True},
            '4238': {'serie': ['ciclo.mandata', 'risc.acqua'], 'scala': 0.1, 'segno': True},
            '4247': {'serie': 'risc.setpoint', 'scala': 0.1, 'segno': True},
            '4205': {'serie': 'ciclo.evap_ingresso', 'scala': 0.1, 'segno': True},
            '4206': {'serie': 'ciclo.evap_uscita', 'scala': 0.1, 'segno': True},
            '4236': {'serie': 'ciclo.ritorno', 'scala': 0.1, 'segno': True},
            '42E9': {'serie': 'ciclo.portata', 'scala': 0.1},
            '40C4': {'serie': 'ciclo.vel_pompa'},
            '427F': {'serie': 'risc.mandata_obiettivo', 'scala': 0.1, 'segno': True},
            '8204': {'serie': 'ciclo.esterna', 'scala': 0.1, 'segno': True},
            '8238': {'serie': 'ciclo.freq_compressore'},
            '8237': {'serie': 'ciclo.freq_target'},
            '820A': {'serie': 'ciclo.scarico', 'scala': 0.1, 'segno': True},
            '821A': {'serie': 'ciclo.aspirazione', 'scala': 0.1, 'segno': True},
            '82A0': {'serie': 'ciclo.evaporazione', 'scala': 0.1, 'segno': True},
            '8415': {'serie': 'pot.watt'},
            '8416': {'serie': 'en.totale_wh'},
            '4427': {'serie': 'en.calore_wh'},
            '4000': {'serie': 'risc.acceso', 'valori': {'0': 'off', '1': 'on'}},
            '4065': {'serie': 'pdc.acceso', 'valori': {'0': 'off', '1': 'on'}},
            '402E': {'serie': 'pdc.sbrinamento', 'valori': {'0': 'off', '1': 'on'}},
            '4087': {'serie': 'pdc.resistenza', 'valori': {'0': 'off', '1': 'on'}},
            '4067': {'serie': 'pdc.valvola', 'valori': {'0': 'room', '1': 'tank'}},
            '4001': {'serie': 'risc.modo', 'valori': {'0': 'auto', '1': 'cool', '2': 'dry', '3': 'wind', '4': 'heat'}},
            '4066': {'serie': 'pdc.modo', 'valori': {'0': 'eco', '1': 'std', '2': 'power', '3': 'force'}},
            '406F': {'serie': 'pdc.riferimento_temp', 'valori': {'0': 'indoor', '1': 'water'}},
            '8235': {'serie': 'pdc.errore', 'valori': {}},
            '42D8': {'serie': 'bus.acqua_uscita_zona1', 'scala': 0.1, 'segno': True},
            '42D9': {'serie': 'bus.acqua_uscita_zona2', 'scala': 0.1, 'segno': True},
            '42D4': {'serie': 'bus.ambiente_zona2', 'scala': 0.1, 'segno': True},
            '42D7': {'serie': 'bus.mandata_impostata_zona2', 'scala': 0.1, 'segno': True},
            '4201': {'serie': 'bus.zona1_richiesta', 'scala': 0.1, 'segno': True},
            '42D6': {'serie': 'bus.zona2_richiesta', 'scala': 0.1, 'segno': True},
            '4248': {'serie': 'bus.curva_4248', 'scala': 0.1, 'segno': True},
            '4203': {'serie': 'bus.ambiente', 'scala': 0.1, 'segno': True},
            '4202': {'serie': 'bus.acs_fino_a', 'scala': 0.1, 'segno': True},
            '4204': {'serie': 'bus.acqua_uscita_tw2', 'scala': 0.1, 'segno': True},
            '8280': {'serie': 'bus.compressore_testa', 'scala': 0.1, 'segno': True},
            '8210': {'serie': 'bus.compressore_olio', 'scala': 0.1, 'segno': True},
            '82DF': {'serie': 'bus.esterna_acqua_ingresso', 'scala': 0.1, 'segno': True},
            '82E0': {'serie': 'bus.esterna_acqua_uscita', 'scala': 0.1, 'segno': True},
            '8218': {'serie': 'bus.scambiatore_esterno_uscita', 'scala': 0.1, 'segno': True},
            '829F': {'serie': 'bus.condensazione', 'scala': 0.1, 'segno': True},
            '4426': {'serie': 'bus.calore_minuto', 'segno': True},
            '8206': {'serie': 'bus.alta_pressione', 'scala': 9.80665},
            '8208': {'serie': 'bus.bassa_pressione', 'scala': 9.80665},
            '8413': {'serie': 'bus.consumo_ora'},
            '8414': {'serie': 'bus.energia_totale_8414'},
            '4284': {'serie': 'bus.consumo_interna'},
            '4211': {'serie': 'bus.capacita_richiesta', 'scala': 0.11627906976744186, 'massimo': 32766},
            '4212': {'serie': 'bus.capacita_assoluta', 'scala': 0.11627906976744186, 'massimo': 32766},
            '24FC': {'serie': 'bus.tensione'},
            '8217': {'serie': 'bus.corrente', 'scala': 0.1},
            '823D': {'serie': 'bus.ventilatore'},
            '8229': {'serie': 'bus.valvola_espansione'},
            '8405': {'serie': 'bus.compressore_ore'},
            '4424': {'serie': 'bus.accensione_ore', 'scala': 0.016666666666666666},
            '4028': {'serie': 'bus.termo_on', 'valori': {'0': 'off', '1': 'on'}},
            '406C': {'serie': 'bus.resistenza_backup', 'valori': {'0': 'off', '1': 'on'}},
            '406E': {'serie': 'bus.silenzioso', 'valori': {'0': 'off', '1': 'on'}},
            '4046': {'serie': 'bus.silenzioso_interna', 'valori': {'0': 'off', '1': 'on'}},
            '4119': {'serie': 'bus.zona1_accesa', 'valori': {'0': 'off', '1': 'on'}},
            '411E': {'serie': 'bus.zona2_accesa', 'valori': {'0': 'off', '1': 'on'}},
            '406A': {'serie': 'bus.termostato_zona2', 'valori': {'0': 'off', '1': 'on'}},
            '4069': {'serie': 'bus.richiesta_calore', 'valori': {'0': 'off', '1': 'on'}},
            '4089': {'serie': 'bus.pompa_acqua', 'valori': {'0': 'off', '1': 'on'}},
            '80D7': {'serie': 'bus.riscaldatore_scambiatore', 'valori': {'0': 'off', '1': 'on'}},
            '803B': {'serie': 'bus.flussostato', 'valori': {'0': 'off', '1': 'on'}},
            '801A': {'serie': 'bus.valvola_4_vie', 'valori': {'0': 'off', '1': 'on'}},
            '8013': {'serie': 'bus.riscaldatore_carter', 'valori': {'0': 'off', '1': 'on'}},
            '8016': {'serie': 'bus.riscaldatore_accumulatore', 'valori': {'0': 'off', '1': 'on'}},
            '80AF': {'serie': 'bus.riscaldatore_base', 'valori': {'0': 'off', '1': 'on'}},
            '8010': {'serie': 'bus.compressore_acceso', 'valori': {'0': 'off', '1': 'on'}},
            '4002': {'serie': 'bus.modo_reale', 'valori': {}},
            '8247': {'serie': 'bus.sbrinamento_fase', 'valori': {}},
            '8248': {'serie': 'bus.avvio_sicurezza', 'valori': {}},
            '8001': {'serie': 'bus.esterna_funzionamento', 'valori': {}},
            '8003': {'serie': 'bus.esterna_attivita', 'valori': {}},
            '8061': {'serie': 'bus.esterna_sbrinamento', 'valori': {}},
            'FFFF': {'serie': 'diag.esp_avvio'},
            'FFFE': {'serie': 'diag.esp_memoria'},
            'FFFD': {'serie': 'diag.esp_bus'},
            'FFFA': {'serie': 'diag.esp_attesa'},
            'FFFB': {'serie': 'diag.esp_persi'},
            'FFFC': {'serie': 'diag.esp_wifi', 'segno': True},
            '4093': {'serie': 'fsv.2041'},
            '4094': {'serie': 'fsv.2081'},
            '4095': {'serie': 'fsv.2091'},
            '4096': {'serie': 'fsv.2092'},
            '4097': {'serie': 'fsv.3011'},
            '4098': {'serie': 'fsv.3031'},
            '4099': {'serie': 'fsv.3041'},
            '409A': {'serie': 'fsv.3042'},
            '409B': {'serie': 'fsv.3051'},
            '409C': {'serie': 'fsv.3061'},
            '409D': {'serie': 'fsv.3071'},
            '409E': {'serie': 'fsv.4011'},
            '409F': {'serie': 'fsv.4021'},
            '40A0': {'serie': 'fsv.4022'},
            '40A1': {'serie': 'fsv.4023'},
            '40A2': {'serie': 'fsv.4031'},
            '40A3': {'serie': 'fsv.4032'},
            '40A4': {'serie': 'fsv.5041'},
            '40A5': {'serie': 'fsv.5042'},
            '40A6': {'serie': 'fsv.5043'},
            '40A7': {'serie': 'fsv.5051'},
            '40B4': {'serie': 'fsv.5061'},
            '40C0': {'serie': 'fsv.4041'},
            '40C1': {'serie': 'fsv.4044'},
            '40C2': {'serie': 'fsv.4051'},
            '40C3': {'serie': 'fsv.4053'},
            '411A': {'serie': 'fsv.4061'},
            '411B': {'serie': 'fsv.5081'},
            '411C': {'serie': 'fsv.5091'},
            '411D': {'serie': 'fsv.5094'},
            '4127': {'serie': 'fsv.2093'},
            '4128': {'serie': 'fsv.5022'},
            '424A': {'serie': 'fsv.1011', 'scala': 0.1, 'segno': True},
            '424B': {'serie': 'fsv.1012', 'scala': 0.1, 'segno': True},
            '424C': {'serie': 'fsv.1021', 'scala': 0.1, 'segno': True},
            '424D': {'serie': 'fsv.1022', 'scala': 0.1, 'segno': True},
            '424E': {'serie': 'fsv.1031', 'scala': 0.1, 'segno': True},
            '424F': {'serie': 'fsv.1032', 'scala': 0.1, 'segno': True},
            '4250': {'serie': 'fsv.1041', 'scala': 0.1, 'segno': True},
            '4251': {'serie': 'fsv.1042', 'scala': 0.1, 'segno': True},
            '4252': {'serie': 'fsv.1051', 'scala': 0.1, 'segno': True},
            '4253': {'serie': 'fsv.1052', 'scala': 0.1, 'segno': True},
            '4254': {'serie': 'fsv.2011', 'scala': 0.1, 'segno': True},
            '4255': {'serie': 'fsv.2012', 'scala': 0.1, 'segno': True},
            '4256': {'serie': 'fsv.2021', 'scala': 0.1, 'segno': True},
            '4257': {'serie': 'fsv.2022', 'scala': 0.1, 'segno': True},
            '4258': {'serie': 'fsv.2031', 'scala': 0.1, 'segno': True},
            '4259': {'serie': 'fsv.2032', 'scala': 0.1, 'segno': True},
            '425A': {'serie': 'fsv.2051', 'scala': 0.1, 'segno': True},
            '425B': {'serie': 'fsv.2052', 'scala': 0.1, 'segno': True},
            '425C': {'serie': 'fsv.2061', 'scala': 0.1, 'segno': True},
            '425D': {'serie': 'fsv.2062', 'scala': 0.1, 'segno': True},
            '425E': {'serie': 'fsv.2071', 'scala': 0.1, 'segno': True},
            '425F': {'serie': 'fsv.2072', 'scala': 0.1, 'segno': True},
            '4260': {'serie': 'fsv.3021', 'scala': 0.1, 'segno': True},
            '4261': {'serie': 'fsv.3022', 'scala': 0.1, 'segno': True},
            '4262': {'serie': 'fsv.3023', 'scala': 0.1, 'segno': True},
            '4263': {'serie': 'fsv.3024'},
            '4264': {'serie': 'fsv.3025'},
            '4265': {'serie': 'fsv.3026', 'scala': 0.016666666666666666, 'segno': True},
            '4266': {'serie': 'fsv.3032'},
            '4267': {'serie': 'fsv.3033', 'scala': 0.1, 'segno': True},
            '4269': {'serie': 'fsv.3043'},
            '426A': {'serie': 'fsv.3044', 'scala': 0.1, 'segno': True},
            '426B': {'serie': 'fsv.3045'},
            '426C': {'serie': 'fsv.3052'},
            '426D': {'serie': 'fsv.4012', 'scala': 0.1, 'segno': True},
            '426E': {'serie': 'fsv.4013', 'scala': 0.1, 'segno': True},
            '4270': {'serie': 'fsv.4024', 'scala': 0.1, 'segno': True},
            '4271': {'serie': 'fsv.4025', 'scala': 0.1, 'segno': True},
            '4272': {'serie': 'fsv.4033', 'scala': 0.1, 'segno': True},
            '4273': {'serie': 'fsv.5011', 'scala': 0.1, 'segno': True},
            '4274': {'serie': 'fsv.5012', 'scala': 0.1, 'segno': True},
            '4275': {'serie': 'fsv.5013', 'scala': 0.1, 'segno': True},
            '4276': {'serie': 'fsv.5014', 'scala': 0.1, 'segno': True},
            '4277': {'serie': 'fsv.5015', 'scala': 0.1, 'segno': True},
            '4278': {'serie': 'fsv.5016', 'scala': 0.1, 'segno': True},
            '4279': {'serie': 'fsv.5017', 'scala': 0.1, 'segno': True},
            '427A': {'serie': 'fsv.5018', 'scala': 0.1, 'segno': True},
            '427B': {'serie': 'fsv.5019', 'scala': 0.1, 'segno': True},
            '427C': {'serie': 'fsv.5021', 'scala': 0.1, 'segno': True},
            '427D': {'serie': 'fsv.5031'},
            '427E': {'serie': 'fsv.5032'},
            '4286': {'serie': 'fsv.4042', 'scala': 0.1, 'segno': True},
            '4287': {'serie': 'fsv.4043', 'scala': 0.1, 'segno': True},
            '4288': {'serie': 'fsv.4045'},
            '4289': {'serie': 'fsv.4046'},
            '428A': {'serie': 'fsv.4052', 'scala': 0.1, 'segno': True},
            '42CE': {'serie': 'fsv.3046', 'scala': 0.016666666666666666, 'segno': True},
            '42DB': {'serie': 'fsv.5082', 'scala': 0.1, 'segno': True},
            '42DC': {'serie': 'fsv.5083', 'scala': 0.1, 'segno': True},
            '42DD': {'serie': 'fsv.5092', 'scala': 0.1, 'segno': True},
            '42DE': {'serie': 'fsv.5093', 'scala': 0.1, 'segno': True},
            '42ED': {'serie': 'fsv.3081'},
            '42EE': {'serie': 'fsv.3082'},
            '42EF': {'serie': 'fsv.3083'},
            '42F0': {'serie': 'fsv.5023', 'scala': 0.1, 'segno': True}},
 'config': {'esp32': {'host': '127.0.0.1', 'porta': 1883, 'utente': 'pdc', 'password': '', 'diario': True}},
 'avvisi': {'esp_conn_rete': 'Collegamento al server MQTT',
            'esp_conn_auth': 'Accesso al server MQTT',
            'esp_config': 'Configurazione ESP32',
            'esp_script': 'Script (lettura ESP32)',
            'esp_offline': 'ESP32 non collegato',
            'esp_muto': "La pompa non parla con l'ESP32"},
 'avvisi_brevi': {'esp_offline': 'ESP32 non collegato',
                  'esp_muto': "La pompa non risponde all'ESP32",
                  'esp_conn_rete': 'Server MQTT non raggiungibile'},
 'spiegano_silenzio': ['esp_offline', 'esp_muto'],
 'impostazioni': [{'id': 'collegamenti',
                   'tab': 'collegamenti',
                   'titolo': 'ESP32 (pompa di calore)',
                   'nota': "L'ESP32 manda i dati a un server MQTT (Mosquitto); il pannello li legge da li'.",
                   'campi': [{'chiave': 'esp32.host',
                              'tipo': 'testo',
                              'et': 'Indirizzo del server MQTT',
                              'aiuto': '127.0.0.1 se sta sullo stesso computer del pannello.'},
                             {'chiave': 'esp32.porta',
                              'tipo': 'int',
                              'et': 'Porta',
                              'aiuto': '',
                              'min': 1,
                              'max': 65535},
                             {'chiave': 'esp32.utente', 'tipo': 'testo', 'et': 'Utente MQTT', 'aiuto': ''},
                             {'chiave': 'esp32.password', 'tipo': 'segreto', 'et': 'Password MQTT', 'aiuto': ''},
                             {'chiave': 'esp32.diario',
                              'tipo': 'bool',
                              'et': 'Diario dettagliato',
                              'aiuto': "Scrive nel Registro tutto ciò che di strano arriva dall'ESP32. Serve nei primi "
                                       'giorni.'}]}],
 'dispositivi': {'sotto': 'Samsung EHS · via ESP32',
                 'solo_con_dato': True,
                 'altre': {'info.pdc.prodotto': 'Nome del prodotto',
                           'info.pdc.nome_modello': 'Nome del modello',
                           'info.pdc.micom': 'Codice software unità esterna',
                           'info.pdc.eeprom': 'Codice EEPROM unità esterna'}}}
# ==========================================================================
# FONTE ESP32: la pompa letta dal suo bus da un ESP32, che manda i valori a un server MQTT (conf.json)
# ==========================================================================
# L'ESP manda righe «ora,dispositivo,codice,valore» (valori grezzi), solo quando un valore cambia; in piu' un «battito» al
# minuto finche' la pompa parla. A ogni battito il pannello riscrive i valori fermi, sennò sembrerebbero dati mancanti.
# Il protocollo MQTT lo parla mosquitto_sub: sessione persistente, cosi' il server tiene i messaggi mentre il pannello e' fermo.
# shortcut: mosquitto_sub conferma il messaggio appena lo riceve, quindi un riavvio del pannello mentre smaltisce gli
# arretrati ne puo' perdere qualcuno; se succede, client MQTT interno che conferma solo dopo il salvataggio.

import atexit
import subprocess

ESP = FONTI["esp32"]
ARRETRATO = 300              # una riga piu' vecchia di cosi' e' un arretrato
MESSAGGI_PER_PASSO = 50      # oltre, si va al giro dopo (il pannello resta reattivo mentre smaltisce gli arretrati)
FUTURO = 120                 # tolleranza fra l'orologio dell'ESP e quello del pannello
WIFI_DEBOLE = -75            # dBm
_SERIE_ESP = [s for c in ESP["codici"].values() for s in ([c["serie"]] if isinstance(c["serie"], str) else c["serie"])
              if not s.startswith("diag.")]


def esp_converti(codice, grezzo):
    """(serie, valore) per ogni serie del codice: valore e' un numero, oppure un testo per gli stati e le FSV."""
    c = ESP["codici"].get(codice)
    if not c or grezzo > c.get("massimo", grezzo):
        return []
    v = grezzo - 65536 if c.get("segno") and 32767 < grezzo <= 65535 else grezzo
    v = round(v * c.get("scala", 1), 3)
    serie = [c["serie"]] if isinstance(c["serie"], str) else c["serie"]
    if "valori" in c:
        return [(s, c["valori"].get(str(grezzo), str(grezzo))) for s in serie]
    return [(s, f"{v:g}" if s.startswith("fsv.") else float(v)) for s in serie]


def esp_righe(testo, scarta=lambda motivo, riga: None):
    """Le righe valide di un messaggio dati: [(ora, dispositivo, codice, valore grezzo)]; le altre vanno a `scarta`."""
    out = []
    for riga in testo.splitlines():
        try:
            ora, dispositivo, codice, valore = riga.split(",")
            ora, valore = int(ora), int(valore)
        except ValueError:
            scarta("riga non leggibile", riga)
            continue
        if ora < 1_000_000_000:
            scarta("riga senza orario (ESP mai sincronizzato)", riga)
        elif dispositivo not in ESP["indirizzi"]:
            scarta(f"dispositivo sconosciuto {dispositivo}", riga)
        else:
            out.append((ora, dispositivo, codice, valore))
    return out


def _quando(ts):
    return datetime.fromtimestamp(ts).strftime("%d/%m %H:%M:%S")


class Diario:
    """Le righe «ESP32 diario» del registro: di ogni caso la prima subito, le ripetizioni contate e riassunte ogni ora."""

    def __init__(self):
        self.acceso, self.casi, self.dal = True, {}, time.time()

    def nota(self, caso, dettaglio=""):
        if not self.acceso:
            return
        if caso in self.casi:
            self.casi[caso] = [self.casi[caso][0] + 1, dettaglio]
        else:
            self.casi[caso] = [0, dettaglio]
            log.info("ESP32 diario: %s%s", caso, f": {dettaglio}" if dettaglio else "")

    def riassunto(self):
        if time.time() - self.dal < 3600:
            return
        for caso, (volte, ultimo) in self.casi.items():
            if volte:
                log.info("ESP32 diario: %s: altre %d volte nell'ultima ora%s", caso, volte, f" (ultima: {ultimo})" if ultimo else "")
        self.casi, self.dal = {}, time.time()


def esp_testo(esadecimale):
    """Il testo di un messaggio a struttura: caratteri leggibili senza riempitivi, altrimenti i byte come sono."""
    try:
        grezzo = bytes.fromhex(esadecimale)
    except ValueError:
        return ""
    pulito = grezzo.strip(b"\x00\xff ")
    return pulito.decode("ascii") if pulito and all(32 <= b < 127 for b in pulito) else grezzo.hex().upper()


class ServizioESP(Raccoglitore):
    def __init__(self, app):
        super().__init__(app, ESP["sigla"])
        self.proc, self.errori_proc = None, ""
        self.coda = queue.Queue(maxsize=2000)
        self.arretrati, self.giro = 0, None      # giro: [prima ora, ultima ora, ritardo massimo, inizio] degli arretrati
        self.avviato = None
        self.diario = Diario()
        atexit.register(lambda: self.proc and self.proc.kill())
        self.viste, self.unita = {}, {}          # (codice, dispositivo) -> ultima (ora, valore); codice -> dispositivi che lo mandano
        self.ultima_ora, self.ultimo_battito = 0, None

    def intervallo(self):
        return 1 if not self.coda.empty() else 5

    # ----- collegamento -----
    def _apri(self):
        c = self.app.cfg.leggi()["esp32"]
        cartella = self.app.base / "dati" / "mqtt"
        cartella.mkdir(parents=True, exist_ok=True)
        opzioni = cartella / "mosquitto_sub"     # la password sta in un file riservato, non nella riga di comando
        opzioni.touch(mode=0o600)
        opzioni.write_text(f"-u {c['utente']}\n-P {c['password']}\n" if c["password"] else "", encoding="utf-8")
        comando = [ESP["comando"], "-h", str(c["host"]), "-p", str(c["porta"]), "-i", "pdcpannello", "-c", "-q", "1", "-F", "%t %x"]
        for argomento in ESP["argomenti"].values():
            comando += ["-t", argomento]
        try:
            self.proc = subprocess.Popen(comando, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                         env=dict(os.environ, XDG_CONFIG_HOME=str(cartella)))
        except OSError as e:
            raise ErroreConfig(f"Non trovo {ESP['comando']} (pacchetto mosquitto-clients): {e}") from e
        self.avviato, self.errori_proc = time.time(), ""
        errori = threading.Thread(target=self._leggi_errori, args=(self.proc,), daemon=True, name="mqtt-errori")
        errori.start()     # se nessuno li legge, mosquitto_sub si blocca quando il tubo e' pieno
        try:
            self.proc.wait(timeout=ESP["attesa_avvio"])     # accesso rifiutato o server spento: esce subito
        except subprocess.TimeoutExpired:
            self.diario.nota("collegato al server MQTT", f"{c['host']}:{c['porta']}")
            threading.Thread(target=self._leggi, args=(self.proc,), daemon=True, name="mqtt").start()
        else:
            self._leggi(self.proc)
            errori.join(2)
            self._caduto()

    def _leggi(self, proc):
        for riga in proc.stdout:
            self.coda.put(riga)

    def _leggi_errori(self, proc):
        for riga in proc.stderr:
            self.errori_proc = (self.errori_proc + "\n" + riga).strip()[-200:]

    def _caduto(self):
        motivo, self.proc = self.errori_proc or f"uscito con codice {self.proc.returncode}", None
        tipo = "auth" if "not authorised" in motivo.lower() or "password" in motivo.lower() else "rete"
        raise ErroreAPI(tipo, 0, f"Server MQTT{' non raggiungibile' if tipo == 'rete' else ''}: {motivo}")     # mosquitto_sub a server spento dice solo «Bad file descriptor»

    def _controlla_collegamento(self):
        if self.proc is None:
            self._apri()
        elif self.proc.poll() is not None and self.coda.empty():
            self._caduto()

    # ----- dati -----
    def passo(self):
        self._controlla_collegamento()
        cambiati, prima = [], self.arretrati
        self.diario.acceso = self.app.cfg.leggi()["esp32"]["diario"]
        if self.coda.full():
            self.diario.nota("coda dei messaggi piena: il pannello non sta dietro al server")
        for _ in range(MESSAGGI_PER_PASSO):
            try:
                argomento, _, esadecimale = self.coda.get_nowait().strip().partition(" ")
                testo = bytes.fromhex(esadecimale).decode("utf-8", "replace")
            except queue.Empty:
                break
            except ValueError:
                self.diario.nota("messaggio non decodificabile")
                continue
            if argomento == ESP["argomenti"]["stato"]:
                cambiati += self._stato_esp(testo.strip())
            elif argomento == ESP["argomenti"]["dati"]:
                cambiati += self._dati(testo)
            elif argomento.startswith(ESP["argomenti"]["testi"].rstrip("#")):
                cambiati += self._testo(argomento.rsplit("/", 1)[1], testo.strip())
        self._controlla_muto()
        if self.arretrati and self.arretrati == prima and self.coda.empty():     # smaltiti: una riga sola
            dal, al, ritardo, inizio = self.giro
            log.info("ESP32: recuperati %d valori arretrati (dal %s al %s, in ritardo fino a %d min, arrivati in %d s)",
                     self.arretrati, _quando(dal), _quando(al), ritardo // 60, time.time() - inizio)
            self.arretrati, self.giro = 0, None
        self.diario.riassunto()
        return cambiati

    def _stato_esp(self, stato):
        if stato not in ("online", "offline"):
            self.diario.nota("stato imprevisto", stato[:80])
            return []
        prima = self.app.db.ultimi_dict().get("pdc.salute")
        if not prima or prima[3] != stato:
            log.info("ESP32: %s", "collegato" if stato == "online" else "non collegato")
        if prima and prima[3] == "offline" and stato == "online":
            self.diario.nota("ESP di nuovo collegato", f"era scollegato da {int(time.time() - prima[1]) // 60} min")
        rec = Rec()
        rec.stati["pdc.salute"] = stato
        if stato == "offline":
            self.app.eventi.apri("esp_offline", "L'ESP32 non e' collegato (corrente, Wi-Fi o rete di casa).", "errore")
        else:
            self.app.eventi.chiudi("esp_offline")
        return self.app.db.salva(rec, int(time.time()))

    def _testo(self, codice, esadecimale):
        serie, v = ESP["testi"].get(codice), esp_testo(esadecimale)
        if not serie or not v:
            self.diario.nota(f"testo della pompa con codice sconosciuto o vuoto ({codice})", esadecimale[:80])
            return []
        if v == esadecimale.strip().upper():
            self.diario.nota(f"testo della pompa non leggibile ({codice})", v[:80])
        rec = Rec()
        rec.stati[serie] = v
        cambiati = self.app.db.salva(rec, int(time.time()))
        if cambiati:
            log.info("ESP32: la pompa comunica %s = %s (codice %s, byte %s)", serie, v, codice, esadecimale)
        return cambiati

    def _dati(self, testo):
        """Un messaggio: le righe si salvano istante per istante, col loro orario (anche quelle arretrate)."""
        istanti = {}
        righe = esp_righe(testo, self.diario.nota)
        if not righe:
            self.diario.nota("messaggio dati senza righe valide", testo[:80])
        for ora, dispositivo, codice, grezzo in righe:
            istanti.setdefault(ora, []).append((codice, grezzo))
            self._controlla_riga(ora, dispositivo, codice, grezzo)
        cambiati = []
        for ora in sorted(istanti):
            rec, battito = Rec(), False
            for codice, grezzo in istanti[ora]:
                battito = battito or codice == ESP["battito"]
                for serie, v in esp_converti(codice, grezzo):
                    self._annota(serie, v)
                    if isinstance(v, str):
                        rec.stati[serie] = v
                    else:
                        rec.agg_num(serie, ora, v)
            self._controlla_tempo(ora, battito)
            ritardo = time.time() - ora
            if ritardo > ARRETRATO:
                self.arretrati += len(istanti[ora])
                dal, al, massimo, inizio = self.giro or (ora, ora, ritardo, time.time())
                self.giro = [min(dal, ora), max(al, ora), max(massimo, ritardo), inizio]
            cambiati += self.app.db.salva(rec, ora)
            if battito:
                cambiati += self._riporta(ora)
        return cambiati

    def _controlla_riga(self, ora, dispositivo, codice, grezzo):
        c = ESP["codici"].get(codice)
        if not c:
            self.diario.nota(f"codice sconosciuto {codice}", f"dispositivo {dispositivo}, valore {grezzo}")
            return
        if grezzo > c.get("massimo", grezzo):
            self.diario.nota(f"valore oltre il limite, scartato ({codice})", str(grezzo))
        unita = self.unita.setdefault(codice, set())
        unita.add(dispositivo)
        if len(unita) > 1:
            self.diario.nota(f"il codice {codice} arriva da due unita'", ", ".join(sorted(unita)))
        prima = self.viste.get((codice, dispositivo))
        if prima and prima[0] == ora:
            self.diario.nota("riga doppia" if prima[1] == grezzo else "due valori diversi per lo stesso istante",
                             f"codice {codice} alle {_quando(ora)}: {prima[1]} e {grezzo}")
        self.viste[(codice, dispositivo)] = (ora, grezzo)

    def _controlla_tempo(self, ora, battito):
        """Ordine, orologio e buchi: l'ESP manda tutto in ordine di tempo, anche gli arretrati."""
        if ora > time.time() + FUTURO:
            self.diario.nota("orario nel futuro", _quando(ora))
        if ora < self.ultima_ora:
            self.diario.nota("righe fuori ordine", f"del {_quando(ora)} dopo quelle del {_quando(self.ultima_ora)}")
        self.ultima_ora = max(self.ultima_ora, ora)
        if not battito:
            return
        if self.ultimo_battito is None:
            r = self.app.db.ultimi_dict().get("diag.esp_bus")
            self.ultimo_battito = r[1] if r else ora
        if ora - self.ultimo_battito > ESP["muto_dopo"]:
            self.diario.nota("buco nei dati della pompa",
                             f"dal {_quando(self.ultimo_battito)} al {_quando(ora)} ({(ora - self.ultimo_battito) // 60} min)")
        self.ultimo_battito = max(self.ultimo_battito, ora)

    def _riporta(self, ora):
        """Al battito: i valori fermi si riscrivono all'istante `ora` (l'ultimo noto fino ad allora)."""
        db, rec, dal = self.app.db, Rec(), self.app.db.cambio_fonte()
        with closing(db._c()) as c:
            for serie in _SERIE_ESP:
                r = c.execute("SELECT ts, num, txt FROM ultimo WHERE serie=?", (serie,)).fetchone()
                if not r or r[0] < dal or r[0] == ora:
                    continue
                testuale = r[1] is None
                if r[0] > ora:       # arretrato: serve il valore di allora, non quello di adesso
                    v = c.execute(f"SELECT valore FROM {'stati' if testuale else 'misure'} WHERE serie=? AND ts<=? AND ts>=? ORDER BY ts DESC LIMIT 1",
                                  (serie, ora, dal)).fetchone()
                    if not v:
                        continue
                    v = v[0]
                else:
                    v = r[2] if testuale else r[1]
                if testuale:
                    rec.stati[serie] = v
                else:
                    rec.agg_num(serie, ora, v)
        return db.salva(rec, ora)

    def _annota(self, serie, v):
        """Le righe del registro per le cose che interessano: riavvii, memoria, errori della pompa."""
        if serie not in ("diag.esp_avvio", "diag.esp_memoria", "diag.esp_attesa", "diag.esp_persi", "diag.esp_wifi", "pdc.errore"):
            return
        r = self.app.db.ultimi_dict().get(serie)
        prima = None if not r else r.testo if serie == "pdc.errore" else r.num
        if serie == "diag.esp_persi" and v and v != prima:      # dati persi davvero: si scrive anche col diario spento
            log.warning("ESP32: memoria piena, %d righe sovrascritte prima di arrivare", v)
        elif serie == "diag.esp_attesa" and bool(v) != bool(prima):
            self.diario.nota("l'ESP ha righe da parte in memoria" if v else "memoria dell'ESP svuotata", f"{v:.0f} righe" if v else "")
        elif serie == "diag.esp_wifi" and v < WIFI_DEBOLE:
            self.diario.nota("segnale Wi-Fi debole", f"{v:.0f} dBm")
        elif serie == "diag.esp_memoria" and v >= ESP["memoria_minima"] and prima is not None and v < prima:
            self.diario.nota("nuovo minimo di memoria libera dell'ESP", f"{v:.0f} byte")
        elif serie == "diag.esp_avvio" and v != prima:
            log.info("ESP32: avviato (accensione numero %d)", v)
        elif serie == "diag.esp_memoria" and v < ESP["memoria_minima"] and (prima is None or v < prima):
            log.warning("ESP32: memoria libera scesa a %d byte", v)
        elif serie == "pdc.errore" and v != prima and (prima is not None or v != "0"):
            log.warning("ESP32: codice errore della pompa %s", v)

    def _controlla_muto(self):
        """ESP collegato ma nessun battito: la pompa non gli parla (fili del bus)."""
        ult = self.app.db.ultimi_dict()
        collegato = _collegato(ult)
        battito = (ult.get("diag.esp_bus") or (0, 0))[1]
        muto = collegato and time.time() - max(battito, self.avviato or 0) > ESP["muto_dopo"]
        if muto:
            self.app.eventi.apri("esp_muto", "L'ESP32 e' collegato ma la pompa non gli parla: controlla i fili F1/F2 (oppure e' fermo il server MQTT).", "errore")
        elif collegato:
            self.app.eventi.chiudi("esp_muto")


def _collegato(ult):
    return (ult.get("pdc.salute") or (0, 0, 0, ""))[3] == "online"


def _righe_stato_esp(app):
    """Le righe della scheda Stato proprie dell'ESP32: [{et, cls, testo, nota}]."""
    ult, ora = app.db.ultimi_dict(), time.time()

    def quando(ts):
        return datetime.fromtimestamp(ts).strftime("dal %d/%m %H:%M")

    righe = []
    salute = ult.get("pdc.salute")
    if salute:
        r = app.db.uno("SELECT MAX(ts) FROM stati WHERE serie='pdc.salute'")
        acceso = _collegato(ult)
        righe.append({"et": "collegamento", "cls": "si" if acceso else "bad", "testo": "Online" if acceso else "Offline", "nota": quando(r[0] or salute[1])})
    else:
        righe.append({"et": "collegamento", "cls": "no", "testo": "mai visto", "nota": ""})
    battito = ult.get("diag.esp_bus")
    fresco = battito and ora - battito[1] <= ESP["muto_dopo"]
    nota = f"ultimo alle {hhmm(battito[1])}" if battito else "mai"
    righe.append({"et": "dati dalla pompa", "cls": "si" if fresco else "bad", "testo": "In arrivo" if fresco else "Fermi", "nota": nota})
    wifi = ult.get("diag.esp_wifi")
    if wifi:
        parola, colore = qualita_wifi(-wifi[2])
        righe.append({"et": "segnale Wi-Fi", "cls": colore, "testo": parola, "nota": f"{wifi[2]:.0f} dBm"})
    return righe


NOMI[ESP["sigla"]] = ESP["nome"]
FUNZIONI["esp32"] = {"lettore": ServizioESP, "righe_stato": _righe_stato_esp}
#@@PARTE fonte_smartthings@@
FONTI['smartthings'] = {'nome': 'SmartThings',
 'predefinita': True,
 'ritardata': True,
 'sigla': 'st',
 'attese': ['acs.temperatura',
            'risc.acqua',
            'pot.watt',
            'en.totale_wh',
            'ciclo.freq_compressore',
            'ciclo.mandata',
            'ciclo.ritorno',
            'ciclo.portata',
            'ciclo.esterna'],
 'tempi': {'passo': 300, 'campione': 120, 'buco': 900, 'intervallo_config': ['generale', 'intervallo_pdc_secondi']},
 'config': {'generale': {'intervallo_pdc_secondi': 60},
            'smartthings': {'device_id': '',
                            'pat': '',
                            'oauth': {'client_id': '',
                                      'client_secret': '',
                                      'access_token': '',
                                      'refresh_token': '',
                                      'expires_at': 0},
                            'refresh': {'_nota': 'Facoltativo. SmartThings consegna i dati del compressore con 4-5 '
                                                 "minuti di ritardo. Con 'attivo' il pannello, SOLO mentre la pompa "
                                                 "lavora, le chiede di aggiornarsi (comando 'refresh') ogni "
                                                 "'ogni_secondi' secondi. Non cambia nessuna impostazione della pompa; "
                                                 'serve il permesso di comando del token (x:devices:*).',
                                        'attivo': False,
                                        'ogni_secondi': 60}},
            'mappa_ciclo': {'_nota': 'valore = (byte + offset) * scala. Fonte: guida di decodifica Dwellsee. Per '
                                     'disattivare un campo metti "attivo": false. Dopo ogni modifica: python '
                                     'pdc_pannello.py ridecodifica',
                            'outdoor_28': {'freq_compressore': {'byte': 0,
                                                                'tipo': 'u16',
                                                                'offset': 0,
                                                                'scala': 1,
                                                                'min': 0,
                                                                'max': 200,
                                                                'nulli': [65535],
                                                                'unita': 'Hz',
                                                                'attivo': True},
                                           'freq_target': {'byte': 2,
                                                           'tipo': 'u16',
                                                           'offset': 0,
                                                           'scala': 1,
                                                           'min': 0,
                                                           'max': 200,
                                                           'nulli': [65535],
                                                           'unita': 'Hz',
                                                           'attivo': True},
                                           'scarico': {'byte': 4,
                                                       'tipo': 'u8',
                                                       'offset': -55,
                                                       'scala': 1,
                                                       'min': -20,
                                                       'max': 150,
                                                       'nulli': [5, 255],
                                                       'unita': '°C',
                                                       'attivo': True},
                                           'evaporazione': {'byte': 6,
                                                            'tipo': 'u8',
                                                            'offset': -55,
                                                            'scala': 1,
                                                            'min': -20,
                                                            'max': 100,
                                                            'nulli': [5, 255],
                                                            'unita': '°C',
                                                            'attivo': True},
                                           'esterna': {'byte': 8,
                                                       'tipo': 'u8',
                                                       'offset': -55,
                                                       'scala': 1,
                                                       'min': -40,
                                                       'max': 60,
                                                       'nulli': [5, 255],
                                                       'unita': '°C',
                                                       'attivo': True},
                                           'aspirazione': {'byte': 7,
                                                           'tipo': 'u8',
                                                           'offset': -55,
                                                           'scala': 1,
                                                           'min': -20,
                                                           'max': 100,
                                                           'nulli': [5, 255],
                                                           'unita': '°C',
                                                           'attivo': True}},
                            'outdoor_18': {'freq_compressore': {'byte': 0,
                                                                'tipo': 'u16',
                                                                'offset': 0,
                                                                'scala': 1,
                                                                'min': 0,
                                                                'max': 200,
                                                                'nulli': [65535],
                                                                'unita': 'Hz',
                                                                'attivo': True},
                                           'freq_target': {'byte': 2,
                                                           'tipo': 'u16',
                                                           'offset': 0,
                                                           'scala': 1,
                                                           'min': 0,
                                                           'max': 200,
                                                           'nulli': [65535],
                                                           'unita': 'Hz',
                                                           'attivo': True},
                                           'scarico': {'byte': 5,
                                                       'tipo': 'u8',
                                                       'offset': -55,
                                                       'scala': 1,
                                                       'min': -20,
                                                       'max': 150,
                                                       'nulli': [5, 255],
                                                       'unita': '°C',
                                                       'attivo': True},
                                           'evaporazione': {'byte': 6,
                                                            'tipo': 'u8',
                                                            'offset': -55,
                                                            'scala': 1,
                                                            'min': -20,
                                                            'max': 100,
                                                            'nulli': [5, 255],
                                                            'unita': '°C',
                                                            'attivo': True},
                                           'esterna': {'byte': 8,
                                                       'tipo': 'u8',
                                                       'offset': -55,
                                                       'scala': 1,
                                                       'min': -40,
                                                       'max': 60,
                                                       'nulli': [5, 255],
                                                       'unita': '°C',
                                                       'attivo': True}},
                            'indoor_31': {'ritorno': {'byte': 2,
                                                      'tipo': 'u8',
                                                      'offset': -55,
                                                      'scala': 1,
                                                      'min': -20,
                                                      'max': 100,
                                                      'nulli': [5, 255],
                                                      'unita': '°C',
                                                      'attivo': True},
                                          'mandata': {'byte': 3,
                                                      'tipo': 'u8',
                                                      'offset': -55,
                                                      'scala': 1,
                                                      'min': -20,
                                                      'max': 100,
                                                      'nulli': [5, 255],
                                                      'unita': '°C',
                                                      'attivo': True},
                                          'portata': {'byte': 6,
                                                      'tipo': 'u16',
                                                      'offset': 0,
                                                      'scala': 0.1,
                                                      'min': 0,
                                                      'max': 60,
                                                      'nulli': [65535],
                                                      'unita': 'L/min',
                                                      'attivo': True},
                                          'vel_pompa': {'byte': 8,
                                                        'tipo': 'u8',
                                                        'offset': 0,
                                                        'scala': 1,
                                                        'min': 0,
                                                        'max': 100,
                                                        'nulli': [255],
                                                        'unita': '%',
                                                        'attivo': True},
                                          'acs_ciclo': {'byte': 27,
                                                        'tipo': 'u8',
                                                        'offset': -55,
                                                        'scala': 1,
                                                        'min': -20,
                                                        'max': 100,
                                                        'nulli': [5, 255],
                                                        'unita': '°C',
                                                        'attivo': True}},
                            'indoor_36': {'ritorno': {'byte': 2,
                                                      'tipo': 'u8',
                                                      'offset': -55,
                                                      'scala': 1,
                                                      'min': -20,
                                                      'max': 100,
                                                      'nulli': [5, 255],
                                                      'unita': '°C',
                                                      'attivo': True},
                                          'mandata': {'byte': 3,
                                                      'tipo': 'u8',
                                                      'offset': -55,
                                                      'scala': 1,
                                                      'min': -20,
                                                      'max': 100,
                                                      'nulli': [5, 255],
                                                      'unita': '°C',
                                                      'attivo': True},
                                          'portata': {'byte': 6,
                                                      'tipo': 'u16',
                                                      'offset': 0,
                                                      'scala': 0.1,
                                                      'min': 0,
                                                      'max': 60,
                                                      'nulli': [65535],
                                                      'unita': 'L/min',
                                                      'attivo': True},
                                          'vel_pompa': {'byte': 8,
                                                        'tipo': 'u8',
                                                        'offset': 0,
                                                        'scala': 1,
                                                        'min': 0,
                                                        'max': 100,
                                                        'nulli': [255],
                                                        'unita': '%',
                                                        'attivo': True}},
                            'indoor_24': {'evap_ingresso': {'byte': 0,
                                                            'tipo': 'u8',
                                                            'offset': -55,
                                                            'scala': 1,
                                                            'min': -20,
                                                            'max': 100,
                                                            'nulli': [5, 255],
                                                            'unita': '°C',
                                                            'attivo': True},
                                          'evap_uscita': {'byte': 1,
                                                          'tipo': 'u8',
                                                          'offset': -55,
                                                          'scala': 1,
                                                          'min': -20,
                                                          'max': 100,
                                                          'nulli': [5, 255],
                                                          'unita': '°C',
                                                          'attivo': True},
                                          'ritorno': {'byte': 2,
                                                      'tipo': 'u8',
                                                      'offset': -55,
                                                      'scala': 1,
                                                      'min': -20,
                                                      'max': 100,
                                                      'nulli': [5, 255],
                                                      'unita': '°C',
                                                      'attivo': True},
                                          'portata': {'byte': 7,
                                                      'tipo': 'u8',
                                                      'offset': 0,
                                                      'scala': 1,
                                                      'min': 0,
                                                      'max': 60,
                                                      'nulli': [255],
                                                      'unita': 'L/min',
                                                      'attivo': True},
                                          'vel_pompa': {'byte': 8,
                                                        'tipo': 'u8',
                                                        'offset': 0,
                                                        'scala': 1,
                                                        'min': 0,
                                                        'max': 100,
                                                        'nulli': [255],
                                                        'unita': '%',
                                                        'attivo': True}}}},
 'numeri': {'acs.temperatura': ['main', 'temperatureMeasurement', 'temperature'],
            'acs.setpoint': ['main', 'thermostatCoolingSetpoint', 'coolingSetpoint'],
            'risc.acqua': ['INDOOR', 'temperatureMeasurement', 'temperature'],
            'risc.setpoint': ['INDOOR', 'thermostatCoolingSetpoint', 'coolingSetpoint']},
 'lente': ['acs.setpoint', 'risc.setpoint'],
 'consumi': {'percorso': ['main', 'powerConsumptionReport', 'powerConsumption'],
             'inizio': 'start',
             'fine': 'end',
             'kw': 'power',
             'totale_wh': 'energy',
             'delta_wh': 'deltaEnergy'},
 'stati': {'pdc.acceso': ['main', 'switch', 'switch'],
           'risc.acceso': ['INDOOR', 'switch', 'switch'],
           'pdc.modo': ['main', 'airConditionerMode', 'airConditionerMode'],
           'risc.modo': ['INDOOR', 'airConditionerMode', 'airConditionerMode'],
           'pdc.valvola': ['main', 'samsungce.ehsDiverterValve', 'position'],
           'pdc.sbrinamento': ['INDOOR', 'samsungce.ehsDefrostMode', 'status'],
           'pdc.resistenza': ['main', 'samsungce.ehsBoosterHeater', 'status'],
           'pdc.riferimento_temp': ['INDOOR', 'samsungce.ehsTemperatureReference', 'temperatureReference'],
           'info.pdc.firmware': ['main', 'ocf', 'mnfv'],
           'info.pdc.modello': ['main', 'ocf', 'mnmo'],
           'info.pdc.nome': ['main', 'ocf', 'n'],
           'info.pdc.id_ocf': ['main', 'ocf', 'di'],
           'info.pdc.vid': ['main', 'ocf', 'vid'],
           'info.pdc.binary': ['main', 'samsungce.deviceIdentification', 'binaryId'],
           'info.pdc.descrizione': ['main', 'samsungce.deviceIdentification', 'description'],
           'info.pdc.anno': ['main', 'samsungce.deviceIdentification', 'releaseYear'],
           'info.pdc.seriale': ['main', 'samsungce.deviceIdentification', 'serialNumber'],
           'info.pdc.driver': ['main', 'samsungce.driverVersion', 'versionNumber'],
           'info.pdc.aggiornamento': ['main', 'samsungce.softwareUpdate', 'newVersionAvailable']},
 'stati_uniti': {'info.pdc.piattaforma': [['main', 'ocf', 'mnos'], ['main', 'ocf', 'mnpv']]},
 'versioni': ['main', 'samsungce.softwareVersion', 'versions'],
 'fsv': ['main', 'samsungce.ehsFsvSettings', 'fsvSettings'],
 'ciclo': {'percorso': ['main', 'samsungce.ehsCycleData'], 'tipi': ['outdoor', 'indoor']},
 'interruttori': {'riscaldamento': 'INDOOR', 'acqua': 'main'},
 'fsv_capability': 'samsungce.ehsFsvSettings',
 'regolazioni': {'acs_setpoint': ['main', 'thermostatCoolingSetpoint', 'setCoolingSetpoint'],
                 'acs_modo': ['main', 'airConditionerMode', 'setAirConditionerMode'],
                 'pompa_modo': ['INDOOR', 'airConditionerMode', 'setAirConditionerMode']},
 'avvisi': {'st_conn_rete': 'Collegamento a SmartThings (internet)',
            'st_conn_auth': 'Accesso a SmartThings (token)',
            'st_conn_pagamento': 'Servizio SmartThings (piano a pagamento?)',
            'st_conn_limite': 'Limite di richieste SmartThings',
            'st_conn_server': 'Server SmartThings',
            'st_conn_richiesta': 'Richiesta a SmartThings',
            'st_config': 'Configurazione SmartThings',
            'st_script': 'Script (lettura SmartThings)',
            'st_pat': 'Token personale SmartThings',
            'st_pdc_offline': 'Pompa di calore offline',
            'st_ciclo_formato': 'Formato dei dati ciclo'},
 'avvisi_brevi': {'st_pdc_offline': 'Pompa di calore offline',
                  'st_pat': 'Token SmartThings in scadenza',
                  'st_ciclo_formato': 'Dati del ciclo in un formato nuovo'},
 'avviso_scadenza': 'st_pat',
 'spiegano_silenzio': ['st_pdc_offline', 'st_config'],
 'testi_accesso': {'oauth': {'testo': 'OAuth',
                             'cls': 'si',
                             'stato': 'si rinnova da solo',
                             'nota': 'token valido fino alle',
                             'esteso': 'OAuth (si rinnova da solo)',
                             'registro': 'OAuth'},
                   'pat': {'testo': 'Token personale',
                           'cls': 'no',
                           'stato': 'dura 24 ore',
                           'attivo': 'attivo da {ore} h su 24',
                           'esteso': 'token personale PAT (24 ore)',
                           'registro': 'token personale (PAT, 24 ore)'}},
 'impostazioni': [{'id': 'collegamenti',
                   'titolo': 'SmartThings (pompa di calore)',
                   'nota': 'I token che si rinnovano da soli (OAuth) non si modificano qui.',
                   'campi': [{'chiave': 'smartthings.device_id',
                              'tipo': 'testo',
                              'et': 'ID della pompa di calore',
                              'aiuto': ''},
                             {'chiave': 'smartthings.pat',
                              'tipo': 'segreto',
                              'et': 'Token personale (PAT, dura 24 ore)',
                              'aiuto': "Usato solo se l'OAuth non è configurato."},
                             {'chiave': 'generale.intervallo_pdc_secondi',
                              'tipo': 'int',
                              'et': 'Leggi la pompa ogni (secondi)',
                              'aiuto': 'Minimo 20.',
                              'min': 20,
                              'max': 3600}],
                   'tab': 'collegamenti'},
                  {'id': 'refresh',
                   'titolo': 'Dati più freschi (refresh)',
                   'nota': 'SmartThings consegna i dati del compressore con 4-5 minuti di ritardo. Con questa opzione, '
                           'solo mentre la pompa lavora, il pannello le manda il comando «refresh» (non cambia nessuna '
                           'impostazione) e a volte i dati arrivano molto prima. Serve il permesso di comando del '
                           'token (x:devices:*). È una prova: migliora, non elimina il ritardo.',
                   'campi': [{'chiave': 'smartthings.refresh.attivo',
                              'tipo': 'bool',
                              'et': 'Chiedi alla pompa di aggiornare i dati mentre lavora',
                              'aiuto': ''},
                             {'chiave': 'smartthings.refresh.ogni_secondi',
                              'tipo': 'int',
                              'et': 'Manda il refresh ogni (secondi)',
                              'aiuto': 'Minimo 30, consigliato 60.',
                              'min': 30,
                              'max': 600}],
                   'tab': 'collegamenti'}],
 'dispositivi': {'sotto': 'Samsung EHS · via SmartThings',
                 'fissi': ['info.pdc.nome',
                           'info.pdc.binary',
                           'info.pdc.descrizione',
                           'info.pdc.anno',
                           'info.pdc.seriale',
                           'info.pdc.modello',
                           'info.pdc.versioni',
                           'info.pdc.firmware',
                           'info.pdc.piattaforma'],
                 'seriale_mancante': 'SmartThings non lo comunica.',
                 'info.pdc.driver': 'Driver SmartThings',
                 'id': 'ID SmartThings',
                 'id_config': ['smartthings', 'device_id'],
                 'registrata': 'Registrata su SmartThings'}}
# ==========================================================================
# FONTE SMARTTHINGS: tutto cio' che serve per leggere e comandare la pompa dal cloud Samsung
# ==========================================================================
# I dati (mappatura delle serie, codici dei comandi, decodifica del ciclo, testi, impostazioni) stanno in conf.json.

import base64

ST = FONTI["smartthings"]
ST_BASE = "https://api.smartthings.com"
ST_API = ST_BASE + "/v1"


# --------------------------------------------------------------------------
# Decodifica dei dati ciclo (samsungce.ehsCycleData)
# --------------------------------------------------------------------------
# Fonte del layout: "Cycle Data Decoding Guide" di Dwellsee (reverse engineering, Samsung non lo documenta) + controllo
# sui dati reali. Si sceglie dalla LUNGHEZZA del blob; valore = (byte + offset) * scala; un byte fra i "nulli" = dato non
# disponibile (temperature: byte - 55). Sul formato a 31 byte la portata e' un numero a 16 bit (byte 6-7) in decimi di
# L/min e sopra 60 e' un campione corrotto. Si corregge da config.json -> "mappa_ciclo" (poi: ridecodifica).



_TIPI_CAMPO = {"u8": (1, False), "s8": (1, True), "u16": (2, False), "s16": (2, True)}


def decodifica_ciclo(tipo, hexstr, mappa):
    """tipo = 'indoor' | 'outdoor'.  Restituisce (layout, {nome: valore}, problema)."""
    try:
        b = bytes.fromhex(hexstr)
    except (ValueError, TypeError):
        return None, {}, "dati esadecimali non validi"
    chiave = f"{tipo}_{len(b)}"
    campi = mappa.get(chiave)
    if not isinstance(campi, dict):
        return None, {}, f"formato sconosciuto: {tipo} di {len(b)} byte"
    out = {}
    for nome, c in campi.items():
        if nome.startswith("_") or not isinstance(c, dict) or not c.get("attivo", True):
            continue
        try:
            n, con_segno = _TIPI_CAMPO[c.get("tipo", "u8")]
            i = int(c["byte"])
            if i + n > len(b):
                continue
            grezzo = int.from_bytes(b[i:i + n], "big", signed=con_segno)
            if grezzo in c.get("nulli", []):
                continue
            val = round((grezzo + c.get("offset", 0)) * c.get("scala", 1), 3)
            if c.get("min") is not None and val < c["min"]:
                continue
            if c.get("max") is not None and val > c["max"]:
                continue
            out[nome] = val
        except (KeyError, ValueError, TypeError):
            continue
    return chiave, out, None


def _ogni_refresh(cfg):
    return max(30, int(cfg.get("ogni_secondi") or 60))


def _basic(cid, secret):
    return "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode()


class TokenST(_TokenOAuth):
    """Token SmartThings: OAuth (si rinnova da solo) oppure PAT (24 ore, incollato a mano)."""

    def __init__(self, cfg, db):
        super().__init__(cfg)
        self.db = db

    def usa_pat(self):
        oa = self.cfg.leggi()["smartthings"]["oauth"]
        return not (oa.get("client_id") and oa.get("client_secret") and oa.get("refresh_token"))

    def get(self):
        with self.lock:
            c = self.cfg.leggi()["smartthings"]
            oa = c["oauth"]
            if not self.usa_pat():
                if (not self.forza and oa.get("access_token")
                        and time.time() < float(oa.get("expires_at") or 0) - 300):
                    return oa["access_token"]
                return self._rinnova(oa)
            pat = (c.get("pat") or "").strip()
            if not pat or pat.startswith("your-"):
                raise ErroreConfig("SmartThings: manca il token. Incolla il token personale in config.json "
                                   "(smartthings -> pat) oppure configura OAuth.")
            h = hashlib.sha256(pat.encode()).hexdigest()[:16]
            if self.db and self.db.meta_get("st_pat_hash") != h:     # gli strumenti non hanno il database  # token nuovo: parte il conto delle 24 ore
                self.db.meta_set("st_pat_hash", h)
                self.db.meta_set("st_pat_ts", int(time.time()))
            return pat

    def chiama(self, metodo, percorso, dati=None):
        """Chiamata alle API col token; un 401 con OAuth rinnova e riprova, una volta sola. -> (codice, risposta)"""
        h = {"Accept": "application/json"}
        if dati is not None:
            h["Content-Type"] = "application/json"
            dati = json.dumps(dati).encode()
        for tentativo in (1, 2):
            h["Authorization"] = "Bearer " + self.get()
            code, js = http_json(metodo, ST_API + percorso, dict(h), dati)
            if code == 401 and tentativo == 1 and not self.usa_pat():
                self.invalida()
                continue
            return code, js

    def eta_pat_ore(self):
        t = self.db.meta_get("st_pat_ts")
        return (time.time() - float(t)) / 3600 if t else None

    def _rinnova(self, oa):
        return self._rinnova_oauth(
            "SmartThings", ST_BASE + "/oauth/token",
            {"Authorization": _basic(oa["client_id"], oa["client_secret"]),
             "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            {"grant_type": "refresh_token", "client_id": oa["client_id"], "refresh_token": oa["refresh_token"]},
            "SmartThings: il rinnovo del token OAuth e' stato rifiutato. Il refresh token e' scaduto o gia' usato: "
            "rifai 'python pdc_strumenti.py st-oauth'.", 86400, ("smartthings", "oauth"))


def _v(status, comp, cap, attr):
    try:
        return status["components"][comp][cap][attr].get("value")
    except (KeyError, TypeError, AttributeError):
        return None


def _st_consumi(rec, pc, ts):
    """Potenza ed energia: il blocco dei consumi ha un suo orario di fine."""
    cc = ST["consumi"]
    if not isinstance(pc, dict):
        return
    fine = iso_a_epoch(pc.get(cc["fine"])) or ts
    inizio = iso_a_epoch(pc.get(cc["inizio"]))
    kw = _num(pc.get(cc["kw"]))
    if kw is not None:
        rec.agg_num("pot.watt", fine, kw * 1000)  # la potenza arriva in kW
    rec.agg_num("en.totale_wh", fine, pc.get(cc["totale_wh"]))
    rec.agg_num("en.delta_wh", fine, pc.get(cc["delta_wh"]))
    if inizio:
        rec.agg_num("en.finestra_s", fine, fine - inizio)


def _st_ciclo(rec, v, mappa):
    """I campioni grezzi del ciclo frigorifero, decodificati byte per byte."""
    for tipo in ST["ciclo"]["tipi"]:
        campioni = v(ST["ciclo"]["percorso"] + [tipo])
        for campione in campioni if isinstance(campioni, list) else []:
            c = campione if isinstance(campione, dict) else {}
            t, hx = iso_a_epoch(c.get("timestamp")), c.get("data")
            if not t or not hx:
                continue
            rec.ciclo.append((tipo, t, hx))
            _, valori, problema = decodifica_ciclo(tipo, hx, mappa)
            if problema:
                rec.problemi.append(problema)
            for nome, val in valori.items():
                rec.num.append((f"ciclo.{nome}", t, val, False))


def estrai_st(status, mappa, ts):
    """Stato SmartThings -> Rec, con le serie del pannello (quali e da dove: conf.json)."""
    rec = Rec()

    def v(percorso):
        return _v(status, *percorso)

    for serie, percorso in ST["numeri"].items():
        rec.agg_num(serie, ts, v(percorso), serie in ST["lente"])
    _st_consumi(rec, v(ST["consumi"]["percorso"]), ts)

    # stati, identita' e versioni (pagina Dispositivi): cambiano di rado, la tabella "stati" ne tiene lo storico
    for serie, percorso in ST["stati"].items():
        rec.agg_stato(serie, v(percorso))
    for serie, percorsi in ST["stati_uniti"].items():
        rec.agg_stato(serie, " ".join(x for x in map(v, percorsi) if x))
    versioni = v(ST["versioni"])
    if isinstance(versioni, list) and versioni:
        rec.agg_stato("info.pdc.versioni", json.dumps([[x.get("swType"), x.get("versionNumber"), x.get("description")]
                                           for x in versioni if isinstance(x, dict)], ensure_ascii=False))

    fsv = v(ST["fsv"])
    if isinstance(fsv, list):
        for f in fsv:
            if isinstance(f, dict) and f.get("id") is not None and f.get("value") is not None:
                rec.agg_stato(f"fsv.{f['id']}", f["value"])

    _st_ciclo(rec, v, mappa)
    return rec


def e_pompa(dispositivo):
    """Un dispositivo dell'elenco SmartThings e' una pompa di calore EHS?"""
    return any(c.get("id", "").startswith("samsungce.ehs")
               for comp in dispositivo.get("components", []) for c in comp.get("capabilities", []))


class ServizioST(Raccoglitore):
    def __init__(self, app):
        super().__init__(app, "st")
        self.ult_info = 0          # ultima lettura dei dati di info del dispositivo
        self.passi = 0
        self.offline = 0
        # stato del "refresh" (vedi _refresh): lo legge la Dashboard
        self.refresh_info = {"stato": "spento", "inviati": 0, "ultimo": None, "messaggio": None, "bloccato_fino": 0}

    def intervallo(self):
        # SmartThings concede circa 12 richieste/minuto: sotto i 20 secondi non scendiamo
        return self.app.intervallo_pdc()

    def _get(self, path):
        code, js = self.app.token_st.chiama("GET", path)
        if code >= 400:
            raise classifica("SmartThings", code, js)
        return js

    def _trova_device(self):
        items = self._get("/devices").get("items", [])
        ehs = [d for d in items if e_pompa(d)]
        if len(ehs) != 1:
            elenco = ", ".join(f"{d.get('label') or d.get('name')} ({d['deviceId']})" for d in items)
            raise ErroreConfig("SmartThings: non riesco a capire quale sia la PdC. Scrivi il device_id in "
                               "config.json (smartthings -> device_id). Dispositivi: " + elenco)
        dev = ehs[0]["deviceId"]
        self.app.cfg.aggiorna(lambda raw: raw.setdefault("smartthings", {}).update(device_id=dev))
        log.info("PdC trovata e salvata in config.json")
        return dev

    def passo(self):
        cfg = self.app.cfg.leggi()
        dev = cfg["smartthings"]["device_id"] or self._trova_device()
        status = self._get(f"/devices/{dev}/status")
        ts = int(time.time())
        rec = estrai_st(status, cfg["mappa_ciclo"], ts)
        cambiati = self.app.db.salva(rec, ts)
        if rec.problemi:
            self.app.eventi.apri("st_ciclo_formato", "Formato dei dati ciclo non riconosciuto "
                                 f"({rec.problemi[0]}): forse un aggiornamento della PdC. Fammi vedere "
                                 "diagnostica.json.", "avviso")
        elif rec.ciclo:
            self.app.eventi.chiudi("st_ciclo_formato")
        if self.passi % 5 == 0:
            self._salute(dev, ts)
        if time.time() - self.ult_info > 3600:
            self.ult_info = time.time()
            self._info_dispositivo(dev, ts)
        self.passi += 1
        self._controlla_pat()
        try:
            self._refresh(dev, ts)
        except Exception:   # e' un extra: non deve mai rovinare la lettura normale
            log.exception("refresh: errore inatteso (ignorato)")
        return cambiati

    def _pdc_lavora(self, ts):
        """La pompa sta lavorando (o sta per partire / appena finito)? Si guarda solo cio' che e' gia' nel database:
        compressore in marcia in un campione recente, Smarther che chiede calore, acqua dell'impianto che si muove."""
        db = self.app.db

        def ultimo(serie, da):
            r = db.uno("SELECT valore FROM misure WHERE serie=? AND ts>=? ORDER BY ts DESC LIMIT 1", serie, da)
            return r[0] if r else None
        hz = ultimo("ciclo.freq_compressore", ts - 900)
        if (hz is not None and hz > 0) or ultimo("casa.richiesta_calore", ts - 300) == 1.0:
            return True
        acqua = [v for (v,) in db.tutti("SELECT valore FROM misure WHERE serie='risc.acqua' AND ts>=?", ts - 420)]
        return len(acqua) >= 3 and max(acqua) - min(acqua) >= 1.5

    def _refresh(self, dev, ts):
        """Se attivato in config.json (smartthings.refresh), mentre la pompa lavora manda ogni N secondi il comando 'refresh':
        la pdc consegna subito i campioni del ciclo che ha (dalle prove: 4 volte su 7 entro 10 secondi, a volte freschi, a volte
        arretrati). Subito dopo si rilegge. Se il token non ha il permesso di comando, o SmartThings protesta, si smette per un po'."""
        info = self.refresh_info
        cfg = (self.app.cfg.leggi()["smartthings"].get("refresh")) or {}
        if not cfg.get("attivo"):
            info.update(stato="spento", messaggio=None)
            return
        if info["bloccato_fino"] > ts:
            return
        ogni = _ogni_refresh(cfg)
        if info["ultimo"] and ts - info["ultimo"] < ogni - 5:
            return
        if not self._pdc_lavora(ts):
            info.update(stato="a riposo", messaggio=None)
            return
        try:
            code, _ = _st_comando(self.app.token_st, dev, {"component": "main", "capability": "refresh", "command": "refresh"})
        except Exception as e:
            info.update(stato="errore", messaggio=str(e)[:120], bloccato_fino=ts + 300)
            return
        if code < 400:
            info.update(stato="attivo", ultimo=ts, messaggio=None, inviati=info["inviati"] + 1)
            _sveglia_tra(self, 12)   # i dati arrivano in ~10 secondi: rileggi subito dopo
            return
        stato, pausa, messaggio = "errore", 300, f"SmartThings ha risposto {code}"
        if code in (401, 403):
            stato, pausa, messaggio = "permesso", 3600, "il token SmartThings non ha il permesso di comando (x:devices:*)"
            log.warning("refresh: %s; riprovo tra un'ora", messaggio)
        elif code == 429:
            messaggio = "troppe richieste a SmartThings"
        info.update(stato=stato, bloccato_fino=ts + pausa, messaggio=messaggio)

    def _info_dispositivo(self, dev, ts):
        """Dati di registrazione della pompa su SmartThings (non stanno nello 'status'). Sono accessori: se falliscono
        non e' un problema."""
        try:
            d = self._get(f"/devices/{dev}")
        except ErroreAPI:
            return
        rec = Rec()
        reg = iso_a_epoch(d.get("createTime")) if isinstance(d, dict) else None
        if reg:
            rec.stati["info.pdc.registrata"] = str(reg)
        if isinstance(d, dict) and d.get("deviceTypeName"):
            rec.stati["info.pdc.tipo"] = str(d["deviceTypeName"])
        if rec.stati:
            self.app.db.salva(rec, ts)

    def _salute(self, dev, ts):
        try:
            stato = str(self._get(f"/devices/{dev}/health").get("state", "")).upper()
        except ErroreAPI:
            return  # se e' un problema vero lo vede gia' la lettura principale
        rec = Rec()
        rec.stati["pdc.salute"] = stato.lower()
        self.app.db.salva(rec, ts)
        self.offline = 0 if stato == "ONLINE" else self.offline + 1
        if self.offline >= 2:
            self.app.eventi.apri("st_pdc_offline", "SmartThings non raggiunge la pompa di calore "
                                 "(Wi-Fi, router o modulo di comunicazione).", "errore")
        elif self.offline == 0:
            self.app.eventi.chiudi("st_pdc_offline")

    def _controlla_pat(self):
        if not self.app.token_st.usa_pat():
            self.app.eventi.chiudi("st_pat")
            return
        eta = self.app.token_st.eta_pat_ore()
        if eta is not None and eta > 22:
            self.app.eventi.apri("st_pat", "Il token personale SmartThings ha oltre 22 ore (dura 24): sta per "
                                 "scadere. Generane uno nuovo su account.smartthings.com/tokens e incollalo in "
                                 "config.json.", "avviso")
        else:
            self.app.eventi.chiudi("st_pat")


# --------------------------------------------------------------------------
# Comandi verso la pompa (accensioni, regolazioni, FSV)
# --------------------------------------------------------------------------

class ComandiST:
    """Scrive sulla pompa tramite SmartThings: il pannello ne apre uno per ogni operazione."""

    def __init__(self, app):
        self.app = app
        self.sv = app.servizio("st")
        self.dev = app.cfg.leggi()["smartthings"].get("device_id") or self.sv._trova_device()
        if not self.dev:
            raise ErroreAPI("richiesta", 0, "SmartThings: non trovo la pompa di calore.")

    def _manda(self, componente, capacita, comando, argomenti=None):
        d = {"component": componente, "capability": capacita, "command": comando}
        if argomenti is not None:
            d["arguments"] = argomenti
        _posta_st(self.app, self.dev, d)

    def accendi(self, cosa, acceso):
        self._manda(ST["interruttori"][cosa], "switch", "on" if acceso else "off")
        self.rileggi(4, 20)

    def regola(self, cosa, valore):
        """Cambia una regolazione; restituisce il nome del comando usato."""
        componente, capacita, comando = ST["regolazioni"][cosa]
        self._manda(componente, capacita, comando, [valore])
        return comando

    def fsv(self, codice, valore):
        """Scrive un'impostazione installatore; restituisce il nome del comando usato."""
        comando = costruisci_comando_fsv(_definizione_fsv(self.app, self.sv), codice, valore)
        _posta_st(self.app, self.dev, comando)
        return comando["command"]

    def rileggi(self, *ritardi):
        self.sv.ult_info = 0
        _sveglia_tra(self.sv, *ritardi)


# SmartThings espone gli FSV con una funzione di cui non documenta comando e argomenti: si chiede la definizione
# (una volta al giorno) e si costruisce il comando da li'. Se non e' chiara, NON si scrive niente.


def _definizione_fsv(app, sv):
    """La definizione della funzione FSV secondo SmartThings: dict. Si tiene in cache 24 ore."""
    grezzo = app.db.meta_get("fsv_definizione")
    ts = app.db.meta_num("fsv_definizione_ts")
    if grezzo and time.time() - ts < 86400:
        try:
            return json.loads(grezzo)
        except ValueError:
            pass
    d = sv._get(f"/capabilities/{ST['fsv_capability']}/1")
    app.db.meta_set("fsv_definizione", json.dumps(d, ensure_ascii=False))
    app.db.meta_set("fsv_definizione_ts", int(time.time()))
    return d


def _tipo(schema):
    return schema.get("type") if isinstance(schema, dict) else None


def _numero_per(schema, n):
    return int(n) if _tipo(schema) == "integer" else n


def _fsv_comando(cmds):
    """Il comando che scrive le impostazioni installatore: per nome noto, altrimenti l'unico che ci somiglia."""
    scelto = next((n for n in ("setFsvSettings", "setFsvSetting", "setFsvValue", "setValue") if n in cmds), None)
    if scelto:
        return scelto
    c = [n for n in cmds if "fsv" in n.lower()] or [n for n in cmds if n.lower().startswith("set")]
    return c[0] if len(c) == 1 else None


def _fsv_codice(nome):
    return nome.lower().endswith("id")


def _fsv_come(schema, codice):      # il codice FSV nel tipo che lo schema chiede
    return int(codice) if _tipo(schema) == "integer" else str(codice)


def _fsv_oggetto(schema, codice, valore, non_capisco):
    """Comando con un solo argomento: un oggetto (o una lista di oggetti) con dentro codice e valore."""
    t = _tipo(schema)
    elemento = schema.get("items") if t == "array" else schema if t == "object" else None
    props = (elemento or {}).get("properties") if isinstance(elemento, dict) else None
    if not isinstance(props, dict) or not props:
        raise non_capisco("Il formato dell'argomento non e' quello che mi aspetto.")
    oggetto = {}
    for nome, sch in props.items():
        low = nome.lower()
        if _fsv_codice(nome):
            oggetto[nome] = _fsv_come(sch, codice)
        elif "value" in low and "min" not in low and "max" not in low:
            oggetto[nome] = _numero_per(sch, valore)
        elif nome in (elemento.get("required") or []):
            raise non_capisco(f"Il comando richiede anche '{nome}', che non so cosa sia.")
    if len(oggetto) < 2:
        raise non_capisco("Non trovo dove mettere codice e valore.")
    return [[oggetto] if t == "array" else oggetto]


def _fsv_coppia(args, codice, valore, non_capisco):
    """Comando con due argomenti: codice e valore, riconosciuti dal nome."""
    argomenti = []
    for a in args:
        low = str(a.get("name", "")).lower()
        if _fsv_codice(low):
            argomenti.append(_fsv_come(a.get("schema"), codice))
        elif "value" in low:
            argomenti.append(_numero_per(a.get("schema"), valore))
        else:
            raise non_capisco(f"Argomento '{a.get('name')}' sconosciuto.")
    return argomenti


def costruisci_comando_fsv(defn, codice, valore):
    """-> {'component','capability','command','arguments'}. Alza ErroreAPI (con la definizione) se non si capisce."""
    cmds = defn.get("commands") if isinstance(defn, dict) else None
    riassunto = json.dumps(cmds, ensure_ascii=False)[:700] if cmds else "nessun comando"

    def non_capisco(perche):
        return ErroreAPI("richiesta", 0, f"{perche} Non scrivo niente. Definizione trovata: {riassunto}")

    if not isinstance(cmds, dict) or not cmds:
        raise non_capisco("SmartThings non indica nessun comando per le impostazioni installatore.")
    scelto = _fsv_comando(cmds)
    if not scelto:
        raise non_capisco("Non so quale comando serve (ce ne sono diversi).")
    args = cmds[scelto].get("arguments") or []
    if len(args) == 1:
        argomenti = _fsv_oggetto(args[0].get("schema") or {}, codice, valore, non_capisco)
    elif len(args) == 2:
        argomenti = _fsv_coppia(args, codice, valore, non_capisco)
    else:
        raise non_capisco("Il numero di argomenti non e' quello che mi aspetto.")
    return {"component": "main", "capability": ST["fsv_capability"], "command": scelto, "arguments": argomenti}


def _st_comando(token, dev, comando):
    return token.chiama("POST", f"/devices/{dev}/commands", {"commands": [comando]})


def _posta_st(app, dev, comando):
    """Manda UN comando alla pompa tramite SmartThings (unico punto: accensioni, FSV, regolazioni, boost). ErroreAPI se non va."""
    code, js = _st_comando(app.token_st, dev, comando)
    if code in (401, 403):
        raise ErroreAPI("auth", code, "Il token SmartThings non ha il permesso di COMANDO (serve lo scope x:devices:*): "
                                      "rigeneralo come spiegato in docs/comandi-e-regolazioni.md.")
    if code >= 400:
        raise classifica("SmartThings", code, js)
    esiti = [str(r.get("status", "")).upper() for r in (js.get("results") or []) if isinstance(r, dict)]
    if esiti and not any(e in ("ACCEPTED", "COMPLETED") for e in esiti):
        raise ErroreAPI("richiesta", code, "SmartThings ha rifiutato il comando (" + ", ".join(esiti) + ").")


# --------------------------------------------------------------------------
# Cio' che il pannello chiede alla fonte
# --------------------------------------------------------------------------

def _prepara_st(app):
    app.token_st = TokenST(app.cfg, app.db)


def _accesso_st(app):
    """Come ci si autentica: OAuth (si rinnova da solo) o token personale (24 ore)."""
    testi = ST["testi_accesso"]
    if not app.token_st.usa_pat():
        oa = app.cfg.leggi()["smartthings"]["oauth"]
        return dict(testi["oauth"], tipo="oauth", ora=int(float(oa.get("expires_at") or 0)) or None)
    eta = app.token_st.eta_pat_ore()
    out = dict(testi["pat"], tipo="pat")
    modello = out.pop("attivo")
    if eta is not None:
        out["stato"] = modello.format(ore=f"{eta:.0f}")
    return out


def _refresh_st(app):
    """Stato del 'refresh' dei dati del compressore: {attivo, stato, ogni, inviati, ultimo, messaggio}."""
    try:
        cfg = (app.cfg.leggi()["smartthings"].get("refresh")) or {}
        sv = app.servizio("st")
        i = getattr(sv, "refresh_info", None) or {}
        return {"attivo": bool(cfg.get("attivo")), "stato": i.get("stato", "spento"), "ogni": _ogni_refresh(cfg),
                "inviati": i.get("inviati", 0), "ultimo": i.get("ultimo"), "messaggio": i.get("messaggio")}
    except Exception:
        return {"attivo": False, "stato": "spento"}


def _ridecodifica_st(app):
    """Rifa' la decodifica dei dati grezzi salvati: (campioni, valori). Tocca solo i periodi letti da SmartThings."""
    db, mappa = app.db, app.cfg.leggi()["mappa_ciclo"]
    storia = db.storia_fonte()
    with db.scrivi() as c:
        c.create_function("da_st", 1, lambda t: fonte_in(storia, t) == "smartthings")
        c.execute("DELETE FROM misure WHERE serie LIKE 'ciclo.%' AND da_st(ts)")
        c.execute("DELETE FROM ultimo WHERE serie LIKE 'ciclo.%' AND da_st(ts)")
        righe = c.execute("SELECT tipo, ts, hex FROM ciclo ORDER BY ts").fetchall()
        n = 0
        for tipo, ts, hx in righe:
            _, valori, _ = decodifica_ciclo(tipo, hx, mappa)
            for nome, v in valori.items():
                c.execute(SQL_MISURA, (f"ciclo.{nome}", ts, v))
                db._upsert_ultimo(c, f"ciclo.{nome}", ts, v, None)
                n += 1
        return len(righe), n


def _diagnostica_st(app, da):
    """I dati grezzi del ciclo da `da` in poi, con la decodifica: per esporta-diagnostica."""
    mappa, campioni = app.cfg.leggi()["mappa_ciclo"], []
    for tipo, ts, hx in app.db.tutti("SELECT tipo, ts, hex FROM ciclo WHERE ts>=? ORDER BY ts", da):
        _, valori, problema = decodifica_ciclo(tipo, hx, mappa)
        campioni.append({"ts": ts, "ora_utc": datetime.fromtimestamp(ts, UTC).strftime("%H:%M:%S"),
                         "tipo": tipo, "hex": hx, "decodificato": valori, "problema": problema})
    return {"mappa_ciclo": mappa, "campioni_ciclo": campioni}


NOMI[ST["sigla"]] = ST["nome"]
_funzioni = {"prepara": _prepara_st, "lettore": ServizioST, "comandi": ComandiST, "accesso": _accesso_st, "refresh": _refresh_st,
                 "ridecodifica": _ridecodifica_st, "diagnostica": _diagnostica_st}
FUNZIONI["smartthings"] = _funzioni
#@@PARTE web@@
# ==========================================================================
# WEB: server, API, tempo reale (il resto nei file p2_web_*.py)
# ==========================================================================

import gzip
import queue
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

WEB_ASSETS = {
    'app.css': r'''/* --casa --acs --est --en --amb sono usati anche da app.js come var(--${nome}): non toglierli se nel CSS non si vedono */
@font-face{font-family:Geist;font-weight:400 700;font-display:swap;src:url(data:font/woff2;base64,d09GMgABAAAAAHJoABMAAAABAPAAAHH1AAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAGoYFG4GfHhyHTD9IVkFSh1s/TVZBUjwGYD9TVEFUgTgAhRAvfhEICvZo3iMLhEIAMIGoaAE2AiQDiQAEIAWIGgeLSRsb8TXiaSfwQ3YDqtKW2nl5FB2o3S3CkCIhRyMj2DggCNCPTPT/n5V0yNDAXAKlra7q/QZ6lBBMBlImqGALZGVjltQTMVpDn1UF7ZU47AetFebEItFFyqShhLOZK9VfuANBq2GKZoCfPcy1uBOJ814DRVt/coTEWT0GHRk6PCAr3P4xn4nD9P8n6ylUr4a20NrXJT1JzgnJbfhhmf7QeQbkEacc8e2mSY9vt0yENv1ZyugXwW0mz3vbpDs4aPJhVhqC+F6mmzPAnRypIxJ6aK3eqtc9Pbv7gUIIc0FHrIAV0YGQIWAX+0+GVFg44Pl5fm5/7ntv9ZZsY4wxxqPGYMEYOFIkWphRCBMxCpGyQZGPo/1YjdGIURiFShtNlPHLCr6fX0D8k3/x1bn9PoAVIzCjFM2sECmGg5xGD0+6+Q8lWkGNDBUFwko2ZI+7yyV3Se4uyeUySSCTNRQcswUH/roWHdpWbUvHdv8tdMyBdq//eafWX7uWmzqAdR0o4s5kgCiL/LdnP/Frz7rKAp//BwSZEgQmMUVSZNkWWAiWZOBDO0xBbVAqMvDfg9tYeP65d7exXnsA/4lpQB1P04A1f/dyzvPxftOTvgQ05m/6Q259vgABEkKEqBEk4BMyxoh+l624zVK3y6k99trTivhXHUchaROM7k3Z5hMBuysw0Ro7v7LZ+3p6ZncWWPxPR4IjGVEqB5HDcHpXYHMKHAFlCBw782BOK0mWHcdJSjDQDnRmFgl6QBCnC5/XweN3v2W8Icx0m5SS1EkMsmQLrVpLoezr1zHidEitfr166+UGaAI0AeoHmsCmrvqOf8qp3xuUZiQLbBlYdaCU9i8RHY57OXRkL1+ue7l85hQp+WU3YDuOcET/yO1BBInkbVkLQ7ntF8A/PPzfuz92HHknkVC7vdoIAa+9r3+3qpvATFU3WXV9AnnsBJM90zVS9xe+VtWB+TyTZBPJ+0UQtZWdZbRW51Zlw9QvIKdCSybBjXm8WA1Typme57+/9+Uz66eVOw8oFsGm0sqeP55aQEsTjHGoC0YjqPl7U63S/wBCaHBcgyPzqXWfaz93z2BtrF2cMT668DLb/RsQ2hBSAyBnGk3OqAFqZxsyMx8QbwSSYwhwNAZSwDljDc+5D5C790lJp5aZW4z2jDPprM777ILwktxH8QXR1AXR1QRhdqENkvP/f5mz8+bmn7cZyuan9k8Y6EIuCtxEOGwkLsnsnsnPy2QobRJaW3pPpzRZqsWVKjxdoQVC4v+31qed3t0QsXBEjnVOhMKe+6q6Gj/0THZggWle19T0pD8sUBjURgKR0ZHx9vdf91XAAToZIVQIcjdPsnZbjKE9xC+QUJAnFIBn4k/7PBKlB6JlFeEYI/z1Sr/z3ai++ukcu7d/rkYKKUIhIYhIcEO+KzUnmFFTaR1o2Z0LHQUfrx6yZnWCaN1KP08pRRpjDDFCCIGkMXUpbdnds+9fIdxcwHrAy4BlHIQoRkoSGCRPPkAEPMnQYWA+Ch3i0wwJTCw6r+YgISLc21o0JFZu7Srm+5RG/kwjAyoKQ5+rLETuKg9ZGTJDYDNAxrOKoPQRhB4GTW/SfCR4ah2yDBrIRADfBzgOsDdgGwhQAIH/sNMFwCEYBLjvXta8AD9/AncBAZgnPvcdfCMBEwixsRTgWqtlQqPZaiak/dLj8iX5eeXzCqNq9HljyjhqnDAuGo+as2bSnDePWl6QsKatOTvuIE7cmXUOuqfdc+4F94r7Kfc5D+95eyP3dz0o7Y882PPg6gfXPCzNph/OPtz28OyHVzy8ct2Zl+aV+eT61Pr0+lnrl2w4i80bWzdmN3ZtnLPpHsxs7tg63mg2ggalcOkuvWV5ObY1s33WDslw7MRe/MSvMCkmw7tn7p7X5RylOHXSrb2vunY21buo3+kRifOBfKy/p3/Ln7ODs4adQW+QaamRxvqc4bnIuZFm1ENLlKIM5UgjE0scRpml8eNYiHOMaRibQwOkbWd2blNmMIvPnIWzdGInd6i5NdJwYzd3TdPDhvF6opowElbCSXjezFt6iZd72mPSkFJW8TF8OjVgfzJmjfnl5YB0fAq7lnd9yh+7NmfNJcY4zpAYSdL5/M4FzmT3FsWeV8ExABAgVwTDcrwoJinNci6kRpQbprQrTiApRsGHNAAI4O9DQ2pEGZdVzkAsQIgHqQPACUIAB++z85HlDQGz7nubhdjmlPjxoDy6yEkH2fHhrPkgO+V3UQYoEcApCzhQ3LPl5CtyMkA1eQHITzXbABADgo5BZoR5BFrp1xICTBY9TD5oI+gg/dLFEKITQEgYNKEHJTRhOhwIAbesfkKAhGGPgHAcAQhFcAkhPHXJbOSmqaleYv9xVDktlfVyxYQmWNgETSCBg5AkhEfNyxOgw4uJVbKLGO5EVbL/4UjZbOX5knxNFeS2v8szinFBc29m2L+9C5/UVBscdZIqSJ/cnrSOm090fnuQgafcg/PoKbX/vbx4lS6KHjklETQJgBnwYZ6s/HE2bGAtV7Ol5EUQQxJEV4Fx0y1upGwBEB8n1XCVWzvEl7u/2p7AkdcOvthyKRaUJSUPSrC3y1wMRUVSPxNXZTCfcqVflVPIRm6mJruyIaUPf35WpStt3Zl426Doo6txiaxnQQD96O8gKVN2349Xie4vPBk/D7rDcnPtMib1WBjVrEGnP5XKhIFKBY82lyC3WQaY5SMQ+x2S0b0JiRmn8jBhTZuTGYe7G3LbtRmEkqvOmgO7A3rJ8IM4esXwgeRlhcPr9RqvlW7zDSTbVXk0DPE/Cjqnj915G9SDXhYPOLLdddmwzZBa5w+V9EpbBgs56/Ihl2rL1g1Zy8mtW2rjySekvBZd4iaXyh2tGeIRPyQC1rCjgygm1P1AdeQ7UhTU5pMmZkc1Uk8OGTno8wNBan3l5H/ovq472XMkTkeKX5rGmgGIAkaeoKgDLJkg0WQYJIbnGApSkZuMOWK4k7GhewTWWIKGjTRub10psojabGAkKawAFl3ERBJzgrik7+jOXafEiTk7y2AhSadIxBUe7sZmEj7rxHeTtIhhzviR7hiw/xucoQRcIlO8bLdHEBF4jQGRRL26wDIst7kuDVz77YsAZwCOAuwF2Mpq28ohtzqLnHpjnKWTsACtdBCCMIZ2ghKHaD1EOEUhfLzXKzdbTNmluqh02P/48iHyYt1S1FdVlcLhZfHBrk+FLTn/7XKyVJXK3Pyf9ZVkIQpS1MWliAvxWA7rz68h8rD7/+Zg26ZYsmggiwg900GijgvE8xOo318lQlqEi/x/Vj3vQRxykxbjJBsWpkVU63KmWAL6q/6V5NXAbIsbAaOzlwbMWVcyLbLmwanHJjX9x4Kds6tYgXdAxhzwWO7OynonqWA3CQCzkMcyeLEawfwKa9gZI7jWdc46dCc7fvfnLQrbdb2zciFmZ4QktnRMVE0VFbAKIxMHIJrV8OX7KGI2clgKP6bgzp6SBe6AgU0I48nwYTEyORqunAIGZQwNVhedQJ9EHl1tthRudjbZiFKLK8DkYoSR/TE6SYaryCoRIXgWKM6QSPAIBDrhmZO3GkuEC4+HNPkfoHECuGwizs5gmCXZHVGIJrNMRGAJlupl0GBbKqMaZKte/C/sf2UMEz59ycpKOLCpFBGgrab/scYRbpBuek2vgir0u7gezkrPo+cBcWPpy92h2BsycAi+a3cEj16c11IO4y4ezW+jDwayudzR8nY8dcENuVf9/r4W+5mEs4326fh7FNO+PcLted70o7cbxqY+8vIBfKWkdH3m2JHilCAJNLR3nc7h5kcw2u3anmt14ujU9rRU9/zYW6Fq1fYTCKW/0/h88rgtXj2tngnHT/14AP0c9Bs8eKwr2usHWt/h4mSBTnlvUwK02Rml0xpPiPwIZ5LANVFgedlrs5SBY/doaayPkhv3VFHNI7fNyGKAfACmB44fasc/GhVgUX7/mG43nj7q5bwmdx+eS7a0Tdb+lm9h/KQlGUNdnLLu1fMRMZVdULfPKejOdP54P8unkG/v1SfXAnh1wWyN3w4LtinecXmWRJ533+UOnsEwS2uog9YSfSR+Fo4QH9H71rYHHcFzYz+2o9q8yxmbZL70PRHz0Hnl1lPYVtgPLiu1QqtZFClWolSZchWuue6Gm+rUa9Ki1X2PtevQpUevF1557Y33BvztH//6z/8GDQkFYQgHxGoEEGc/l5J0UrjBrSZhIVPEVjGREkKlcGWkylmpCGtJgd4npo4gtxDuYKjH1ISnBUcrvvvEnoSN/EQ6gdSFrRupB1svmj50L9C8DHqjyfIGuN4TGHjtYOTtTI5Owhofj4gQdzF8pQUMbGLErsBj6lthRXxYsgdYq4JXpWIicSh/sugQiQhAYxIlmJGOEkJXZp9qT/Xqg7R2mc8CUtY/na3nOHKTE8wd6VSf/6VQTbU+AZhnFHghgFzvUwCYB5IiAD2TGGGCGOl5QBiKlTnituf6CPq/+pRxGO+cHa+tsSnU0VcN6ugeY5PZ+0u1r9F71zdQjy4FF0BrVnn4/ZryjtJndtGYRSr3EYKPhiFnIEqDNqhRVm9Tj/KnclkXY1pTxYS5leLXxadRUcBluIxoDf8ZqFA6LngonjuWc1r6/q56+pR/VPpZSNHRwWcUIUVzrZRPY6n+542eLq8NBZXrPZa5rqWqzplSSduYZ17nUel3d1ppTv0+N2r04yWT1PBBVtMRUhJLF2GWGxY5OypSQzsEOYz+h3u5urMjPWtTHVWuMmaZSt1FCvmZpdvcFPMU5s3KboDilhTwGYx4g6xYNOMskUh5UHNHWWU/bWyyleEz7/OelBq7C+djOYlXiBKMnbMaRlVZFI+mpbRF5U1SbEphU9vDcnSdkLBYEWAbH6mypQdfRlfr9BIVO+OPdHt+J+eR049EWsT1LhOC8e4FvdpBSWl5f5dR9ScCEfKo+rQk8Y/BkfvDEgP3+Tbw4Yjf04K+O5Ae21GPbPMlVuEnL0MMsD0qL4jW3hDAR7KaTSRlLGqUKLjOUnqj66GXPOvXuCUPQrvqpwqaRbTREMpFaf2UbA98qSxn0M3HmMQ1ty+TokQDqyFaPXJN+rvmzPGK2onTLVAtt5q3KQeXR3BzXGwytb1gaRM8QXMiYk51882flAczxxTVtqu8WPGZJ8WdOkZFgxDMdM5xH1u0b6FqlcrImaOz00m2JbyJ/3XAkA3pJfAZUSAlXZ7APg5aCbovrIlDet34dxRrTIHdwI4cS5Mr1G4eoyku3SbHXCthBmCDNk2oXuRmkFzf48jbR2QjhsU9ZKNgFMR93yWLfLft8HZ5lTlTSVFwfORNxJ4MWaktMffqqj9MN8cMJLVP9Hi3lCp8sDzuxWVGa3BkTZZufEODHrAIbsYHWb0lJUpRvajeMJgDuojjjYi4jWn0Rrcnr2bMDx4N8xjQijzCxeBGh1m+bF1PscXwlgZSCFKi6nEUfLMa+SA44inXkyyVZe3q47qcK/hCL+E3Qt+0Jz3TzeL+lMCdMAYDm4CU5NLiXQyWaFqOcyNfxQVKCYUGe/NlPaWP9SSepHoCK3QBSQvFz/5XArfRCPX+JYIlIw+hWQ50XOh5wFs3DggwcezEfDZiX/wIE/xfl6p3/qHpCcbRpp2kb80vuTQTaaX3orX9GOfjCX9ZI3aJUUO/465P/CuFa0/MtiuLk/aX7PBfzKG6GQYdZTEHthV92/xoXiP2F5iS4kX2Q50p7ou1vgO63Ibu8CQtuBb71rZGWIzK5zervk/rJ/v8xr5nX4snNxbX6W8jX+FGG8XUi5xf++Ssb6v4rHtcs+CDrKYDpACORID2U7pLeFniXcgPt5nZwafpbKpnPkrBuMhilp57/zfvWmtFHx3bbGZ/upTQr3cZYeyt/maAklQGjwUwE5wSvekzK/rcG+rix6tKNBf1J2+ZadYedLtY8X/9mGg9qA4aliJ5WznfW0bF62bflxWcZirosHPLxkWXz6V8Uh5mPZmUyhZ78t2MKG5FIT4lS59ISqJ/033I/p/Od+YIdZUEvrpg5WF+KkpilGI1meJl1r7QZhytm6fhpvg056Y1q390ScU5+3rBrEYw1zr1pc073f8XVc+mr/vk9Xcnta50d/qH7o2yqcUJ3Do+FWDT5jthAFCfG3f3wCfcZ+6YeprauI51H1ZDljh64WW9Ks9vwYg/JVs3bk3ll2zKyuCjUldKY8xKZDmXCRo6Kcw7B0Xw4If8ZOPaK691/Gd/4z22PqbS8R4atQiyfRe+TEmuEdp1QHBzirn2Uu7D0K+Uf12ZS5HzEE3vFWpru+icCIMVaxtWj92kdK/c1qO/PUea0ZFV+PBo7Q8PGVgzuBkfZGl2yBzfWbKoQc4TWdtOHODXljBvgF52RzZ1VG2Ouwse8W2Oth764Dkuc73DO1K39NRnDVIGcoR9Do1+8V+t0c0kIVHuFeKOFNbP7D/Zd87g+ABstf0NM4Wr7NtwIs9n1PNfF+WXWSj948xMR0nbG0ZE7VVF1fNME7SHsqSHn4C9vnHXcIWwF9LRMg+UEXcg49UI3P0vCRmtvVK+Mv5Nx/c/ork/DTJI/0c+riOuGTlG/venAS75t4Wi8Ost9Nha+QsSQxBHR98+2JmICvL+u9eEoXK3ept/y1F86y0HIWc/HoFogsEh/cuLu9+fEDcIGIbkKayK+ccZgwdJr92oQN+6UIVVrqlTpn47oFLTBddqcd86jy+4WbtOW3RfcLter+3w5oC93r/1PgPBYT/M0RHTZtSiyS2tdbtB2xcWq+xHAmRoZFFfixpMZF9y8GSXJbAj68q4aQ4cMi647IZaU1xzodL3YSVcMUsVnBGvgVoSc8bzsjcBmZ/KxPJVpxBKrch0OJmdcFilCgurpu8ld1xkcj6LgWaXlamLCLOzp8BWmVFY2ZazrktdyN103XGbrXfIFpNsN5N9jsQSdeJbRVJXu9hrTC3bl/AzXgRQ4ETCy3CJOVDAqeJOCDPzkbGf7bbaCvucrg19+qncKWnoldLJhqI2dTBFZmnUAwdTYXLWnmL8jxgPYaEjkRA2DhwXF8LDg+MTQ6xZw0nYQeTsSSk4YKM4QZx5wKlpIFpaOB0dxJMnnJ4ej5dhmIx8cfjxY8VfAK5AgSSChCNEiIBESoAxMREaZRTMaJMgiZKIJUuGmJlZm2IqmlRzYOaai2aeeZA0aTDzzUeTLh1mgQWQDBn4Mi3EsMhiLEssIbLUciy5ctnIs5JQvnx8qxRQKFRIZrXVPFlYeCtSxKBYMY0SJdRKlZIpU8ZLuXIeKlTQueY6gRtuslWnjsAtt9i54w5HTZq4adHCVatWKnfd5eCeeyj33af1xBN67ToIdOrkrEsXF926OevRw0WvXnJ9+th74QW5l16y98prTt54Q+m999wNGODj7+BAwoyBMNGxsDCQSFxsHAJcXDgeHnt8IgxiYu6sWSNJ2MHI2WNRUOBx4ECC4gTjzB3OgwcGNTUFjSbmiljNZeHhl81NGJrobV0N7ArNjEYYAyNGCzF6KMJxk0KYxJhlu8TNzoqGWRlaIOVMzonRMJ50vBloyVmTxdoJKUu9RDs+Qx/jwIVr9A4ZL7COatxRDRrFEcWRGw8aTu+xIToRgPW55215KRrfflG9Tuy3af69AjnSTIQIsZD4BKwIiXjQ0TNJNl+e20PFpjHGc/H4wtuYYyNA+v6p6uJTJGayNEuZndEjePJXCc28Ofu9laAc7m/ilX+hiIsbBufh5UNq0y4tIysnr6BLz/4c+4VpbegQkaWq3SEQ0VRVVVVVbW389pLOdY4tozb+LEEAmiwpIhhoBvW9JomH29GXvhH0LI1ECpMFkibTGftx+bLhc5AHK6yV6E1kzCIZjJYDM3tDgf11Pif/L/JJeBZhbHlRJAVJW4eOP6Yjth47nrRzaJK6W3yEr9tnNyO9z9iRxt/r27H9toYzol4iMztL0FkKMEk/N37i8mjifJQf44FD4XeRciKSpyjxi07HYdaij0X8adHNaYkL0dkZtY8OzoHKloSCOL+BOHwsDAS8rFLsMtxjkclHSHRhpcadxojtcNub5tsjLaqSz8o7PerVUiIwIVgr7Ox0iQZ4OQSKlADpF5j7foVbgvP7kwz6DcFeDD9+bTxMV2EGXTmPX2YZIDt/9nR2xERY6ZiNzh8jz1QNStUkww9DRZDziQ8iD0+c3ikYZI3NoAzBj4UOCCUSDhFCdJT0atjRLfaAM5C/sjC91zHwkdVsdqO0RwvmPR0ETAEzdoyCHMOPxFns7NudSeiElmzERah+rE0kSwiNA8STjBxpRP24C0bKSNDR80h4Yo42wHAaccgvBNIww3xrx+jNcjSYiEoqKxRkTa3GmEYQAUFISnRC6RiJVgQFE45sY5B87MGDUJyYTU5KOMGfZhWE2gBywOZNXL9981Dk4YfL8/DR2Qul0RywtL8oalIK8cfwE8aQG6ln85YI27NzgRHgj+UbDnh2H2N620rRpsyLNsqcNRaAM4WTIcg/QSCj8NxRxQLRTHKj1gxx3EyEhQUcCCn/T9PCQgxERzh4EJkomZdFcpilyqCzUJblZ//yJBrZMiWaZ7wU843P+jAfDBgSZxcTlpTWj+LOhnOYYBdAfjkU3KosArF01pB4CWfAhGHAJu7BECiw06SwEQv0z6NxtWRpYUggzJTvchZxwQ0CB1zeFBJJVpjK01LLWBlnrC9dXcpRGhzAAr0lllRSzOxvi2U4lTTBbCHg8eCA8wE7Azb5g78v+GjuC8Ab7ombOX4La2+l/g4ovZsr91P9DNQ8Bw9fh4Z30vhduPLB/0n3p8tgCRCAl+xeHLg/9UDwUO9h/OTqy96b/jrq3sC6a8O0uW+zf6uwvTZnz/cUWgqrhfAuG9scaxJtYpbYv6clc6RPNsnpIrTvSC2nCpRPHaciFCktKz1XfrwyQb9Ke5lG5mtckOupLqye4huNo/wZ/gcCW0gJR4X3hVFxoTwrp+Rl+XH5JXVZfV59QX1Zdah+tVMd1iD9z/Z+/RH9PYNrftaqtM5ZT1rftLXOs+6y+4Z3y7cXPbj128e+27R+zfrd39/zwx0/PPzD8z9u2rx0866fvOU1O1t2rtm555f7f7+id13v+v4Z/Wv78wCUk9AD2IRK0GDTAWPzPmz208pvK8PW/uBS/ojuFKZx/7d1cC8AuO2EOYuMwSywcgGbFRG1E9yVQZsKREW6FxrI1UkEODP+yj0MQ4K5JvPgKjdc60fsvL3C46EOtaoQ//j/FwB1C+dRwEMAMjeNADsgIaN9OcAmSMAusPOvmrsIAeD0aFKI/z0Vo2j4iTFeqnTLWCAAzmcmSO5ZSPOhxWrq2MlY1gG5F3douf1oz4pJfPjKJHtWLVR69WJ5xQLB4gbMEA7OJgGL00St+KV2DApBzpO/fDWGLOTluFxKY8qhSwQncBbuvIOYklEKyolSUt5UABUxXOPo5LjecaOTcMiAHegF2OskdXLsBOANZz5HREkp+bttoPwrZ7n++3C0bwf+PzpP5kLOJza4AuC/76tXAeD721/ueHn95eGXs6s499SLRdwwOwtIEOACLw0A8CbO0l7LB8OrreSppI/c8kqzP0PAG6899kSTv1133zUtbrhpiP8MuuMPCImNi0/MmoQNOQUHFEfO1LR0POl5MfLlx1+g51q1ZR88SoogESJFi2UyymhjJEpmNkWKVHOlmS9dhkyLLLbEUrme+upZInDJbd/9pd+Ab97lEO+t0psofMhhPgXgbWdiy0/easgRTinQp8ZxJ9SjwxCYaBhYOEQErAjZkbIlw+PEjQtX7pT+pTKMgTcfATQWCDFcsDAjhAoXJUGckeJNMs54E8SYaqZppptthv/MslCWbDmWmWc5D3MyHwno1qNdpy4dEGAtDCLGQrYhBWYy3Tf0t4ytxYYJdoESBthFStn4sEuUEY+7TDn9K+AKKozWPreSVBvCrqITax3Y1XRh45RrHEXdWBPGV7a3YP6nD6w+HthkbwTdukB5FAAqrF/PE05vJ7kyE6HjLM1mCSwqcmMhHWyKFFYlNkhw6ERCmHJWE4HvEQMkOTGfEArxzL71ay1JA9dNK2wRKI4JIkgR24iJ5sbhqdSjmFPg43P1ZCykCSKxEX0c4eQittBwdG+aJHZBCTeZGHTXVZ40rXystxspzdro4J1RE4Gz2ciQmtTp9NIjthNCpLzFEP3QkimqVOyVBy24R1jdY/8YdKVl0mSXE6hzvdHIm4JXoUlZXEp9M1eexv1mZqAy5CHTKZfnx1Kf2RL3a8972jAFEEwPWZOu32Qp63WMYdo5Qst/bvnS/Sz21HZ70TZJcdZuxuFPzZBKjyU6OOmeDZwd1/NGPhLjykaGDO4lwJDa1J99j53SPxu8j8F2aXCsOLTALq8jFRaGHS7ZEIb5ZWBYs0V5DnFlhDJUqUPskorvPqGHifACJ3xcL03NF10p5oB8qKI01ipXS3KqDDop13CIj5GcnRmYsVjJqGu4QXNfQjtAqv0BhvqN5mkWB8mafk+P7eCmFaXXPYYWB8pES3KczpAjgEArYMvSOrdoIhSjpqBV6D8JFYP5WjC6qmLXoJf/SvyjZmMZ9X6y7oryup0CVnFv1SizHPYakAhx8Ad14kCcr5GQyUrdUbH8vNWiLZg7rsPLVyElqUMv9rmiO0fD4Dl62eERdTk6h0IPyqGdqm1nIYcIWwLtOZPWynIr20UZVfPc9MkCvTtXjI3DUcORKDkRtpKDA4ylMNqQt0H63JZr7WHyP90U33MDlElm2GGQ313D9gc+wUIUL56Ge1J8luaJuh564gi49rndqZYKhIvn9pSeimMXSD//qkYICjFcVtzHiN64XustjmU7sK9eX3mkWYn9qoYjB0ldUKZeLXDHpEZHvHqlrbdChNyQYoEXG52KoC6HFo8ZTGsA2kEb1sc99MHnVzkhXgAShFWC6Qy36OMjVpPnOhzeb30uQFauhta7ApeSjy9z5Q/p+7iIkqr4r8yaywxtUW7eU27nUY9qIkf48D+B84nTau2jUHBb0hy4/hDbly/6rUfHgFbDtGxUUWGdT24E6HZT/YGsP5EOSXzR0e00R9Rh7N5Uc0lOX67sltlnQV/ujZ73bkFkPQPLJ+wu9kXvau4B5fDt+OOCp1AGtrbLWlmly0tB9puwgztj5vz2F9mF0qtksX53NJIgSNi+LXNTK3BiS2PKmgYyitSsCmypmLmuY2m9lgMPYsw1F5RWjf9S/gvR6n05ndRxRCjVpcaex5zKu1FOOKOuYWsZtQ7t0Q5tvppbaUl4Fm11dRVkXeUQUVN/GTnIQ6Dfv3c9m8rerRGKxhS9062m5o3qI57bfN27T7dpgZucw8Yw5jjAQJC0LeXYR2nzub+OYWRsCEc67H/PCoLmXEfq0K8iBmjgqoI7NXGZFK1qnKf9JLrzu739GBZ11dEepqVOqZb3LnX/qkFl/Ork+IDr/hditIFKs2gMP+e/eizc6/ZH9333NFR16mp/cJbrvRccXrmfmUqcr/jOnCf3G6NHGxTiNXLAePrzqUtP+/vzqJsbui2oUduXP5MmnQggAuPfrg0W7m2JK95KhahH3njTacHhli+Uh34v20irQULNcIkVoznYZzNGbFHuMInd9Q7ldk6vw2f3efu8/OFNr/095sAaisaFTgeWxrN8JqENT6AK0YL9xFMRejmPBf1u+qrSB6z4862u+MIZmr8BbgCay3ImvWFh/RvHod+v2BYYGaQmLBH6EK4jcsmWu4nVbNf8nnzQGodNDKSP9aX314clmKvn+bAp+TLpTgIFeW26UP596v0cuQyL7gwHwPkwi1yoRe3frjnM93PperXQf2NW8L44tVLq5YKB5DLFLseS2hZxBWdTuYH/TtC/rNGGOWkNEu2jdfLmbD3LkvStNOPBXDSDEL3sHmGlv44SajDUAbrGOLg5gtvVUPtYa+D8iXgL2bgWMNSa3mXwmytogwQ1MlCQJbb0UoP7xTG15pb5lJ8itWoqgfLI01oVYXgwSo2wYyQsyN4rm+P0P22wLdT+xQ0bxPk7lVOM3eby5EwWN4B706pWmvzP+uvRcY95h+5fidijgHMNROFgrzZVVf5vlexT8dFo2Wa1leeya1o4WBrwnOQRGCZpxpnmURmqSO8w99eXa9Md4kXbypMd9k1T0CrBQevuqmDlMj7Tfuq9nZ8Ah8rNmYMUw3FUN5Pu7vr/DMzJ2C8cumCHu5QLCv5Azm9k4cq9WVvTBsTpbuFaHlfg0o/N3OsqD4ynS22p1xorVFJWjjXThZIUAXITGUy/ORwlw5GwxYHDCiuqli29jdFiu264wz5Po1nIRm4wPisiX3rpckz7SadJMWMuiEUs6vNRrNGrE2qtdBTiX+pEIzcojzRb787yXP1pRD2JtphXGT8PXynXgZAPSZYJzeAeancGKsOiFmcnHe7+A9Y7tcWBZFMU51annbWZVSl/hd56+MJLcIOTtOIeywiL+yzFFPxhAkiyRj82bznPamDK70ac806Rn0ComUE7/KI7GybET2F4K19ThqOkWDyKn0kme7h4ifO/ZdOYy6RDHPwNaBYzTRwkFxlYRsGdrFi6moUteSA36MMH2zrse/IRiOZ/6P3N7NrPHKPaVPKrAacsW+1Gx89J2X+nyXrB8o+LNrh0Pl7XN9qhqWelYUuLWvdfPZa6K2NL9SFzedpjhh+8Ge+m9DIW7xeN6Zh80Cv71abv+83v/ZS893qf2+at3Pahcwgq/15fNOEU9Anxk1Gm9pvRBKhcf+V34f7EHDB/RtGnn6wXB38Mq5BVIDH9w+aN8YxU4MT4Kla8o41o39i+6kpwGiNMej1hxabpW4igUaOntP5bQDc7tSdCnhoeJk/viaa23rh1aX+MtdjTHo4iecSwJRYzbM7DSGuubWEgxlro9QxvsIPE9NsHHzg3dfe9Z0/uCm7buHHb9p2iNXp6g3/SHZ8kAonPBuh7P98OTKFTWwNbp5Kgk529MYWf7u72nNndlg2tsiCdCx1R1kIkysT9WVJ6vc8v25LzkLa4XpGa//RdTcHOuv3yv2A8KQbmaSb64OUHo4xCq926Iuo04LKhnFXfD9xhFljtCjsQdyvz7HbErxvJ2gi2abe29S5VCfd1/uqPZ7/M8G+Z2r1b3JoPCx8U1iwB/0ne8NPi8xDrkv0DzPSWSCYLBti5vRHfqeFh3+m90VxeNNWteSolywXxDli3ORbTbelAcIw11tnczCLQzy7safWc7u3D70RKFqhRcyF3gsY/sQasnwXoO7P55fufDJIFt3oLHVRt7cBJooArtwZp1Za8GySm/86awRxiSveryLsqO+6iKBh2UJvoLrDqED3jpxwQ1Gb6Z+iZ0bHBfN4ffe/Q3kdqQoyetX805XenPWcKHfiZPZl8B4bDznSknbc7FOG+sh3LKq/ktyQ8mXnyDQFSuTVPrG6OUIukJ528DySmF3m6VcY2SN6MOyX+iAM3sRwVz4fLZkyd1mc5Q/91eBwWqw/CzwKSHVhrQXtYrigrK8MonkHpXOHgNnzIiOlKf2WbQuzSmPWxTiVG9Bsdufn2KCsmhjCeBvJZVQ3XyHq8PLK0w9xMqqy2WL8cvB16h15CvzMEIuzAGpt9xP8s01STrWEY1afaR0Yl1qAh+VbhzUISXAEfXLBH9pF7yfR/Zmr0enbxtiiAP0s+bc+fq32sNvtp6louf6EhZIA/l7/dnv+Xx8zr4kYgj6xf0U+/0DzJbKPBu6WBNg+CkD6GfbERtjpsum8uR+YtxocSsXz3UO6t8mfZS3H5khLutFy4r50hOVxMgwsFaDN/qi66o4HnBu+Xkjm3Sy91eBtOXawCsSYE0X1yNDKP7RmMh3P9ff0rDoxYA+kWAXYS4QpgRc3U0sektYKJGdTTAxs30LRxfReCOTvt+PGJrthaTFMhpxqSz0TnVaKrYl8hPJbX6zJZCBxApbqQvGsO6Z2m/5IH1To0B+vWh0Ki4ccHJ2FfZzzh63AonFJu2GrmRhAZUJTiPbBpA02b1vcguCUpNvknwqwxTK/F/B2JBExsdE27ErIJE5OUAXapMwtr1odCpOnPH6cm3Bz5i572ziFjUTmflNllDRGztSFsl8rQQEciHugEXy3arOje3Da0xXzHxmBqfgWWXHCDl1rfdCL1bQnWazENk5RpKAyD6SJSG94QEmy+YVcviVGJpI+KYpg/Hgrh0xNwSqXw78MYZILdbhon6j7gmCdn8AYcVJ00xHkW571h1iNPWtxeg5ERBRVquMNhHPZ4DUN5B6SPqKpp6iurLlKQ4osQfxL453EJRCxFvclAgEgCapoW7Zv82blSbCCUwpgpRFt8Wkxv9/lwMxhdTpcD4hAuWflLA5cWom+4yR/PC0U1A8+/36nP3/NzoXcCnJPeqk7T8SVAIMXbnwrfnPGHdz3raBQ6GU8J/M3G++CGZoNPKojaQzTs1rl1vEwtJLfQFpeCNPEyHFhmoZJsO3pLDVorshAafkwfOs9ULIPKhRbCi9cVpVhvdaKQphjDemAcok0bam4So0ZE5dUqB+ShO4miwUeNCbOFzPrkG0800VRGitDqoq2Xrzv0hpMstLair1MKSbhhh6MpDEtK+iWYn3OU0OBL+2SNRprKfAZSMPzqnjd0kI4TU2rAQXqdFjbAVSvwxsF6gB2ir7u8tQitFuUjtybM4keLBomrz3hCkqaww9FpXJTyfByAKsfnjg8tgCGrXk2phN47m+1gSSmWbome9MKszbOo9jbBUsmqKLYoKKoWuzpibWhE3uLDw6yqSWOzId640o685lsYFojF2AAFqJ9gTXub2pHuzQWQEIMWg2sxhTKoTd7QvcZO2UnaYhd3eTnGZrLZ6rRpZBesZpfb8RModyMOdB5dzP29wYtLZ3AZDv4sZLIrGaKtPq3bYHNRLjNdTt0wzbZHUfDav60Sxy5uZoI9cOV2G64/v/F87OltOJ8Yva7V+7fvHyD7L/tcUXpiZttM9rG5/1qU3vfK/ldA/hBuqTmRbqj9z/zEzecPu/u/Sl87qwHeNDHsxE/uP/5hHEyOqv+StAwZ+pY2FtXW/OoKzR0j9DY3hsIbF00sKDHXf1taWdtQl+572yhYyVseKDs0WlYeBC+MEvEkRUmD8MVTpIq8dtF5teqCSHxRSd+SgDy0IfjQE9Gd+yTD2czGKHJqaAg5vTHGhFmzaNg8lRIzwUTm4M5E8xYaslpIUzexM/4PRnBp8UHcLPjIJkamgdkjXTPS26lbcPFBLu+nr/EwvhJXlFVa2L5+GCuotAmLtomgYYyfUqYLwp00aGaPbO4rDkdYLHtEB0t9Vb/IXa0On57W2wIKiw7Vu1BU0xdlLSDXprvcBakuZIICFLW4nFmQKxAIlFqtACXHO4n0O4nXI3TkOPNlEQ10bE+PwhrFo6z1jBn2hGmPku/GBGoFKWIlpLt307Y61t/pRir5rm6rqc/lsvUNWoCWTQ24jTfmIjXH7Ku6IDJVSFTi0fnnT5oi2UNzjlTc3kNxVWinydiDEbaBAbMriEYipILngvktcg9f4lIo+B6XGJztM7058AwRO07/QkRyQ9OaF9eAFrZ3RAa1On3xrKes4t+4F9Lrwzml05lX6sJ6CPM+X+Eti2V9Tqh1tcwbJBN22BrAo5EgboUTdiIBufQGldOEwKhJZXDpAZsd6WMqHLF5D/+sjiZ3g1vgKqjgdjo7LeZ+nLAN9Jtd0QG/Zn82Wn3Y1tdhsaEKjCd2qRR8r0uiVDjFPI9CyXfDAqBm+4ej1lNDQ9bTwzF/gMYtp4aHBFF/MEQf3DlBH+rPGzo0sTN0EHTS2+jZxbfgaGV//56fcBDxiIWTRcx68633vxL6hCP4nbfvtXqjD3I6Aq43BJM87qiwqsFRVTzpfit7Jnj8asPopxD+Z0RD3ckk3eVyia6ibtTU3OJCEalbEv6T5HTZFT7w4d4vPoBh6K8UUFY1Py1UjAEBJH7mwFmzOHC0YqWpiquEv4ugiN0IW5Ry7WPj791Z+W8j2GtUXzzJ+W55i5DXVlMbkKwwrKhZsWL5O/V1Cyu+jztMRttvskber9WqBh1lBdeh2COqsz9av9YatbH7D/TtAfcYDaja/l2Yz2ka59WXNtVwH7RUv/9qwImSzOXeKqvJo7d5neCs0U4WeZT5+N04+Vrdj89yhWJ+8RSIOiwrB5Vd5HljcXO7rpMz4gT3GVHcqGk6YrnrJ67MrrFYf5Rxf7pLerpJg2XaDfx/1NZu4/MO7203cc/XXqteNmuizS6rvgYsJmLnA4BIsLU6jaZfo11fA8bam6+4kH8JkTuRPwSekoRtf7CJOQRoHmQOSCdlkyqNkDHdBQJPN85rZ+WEnzKfCotzvd8YfprAhU4eYyxLt0BxOX9l9Q/m1cdjmmlbYex1jhqBLTjhme+KslgOW67bgDnSKl3cLL53eGrtE5rc4+uX55+cjSZM8zsvqJmNr181u4f0zCvPfQX1mXyyqfpEXf2J6iZV6uvawaaNCii3xr6ma1U4uqAuBXwPwTzUCa7dcMU9EdP/S53nKxP/T13nO9sMBL3lwwlKfHBL75SngOR30kNWe/8gfiZApfqIVy7ybO/E8+/0lT/n2fTaq/Ntr1q7QbTXYzVu96sJ05OO9m4vWIbIWMoblGx4ryHY8N4GSdC7RCL1BDEHEmkSHkfgzaKrOyFPQh04oogA6NCDkEUOkVpLeleL3sxrZGqO6yDnEHoquh0Ng4Gn95vEN+iJ50+Axb1LE8Xt4PgrlXPgtTsrs3jA8RR23YY/7ypMzayeudux2gMSz0dxCicB9osV56kIa0GCtSBCcQ2YL7Jjk+LfOfhI0q/VarT9Go2ZEs4h5lz47c8L648udbDdYNY0HbcPf5DEd9a2ImeltjxFkWITyW8AAUbhyt5K6/BtNHNyMG87M7LuJJQePBOO39pLydYGEZ30VMtHlxSOmiYT1SLya2F1b9Ju1+DSQ8fmJTD2CxWu8mWjVSpDd7LVuXUblA5s17Xn1TeGW5Hrb4CT2o7Khy7tUb7P8YqaOurFLc/WeaVquRPMZedXp+PSFajZgfT+wKrzJRi/BuPyYZkBjpHqk88q8sH5pdz+/9L5nPepbL2FVMHLi+5/h25xypSQST8Yft20gruaKzzPrzy8E1QqnQW5IWa1GmIdcuTj6dHrkHWg2gZnpHoKYlibnXq7VNG+rM7eQrDhxQFBmN/8N/60w1mmQuI8izkm0HlyIdZGl8JQ9+2/Kusgd4WvPCrxtAgP7z2wXirRQAlenU7W1dRQhZfzq///0LJlT6LVYHepd1yfy+nHvT79WC43rvf6xtJkzOfVj6MxAWnKN5NEc4fZLJpq9rjJVGgmAo00Elk9prhG1Wa1qpKIbFISfIXT7CsO7RVxr/9LJPobXdfMvhn4Rk4oMUoEhj9kSItxXJQ2GEQjJS1a0y5KR2gX77CnjNq0yaRtTxns9jYDdPv9mG4zNkPijNEuk9RVf+Zdb0NWSVffrqr9ZWnlj7UqEJzfnNStsS1ba9N2W11OmpNTfH21XspPGVPXiQw8cUziEonRlhaxyyWUUFoodlloagisaTGPX9fYWMfncYDbBy0fhbQfgXhvgkrsTRMZKkP+UnHgpVLrB2izrDiO9yCm9fSB8Kkd47T7bjem9PqU0SiaPtyYFBuc/B/7BYL+H/mCH1MQp36c2jAyPj5aNzY+NhrU8fpRZWSPMj7yX5egJroOX1eDUSNmZxfLGWZlpC6Cq1cgVfKmhhdCokAFWZmSC1G1URfJK9zeXr09sznCwkQON1ft8FiU9W8Sde4yZmneKCGUZmukVw5OsqEurTct2ub3C7f7Ml1ayJYzOLOL7VEW2x6ijFDU07I14G/ZGsUhazi+yBlnlSJIT6fl0m/4vhJs/Bh+qgQD+sCgOW1bULFiCG+fZsN1em0kpTJ7UnIV2ZeZ958DeTN/yyxv+dtnH8JPR5t7vj4eBuHdxDRx5QAxTQgbnyS3fda9S7y7dIaYJoDg7w8fDyb6+vKdrZ1skAeLVJzy6upyDlpb23mvNvdm4mm31UXlp565G9bRNz5YsjTTV55KA1/WkYZchhgI8Sfx0s4niSdLLxN0NSD1edPdL+nzrNKVj2rIgCtn5D+zb99tFStPq1MSsNXxQAy/4zcg2DTa0MU40PbxwqHAlV6YiYUYJgojoSgTCsVgi2iXVrtLJJykT/Xk5Yex0//SeB/88TqdVqPpFy0VpnYfDBzszFMHU9uSfo1GwCwKAEk2HUkzkksIwXgoujnp2AwkIYfGokp0LBxD8cyS53cZnI1ZPE6R0XF/Y9OtCqMIc4LtNgEi6OicPbO9fLT85zcobq/gLFxkYpd3VKhX4MIq2aI/nIUVRq5aaAXqAfdCdzGKjbsGeV8Q8oWbc+sXAwoJyQEXlE52oL4xKTEJ9r6j/9O9Oxc9tV04LxJd0l9PDrFHL3dfahFh1QXaGESQt5FJmmDVn1c+h3550a1K/hYMr+i1E/VXgN0gQB8S/nc+FeTAliAbtgcZsKeSBcfc/jgXbuMqeGARNrQJuQOIW2wRP8ywMZ83PuRRkA2lQQZUVrBgG2yCJBiD7KGDQcbQ8QrWUBPyChL9HDsKiUuxM+5WCgXZcC3IgNs1LLh3osV6Z5hV8OBI7MUQTOWFg8oL1coL52P/wuFhHBRUNYDXWtjTkjWMOexkZUMR5EKlx4tHpCe8KY5lqx/0viT2ljS0EiPLY+VibA3TiRrSnRp2A8+W/AjkHus5Jj/CNIBH+iPF400eThVORAUIgwKEUICboEK0GRYy4gkNYnNjnMkWd0syb5mDZjMWhOAujZdS4BqWeowUMUUHTKkndWR3Y5Mhf42JiiCpMGdUMpDOSMuexvLHwiv62ytuXsmvXmn3ypZ75f9nKqac2jsJ/r9P1Sl1Wp1RZ9U5dZ4u0P1Smx6ks+ljnMJpnMFZnMN5XKBa2Y389N1VRwbwzqR+/MyKs9mgzqh41B+6th5AX2fRpwy3uI/tdabdBMYbLiPZmJy4HvDn7L66B7gxTUisrzt0U6rtcE2AcSsKlnXzUgOgDf7Dhz4PtC+6qDwM6PmNs+JknB3nxnlxPhL+iB5/9ZdfPevaZ1+3v/m/Gb68D3jXo4NfugWqBuYB/o8Y5MpSjl7V2oN5eBDtuqLUvHQl2j6XrWmbuC6NmK1VfTmUWPuIvGzXMjVqa3YeESmnIl6Kd4+H9zCT6Z1r2GtzqM3FibU98rKvT5vuhwSYmUOJPYn19MTIgWz3cmg6iThtie5eTSgxAF3PmQtgK95Gw55BovNgA7BWM/FiNTFa/lu1jQmwYd3wAL9awAOC58NmHFIri11Zc0aHdLrYWVaUixPdD2/KhjhBGeRU2RAFo10/384HicrBzeAuSf9x5sJLNxEEcmkai1PScBL4TlyfSrydNflVw2jJciRrs7ylh+XO4GWpyNKnYW1Q7jGkTabqmanuQgz4MJbaC9xIB+gQid3E1TqKgfFUHHnKxZaCIMRSZVtT8yzihMtLp5vDVWvroEMkVptGHcXA2InDV8OsIlDEQk4A+TNNKPGk9XcamQM2puN1fX6yBmQWZE8esDvzsILCqibD2Dys0udHZaeEXliby4ZnOkVVfzfx+VgaVV57Gkc0NUul+nBN5F4HGtea7okQfq3WRLKFvEmy1efya/qcVsMpqxjw/78d6wHIQQA9N0aRxpshR4G1GnLQyRbc6x4v22xRxXqkycjhHM6F1AePUKaKQwkt0bKpTJbq8qn0K4ewqx7Vr0bXO2tPN91ldeebS/Nv89qatr1taYfa1dbXRxn2vbqP6h/t7/S7PdfbfWfCZO6a/D69NA2YFk5fvSZnCE2mRaQpS+dRG17EinP8B/+HtqLD6AK6h/53zXk2JtXwJzQC51m2ucYzfIAjnOdVPC1J+Zzslx8qdaue1TrNKa2GRekDfVDLVaLNOq2beihWdn2hKqvxxDPbzDdP+2nei3v+dr6Vd/n108vn+CY/y+9nItPJIJdiNlBFNbXcJkcF1S8JBzzJM5zpPJd4o/f4eONiS3TEhjjfBb2n3/43/+x/YmjySf777Jz9c2O6prGVykJpKos7Zlfusf0rhxmXvNSkO0a+8G81C2qW1whrDDV4TbxmXc2xmi9rHbVMbV/tutpdtWdrn6j9qPY7ThVHwLFyQpwRzh7OFGeG81FdSd2/6tH67oYFDTsbixuljQON440HG+9oPNc0v6mv6X2ulTvJnea+w/2KV8pz85K8dbwjvEd4P/FL+A38/fwH+M/xP+J/KygWLBcoBVHBhOAJwWvCEmGVMCjMCAeFm4X7hbcI7xY+Jvyv8Fnhm8JPhd+VTZERQp2CABMNsg5tfN98gEMKkQFWDuzrXyL/q816QqJ5bOkcd4T336hRzuD/875DM6eJqUw1c8Zj9fhrfP4hZPibJVBQwMGAkCsD8/UnzeOiIIQhzhx/wiY/ZXM5cxptUpDty5n8w1hhICU/aArLwIGQeeo6S35NuoMavBduOvz7Qfn003P8VVvfrTfsdROcHC/2xsN+vypbaH3qJ5rjju9veT9m4XEB1XUFocnCwf8jKJVPD/4aXZl3Sfu0eqGwemvwxuT6O3DPg//+3yPCC/Yp++LGFD8SmWpQBE5Qyul6To8e1OyqbWGAoA+QNKGCZUqJElxVi/cwXUcBeg/X7H5Id8ZbQurEZGPe7fHixLnkA0Vi3iYpskItuc0RjakVwFdNaApgSponCupq8R2xSEQ7KIn77b3bedXClLJQuLtHtG27JuEyX51PDU4unjUSLnp6Wv6AFw2QubrKpGkEUDkKPGhnRGokBqPJbo3CGWJjNQszs8/htUn/aBfDBJr5h99uPfNUxYRAiTYaFD+/WtQrmTWoV2SY//K+r1KmawScKJM4ZUB+vlPjEICjOMBVFM8CWcry9/pW34yeOTC4yn6tb8Jc6aDKG10oSimpB0rV6+ZvVQJch3lncCOyuNZdo3d5cPPpQRaZA+o4BeDzKq9x+ii39RV+xpddTm2nvebySvDNn7Gye6YZ7nLg4sdw56gmn/kENrk92xvJUjIGTdFgeUrpI93fm/MXFRBq8VlZuLM7fvwXaVO4eDH1AFUKJVCVu9cbj/3v9NrbFQnDMTgcHu5xi7UEdq4rdFVYnN0ifTpLO2M7TatS3SA/keMjVFQT4BqieQ5MHrW5dcBmAqmGBjfKmQh79Wn5kpjmSxbV/M8PK0WUIUFu22stOF9+vbW5/ZEuho4bTHQxu5tKrTgrqGlN52GekJKvtBFbl/fWoD4Igf+ZfZuKdhr89PQaBw0mNQVssEUFxR/lau3x8cvFwX1UGw8DFWq2pxaCsjdy8IViS1hZEV25/exsQ/eX85bA4gt4YM0jj8V12l8oOmCA2YbdEcDYGDoXKC9WsUKJczftX1TAvsW95Hi2i0mTFJBTCiCsZgxQ+lFe8UGz0QWxbIGMWCmhXslwCQJKQi5U3VFLED78SK0Om+JXKYewb5Wg1HW9Wv1fL1FVZUEn4a4yXDm4xxlUUO1EItxpjhDOdM/bgUqNfxcMFZ3VX0h4cNfiP2E+VVoC/jP0NmrOvPkBB2AUBmYtpbWSnbeo7vb2qqVslJ5wgHpzG/wxRg66Y+lxH/qav/MCf+jQ0wsByc14KBauF7GW44t//+jLX//6119fnEU2b+HUzcY02kf2nH4ADyKKHs+zZfUd+nIuB1VqbAm8vqgpXLn59PGJy/djC+H93lKp7OpD9canY7CsjIfh3oJD1hRKSVcRKMUOjadQ9Ii0i1m6qIOKkKcwdPOhKhGEZ7JlH7jrphM9rKOFh2zdws8JRDCm0T0uKoQ1nFqEjIlD+JPf67L8LIOoLIFvBkI/XnZz7c+kQ01ce3sOrz3zcWxyW7brSe+V3VsTwFc7qQJ8vessCZMBnFfOV5stDFs345o4HVHsywY/18acghJe6aROcNIzON9fFQfqiNYaEBLRyY/Fvyy8LKVST22nyx/z4ZnsngXJjUBhWYDbtQw6G2gpwWblnoGnhNzhTqfn2phLvQG2thtKPnAkPNcli+igpUTnDFgioq36/huPGUL+nXe2lh9IcOIMMtxMrVX5DcNF5d0FVJQK2B0HZKqFDcffq/r2sIzG9Ytvcur5iq4F2UrXc9So482eGA+u6uxRtVj4pCHGVgD3cri3whJZFUh+osFK1i1BVakC181Euz9radB+sY0cZ/VYTI+9wjleWBlMFNG6kGnLcf7VtUr99a9wg61VHlU5Oo4JC7mq0HcU5sLbSUQqRjpv1eCscrZjJ40UTtWCmNfihQh5qRqiYVX4ABnrMJ3KXcAPDO2AiqNBHuk8A8KMQlfA+lOAD7LFajo9SDiw8KleWlfgajGDngxzhZypJEUo6JulqQUh6gvXMQNmvkj1MSjlwNHW6a6lYQ20lSrDiC2rbvPUcFYYNQTiTgyFNK3Ph6vhhjqeqcOhL8ISLKK92kNDk1ZxeSdTEXhmNimMghyqBkvTsbVDKim2bMFQoTWJqyn32ipwyW96o0u0F5y7PDGrZAXWTi3DDsszBKnWH0D9tV2IasZWgFgtA4sRlJE0jVk1XSwRKHDYjwVE1Rkj+BR8StKb5cqwD9bzis+HnVA6HfcEk+BSddOecuSURYIrOajdYlm1DYlugYu0kInT5LsMl1LyAHObEk+VHT5uZcq1anYjopI0865ju/WM64Wzh5RJxXyauvBS/Wooa+yihuYS3Cm1D/qpq1/2JktLGai4vWlsGRc7lbCibrGSE06uIja4XDysY7tE1fLFMp9FLYXevO5r/cxpOzXDsVWBsi0ipJpTAIYijCukzQhttNAXIFQ61A+myDlrWBNCKLSXQoD2jCgs+miu6tvualTzJpFWNb2GlBOVXkjKEDF/NlpkENt6KqysSIRbTz5Zkn4WYQfIH5eOntTC7LLgirKd6op9i48mZ7K9nXSTGVAKDQNsJ/ZVMHMpC6pDunDYKv1DNfKTLtCpXtiydptgbJl6sS/88iV3kdkdrx0Bvkb/cmn/0uCnSx39Y4hzVpX6fX/F9CfBKurScZG7msXUpSME46cxYQP8m8659+vBRcMvoYVDVIEEA3BhYkQx+4OT/SrYg6v4PQ+vrAf2dkiDD4f/HicYM+wfEfqGO18iCGBosBEJGdM/ld1/Lp8HCQ4aeB80hRdRadxWgxm/LeNvTsYvRgiQEB+LtB/oZmzjSZhCyvotfsAOdtGjweLn/4eH78YIPqd8vuCcwuK9lQ9yG2Or2VwcyVhXDKrb7kjqolgXRTZdpIey3EbdDfdKBAiRBGka9YKpJiI5aljkFWF3SKCm24gvoO1UOMxktO7PSkIiWyPQcyhcuJVFHxvIqcmT8R/S8upiJAgTiUDAp6u2suRAdRsyTWmno/riVzMSFLjJGRibhhR7JyFGiw1IYuVXNuoqDN88Mw4M/qCulR7lax5BzqDecYpjFmzsYeBHBdxbdHRkJuupEXefwQQ6VY9PO001YvYZg9/Bn4O5Vk5fcpmCdiem29lcPJLRZEWqc56vd4bkDkkojiZ8SYrGStUUHPoO0yoNgvEhMO88H7/eT5GTsF9JYpc7qmnoB5f5QdGj5h/ZGI7glXLVT8Y5DqPLxbR2BWy//NaSuXW+y7Y5zBV4sIACDq3NsSQR9EP82IycbZ+KjwcW15ZaI4vjhJ5QB1UD3wnhlWQehGoPGfUVYuhE1GQkuvpHH8o+NDvPThwJTwKIjCguJJa1zZOMuy3mXTyN15QAnD6lozQMI8fq1de2MGbczPE4pl17+mkzdYbUwLKeklO2MmERVtr2H5Zz+TyCDFyB0RSRDxEVOzJPkA2Zylco5SBv27mwQ1/KV8mU42RvTgdZiGwcrPdy6P7vg9EIZme/8IVoKBQgfRAyUNVbJP0Jf5WpoxJYMIp1Xevx2uaaLBkYpr+qor38AqZuB5VpkWAO5sOdRSId3Tw5t3ck7dihJFnN+Trl0O27tzQrAPtInC9zXbD6TbEAN/N91Eau4WRnTUQGMWx64Yls+ns64i1k/E4cPHYneSnHGOA0GUiooTc4hioMbGRpOuuuep6cXPABYw9274LTB2ZkFxCL8QgYIVVNki4KKQgWi0qLpEXcyFk82q+m01to/hUTpg0mAMZwqfJwq6k9dQOyNkXdMDDN76AmsU9O72yQ1rA7n7EdAR1AyriQkww+zrVuFCk7WWo9EzmmgxBOwYe4WVIo96daSOR9L1BFMeSIQ+OUhG1ZxGaIuzhGVnLDSaCTzMFoZScrhFXYOAs0xvAfyvNJP7ruW5AsVSZmpNksOHFuZNw23ZxYocJhHpGRorPymhfsDWOch7WmDpTxMMAjPcalpqbQUwQGES1RRfXzpG8IrEIlwBUNvvhF/srGP/CZXneTT2kiLIW7SWa4VMFykBz+UsntKO3yyLvtNPZeuCztNregTkOb3R0JFR+2chOHmPylnm2H+VQaPc7oPvVNOpKb/RDAtQ2IzyZDcAkNdgAx1Ja63XuFfYvXE2H2RkLGxycYKOC1e6/AY78DYNEIvqWrWzhN08Wpit+gJAiyJQCPownK985D4MpQVbgyLg6gK+tHSBwn3C+/HErAeal+wLoaeGBcAfaskYuas6aH659IJxLt7uzsUAIMKZ9r5kcJNh7CP61N/ZME4GPSjwVwxmGuXP/Ngtm026E4nHPIM3ChS1WevzRI9ajTkSUKbC1a6FLQkIpYWDfGsDmZ5we5PC4AxhGtEOm8RtrwdEaDxKh2ne16Bj3jBEYzOp+ExKkOlKwawrjvBGtj8yvZCFOW6DuW2Z0urTqvdkh9XHAU+BJDuRWISbmAxJSmvRf1CAjV03yULlN+ZntfqnqsAQ27Z+bCvTzOye+O0FwDvM/km3k6Yl4RjJZPStVMccN6Gk56Jq0ZhRwQ5MKB3sbtgY3TAqBUdaBybUsyhMGVlxy98zF84XTuxYjdCfgGYAoR2kYMPetvGHmb63r4hRcBV9QjIs664d6ipZHxeOnUBCq42BwGBrvDWAUu7j4Hvgsq2KFEYanW6N0MwQEBpw+K+U6VuHrFw3To2fiLYE9Y5V8i9z1nr8+6ZxdLEt9p5DJSjF/QpWuGSYs7y60bl4xzCSxCWdRX5jKsirgfvl9o/3UuLkiF8B9KEr7STHZ2Gc4me2mpN/JlhaKGdqEsSOtVGmuymszFWugLbqowlIA3p8wseg86bckzgRNwzjzZbX2BqBBF0ahWyEqpatgiTWiGRBVp4OhAPcnDep0CPtpaLcp93amwSsNXIldVn5U2pBXYDpjRcmQt+crJQ+2d93GvF0Nh88zk9Ox0ODY+C3qB2NGZ6iy6TmD++AozCPCVq6RXFTjKHdSkISzVBo4r/7vCnfLeKMmj0dXiTFkWHErQgv49cAonOUWWNP8Qg8ThojSo8deN2+884pX+5mXf+dBunp5bti0dNiKTR2GRizx5jw2dVvHomn9qd73+ZN+urGpTTN1dgSa0YMYfLjID0kAxCVvNR6d5j0ltNYb/xlBFFg0HhG5OD9fMer3hBfsdTi912Cp9jBkzSsVnjB5apDW0y1z6aTodOrEbexT4aQH3Fh0f2Za1MeK9ivE4Ghs5bU01Ak+7CcYmgdidge/AfjgknDD77C5B8DbP8C1kBVcpYUQ+3yy0IfE0KOeN7ouwVp/cZ7dn82zYuPtlI5idhufypt9GdBT0JsLJQ+2LX45EggEP7qt+GEYFI5EQw6wYPsYG06WYq+xiLbOFypdSds79EtnmgUjVQjtNWAnsZs0uPUCsqXE5UaYZsUOGlmViGnTU4ECKUlxuUGWzV9lB8CXTt+JauyjqNeHZHKZA8njJJVkGbtez6LhdcpSuUGi2NZsnd+7ENCjbPpENVWoOl/aFviFMAnVVB+equyfaa8L7n4ZDyaEbfpSP6natdVAL4AAcFE62UimWJ2FsC+6mkqdOjRWEi15WOnSDJlQjCV89GwiPakqALSO1eP9BOrlxp9gFrO/FDZj8+fPPLV13aplX1JfRvq3rmvHlc0L3Md6dKCzF4IGsXYaiQSpt13vkEElLyq9O10Q0OfVbzhuhAeCAt03B7PNEgaJVkmS5YktFNK+WZPequaBDA3Mnxcegr3yNiceSkUg8wjRQ5EUJvi93PfOVzGUqvEuCD8NHhKfHCjH+4ZbaGilIeWxPWJaYLaMN3Tx1Qo5nPRyqqLRpHA6SYIGUOifxsp8l8XmxLomZtGdGFa+oNgvNyGZcxYFu2DWSLZy+SnJCnm918sgYirmtBAnEyMWZU+2pn3PUKO2NQ4UQ9dyJdiEGguQIIYKrZYQGbiVxz7V9jiWqhWdKi92sJguBbrsmT9rFgDNwzp0xSXkYr4sUmc0VOZ52h0/Mod32sDQcpTww14+bBq5JyJRReKceZynxuT2/+qAJ7/FSA13CjUKvidlfzB6S1uzcxzZR3QyTHdmsdgYIRclk2LMnfT5Xc8bPz+2VNRqOpD74PPRDMwujvuuRLON+62cSGT1YKqBDeGsx+78zTzxnHQ94ip2eRp7n5EQFwxBkEAKFUFRPe3UK67w/57VQKpp3c/lSZmeFIEKSUT9d+Z7d5nF42km8r9VQgEq5wwB9jNWmO9CeEh9ZZFUG7rDyaItwM3s4VgN1YqEzVdxdYLJiS0b48MNv2j7n4AuqjiwpW40DXOMWC/eU2lPO/NzziN15d1LwhTPdjBvZnfXEyNA+FaCA/Z5bA78lx7YewDY1NsLW0j+2UH9ZDdZy2pN/L0lINqFum/qRz91ETpsi1ketDJBUlwY2BD69lOoXmoeXJA4+/nx3evKxDNGhb4Hdi0MKf+yfyfsMw2BevqJM5jeyY9p9yOPQARjogZNbiWb0GRXx28G+6576DOhhI+PJL+EeVtgOAmShuKTcj+pmC9Bdu8cMmdvBCaA8pZALa9h4v1Kr/Edpl/syz2Opnhfd/dx3WykYBM7q7bamCaiM8SfXxV+R3BiGN9IIjnfDjcwm1lbv0up7MhJ9WUvwe1cgPBfUd9X938FOus9b/PTTCewlj/Q6wNKn4fbdaB7YuzCBZAyXcZ6BD1k79fN2YO+eUS9Qj7VhB56L392JHfs//B38dMf/4ZPwiYuiQ+HPUD7gwO3u1joMFwFHrEtKbLlcUexaF6wHG5vbWtTt8jpXhjKShMviMBnJK5ISNo62sOqKLGo0Sn+AGOeCw7s9X46SFZZsMCgNGtHMGEJtT3FLFUBkp9wK8vHxIKi7mqmwLMdksjyKulJt+j4EefCIFKA8DPUY53LWZJMc75VFYJSXkGkBfB8184wjbvm2HZrQaKeHvt+atbiCmNOaLj5slbeOlKFAbauWEixVdJxyh2Zawo56FEoTKb8lJ9xKsCMkGXYbXjjQg4oSBWE0SWBnowe2Fx5uAbPND2oQ2AOz8ICsw2cjOP3PqTnwY/XFLxqJz5VgejyFEGb8nUQfIta5zpPnkEIryN1hU1wk7zOY1IAaS0T+k3ybMWBiLUDkkeBmFt3pkIpC6YGOF7RJy1O2/k9VowuN4znfDM0XV0hLiKAIkUlyJ1YDdzJrHnvLhqUfFxdkkJtjy5JSG/S5uAccztud2wpb8ldjh+dSFwJN+9Yq0HPi/euOr50RA22FVVht35eeh/NiWFZsp3WPKIwkTC0ogdtQrNLGw7MUaFy+7NC7RbmJnPXAq9AQDaNQG4wgYpL729ur+4UC826FVLJwMD7xsfwvBNfsYFauveBNrltXUphULu/Wi5qaQeKljTUv9J6otfxQsTgkAojP9xnDh+HDwtPJYEVuYsa+Oc+XZvpRJCdLQgqV22xyIRMRaQJZY1ndF1INcmSQMhJkIFwL8hDdxPvHu8GwLsek/AhxYZQUl4VCZHL6OkXpfMaU4x8ch4bDHq3DOwOG3fA4fe3z/Yu144EQI0m/SyGsgRklA8/3Z/dB4BZu/SRK4Hhpa+0xvFZhPT/SGclZRiONCC4GcIjzAxNZIDaXml18+xVVzizW3PoF4NybK/TBdY8an3zxo3DoqnOEPwf+Xbjwf9DDYXRYjGlhCUtu4lq/POpIGqHjk/gI8tTGtrFCSXWCvsEgpwnmSFFymrx4IFQhEdYV6jS9llwWXqYFX+MpDfbihekqPeT5fM6axVYdHAzn6keY7+hDAZwOfE/QaoQJlnHNkQZf0EpdrO2XiMj8dN4k7z9vOnnjsdJLIoQQEQ4tC1r8uPWaPZNVOtijSXTY042Tx5IswApUiXfqaRI1oYYERcrARbSIBUwAsoh1lmptxiNsi2bgJOwoKYdcKDXE8ExWGZTCCkKXibN6Bj1zSAhKROSpUm7J8eWX0UOts4yfchonZxYgiLGkwDuUEZvLrUQCTAoTXxLj+ryYSfqjRZMt3JD6a24uSQOxxySX4Bvf0Lrr2bssyKqdysYsgAnGttqjeVlY808zll4uA/NYfJWr42G4xhcttGALuq0L+Vvi73CmjoXDoFEJ9zEvEH7ni6G0EvA1+Nr4BdqwWtOy+E+OllqzuGtrDKMgZEpP+FbS+hnU0qBs05lh2/Zq9fdDhKkGHBmcSUGjMS1KxgzEYahReCard4pHSoDxdsZ1h3Y/QKATZhe94DMKQiGWR0cYpaeaB3O9pJ2m2/pIFlfKI+x+5mTO9MRExJ3m/sx2HpAlkdEKslJn1vO2MJZGU20oKrSBd1+9im4oQBYn9i8XB6uFj3n1+3J/0js78Ak9OAcfV9ULStdpl0uuy3RBNljB4/7EJ5kp5bDcc2aSBzGfK+dRj81IRi67ChFBUuj//I4xWMsQNrzekBqf7kogl6dha1I0wnERlY+HrEXmhiaLdZYSKsXdhju9r8lSz2WZB+Ds0aPBkaQBoYY5uZLvLrZWJItLmDYSkeYZV34H02VGCsCnP52jdHj4PvfDnV55tdGBU4FJXzRWm6/KUv9CYSB5unwBbpp4Gx3HIutgZfOjvcMhPQyHzdLMahNL2Rwcq/Zn56Z3ZYN2LLIuVfZPo4Ll2A12qCKEOLmcwYcz3XIdtjG79/YQkOLh7Ym49Q32XZKzwnvMsI/+l6F3qiOIQfxagMZLBaGtlsgGlc2An02Aly0DlQ1Bma0C6i0S7KMBBfRDIXBYCp6N0VlejfWynIt1s7wYc7MsQ2NVcWLWjieTiW+GD4ZjwcLkkS1GcAyOB+39KOh2zQggDDqcdRL6dMrE3M/SuMsa2fZSZFkyAVOEMfS+/rDUslsFx89JCYENAykMKZSsI/AB963OYbsUEsFXGCoTe1xboCxKbRuiYNH06iQv0ai2XQ9HyHAZUn/IsFVXxDGqsYDBCISxD0SDf3MycR03UUXsi/5DYzkGDLB2p0cv5IBnc0GajTHYWnGcEk/i+i1c0874vCwc7I69+X/w1+9OFT62VxyEe8+8bha+BhMw3U6Hud9LWNprHDJYxVEW0H013h0fgkODSNTy2SIbAmekMAXu9tv1+IkObU29Fthbq1Piqs7F/Lqe9+wjl/PUGEwpUQaiUYXBCJZ6BNieeu8QiB5Z2XXRo7qnIyCHaYSIGDYfrE7HjtmoXap1C+rXC2PCbRvile9AW8y32bo0AH1vsNwuO2KUBbqnt4jicZOFCHQ/OSfizJkWqYEnKYoVY0GoEfYMh6Gq2BcFGEtXepGoKazucceuMphd5vQZqPSLxRFI2KshcqXs+WHo+1BQLg8cQ6YJnMYtAUktlzgKcppnnOvN5nUPTsPpQY5sqqa3qxZM51h3GTMlN8/H0o6rcnHZOMuJENnQo+6XEO03wW4f19AGlkOSaQoPRheRKkipGMFQnpwM2QSCiS/VTCYu7dmiaMukqG2Vg6AvC+HUEtiuD2aFC8CqJJG6KKsGmE7KLnU1yMOu+AfRcTwUWURRzA2HuHf7I2RB4p4rl0fdEeQhyDpc8UCSwl3v8lQudlGynQDsERy4cQbzsCDaLSSED3pmt9BSGhPxMtdXeb5EElLQayDKwRJBTIWkCW4Cr5tB1oIZ46I5lFFAJ7QzVt36UuCbcgypbNvVAKLfsitbQaUetrFDZ8tlRdttGmIpCfculApR5aXqyL5IlUxzYgPgmIQy7o8oSjYsd3ocnvgKXbXCOAhucuMsK3PWqfKCj7AEjIUI0aol7h7X2wICKHwwrOlCm+Eo0D1UUdqK+yN7q5efnabGeCsfNJu+H47hVFQSuoNcY0KnYgKwkR4eZjLtKI73PJJnAgTGgATb6+NuBzkDDwGsKdNDVWXHkcRxmoQhmGEgpLsvWGsngkgOxzrLGOnffn03KapXr4OinKYdliTTvJdQOgteG3zSp9yqPTyPponUWeO452eYSLeHEzKsV91ewaaZ/voGNRAjlusi80Aq0d5SxIXmYGts9bxmLcFlINRTYdcpSQYVaY1mIv6MjyWkGA0m57G2MN7GkwYXLweGLQjyBk+JW4ZXsQuqE1qr5AgQTEi0N0gwgggrCRgDnk6ICAoebyBw2TMEjhtOA46HyawT4ECTYoUF8aLZEED8MwoLiONPUIhg6rqW6gNCbNlgfRaRM/zR9ScR+/TTg3YAXUKaMucBNOB85oBtrpMJOxVjNC7Y0bTfh+4i37mV6zV94/kmCQUUud0ES9pfdFgyL4rzuAolcFTx/kJntmORvXi07tLBtOt9E3wzXNyrAQ74Vqw1OIfD3Jh7DhwyxQcEgMUwRN0rbEYm2malEwVC2IBk7fDuDQ66wXrOdnb7Boe5Ro0+uC1PkD3AIsee3rDSHJgD2ml/YbXIsjAQfTkC7cN/F/cRAKd3uaaqrvnDOk3Xg6WnO9nEoXXOjhL5DPtNj8EWj/ER2kZRnXuULqiXviz2MnGXj45Go631O5/XBasyz1QqDC/LV+m9ZwLYC6toFOIEGqIHxevl7Uw8lvZUuX8pwIksftx2ZOQcBnvkLjqg0K4bv8mRiVFDSBRb7kAz1Ax7SwheKK6OPpFERahQPagzNvXR9A+E2UH1qWmAYqjXCN+EN8NAq9I9rVbZ5eO8cZvz/TBEk1jmnAnEnUG+yB2iBTuedBJgbOIjv1kg6L1sxv6M0/XEx7sVLZvdt48vTgY6bEqC4jhuLTKWLBcbAu1rN/qwUFW6oG4wSqakcNj1OvRnPhOk6Fiyv8XpHyNefdXWWEW/T+BLj/7OUKZ53CyVMjsEY3ac4WK+8jrEjOm9Z7zdeAKRMPqZn1MoH73EPRURpFD8GLe7Tnbw7p89/zd2l3Qlf/9+9DSkJHqhvK5XKvsxgvvhkRSpPVFy443aVC4nXfzkBjvw5T4AqmzciDsDvud4W73PKDuNoTggVOENx/n1xIu/a3k77ftHdjjkd6rqNTIkR9WZTmNsaai3EI0OmFHcDU4UZ6e3i6sYG2ZfLwWNTYHB3L4BgKzG3jKhJ9GAu23F1XHDCXP262dm/I59EKVndQvgDnwiJ40FcA/+Vk09fN4OxmhEWQBn8Bdu4bw0/OXCwhMoLy0vf8AckoDJhPfnocDGxOT7WYD+dhmmMumTg3OXobXOF7764hvg9ebqqgCbZT2vBuBMWECQWKiuwC8ERytiTU/MChbkD8K2HmUmILIoFmjtHQCCGKuMJt563r75Z3TBrn/SmyAhKUA8RVqdXn9fvn4dd8SpAnRB9F9xKlDTx9pqcQb402MO7HajDs4j3X5UBL+uQ7JEVCkOjHH8zO8sUhXPMDqM7MM54GOAQ3C4NuFFm1OC5RINfoNmaASiJImfxuRqgSdDuACipqjqNVXzcsQjdUGFqEZKQNQEFy8PY1F00h6ucYvTEiLrJZoG09nsPAkFx1hs2ufRwFSjXRfGbHnQFJaWkiSO9UDO++zjT71u1zlKofTDudlZz7YgZv06gpDzulZKx/qher24t9qlwC4lrOIDxY/7HNFAmHOEMlVV5VP1R1MHJ2FLVRcXFRYDg9DgQiwWGEgWm+y86hyZpJZGPpvNNxJTtphbvvjiXMjgMEVp2t268fgTrUTHMXF72kWh7tk2uOorx8X0FeLuelqd9RrEtt7vBa6t6n9XAsBRZj9hO9u3X12PkBeuLgDYZGjher/n2kIPPCBHZ7HSjucAh9QV4Q3w10Kc1/A5C3uEskwksFGxjuyi3PF/Jfv/evimm97NXcdfitOz5hGSt7aU/ty7QXuY+F2UvgsO4jf46z+TVxspYO/mi0TKt574zwhWcgbiCL8zhL+0oPMd9fT89Ve4D2CBLVrerwaXcdwS9hbYt/1ea9FqCUX0iFqAfYlboIJ7r+xqKu603iwvFwGH0MTNVan9wnv+h3Xy8+12MK1+1XScfWnL31PVEILlhLv1SBFmDN5Oqz+V77gCNNAPt3mw7SdsBQTZ9fon8WTO+Nul0mZbQ53kqiXxTl91em5DBk1AAWXrKLHZ+WIe/6u7H8LfC43hgjipF3QiJcT5FV09QvoAvlLqdICMGd6RA2Qg09/PbHYeZ4CCJvHC8WbHz2u1BvgFiU6HZ7exfZlB9OWn4Z8XAnVek1rXNbiAjDlMfwDQS735V/DNo3THnD1OAW25sZsYF87Ek9R+0vSbYB5PFRBkQRvJjA1f+LlPyRde6GRrYeAdpmzBQq0RNvFtKP/C/t6YOhDCf9F/FsPNM8oLkq0Ugb4iXUm72KiUqsWCTUNCcPqZ0qjlypWxmE2joF1ujkt7mGRdkREZrbGuso2yDApQUhzFTSIjAIEKh3G8EdIAUxzNcxIOBDk6DJoW0b8YUI6LiJY28w16YVDzo0sQLTDNQktWSYGHYxtr6muXyBstVLdtdLtOwWkVnf/aoawZ8WFEij1wT2RKEkUNWY7NFnOGaugaQkXMSKaeKv/Sg3vAPgy20O2xvJd1bJHHlxvTE3ssLqahnF5jNdWVEQdJYRb3xB7JJUDjObbzjEMVHIcXGcUEYBSJUmKlfLDSUgwLEqekI9CqxwGzbIH0qlV5QAJqhwUxtlMIqnYGvge/DtzFwpNqmDJpU7Jcq+C7AwvZAZRXcJLGJvufjiYct3dXMEnYaWKBl2t0JhLGAo2ESkJhIl8WBdyPb5pye3XWueLHT7/vZdVBm4YXilLjLDMumwXFE9gZ9F+1C0yS1rLzcVqKNA5XMLTMYY5EQomtYZ8KlRW4h0cE2nWQVyq2fbmdzt3RW/zpms8KCxmXHGNQ48DYtwV+2nSwnz/Yi1MM4ZBiyM6xJUn21ZisChRnf+OtJagXUNXBwxD87oe0z0nIkfGTKwnWIHvsjr9elprl1gZplDuaNBDDJv5cxoGdpP/9YP3vlriiIm84vYGp8Yu+WM+vbgC71IW1LxcjnGjt467lh3/Bv8XznAPONgtiLy6dkIiDIRrFraYel6AkDtc4dmYqxYLiDkTxk7CPt69/UiOBW8ch7eAjuz0aH8hYECJ9BGG4cX7RlaYaojHFAZbQk20DR0cZB6RW1/W49Yhtt8GBmVCppUwomG77DrVqRkqjNNyw0Pnn7aQQP8h5pGyP0EeB/J5mvCtoB4mebsydyuR+01vCxXBWElY39rThfGdnjiTdS2I5PYRfsuphUoNDKvioU4XiErH6676iCwSah73AmHkUxn2nqf2jnPQcfs/Lr8iGL7yakMYGZ9T0UK02KWlruda6DufG03QSVhf9ZhfcEXCIFIwaFGFqmBzcTgiCbUao7Y5q4+M1hzqF4z6GRIizChmUHmnY7qDoz6Jq70y0L1+Um8VusaFirFYwr9L0S4HXlnJ2kHIDlzcYgsExRDEi7n8WIs+TLQvBLrzR+3Gn4bpHXdfMlM1wIQzkS2bXWw/DHC6iei4zMDC4VxGJpghw/qBvuZFpjkM1DcO+bchFiNQqhdUwK7Icu19xjGT/qPgsf5pSjAkihkAIHyTnNg6c6Bv2ftJKQAKTQ83+as2YoixzNinfMg9MaxqD4VHSYRgizHjgjs47jhztq4mEsKxCleyHENYsC+BSy8VadIZGpuXUZY2WebJkmBZlGpZPE7THDNQ2ww39qrpZPgV2QlGvQhWOgKhsgxdVp0Zy5Z9e5CTqqSJ/1KapxMSKNeg7QaqoZ3tdI0iaQsDBgSqW8m0P3MguAPqNTD+riEU4ktkgmBIScDvzv3OV/QgccC0WFRb/17f1ef6Qb9OeySQSW0I9DcM9eQR+aQIUdS3yIJ8Y5qFMhePDaWC4ch4oZaxISbF8zVKaQyhA4V0WVh2FS/iFMaY41RD3aorlc6KlsHit9GXNKmEGk1oxtE8oQtTWUlDiIgOBlstpBeb/W5TWAMvGlr+UqTlS90UAUiGhj9PyiwJsgtZsihkhdxIAs0L0FK+mGTsJfwUvwVTXof/v9zkMSEgrabADfJ5k9NogTzZyLeyHPV+2EXdu0MN0xOixnXMOSRrFvCmaQdYsY7q7svWbjveSTPDa6IQfBG/ZETTDlAttIEKl4tVSEdvC6rDROrlgmmyE1zpQmz9+gjlAMHI6vr8Vdpz/VA9uBauMp2xWhId3dggxrjxwRrUdc8LNyIhwf/fIqEqtbatdCHQukQeHu/VhD959zyEr8dPocjSHWwhqV588IRR+0CNpoRLIXFpt8ObM5aHgapjlOZ5luK7QanBwF5nJpEXSO7MEl9sQPF64sUnKSpWKsESlImv4PHw5wpYo3mSCXBr24UZBDfiQ3UVtsG0CKSdN92peCitWNNvkDRs8Vm3DhJKlrGbZNHUax0oVjqLQ9cai4/pFL5JaOL8lZbMmpbl4qY1QmKk+L2WNXVDjucTq+NMHSOLaF90Jf7EdKmp1motYBqKEZc2ZJlWpCYV5b3+7WCOz1UqZ0UKB0zxJwr5UeOgFqk3odr1iwTUEwh0Pzh6FMw93QSAZ/dpUjnKeFJGY8cnjM+0IdgPUrmtDxJYBCSUeYhT6H+UPiaVhN5AqZuBuIzNAHGKEwJjFM3C0c+KnVYe9pF/x9XAv9sZ73fLqoj8SiEvkJ4nXX26RemLQjWiYAnOqNhDByIyolQcVKrNGvePC9Gf3iaWWTiLllSzo6uzf1tlTER5TLHuhVQW11zxLIuJ23NWU81c8hPc1rkp3EeRRuFqOx2Edl35DmE3LE4SbRi0CvDheKHEjMCwIBF6smslT/fTm5uqjz5QIVJ5RiR7JeuF+8v2rE8eCoykuoq8HhjuyrQMkCczKpRcVKN9Z0hQi6D2EGbdmp5nX4lSlZvRWu3J8tr0Pmyt1cCB/pIyzFWneMXDW9g+z6+GnD8O30B4pO8rxQNDxVtr7B6eD5LTaV+tvqS3YmMNsCLEmd5/2tTRTOnjz6e4TuH8FuCAmW8mcvVLS4YkbxheIGOoyG2fojELkQi4EQREgorPRXgaYfA18hB8wMAnvbifR1czKt1Qw9q1FMP8N2tX3MW4GOfia2GONENhqA2WLfOxi/NDdxzh0naJU4MHazkwhrf1ZQ+j1u8TDh1W7dzgGlGM7pglevCzGjjz0hk3zCqBwjPzI7MmNe+r0CYe5NkVwBuIg0RnQfoYDsLYxduLPhLE9VgLHzruK3EIIvMJDXWguKysxWOJPXohF1+5xZ9FFBWHsScC/KeE15fdyCxc+QOWi+03vpemD2FSYf989HcV3USSUt5s2zembXrqw8Bx76XkgWuUQ4gwi8rZVJZ3s9GHLQvC/ATR7xoxV1T3il0H1O5EqmEJbmYLht6ZBTHPaVQV8F2IHHUHkBNMKMb+MC1Bk0G3MkkP8BC0I6JrquNYPntcxeps7YZxnyHTrslurrYW2Fy/gJFxnMSyNrhhwpwj4bp3QGJYoFeOqW7qDQ6DuuIKUQoWD6XT1V47PrYzMRFtCf1PIfZgLkE4qfVzeV/zPNxrrXAE2WJaYP59nXD1NDW5UYFpLooSvwGeDnYeh03jRorcxrZkh3tBkGst/cs8TLffceuMVV4Zh+adb77hHfMetN904xE0fSP99J1DR2yyFRv3M9hRrqLGnOQg0Oqar7TRcrSKQPQ5u9SVPIjLzcIX95Xkm2MDAdLuYcpMObrvNHBYticAtKz+G8xYTwb5Vm11Wk3uDpyCvOvKEUebArtRqJcDu0s9NGxit1bnuVJBv2p0P48h6FnV164h9z4UpZY+1J0uOM9EHu3dn2RqfP9qwnnsSO7K0lECgpbDYeMcpNMf2M4TiuMYuooAJFz7WsIf7p4HuIqmk+fkm9decDP69CV48oJ8HB3n0Ds6wyIMhDvZDbmQ3CS3mi3CqRX0FcO68V0AxpjA2ZkLusu72F7wfTnQctzfLe7RePDwd5zd5D1HzRPE5feHJn0WGRv0yIbZdzRCjDKIfSjTqY9W7pxPCZmozKrDAipwsjcXvqzXKbeOBaKPJoCsISbsddiwi3LlkKELInCPSSa3OregEXbtdEbmosjbp2t4FTgi0Cy1S4aaPmzp81mEYs85b9h3HnZyKJmtKYHnbmQ6VjL28ySEeh2aUckEGWlJcO47QAw1DSEyQl8YFTMCEvL9r+ymnSd+y4vvzJInmYtO0bBvHJbQfcPzLptKEFYQ4H6UE5UMWgg7iqpM7VlVSlY1YDDg1kcGw1nKHJ7/G7YVdvyNLDD82PWzpbj60JCkZuooq8Qw+mH3aGcj2i1CGcq26BVEiiBCTY521yphHKzxeYMNM8y0p0BrSWQ3Cu5YgVkwnJAkHTtVU5AulszTekNj2gRHDhPlplQB4MyLA065AJrYggEDU3ZeYP9HMGjPJWKRWdoypcCLJQkuPjmrCYoZhwDDNnHOSVpUlvU7XsGJSsU1WZmSAStyfO2qbS4VULQ0sJ0SC/04Zhu7bVZ5LCzDfWL55PBVGnxHo5vTN2XWA35HZAknSIvC1+gD6cotI5/aRf794Tb/P712m9WxPna5C+3qbyOu+O/iF8P4tBD7jOI11I8NR7wQo3XbpXh7VFjecenasLsvo2C9ZOLHOLJLYQBZ57DcQdR4D0d1f/z0i4RkSZYouoZGs4CMgCD1AD94gEOCzG2e/gjsv55t/S+L4GwB+uWf2uPjKf82PDF0xDk2dqhNAgwFAcLoe7vSIm8p/y4yq47rNlZOIqnbV6lf+bkSx2+75UnUUc/0LbboWs7YGyV0BCOuSB7XcksWgDOkUEM/h1QTCyRbMhSit94b67D30EVplCClVOaweWO/A2qvXegu+pYJTZ0hAwSTi5nJlpcCvkJHDhxSFvNzQlNpWkHGMrkYDYBwMz+LVlAqCaqxtjmS0fiaMjFZ6msHLuhOFGBJAxcTolCqt9/pyMvYPCKbbDXHyUNUkT9F1So2ksgPfGtEdSBWS5s1VLJ5l60qY7F3HCapJUJh5Ad+sR5UDBl3jCIYUWDKfoJo1qeagqBwYQ3NAXGZUOsUTYR54gwYcQV/0ikHJe6UUlW8FKSUejTjITLZWjlia2E9BgR4UMkp1v6JQVPUgbrxTpqv7B8yp6REET2Iqw+m9Wmj2xh1zqUyx/5wBcHmiyeMtP8DJzL6RvkSVpnkbWeHQAaVGlVqFIm0tQrRU5acIUFRNxgyHT2plYCwL7fXuCsoaTdnilpFlgJWURmeZeEzM/eKWWrm3kY6qxuuEK74tyMxzi5aPOQfReEqVBBljgtnQWSuL0OJStRPMYHrf0KEqJqEfMyVHaQpDWlUyxE6lH1XbDfnNaOGDErAP7AF32XsEqaRMDUAqaSCAjTBT5z8dD3hDwJVZRiAFDXKtSGr6R9tmOjg0sAB4smRJg5AlMBheYQanzxNDkOUS0VQV0ZWlk8cY02IIYGXCjBhmAow14ihJooTGBso3I4X0xtgi8eQWmWiPIDu+iyE5HI3GHqmTRoFAlXFArtBQMOUaR8RmGyeExhtnFIzGBZLGuCIhIaUi/8QNErD73gHOL8+pWJe3FOIYs1EinbLX0u8tJjEWnx7KNQ39wkJ7F5oxlrwQTYyz93ano6CQnpiULok+kXDBWBJ7MaWCpAgmI3qEH5M1MU36QNrEi3c+Y2T9896d3xdZM2PBWuaxfNrmiaUbZthot9PJJ0OCeXqHsSSSTkNPDYWi6NNhsyWrr8DwCoZvJrHrVLyz78JMksfY1M1ksi/8zkJYuOKwOVhGFwwX3jIdI4a98aZAJ4SMR3clMhEoghZ2skfl4wkCwaKJP9OILtZnpIUmOQWWRAVKjpPGlEqC61sbH2fwPbsywC5aEoUm050ww0nruFKayc1bKrM0a3WXOw9qGvfc98BD2uCnq/PdZzN45LE5nlrvlNO8feRj2InseM+awtwz8BcgsPbe8DmYF3hp7ScvsFekKJmivRMjSxJjssWeJs4Xt1tkiaUphsUSwkL0E+D5oSwz1nJ5Vsi1z0pnjPPJeBNMVGaSRPkK/GSVyZIkM/vgiimZD3VuZQR2qwoLRCfkI05n593syEMiNuIg7jvG+s+ulUJFirVWoo1SbZVpp1x7FTpI6aiTzrroqlI3run3px9R6a6HajVq1empHjxeGvTWByt89hSOIxzgZL87SnDRCY3IMI0InHVOGDaOFKmChajX4LwLal10TLUbbqIh46uf/gbgjKVUsQrl1lidQIOY6g2L6xgZTpEteD774hKKIwcbTXNQKGaCHWGIDiFhEZ2iunSLievRq09CkkrhftahV6cufaFyU7n7F7KU1SWewjgaz+OImrZA7MPdeVXm6DkndnjOXPybT78ntUnV8XesdYeIJs7PftVX6bdQzCvBY7M4zlJB9cfTLbJf9al1KS6pFH9gpHL6dL5A9FF7cXGgp7yghh1Ohc2vjugOIkBQG1EU1ESUoIjIEBFQJO5SJNZERCAinEobgO4ACCQgIqAEAQGAfkmgiICAgBKQz8Q5TMTHYDyru8xF8/goYJe7S+7CsMif03jkFT/dZ8b3Un5yYlJIL3sf6qktK+z8lMAR+XDIpPynsL/70HeFLwfcb/7cwZI9sWjvWsGyL2GQPTy8WydSWPmxjsPKzzbsl395LtWq3/BjUpb4NTE+b7DQvHtQsDHluyIv3uhyfx6PFCMh0S4WZbyDromVpbNFYksA8zGJkTmpnkL86YgbLsrG4GAvDa4s5L3hNbyxgOALKVpQPPs=) format("woff2")}
:root{
  --bg:#12100e; --bg2:#171411; --etichetta:#0a0807; --card:#1c1916; --card2:#26211d; --linea:rgba(255,255,255,.07);
  --txt:#f5efe7; --mut:#bfb3a5; --mut2:#958a7d;
  --casa:#e4643f; --acs:#4791cc; --sbr:#ecd58a; --stacco:14px; --est:#2f9e74; --en:#c99321; --amb:#ad7cc4; --ok:#6cbf6c; --warn:var(--en); --bad:#e0524a; --giallo:#eab43c; --pioggia:#5fb0bd;
  --mono:ui-monospace,Consolas,monospace;
  --r:16px; --sab:env(safe-area-inset-bottom,0px); --sat:env(safe-area-inset-top,0px);
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{background:var(--bg);color-scheme:dark}
body{margin:0;background:radial-gradient(1200px 600px at 80% -10%,#2d261f 0,transparent 60%),var(--bg);color:var(--txt);
  font:15px/1.45 Geist,-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;min-height:100vh;
  -webkit-font-smoothing:antialiased}
b{font-weight:650} .mut{color:var(--mut)}
code{background:var(--card2);padding:2px 7px;border-radius:6px;font-size:12.5px}
button{font:inherit;color:inherit}

/* ---------- accesso ---------- */
body.solo{display:grid;place-items:center;padding:24px}
.accesso{width:min(380px,100%);background:var(--card);border:1px solid var(--linea);border-radius:22px;padding:28px 24px;
  display:grid;gap:14px;text-align:center;box-shadow:0 20px 60px rgba(0,0,0,.45)}
.accesso img{margin:0 auto;border-radius:18px}
.accesso h1{margin:0;font-size:22px}
.accesso p{margin:0}
.accesso label{display:grid;gap:6px;text-align:left;color:var(--mut);font-size:12.5px}
.accesso input{font-size:16px;padding:13px 14px;border-radius:12px;border:1px solid var(--linea);background:var(--bg2);color:var(--txt);outline:none}
.accesso input:focus{border-color:var(--acs);box-shadow:0 0 0 3px color-mix(in srgb,var(--acs) 20%,transparent)}
.accesso button{padding:14px;border:0;border-radius:12px;background:linear-gradient(135deg,var(--casa),var(--en));color:#1a0d08;font-weight:700;font-size:16px;cursor:pointer}
.errore{color:var(--bad);min-height:20px;font-size:14px}

/* ---------- struttura ---------- */
.shell{display:grid;grid-template-columns:230px 1fr;min-height:100vh}
.nav{position:sticky;top:0;height:100vh;padding:18px 14px 22px;display:flex;flex-direction:column;gap:6px;
  border-right:1px solid var(--linea);background:rgba(18,16,14,.6);backdrop-filter:blur(12px)}
.brand{display:flex;align-items:center;gap:10px;padding:4px 10px 18px;font-weight:700;font-size:16px}
.brand img{width:30px;height:30px;border-radius:9px}
.nav a,.nav button.esci{display:flex;align-items:center;gap:12px;padding:11px 12px;border-radius:12px;color:var(--mut);text-decoration:none;
  cursor:pointer;border:0;background:none;text-align:left;width:100%;font-size:15px}
.nav a svg,.nav button svg{width:20px;height:20px;flex:none}
.nav a:hover,.nav button.esci:hover{background:rgba(255,255,255,.04);color:var(--txt)}
.nav a.on{background:rgba(255,255,255,.07);color:var(--txt)}
.nav .sp{flex:1}
.nav form{margin:0}
main{min-width:0;padding:var(--stacco) 26px 40px}
/* alta quanto i bottoni anche quando non ci sono: il titolo sta alla stessa altezza in ogni pagina, in linea col logo */
.top{display:flex;flex-wrap:wrap;align-items:center;gap:12px 18px;min-height:46px;margin-bottom:var(--stacco)}
.top h1{margin:0;font-size:24px;letter-spacing:-.3px;flex:1 1 auto}
.stato,.custom label{display:flex;align-items:center;gap:8px;color:var(--mut);font-size:12.5px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--mut2);flex:none}
.dot:is(.ok,.warn,.bad){background:color-mix(in srgb,var(--b) 45%,#fff)}   /* la tinta chiara dei bollini accesi */
.dot.ok{--b:var(--ok)}.dot.warn{--b:var(--warn)}.dot.bad{--b:var(--bad)}
.chips{display:flex;gap:6px;background:var(--card);padding:4px;border-radius:12px;border:1px solid var(--linea)}
.chips button{border:0;background:none;padding:8px 14px;border-radius:9px;color:var(--mut);cursor:pointer;font-size:14px;min-height:36px}
.chips button.on{background:var(--card2);color:var(--txt);box-shadow:0 1px 0 rgba(255,255,255,.06) inset}
.chips [popovertarget]{flex:none;display:flex;align-items:center;padding-inline:9px}
.exp{inset:auto;margin:0;padding:6px;color:var(--txt);background:var(--card2);border:1px solid var(--linea);border-radius:12px;box-shadow:0 10px 30px rgba(0,0,0,.45)}
.exp a{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:9px;color:var(--txt);text-decoration:none}
.exp a:hover{background:rgba(255,255,255,.08)}
.exp svg{flex:none;color:var(--mut)}
.exp b{display:block;font-size:14px}.exp small{display:block;margin-top:1px;color:var(--mut);font-size:12.5px}
[hidden]{display:none!important}
.custom{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;background:var(--card);border:1px solid var(--linea);border-radius:var(--r);padding:8px 16px;margin-bottom:var(--stacco)}
#indietro{position:sticky;top:calc(8px + var(--sat));z-index:6}   /* il tasto «Adesso» resta a portata mentre si scorre */
#fin-man{margin-top:var(--stacco)}
.custom input{font:inherit;font-size:14px;height:32px;background:var(--bg2);border:1px solid var(--linea);color:var(--txt);border-radius:8px;padding:0 10px;color-scheme:dark}
.custom button{height:32px;border:0;border-radius:8px;padding:0 14px;font-size:12.5px;background:var(--acs);color:var(--bg);font-weight:650;cursor:pointer}
#i-t{flex:1;font-size:12.5px;color:var(--mut)}#i-t b{color:var(--txt);font-weight:650;font-variant-numeric:tabular-nums}
@media (max-width:513px){.custom label{display:grid;grid-template-columns:2.2em 1fr;width:100%}.custom label input{min-width:0;font-size:16px;height:36px}.custom button{height:36px}#custom button{width:100%}#indietro{flex-wrap:nowrap;justify-content:space-between;font-size:12.5px}#indietro button{flex:none}}
.avviso{--c:var(--bad);padding:11px 14px;border-radius:12px;margin:10px 0;font-size:14px;line-height:1.4;text-align:left;
  background:color-mix(in srgb,var(--c) 9%,transparent);border:1px solid color-mix(in srgb,var(--c) 30%,transparent)}
.avviso.warn{--c:var(--en)}
.fsv-edit>.avviso{margin:0}      /* lo spazio lo dà già il gap del riquadro di modifica */
.avviso>b{display:block;color:var(--c)}
.avviso>span{display:block;margin-top:2px;color:var(--mut);overflow-wrap:anywhere}
.avviso>span::first-letter{text-transform:uppercase}
.av2{
  --c:var(--bad);display:flex;align-items:center;gap:12px;padding:12px 14px;margin-bottom:10px;border-radius:12px;background:color-mix(in srgb,var(--c) 16%,transparent);
  border:1px solid color-mix(in srgb,var(--c) 40%,transparent);border-left:5px solid var(--c)}
.av2.warn{--c:var(--en)}
main:has(#reg:not([hidden])) #avvisi{display:none}
.av2>i{flex:none;width:24px;height:24px;border-radius:50%;background:var(--c);color:#1a0f12;font:700 14px/24px system-ui;text-align:center}
.av2 .t{flex:1;display:flex;flex-direction:column;min-width:0}.av2 b{font-size:16px;font-weight:700}.av2 .t small{color:var(--mut);font-size:12.5px}
.av2 .o{margin-left:auto;white-space:nowrap;color:var(--mut);font-size:12.5px}
@media (max-width:513px){.av2{flex-wrap:wrap}.av2 .o{margin-left:36px;width:100%}}

/* ---------- schede ---------- */
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:var(--stacco);margin-bottom:var(--stacco)}
.cards.c5{grid-template-columns:repeat(auto-fit,minmax(180px,1fr))}
.card{background:linear-gradient(180deg,var(--card2),var(--card) 55%);border:1px solid var(--linea);border-radius:var(--r);
  position:relative;overflow:hidden;min-width:0;padding:15px 16px 9px}
.card.acc::before{content:"";position:absolute;left:0;right:0;top:0;height:3px;background:var(--acc)}
.ch{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px}
/* l'etichetta di stato va a capo sotto il titolo se non c'e' spazio (vale a ogni larghezza, Safari compreso) */
.card .ch{flex-wrap:wrap;gap:6px 8px}
.card .ch>.et,.card .ch>h2{min-width:0}
.card .ch .badge{max-width:100%;overflow:hidden;text-overflow:ellipsis}

/* schede della dashboard: l'etichetta di stato sta sempre sotto il titolo; senza etichetta si tiene lo spazio per allineare i numeri */
.ch-st{flex-direction:column;align-items:flex-start;gap:6px}
.ch-st .badge{min-height:24px;line-height:16px}
.ch-st .badge:empty{visibility:hidden;padding:0;width:1px}
.et{font-size:11.5px;letter-spacing:.9px;text-transform:uppercase;color:var(--mut);font-weight:650}
.badge{font-size:11.5px;flex:none;padding:3px 9px;border-radius:99px;background:rgba(255,255,255,.06);color:var(--mut);white-space:nowrap}
/* stato: fondo, bordo sottile e scritta dello stesso colore; ogni variante dà solo --b */
.badge:is(.acceso,.riposo,.spento,.caldo,.warn,.tema){font-weight:700;font-size:12.5px;padding:4px 11px}
:is(.badge,.pill):is(.acceso,.riposo,.spento,.caldo,.warn,.tema,.on,.si,.bad,.off,.en){
  background:color-mix(in srgb,var(--b) 26%,var(--card));color:color-mix(in srgb,var(--b) 55%,#fff);
  box-shadow:0 0 0 1px color-mix(in srgb,var(--b) 45%,transparent) inset}
/* sta succedendo qualcosa: più intenso e col bordo, per staccarsi da ciò che è solo informazione */
:is(.badge,.pill):is(.acceso,.caldo,.warn,.spento,.bad,.off){
  background:color-mix(in srgb,var(--b) 34%,var(--card));color:color-mix(in srgb,var(--b) 45%,#fff);box-shadow:0 0 0 1.5px var(--b) inset}
.pill:is(.si,.bad,.off,.warn,.en){font-weight:700}
.badge.acceso,.pill.si{--b:var(--ok)}            /* verde: sta lavorando */
.badge.caldo{--b:#ff7a45}                       /* arancio: richiesta di calore */
.badge.warn,.pill.warn{--b:var(--giallo)}        /* giallo: sbrinamento / attenzione */
.badge.riposo{--b:var(--acs)}                   /* blu: acceso ma fermo / in attesa */
.badge.spento,.pill.bad,.pill.off{--b:var(--bad)} /* rosso: spento */
.badge.tema,.badge.on{--b:var(--acc)}            /* etichetta di categoria, nel colore della scheda */
.pill.en{--b:var(--en)}
/* pallino che batte: sta succedendo qualcosa (vale anche per quello di «Aggiornato») */
.badge:is(.acceso,.caldo,.warn)::before{
  content:'';display:inline-block;width:6px;height:6px;border-radius:50%;background:currentColor;margin-right:6px;vertical-align:1px}
.badge:is(.acceso,.caldo,.warn)::before,.dot.ok{animation:batte 1.4s ease-in-out infinite}
.val{display:flex;align-items:flex-end;justify-content:space-between;gap:10px;min-height:48px}
.val .n{font-size:34px;font-weight:700;letter-spacing:-1px;line-height:1;font-variant-numeric:tabular-nums;white-space:nowrap}
.val .n i{font-style:normal;font-size:16px;font-weight:500;color:var(--mut);margin-left:3px;letter-spacing:0}
.spark{flex:1;min-width:50px;height:40px;color:var(--acc)}
.spark svg{width:100%;height:100%;display:block;overflow:visible}
.sub{display:flex;flex-wrap:wrap;gap:3px 14px;margin-top:10px;color:var(--mut);font-size:12.5px}
.sub b,.card .nota .um-n b,.legg b,.riep b,.fermo-q b{color:var(--txt);font-variant-numeric:tabular-nums}
.flash{animation:flash .9s ease-out}
.card .nota{margin-top:8px;color:var(--mut2);font-size:12.5px}
.card .nota .um-n{display:block;color:var(--mut);font-size:12.5px;line-height:15px}
.card .nota:empty{display:none}
.card .nota:has(.ora-n,.um-n){margin-top:6px}
/* riquadri in cima a Efficienza: bassi, una voce per riga (due colonne per l'energia) */
#eff .cards .ch{margin-bottom:4px;container-type:inline-size}
@container (max-width:180px){#eff .cards .lungo{display:none}}
#eff .cards .val{min-height:0;gap:0}
#eff .cards .sub{display:grid;justify-content:start;gap:1px 12px;margin-top:6px}
#eff .cards .sub.due{grid-template-columns:auto auto}
#eff .cards .sub.due>span:has(.come-b){grid-column:1/-1}
#eff .cards .nota{margin-top:1px}
@media (min-width:761px){#c-n,#e-n{display:block;min-height:15px;margin-top:6px}} /* PC: riga sempre riservata, la card non cambia altezza */
.ora-n{display:flex;align-items:center;gap:7px;line-height:1.3}
.ora-n .ck{flex:none;width:11px;height:11px;border-radius:50%;border:1.5px solid #fff;position:relative}
.ora-n .ck:before,.ora-n .ck:after{content:"";position:absolute;background:#fff}
.ora-n .badge{margin:-3px 0;min-width:0;overflow:hidden;text-overflow:ellipsis}
.ora-n .badge.acceso{padding:3px 9px;font-size:11.5px}.ora-n .badge.acceso::before{display:none}   /* il verde «puoi chiudere» ha le misure della ripartenza e niente pallino */
.ora-n .ck:before{left:50%;top:1.5px;width:1.5px;height:3.5px;margin-left:-.75px}
.ora-n .ck:after{left:50%;top:50%;width:3px;height:1.5px;margin-top:-.75px}

/* meteo nella scheda Esterna; il dettaglio e' un pannello sospeso */
/* nell'angolo in alto a destra della scheda (spazio vuoto): non allunga mai la scheda; si adatta alla larghezza */
.card:has(> .mt-bl){container-type:inline-size}
.mt-bl{
  position:absolute;right:6px;top:9px;display:flex;flex-direction:column;align-items:flex-end;gap:1px;padding:2px 5px;background:none;border:0;
  border-radius:10px;color:inherit;cursor:pointer;text-align:right;line-height:1.2;white-space:nowrap}
.mt-bl:hover{background:rgba(255,255,255,.05)}
.mt-g{font-size:12.5px;color:var(--txt);font-variant-numeric:tabular-nums}
/* il blocco e' alto e stretto; sotto certe larghezze lascia cadere prima la frase di pioggia, poi la forchetta, per non toccare il badge */
@container (max-width:178px){ .mt-pi{display:none} }
@container (max-width:146px){ .mt-g{display:none} }
.mt-i{flex:none;display:block}
.mt-n{stroke:#b3bfd6;fill:var(--card)}.mt-s{stroke:var(--en)}.mt-l{stroke:#d6dcff}.mt-p{stroke:var(--acs)}.mt-f{stroke:var(--en)}.mt-v{stroke:#dff0ff;stroke-width:3.2}
.mt-pi{font-size:11.5px;font-weight:650}
.mt-pi.certa{color:var(--pioggia)}.mt-pi.possibile{color:var(--warn)}.mt-pi.nessuna{color:var(--mut2);font-weight:500}
.mt-pan{
  position:fixed;z-index:60;padding:12px 14px;border-radius:14px;background:var(--bg);border:1px solid rgba(255,255,255,.12);
  box-shadow:0 14px 40px rgba(0,0,0,.6);font-size:12.5px;font-variant-numeric:tabular-nums}
.mt-pan .eti{margin-bottom:4px}
.mt-pan .riga{padding:3px 0;border:0;font-size:inherit}
.mt-r{display:grid;grid-template-columns:20px 46px 34px 1fr;gap:10px;align-items:center;padding:3px 0;color:var(--mut)}
.mt-r b{color:var(--txt);text-align:right}
.mt-mm{white-space:nowrap;text-align:right}
.mt-r.certa .mt-mm{color:var(--pioggia)}.mt-r.possibile .mt-mm{color:var(--warn)}.mt-r.nessuna .mt-mm{color:var(--mut2)}
.mt-fo{margin-top:8px;padding-top:8px;border-top:1px solid var(--linea);color:var(--mut2);font-size:11.5px;line-height:1.55;display:flex;flex-direction:column}
.mt-fo span{white-space:nowrap}
.mt-fo a{color:var(--mut);text-decoration:underline}

.grid2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr);gap:var(--stacco);margin-top:var(--stacco)}
.colonna{display:grid;gap:var(--stacco);min-width:0}
.card h2{margin:0;font-size:15px;font-weight:650}
.righe{display:grid;margin-top:6px}
.riga{display:flex;justify-content:space-between;gap:12px;padding:9px 0;border-top:1px solid var(--linea);font-size:14px}
.riga:first-child{border-top:0}
/* stato del sistema: righe tutte alte uguali, con o senza interruttore */
#sistema .riga{align-items:center;min-height:42px;padding-block:6px}.riga small{font-size:12.5px}
.riga>span:first-child{color:var(--mut)}
.riga b{font-variant-numeric:tabular-nums;text-align:right}
.pill{display:inline-block;padding:2px 9px;border-radius:99px;font-size:12.5px;font-weight:650;background:rgba(255,255,255,.07)}
.pill.no{font-weight:700;background:rgba(255,255,255,.06);color:var(--mut)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:10px;margin-top:10px}
.tile{background:var(--bg2);border:1px solid var(--linea);border-radius:12px;padding:10px 12px}
.tile small{display:block;color:var(--mut);font-size:11.5px}
.tile b{font-size:19px;font-weight:700;font-variant-numeric:tabular-nums}.tile i{font-style:normal;font-weight:500;color:var(--mut);font-size:12.5px;margin-left:2px}.tile b i{margin-left:0}   /* dentro il valore c'è già lo spazio */
.tile.vecchio b{color:var(--mut)}
.card:has(#cicli),.card:has(>#boll),.card:has(>#prest){container-type:inline-size}
.cg{margin-top:10px;display:grid;grid-template-columns:122px 1fr;align-items:center;gap:0 10px}
@container (max-width:400px){.cg{display:block}}
.cg h3{margin:0;line-height:1.3;display:flex;align-items:center;gap:7px}
.cg h3 i{width:8px;height:8px;border-radius:50%;background:var(--c)}
.cg .tiles{margin-top:0}@container (max-width:400px){.cg .tiles{margin-top:6px}}
/* Cicli: tre colonne in entrambe le righe, il costo ne occupa due; sugli schermi stretti meno margine nei riquadri */
#cicli .tiles{grid-template-columns:repeat(3,minmax(0,1fr))}#cicli .c-acs .tile+.tile{grid-column:span 2}
@container (max-width:340px){#cicli .tile{padding:10px 5px}}

/* ---------- timeline ---------- */
.tlw{position:relative;margin-top:6px;touch-action:pan-y}
.tlw svg{width:100%;height:46px;display:block;border-radius:10px;background:var(--bg2)}
.assi{display:flex;justify-content:space-between;color:var(--mut2);font-size:11.5px;margin-top:5px;font-variant-numeric:tabular-nums}
@media (max-width:513px){.tlw,.assi{margin-left:-6px;margin-right:-6px}}   /* telefono: barra e orari a 8 px dal bordo, uguali a destra e a sinistra */
/* tutte le legende: stesso testo, stesse distanze, stesso quadratino */
.riep,.legg,.nota-cv.zone{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:12.5px;line-height:1.45;color:var(--mut)}
.riep i,.legg i,.nota-cv.zone i{display:inline-block;width:10px;height:10px;border-radius:3px;margin:0 6px 0 0;vertical-align:-1px}
/* telefono: valore sotto il nome, così anche con quattro voci restano su una fila */
@media (max-width:513px){.riep{width:100%;flex-wrap:nowrap;justify-content:space-between;column-gap:8px}
.riep span{display:grid;grid-template-columns:auto auto;justify-content:start;align-items:center}.riep b{grid-column:2}}
.tip{position:absolute;top:-4px;transform:translate(-50%,-100%);background:var(--etichetta);border:1px solid var(--linea);border-radius:7px;
  padding:1px 9px;font-size:12.5px;white-space:nowrap;pointer-events:none;z-index:4;box-shadow:0 6px 20px rgba(0,0,0,.5)}
.tip span{margin-left:9px}
.tip i{font-style:normal}

/* ---------- grafici ---------- */
/* schede con grafico o barra del tempo: più strette, con lo stesso spazio sopra il titolo e sotto gli orari */
.gr .ch>.legg{margin-left:auto}
.gr .ch>button{margin-left:8px;padding-block:1px}   /* alto quanto la riga del titolo */
/* trascinando un grafico non si deve selezionare la pagina */
#grafici,#tlw{-webkit-user-select:none;user-select:none}
.grw{overflow:hidden}.grw,#g-en,#g-bin{touch-action:pan-y}
.grw svg,#g-en svg,#g-bin svg{display:block;max-width:100%}
.gr text,#eff svg text{fill:var(--mut2);font-size:11.5px;font-family:inherit}
.gr .cur-t,#eff .cur-t{pointer-events:none}
.gr .cur-bg,#eff .cur-bg{fill:var(--etichetta);stroke:var(--linea);stroke-width:1}
.gr .cur-tx,#eff .cur-tx{fill:var(--txt);font-size:12.5px;font-variant-numeric:tabular-nums}
.gr .cur-tx .q,#eff .cur-tx .q{font-weight:650}
.bordo-vuoto{stroke:var(--mut2);stroke-opacity:.4;stroke-width:1;stroke-dasharray:3 3}
.bordo-vuoto.fin{stroke:var(--est);stroke-opacity:1}[data-fin]{cursor:pointer}.fin-scegli #grafici svg[data-id=casa]{cursor:crosshair}
.gl{stroke:rgba(255,255,255,.06)}.gv{stroke:rgba(255,255,255,.035)}
.cur{stroke:rgba(255,255,255,.32);stroke-width:1}
.pila{clip-path:inset(0 round 4px 4px 0 0)}
.legg{justify-content:flex-end}
.legg i.tp{width:11px;height:2px;border-radius:1px;background:#fff;opacity:.85;vertical-align:3px}
.legg i.an{background:var(--warn)}
.tip-l{stroke:rgba(255,255,255,.9);stroke-width:2;stroke-linecap:round}
.tip-a{fill:var(--warn)}
#eff svg .vt{fill:var(--txt);font-size:11.5px}
#eff svg .vt.fitte{font-size:10px}   /* tante barre: a 11,5 px i numeri si toccano */
#g-en svg{overflow:visible}   /* l'unità dell'asse esce nel margine della scheda */
#eff svg .ass{fill:var(--mut)}
.nota.f{color:var(--mut2);font-size:12.5px;line-height:1.5;margin:14px 2px 4px}
.grid2.uguali{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
/* coppie alte uguali: i grafici si appoggiano in fondo, così restano allineati anche se una legenda va a capo */
.uguali>.card,.card.curva{display:flex;flex-direction:column}.uguali [id^="g-"]{flex:1;display:flex;flex-direction:column;justify-content:flex-end}.uguali #cicli{margin-bottom:auto}
#eff>.avviso,#eff>.card{margin-top:var(--stacco)}
@media (max-width:900px){.grid2.uguali{grid-template-columns:1fr}}
@media (min-width:901px){.uguali .ch>.legg{flex-basis:100%;justify-content:flex-start}}   /* affiancati: testate alte uguali */

/* ---------- impostazioni ---------- */
#imp .card{margin-bottom:var(--stacco)}
.nota-sez,.fsv-edit small{text-wrap:pretty}
.nota-sez{color:var(--mut);font-size:12.5px;line-height:1.45;max-width:80ch;margin:6px 0 4px}
.nota-sez:empty{display:none}
/* se la scheda finisce con i riquadri, sotto c'è lo stesso spazio dei lati */
.campo input[type=text],.campo input[type=password],.campo input[type=time],.campo select,.campo textarea{width:100%;font:inherit;font-size:16px;background:var(--bg2);
  border:1px solid var(--linea);color:var(--txt);border-radius:10px;padding:5px 10px;color-scheme:dark}
/* alti come il tasto «Log»; 16 px di testo sul telefono, sotto iOS ingrandisce la pagina */
.campo input[type=text],.campo input[type=password],.campo input[type=time],.campo select{height:31px}
@media (pointer:fine){.campo input[type=text],.campo input[type=password],.campo input[type=time],.campo select{font-size:14px}}
.campo textarea{display:block;margin-top:6px;resize:vertical;font-family:var(--mono);font-size:12.5px;line-height:1.45}
.campo input:focus,.campo textarea:focus{outline:2px solid color-mix(in srgb,var(--acs) 60%,transparent);outline-offset:0}
.sw{position:relative;display:inline-block;width:36px;height:21px}.sw::before{content:"";position:absolute;inset:-10px}   /* area da toccare più grande del disegno */
.sw input{opacity:0;width:0;height:0;position:absolute}
.sw span{position:absolute;inset:0;background:var(--card2);border-radius:99px;transition:.2s;cursor:pointer}
.sw span::after{content:"";position:absolute;left:2px;top:2px;width:17px;height:17px;border-radius:50%;background:#ddd3c7;transition:.2s}
.sw input:checked+span{background:var(--ok)}
.sw input:checked+span::after{transform:translateX(15px);background:#fff}
.sw input:focus-visible+span{outline:2px solid var(--acs);outline-offset:2px}
button.sec,.azioni button,.barra-salva button{font-weight:650;border:0;border-radius:10px;padding:10px 16px;background:var(--acs);color:var(--bg);cursor:pointer}
button.sec{background:rgba(255,255,255,.08);color:var(--txt)}
button.piccolo,#imp button.sec,#imp .azioni button,.barra-salva button{padding:4px 10px;font-size:12.5px}
#imp button.pericolo{padding-block:5px}   /* ha il bordo */
button:disabled{opacity:.5;cursor:default}
.azioni{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center;margin-top:14px}
.msg.ok{color:var(--ok)}.msg.bad{color:var(--bad)}
.allarme summary{list-style:none;cursor:pointer;display:grid;gap:2px}
.allarme summary::-webkit-details-marker{display:none}
.allarme summary .t{font-size:14px;font-weight:650}
.allarme summary .d{color:var(--mut);font-size:12.5px}
.allarme[open] summary{padding-bottom:12px;border-bottom:1px solid var(--linea)}
.allarme summary::after{content:"›";position:absolute;right:16px;top:14px;color:var(--mut);transition:.2s;font-size:20px}
.allarme[open] summary::after{transform:rotate(90deg)}
.barra-salva{position:sticky;bottom:calc(14px + var(--sab));z-index:6;display:flex;align-items:center;gap:10px;justify-content:flex-end;
  background:rgba(28,25,22,.94);backdrop-filter:blur(10px);border:1px solid var(--linea);border-radius:14px;padding:10px 14px;margin-top:8px;
  box-shadow:0 8px 30px rgba(0,0,0,.5)}
.barra-salva span{flex:1;color:var(--warn);font-size:14px}
.pill.up{font-size:11.5px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;padding:3px 9px;background:rgba(255,255,255,.07);color:var(--mut)}
.cl-h .pill{align-self:center}
.sep{color:var(--mut2);margin:0 1px}
#toast{position:fixed;left:50%;bottom:calc(90px + var(--sab));transform:translate(-50%,20px);background:#0a0807;border:1px solid var(--linea);border-radius:12px;
  padding:11px 16px;font-size:14px;opacity:0;pointer-events:none;transition:.25s;z-index:30;max-width:90vw;box-shadow:0 8px 30px rgba(0,0,0,.6)}
#toast.on{opacity:1;transform:translate(-50%,0)}#toast.bad{border-color:var(--bad)}

a{color:var(--acs)}

/* ---------- curva ---------- */
.curva svg{width:100%;height:auto;display:block}
#curva{position:relative;flex:1;display:flex;flex-direction:column}
#curva svg{margin-block:auto}   /* colonne alte uguali: lo spazio in più va metà sopra e metà sotto il disegno */
.curva text{fill:var(--mut);font-size:11.5px;font-family:inherit}
.curva .ass{fill:var(--mut2);font-size:11.5px}
.box2{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px}
.bx{border-radius:12px;border:1px solid var(--linea);min-width:0}
.tn{background:color-mix(in srgb,var(--c) 9%,transparent)}
.c-casa{--c:var(--casa)}.c-acs{--c:var(--acs)}.c-est{--c:var(--est)}.c-en{--c:var(--en)}.c-ok{--c:var(--ok)}.c-bad{--c:var(--bad)}
.eti{font-size:11.5px;letter-spacing:.8px;text-transform:uppercase;color:var(--mut2);font-weight:650}
.box2 small{display:block}
.box2>.bx{padding:8px 12px 9px}
.box2 p{margin:2px 0 0;display:flex;flex-wrap:wrap;align-items:baseline;gap:0 9px}
.box2 b{font-size:19px;font-weight:700;letter-spacing:-.5px;line-height:1.15;font-variant-numeric:tabular-nums}
.box2 span{font-size:12.5px;color:var(--mut)}
.box2>.bx:nth-child(3){grid-column:1/-1}
.box2 strong{font-weight:700;color:var(--txt)}
.nota-cv{list-style:none;margin:10px 0 0;padding:0;display:grid;gap:3px;color:var(--mut2);font-size:12.5px;line-height:1.45}
.nota-cv li{display:flex;gap:9px;align-items:center}
.nota-cv i{flex:none}
.nota-cv.zone .lg{width:18px;height:3px;border-radius:2px;vertical-align:3px;background:linear-gradient(90deg,var(--acs),var(--est))}
.nota-cv .pt{background:color-mix(in srgb,var(--casa) 70%,transparent)}
.nota-cv .av{width:8px;height:8px;margin:0 5px;border-radius:50%;background:var(--warn)}
.nota-cv .in{width:11px;height:11px;margin:0 3.5px;border-radius:50%;border:1.5px solid var(--mut2);position:relative}
.nota-cv .in:after{content:"";position:absolute;left:50%;top:2px;width:1.5px;height:4px;margin-left:-.75px;background:var(--mut2)}
.nota-cv.zone{margin:14px 0 4px}
.nota-cv.zone li{gap:0}
.nota-cv .zn{background:color-mix(in srgb,var(--z) 40%,transparent)}
.zn.casa{--z:var(--casa)}.zn.acs{--z:var(--acs)}.zn.fin{--z:var(--est)}
.nota-cv .zn.nodati{background:repeating-linear-gradient(135deg,var(--mut2) 0 1px,transparent 1px 4px)}
.come-t.graf{margin:4px 0}
.come-t.graf span{display:block}
.come-t.graf .tt{display:none}
@media (hover:none){.come-t.graf .tt{display:block}
.come-t.graf .pc{display:none}}
.vuoto{color:var(--mut);font-size:14px;text-align:center}
.vuoto:not(.card){padding:30px 6px}

@keyframes batte{50%{opacity:.25;transform:scale(.65)}}
@keyframes flash{0%{color:#fff;text-shadow:0 0 14px var(--acc,#fff)}100%{text-shadow:none}}

/* ---------- telefono ---------- */
@media (max-width:900px){
  .grid2{grid-template-columns:1fr}
}
@media (max-width:760px){
  .shell{grid-template-columns:1fr}
  .nav{position:fixed;z-index:10;left:0;right:0;bottom:0;top:auto;height:auto;flex-direction:row;justify-content:space-around;gap:0;
    padding:6px 6px calc(6px + var(--sab));border-right:0;border-top:1px solid var(--linea);background:rgba(18,16,14,.92)}
  .brand,.nav .sp,.nav a.mini{display:none}
  .nav a,.nav button.esci{flex-direction:column;gap:3px;padding:7px 4px;font-size:11.5px;text-align:center;justify-content:center;flex:1;min-height:52px}
  .nav form{flex:1;display:flex}
  main{padding:calc(16px + var(--sat)) 14px calc(86px + var(--sab))}
  .top h1{font-size:22px}
  .stato{order:3;flex-basis:100%}
  .chips{
  width:100%}.chips button{flex:1;padding:9px 6px}.chips:has(.conf-btn){gap:2px}.chips:has(.conf-btn) button{font-size:12.5px;padding:9px 3px;
  white-space:nowrap}.chips:has(.conf-btn) .conf-btn{padding-left:9px;margin-left:2px}
  .cards{grid-template-columns:1fr 1fr}
  .cards .card:last-child:nth-child(odd){grid-column:1/-1}
  /* il riquadro a tutta riga di Efficienza: voci a destra del numero, sennò resta mezzo vuoto */
  #eff .cards .card:last-child:nth-child(odd){display:grid;grid-template-columns:auto minmax(0,1fr);align-items:baseline;column-gap:12px}
  #eff .cards .card:last-child:nth-child(odd)>*{grid-column:1/-1}
  #eff .cards .card:last-child:nth-child(odd)>.val{grid-column:1}
  #eff .cards .card:last-child:nth-child(odd)>.sub{grid-column:2;display:flex;justify-content:flex-end;margin:0}
  .custom{padding:8px 13px}
  .val{flex-direction:column;align-items:flex-start;gap:6px}
  .val .n{font-size:30px}
  .spark{width:100%;height:30px;flex:none}
  .box2{grid-template-columns:1fr}.box2>.bx:nth-child(3){grid-column:auto}
}
@media (prefers-reduced-motion:reduce){*{animation:none!important}}
/* ---------- pagina Dispositivi e loghi ---------- */
.dev-griglia{display:grid;gap:14px;margin-bottom:14px}
/* una scheda per riga; le voci si dividono in due colonne pari, se c'è posto */
.dev-griglia>.card>.riq-c{columns:2 360px;column-gap:28px}
details.riq>summary>.dev-head{flex:1;margin:0}
.dev-griglia .voce{break-inside:avoid}
.dev-griglia h3{break-after:avoid}
/* linea sotto la voce, non sopra: in cima a una colonna non ne resta una isolata */
.dev-griglia .dev-gr>.voce{border-top:0;border-bottom:1px solid var(--linea)}
.dev-griglia .dev-gr>.voce:last-child{border-bottom:0;padding-bottom:7px}
.dev small.mut,.dev span.mut{font-size:12.5px}
.dev-griglia .dev-gr{margin-top:0;padding-top:12px}     /* il margine sparisce in cima alla seconda colonna, lo spazio interno no */
.dev-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;margin-bottom:6px}
.dev-id{display:flex;align-items:center;gap:14px;min-width:0}
.dev-logo{height:34px;max-width:150px;object-fit:contain;flex:none}
.dev-logo.lg-smarther{height:20px}
.nel-testo{height:9px;vertical-align:baseline;margin:0 1px;object-fit:contain;opacity:.8}
.con{font-size:12.5px;white-space:nowrap}
.marca-riga{display:inline-flex;align-items:center;gap:7px;white-space:nowrap}
.dev-logo.in-riga{height:12px;max-width:90px;vertical-align:middle}
.bianco{filter:brightness(0) invert(1)}
.dev-marca{font-weight:700;font-size:15px;letter-spacing:.02em;padding:6px 10px;border-radius:10px;background:var(--card2);flex:none}
.dev-st{display:grid;gap:4px;justify-items:end}
.dev-gr{margin-top:12px}
.dev-gr h3{margin:0 0 2px}
.plg .riga b{max-width:68%;overflow-wrap:anywhere;display:flex;flex-direction:column;align-items:flex-end;gap:2px}
.plg .riga b .val-c{font-variant-numeric:tabular-nums;text-wrap:balance}
.plg .riga>span:first-child{max-width:62%}
.plg .riga{align-items:flex-start}
.nota-r{font-weight:400;font-size:12.5px;text-align:right;text-wrap:balance}
.cv{display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:4px 8px}
.copia{font-size:12.5px;font-weight:650;color:var(--mut);background:var(--card2);border:1px solid var(--linea);border-radius:8px;padding:2px 9px;cursor:pointer}
.copia:hover{color:var(--txt)}
.logo-et{height:13px;vertical-align:-2px;margin-left:3px;object-fit:contain;opacity:.8}
.iniz{margin-top:10px;border-top:1px solid var(--linea);padding-top:8px}.iniz[open]{padding-bottom:6px}.iniz summary{cursor:pointer;color:var(--mut);font-size:12.5px}

/* ---------- sotto-pagine di Dispositivi e impostazioni installatore ---------- */
.sub-tabs{display:inline-flex;gap:4px;padding:4px;margin-bottom:14px;border-radius:12px;background:var(--card);border:1px solid var(--linea)}
.sub-tabs a{white-space:nowrap;padding:7px 16px;border-radius:9px;color:var(--mut);text-decoration:none;font-size:14px;font-weight:650}
.sub-tabs a.on{background:var(--card2);color:var(--txt)}
.fsv-gr>summary{display:flex;justify-content:space-between;gap:12px;align-items:center;cursor:pointer;list-style:none;font-size:14px;font-weight:650}
.fsv-gr>summary::-webkit-details-marker{display:none}
.fsv-gr>summary .d{font-weight:400;font-size:12.5px;color:var(--mut);white-space:nowrap}
.fsv-gr[open]>summary{margin-bottom:0}
.fsv-id{display:inline-block;min-width:42px;margin-right:8px;font-style:normal;font-variant-numeric:tabular-nums;font-size:12.5px;font-weight:700;color:var(--mut2)}
.rosso{color:var(--bad)}
details.riq>summary::after,.fsv-gr>summary .d::after,.cl-vecchie>summary::before,.come-b::after,.tile[data-come] small:first-child::after{
  content:"";display:inline-block;flex:none;width:var(--chv,7px);height:var(--chv,7px);border:solid currentColor;
  border-width:0 var(--chw,2px) var(--chw,2px) 0;transform:rotate(-45deg);transition:transform .15s}
details.riq[open]>summary::after,.fsv-gr[open]>summary .d::after,.cl-vecchie[open]>summary::before,.come-b.on::after,.tile[data-come].on small:first-child::after{transform:rotate(45deg)}
.fsv-gr>summary .d::after{margin:0 3px 3px 12px}
.fsv-gr:not([open])>summary .d::after{margin-bottom:0}

/* ---------- comandi accendi/spegni ---------- */
.cmd{display:inline-flex;align-items:center;gap:12px}
.sw.bloccato span{opacity:.45;cursor:not-allowed}
.sw.bloccato{filter:grayscale(.4)}
#cmd-lock .sbloccato{border-color:var(--giallo);color:var(--giallo)}
.pager{display:flex;align-items:center;justify-content:center;gap:14px;margin-top:10px;color:var(--mut);font-size:12.5px}
.pager button{width:34px;height:30px;border-radius:9px;border:1px solid var(--linea);background:var(--card);color:inherit;font-size:18px;line-height:1;cursor:pointer}
.pager button:disabled{opacity:.35;cursor:default}
.vecchio-et{color:var(--warn)}
.nav a.mini{font-size:12.5px;padding:8px 12px;color:var(--mut);opacity:.8}
.nav a.mini svg{width:17px;height:17px}
.nav a.mini.on{opacity:1}
.lnk{text-decoration:none;font-weight:650}
.changelog{display:flex;flex-direction:column;gap:22px;max-width:760px}
.cl-breve{background:linear-gradient(180deg,var(--card2),var(--card));border:1px solid var(--linea);border-radius:var(--r);padding:14px 18px;display:grid;gap:10px}
.cl-bi{display:flex;align-items:flex-start;gap:12px;font-size:14px;color:var(--mut);line-height:1.4}
.cl-bi b{color:var(--txt)}
.cl-bi b::after{content:" —";font-weight:400;color:var(--mut2)}
.cl-bi .mt-i,.cl-ic{flex:none;width:22px;height:22px;margin-top:-1px}
.cl-ic{display:inline-grid;place-items:center;border-radius:7px;background:rgba(255,255,255,.07);color:var(--txt);font-weight:700;font-size:14px}
/* linea del tempo: un pallino per versione */
.cl-tl{position:relative;display:flex;flex-direction:column;gap:26px;padding-left:26px}
.cl-tl::before{content:"";position:absolute;left:6px;top:8px;bottom:8px;width:2px;background:linear-gradient(180deg,var(--en),rgba(255,255,255,.1) 160px);border-radius:2px}
.cl-v{position:relative}
.cl-v::before{content:"";position:absolute;left:-26px;top:7px;width:14px;height:14px;border-radius:50%;background:var(--bg2);border:2px solid #6b5e4f}
.cl-v.att::before{border-color:var(--en);background:var(--en);box-shadow:0 0 0 4px color-mix(in srgb,var(--en) 18%,transparent)}
.cl-h{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;margin-bottom:8px}
.cl-n{font-size:22px;font-weight:700;letter-spacing:-.4px;font-variant-numeric:tabular-nums}
.cl-ti{font-size:15px;font-weight:650;color:var(--mut)}
.cl-d{margin-left:auto;font-size:12.5px;color:var(--mut2);white-space:nowrap}
.cl-vecchie{display:flex;flex-direction:column;gap:26px}
.cl-vecchie>summary{cursor:pointer;color:var(--mut);font-size:14px;font-weight:650;list-style:none;padding:2px 0 0}
.cl-vecchie>summary::before{margin:0 10px 1px 2px}
.cl-vecchie[open]>summary{margin-bottom:22px}
.cl-vecchie>.cl-v{margin-bottom:26px}
.cl-vecchie>.cl-v:last-child{margin-bottom:0}
.cl-vecchie>.eti{margin:0 0 20px}
@media (max-width:700px){.cl-d{margin-left:0;flex-basis:100%}}
#dsp>.card{margin-bottom:var(--stacco)}#dsp>.card:last-child{margin-bottom:0}
.chips .conf-btn{margin-left:4px;border-left:1px solid var(--linea);border-radius:0 9px 9px 0;padding-left:16px}
.conf-r{display:flex;justify-content:space-between;gap:10px;margin-top:8px;padding-top:8px;border-top:1px dashed var(--linea);font-size:12.5px;color:var(--mut)}
.conf-r b{color:var(--txt);font-weight:650}
.conf-d{font-weight:700;color:var(--mut)}
.conf-d.buono{color:var(--ok)}.conf-d.cattivo{color:var(--casa)}
.nota.conf-nota{margin-top:0}
.conf-t{display:block;margin-top:4px;color:var(--mut);font-size:12.5px}
.azioni-t{display:flex;gap:8px}
.azioni-t .sec{padding:4px 10px;font-size:12.5px}
.mt-pan .rg-az{margin-top:8px;align-items:center}
.mt-pan .azioni-t .sec{padding:4px 10px;font-size:12.5px;font-weight:650;line-height:1;border-radius:8px}
.reg-g{margin:18px 0 6px;font-size:12.5px}
#reg .nota{font-size:12.5px}
.voce{display:grid;grid-template-columns:3px 44px minmax(0,1fr);column-gap:12px;align-items:baseline;padding:11px 0;border-top:1px solid var(--linea);font-size:14px}
.voce>i{align-self:stretch;border-radius:2px;background:var(--c)}
.voce>time{color:var(--mut);font-variant-numeric:tabular-nums}
.voce b{font-weight:650}
.voce b>span{color:var(--mut)}
.voce small{display:block;margin-top:2px;font-size:12.5px;color:var(--mut);overflow-wrap:anywhere}
.voce small::first-letter{text-transform:uppercase}
.voce em{display:block;margin-top:4px;font-size:12.5px;font-style:normal;font-weight:650;color:var(--c)}
.voce.c-no{--c:#8a93a6}
.voce.imp{grid-template-columns:3px minmax(0,1fr) auto;align-items:center}
.voce.imp .az{display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:8px 10px;font-size:12.5px;color:var(--mut)}
.campo.cs{display:inline-flex;align-items:center;padding:0;border:0}
.campo.cs input[type=time]{width:auto}
.altre{margin-top:10px}
@media (max-width:600px){.voce.imp{grid-template-columns:3px minmax(0,1fr)}.voce.imp .az{grid-column:2;justify-content:flex-start;margin-top:8px}}
.ch+.voce,.righe>.voce:first-child,.eti+.voce,.reg-g+.voce,.iniz summary+.voce{border-top:0}
.iniz>.voce:last-child{padding-bottom:0}
/* le schede hanno il fondo stretto: l'ultima riga lo pareggia con la cima */
.voce.imp.dato{grid-template-columns:3px minmax(36%,1fr) minmax(0,auto)}
.voce.imp.dato .az{grid-column:3;margin:0;justify-content:flex-end;flex-wrap:nowrap;font-size:14px;color:var(--txt);min-width:0}
.voce.dato .dato-v{display:flex;flex-direction:column;align-items:flex-end;gap:2px;min-width:0;text-align:right;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.voce.log{grid-template-columns:3px auto minmax(0,1fr);padding:2px 0}
.voce.log b{font-weight:400;white-space:pre-wrap;overflow-wrap:anywhere}
.reg-filtro{display:flex;align-items:center;gap:8px;margin:12px 0 8px;font-size:12.5px;color:var(--mut)}
.reg-log{max-height:420px;overflow:auto;background:var(--card2);border:1px solid var(--linea);border-radius:10px;padding:10px 12px;font:12.5px/1.5 var(--mono)}

/* file che scorrono di lato, righe e riquadri che si aprono */
.scorri-w{position:relative;margin-bottom:14px}
.scorri{overflow-x:auto;scrollbar-width:none}
.scorri::-webkit-scrollbar{display:none}
.scorri a,.scorri button{scroll-margin-inline:44px}
.scorri-w::before,.scorri-w::after{position:absolute;top:1px;bottom:1px;margin:0 1px;border-radius:11px;width:44px;display:flex;align-items:center;color:var(--txt);font-size:22px;pointer-events:none;opacity:0;transition:opacity .15s}
.scorri-w::before{content:"‹";left:0;justify-content:flex-start;background:linear-gradient(90deg,var(--card) 35%,transparent)}
.scorri-w::after{content:"›";right:0;justify-content:flex-end;background:linear-gradient(270deg,var(--card) 35%,transparent)}
.scorri-w.sx::before,.scorri-w.dx::after{opacity:1}
.cl-tabs,#imp-tabs .sub-tabs{display:flex;width:max-content;min-width:100%;margin:0}
#imp-tabs .sub-tabs a{padding:7px 14px}
/* righe che si aprono */
.riga-a{border-top:1px solid var(--linea)}
.riga-a>summary>.voce{flex:1;border-top:0}
.riga-a>.riq-c{padding:0 0 11px 15px}
.ch+.riga-a,.nota-sez+.riga-a{border-top:0}
details.riq>summary{list-style:none;cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:10px}
details.riq>summary::-webkit-details-marker{display:none}
details.riq>summary::after{margin:0 4px 0 0;color:var(--mut)}
details.riq[open]>summary::after{margin-bottom:4px}
details.riq.card[open]>summary{padding-bottom:12px;border-bottom:1px solid var(--linea)}
/* sotto il titolo di una sezione aperta: stesso spazio che c'è sopra */
.riq-c>.campi>.campo:first-child{padding-top:0}
details.riq.card>.riq-c{padding-top:12px}
.allarme .campi{margin-right:-22px}    /* a destra lo stesso margine che a sinistra, non quello della freccetta */
.allarme .campi>.campo:first-child{padding-top:12px}
details.riq .campi>.campo:last-child,.allarme .campi>.campo:last-child{padding-bottom:0}
.riq-c>.nota-sez:first-child{margin:0 0 11px}
.riq-c>.nota-sez:last-child{margin-bottom:0}
#reg .card>.vuoto:last-child{padding:12px 6px 7px}
.lista-allarmi{display:grid;gap:8px}
.lista-allarmi .allarme{position:relative;background:var(--bg2);border:1px solid var(--linea);border-radius:12px;padding:12px 36px 12px 14px}

/* Dispositivi su telefono: logo a sinistra e stato a destra sulla stessa riga (centrati tra loro), sotto titolo e sottotitolo */
@media (max-width:560px){
  .dev-head{display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:12px;row-gap:.75px;align-items:center;margin-bottom:10px}
  .dev-id{display:contents}
  .dev-head .dev-logo,.dev-head .dev-marca{grid-column:1;grid-row:1;align-self:center;height:28px;width:auto;max-width:110px;max-height:none;object-fit:contain;object-position:left center}
  .dev-head .dev-marca{height:auto;line-height:1.2}
  .dev-head .dev-logo.lg-smarther{height:22px}
  .dev-id>div{grid-column:1 / -1;grid-row:2;min-width:0}
  .dev-st{grid-column:2;grid-row:1;align-self:center;gap:5px}
}

#c-um.um-giallo{color:var(--warn)}
#c-um.um-rosso{color:var(--bad)}

.fermo-t{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.fermo-q{font-size:14px;color:var(--mut)}
/* ultimo ciclo: valori scritti come quelli di «Stato del sistema» */
.tile .t-txt{font-size:16px;white-space:nowrap}
/* le schede a sinistra si allungano per pareggiare la curva: righe e riquadri le riempiono fino in fondo */
.colonna .card{display:flex;flex-direction:column}.colonna .righe{flex:1;margin-top:0}.card>.ch:has(+#prest){margin-bottom:0}#prest{flex:1}#prest .tile{display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center}#prest .tile small{font-size:12.5px}
.fermo-w{grid-column:1/-1;display:flex;flex-direction:column}.fermo-g{flex:1;display:flex;gap:10px;margin-top:10px}
@media(max-width:560px){.fermo-w .tile{padding:10px 10px}}
#prest-rit{margin:10px 0 0}#prest-rit>.avviso{margin:0}#prest-rit>.avviso>b{color:var(--c)}.nw{white-space:nowrap}
.agg-corpo{font-size:14px}.agg-corpo p{margin:10px 0 6px;line-height:1.5}.agg-ok b{color:var(--ok)}

button.pericolo{background:#7a1f2b!important;border:1px solid #a8323f!important;color:#fff!important}button.pericolo.sec{background:transparent!important;color:#ff8a96!important}

.campo input.mono{font-family:var(--mono);font-size:14px;letter-spacing:-.2px}
.campo input::placeholder{color:var(--mut2)}

/* ---------- campi delle impostazioni: elenco ordinato, valori corti in linea ---------- */
.campi{display:flex;flex-direction:column}
.campo{display:grid;grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"et ctl" "ai ai" "er er";column-gap:16px;align-items:center;padding:13px 0;border-bottom:1px solid var(--linea)}
.campo:last-child{border-bottom:0}
.campo>label{grid-area:et;font-size:14px;line-height:1.3;color:var(--txt)}
.campo>input,.campo>select,.campo>textarea,.campo>.sw{grid-area:ctl}
.campo .aiuto{grid-area:ai;margin-top:3px;color:var(--mut);font-size:12.5px;line-height:1.45;max-width:80ch}
.campo .err{grid-area:er;margin-top:3px;color:var(--bad);font-size:12.5px;min-height:0}
.campo .err:empty{display:none}
/* testi e password: in linea a destra; a capo solo i riquadri di testo e, sul telefono, tutti */
.campo.lg>input{width:min(360px,45vw)}
.campo.lg:has(>textarea){grid-template-columns:1fr;grid-template-areas:"et" "ctl" "ai" "er"}
@media (max-width:760px){.campo.lg{grid-template-columns:1fr;grid-template-areas:"et" "ctl" "ai" "er"}.campo.lg>input{width:100%;margin-top:6px}.campo.lg .aiuto{margin-top:6px}}
/* campi corti: in linea, a destra */
.campo.in>input[type=text]{width:112px;text-align:right;font-variant-numeric:tabular-nums}
.campo.in>input[type=time]{width:auto;text-align:center}
.campo.in>select{width:auto;max-width:220px}
.campo.in>.sw{justify-self:end}
@media (max-width:420px){.campo.in>input[type=text]{width:92px}.campo.in>select{max-width:170px}}

@media (min-width:1100px){
  details.riq[data-id=allarmi] .lista-allarmi{grid-template-columns:repeat(2,minmax(0,1fr))}
}
/* riquadri dell'ultimo ciclo: si dividono sempre tutta la larghezza, qualunque sia il loro numero */
.fermo-g>.tile{flex:1 1 0;min-width:0}
.fermo-g>.tile:first-child{flex-grow:1.8}
/* corsa con riscaldamento E acqua calda (testo lungo «Riscaldamento + acqua calda»): scheda abbastanza larga = UNA riga sola con il primo riquadro piu' largo
   (cosi' la scheda non diventa piu' alta di quella accanto); scheda stretta (telefono, < 470px) = «Per» da solo sulla prima riga, durata ed energia sotto.
   Si guarda la larghezza della SCHEDA (container query), non quella della finestra. */
.fermo-g.due>.tile:first-child{flex-grow:3.2}
@container (max-width:470px){.fermo-g.due{flex-wrap:wrap}.fermo-g.due>.tile:first-child{flex:1 1 100%}}

.cg .tile{background:color-mix(in srgb,var(--c) 9%,transparent);border-color:color-mix(in srgb,var(--c) 30%,transparent);text-align:center}
.cg .tile small:first-child{color:var(--txt);font-weight:600}
.come-b{font:inherit;font-size:12.5px;line-height:inherit;font-weight:400;color:var(--acs);background:none;border:0;padding:0;cursor:pointer;white-space:nowrap}
.come-b::after{--chv:5px;--chw:1.5px;margin-left:4px;vertical-align:0}
.come-b.on::after{vertical-align:2px}
.come-b:hover{text-decoration:underline}
.come-t{margin:6px 0 0 27px;color:var(--mut2);font-size:12.5px;line-height:1.45;text-wrap:pretty}
.come-b[data-come^=eur]{color:inherit;font-size:inherit;margin-right:4px;text-decoration:underline dashed;text-decoration-thickness:1.5px;text-underline-offset:2px}
.come-b[data-come^=eur]::after{vertical-align:.5px}
.card>.come-t{margin:8px 0 0}
.card>.come-t .nw{display:block}
.card>.come-t b{margin-left:5px;color:var(--txt);font-variant-numeric:tabular-nums}
.tile[data-come]{cursor:pointer}
.tile[data-come] small::after{--chv:5px;--chw:1.5px;margin-left:5px;vertical-align:1px}
.tile[data-come].on small::after{vertical-align:2px}
.tile i b{font-size:inherit;font-weight:650;color:var(--txt)}
.come-t.sbr{margin:0;font-size:14px;color:var(--txt)}
.come-t.sbr>:last-child{margin-top:10px;border:1px solid var(--linea);border-radius:12px;overflow:hidden}
.come-t.sbr .tile{text-align:center}
.sr{display:grid;grid-template-columns:100px 56px 56px 56px;justify-content:space-evenly;gap:6px;text-align:center;white-space:nowrap;padding:8px 12px;font-variant-numeric:tabular-nums}
.sr:nth-child(even){background:var(--bg2)}
.sr>:only-child{grid-column:1/-1}
.nota-cv.alto{margin:0 2px 6px}.come-t.alto{margin:0 2px 14px 29px}

/* Changelog: tab Pannello / Plugin e filtro per plugin */
.cl-filtro{width:max-content;margin:0}
.cl-filtro button{white-space:nowrap;flex:none}

/* impostazioni installatore: matita, editor, cronologia */
.ch-b{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.dev .matita{flex:none;width:34px;height:34px;border:0;border-radius:10px;background:rgba(255,255,255,.08);color:var(--txt);font-size:16px;cursor:pointer}
.dev .matita:disabled{opacity:.3;cursor:not-allowed}
.dev .matita:not(:disabled):hover{background:var(--acs);color:var(--bg)}
.dev .dato-v .in-attesa{color:var(--giallo);font-weight:650;text-align:right}
.fsv-edit{margin:0 0 6px;padding:12px;border:1px solid var(--acs);border-radius:12px;background:rgba(255,255,255,.04);display:flex;flex-direction:column;gap:8px}
.fsv-edit .fe-t{font-weight:700}
.fsv-edit .fe-r{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;font-size:14px}
.fsv-edit input,.fsv-edit select{font:inherit;color:var(--txt);background:rgba(255,255,255,.08);border:1px solid var(--linea);border-radius:8px;padding:6px 10px;max-width:100%}
.fsv-edit input[type=number]{width:96px}
.fsv-edit .fe-b{display:flex;justify-content:flex-end;gap:8px}
.fsv-edit button.cambia{font-weight:650;border:0;border-radius:10px;background:var(--giallo);color:#1a1200;cursor:pointer}
.fsv-edit button:disabled{opacity:.5;cursor:wait}
#b-lock-fsv.sbloccato{border:1px solid var(--giallo);color:var(--giallo)}
.fsv-edit .fe-r>span:last-child{flex:1 1 200px;min-width:0;display:flex;align-items:center;gap:6px;justify-content:flex-end}
.fsv-edit select{width:100%;min-width:0}
body.gesto #grafici .card,body.gesto #tlw{overflow:clip}   /* anteprima dello zoom: il grafico stirato non esce dalla scheda */
.cv-lab{font-size:12.5px;font-weight:650}
#fin-hint{flex-basis:100%;font-size:12.5px}
.grw.tel{margin:0 -6px 0 -9px}
.reg-fine{margin:8px 0 0}
/* ---------- spazi interni delle schede: tutti qui (quelli base di .card stanno con la scheda) ---------- */
.gr{margin-top:14px;padding-block:11px 9px}
.card:has(>.assi){padding-block:11px}
.card:has(>.tiles+.nota-sez){padding-bottom:16px}
.card:has(>#sistema){padding-bottom:4px}
.fsv-gr:not([open]){padding-bottom:15px}
details.riq.card{padding-block:12px}
/* cosa aggiunge l'ultimo elemento in fondo a una scheda */
.card>.avviso:last-child,.card>:last-child>.avviso:last-child{margin-bottom:3px}
.card>.nota-sez:last-child:has(>.avviso){margin-bottom:0}
.righe>.voce:last-child,.card>.voce:last-child{padding-bottom:7px}
.riga-a:last-child:not([open])>summary{margin-bottom:-5px}
.riga-a:last-child[open]>.riq-c{padding-bottom:7px}
@media (max-width:760px){
  .card{padding:13px 13px 8px}
  .gr{padding-block:9px 7px}
  .card:has(>.assi){padding-block:9px}
  .card:has(>.tiles+.nota-sez){padding-bottom:13px}
  details.riq.card{padding-block:10.5px}
}
.reg-log>:first-child{margin-top:0;padding-top:0}
.reg-log>:last-child{padding-bottom:0}
''',
    'app.js': r'''// impronta di questa versione dello script: la prende dall'indirizzo con cui e' stato caricato (app.js?v=...)
window.BUILD = (() => { try { return new URL(document.currentScript.src).searchParams.get('v') || ''; } catch { return ''; } })();
(() => {
'use strict';

// i pallini che battono vanno all'unisono: ognuno partirebbe da quando viene ridisegnato
document.addEventListener('animationstart', e => {
  if (e.animationName === 'batte') e.target.getAnimations({subtree: true}).forEach(x => { x.startTime = 0; });
});

// ---------- utilità ----------
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const ls = {
  get(k, d) { try { const v = localStorage.getItem(`pdc.${k}`); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(`pdc.${k}`, JSON.stringify(v)); } catch { /* memoria del browser negata */ } },
};
const num = (v, d = 1) => (v == null || isNaN(v)) ? '—' : Number(v).toLocaleString('it-IT', {minimumFractionDigits: d, maximumFractionDigits: d});
const gr = v => v == null ? '—' : `${num(v)}°`;
const hhmm = t => new Date(t * 1000).toLocaleTimeString('it-IT', {hour: '2-digit', minute: '2-digit'});
// ogni frase mostrata finisce col punto, anche se arriva senza (dal server o da un servizio)
const punto = s => /[.!?…:](<\/[^>]+>|\s)*$/.test(s) ? s : `${s}.`;
// riquadro di ogni problema o avvertenza con un testo: titolo colorato e motivo sotto ('testo' è HTML già protetto)
const boxAvviso = (titolo, testo, livello = 'warn') => `<div class="avviso ${livello}"><b>${titolo}</b><span>${punto(testo)}</span></div>`;
// scritta sotto i valori di una card, nel box colorato dei badge
const avviso = (t, col) => `<span class="ora-n"><span class="badge on" style="--acc:var(--${col})">${t}</span></span>`;
const dm = t => new Date(t * 1000).toLocaleString('it-IT', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
const data = (t, o) => new Date(t * 1000).toLocaleDateString('it-IT', o);
const giornoMese = t => data(t, {day: '2-digit', month: '2-digit'});
const stessoGiorno = (a, b) => new Date(a * 1000).toDateString() === new Date(b * 1000).toDateString();
const inOre = h => h == null ? '—' : num(h, 1).replace(/,0$/, '');
const durata = (m, ore = 'h') => m < 90 ? `${m} min` : `${inOre(m / 60)} ${ore}`;

const PAGINE = {dashboard: 'Dashboard', analisi: 'Analisi', efficienza: 'Efficienza', dispositivi: 'Dispositivi', impostazioni: 'Impostazioni'};
// pagine fuori dalla barra del telefono: raggiungibili da un link (Changelog)
const TITOLI = {changelog: 'Changelog', ...PAGINE};
const icona = disegno => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${disegno}</svg>`;
const ICONE = {
  dashboard: icona('<rect x="3" y="3" width="7.5" height="9" rx="2"/><rect x="13.5" y="3" width="7.5" height="5.5" rx="2"/><rect x="13.5" y="12" width="7.5" height="9" rx="2"/><rect x="3" y="15.5" width="7.5" height="5.5" rx="2"/>'),
  analisi: icona('<path d="M3 3v18h18"/><path d="M7 15l4-5 3 3 5-7"/>'),
  efficienza: icona('<path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z"/>'),
  dispositivi: icona('<rect x="5" y="5" width="14" height="14" rx="3"/><rect x="9.5" y="9.5" width="5" height="5" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/>'),
  impostazioni: icona('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>'),
  changelog: icona('<path d="M8 6h12M8 12h12M8 18h12"/><circle cx="4" cy="6" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/>'),
  esci: icona('<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="M16 17l5-5-5-5"/><path d="M21 12H9"/>'),
};
const COL = {casa: '#e4643f', acs: '#4791cc', sbr: '#ecd58a', riposo: '#524940', nodati: 'url(#tratti)'};
const NOMI_BREVI = {casa: 'Risc.', acs: 'Acqua', sbr: 'Sbrin.', riposo: 'Standby', nodati: 'Nessun dato'};
const NOMI = {casa: 'Riscaldamento casa', acs: 'Acqua calda', sbr: 'Sbrinamento', riposo: 'Standby', nodati: 'Nessun dato'};
const PC = matchMedia('(min-width:761px)');      // nomi interi su computer, corti sul telefono
const nomeIntero = k => k === 'casa' ? 'Riscaldamento' : NOMI[k];
const nomeModo = k => PC.matches ? nomeIntero(k) : NOMI_BREVI[k];
// disegno della finestrella (icona nei grafici e nei riquadri)
const FIN_PATH = 'M-3.2 -4.7H3.2V4.7H-3.2zM-3.2 -4.7L-7.2 -5.8V5.8L-3.2 4.7M-7.2 0H-3.2M3.2 -4.7L7.2 -5.8V5.8L3.2 4.7M7.2 0H3.2';

const leggiHash = () => location.hash.replace('#/', '').split('/');     // «#/impostazioni/avvisi» -> ['impostazioni', 'avvisi']
const S = {
  pagina: (leggiHash()[0] in TITOLI) ? leggiHash()[0] : 'dashboard',
  sub: leggiHash()[1] || '',
  range: ls.get('range', '24h'), rangeEff: ls.get('rangeEff', '7g'), custom: ls.get('custom', null),
  dati: null, sse: false, off: 0, solo: false, log: false, fetchedAt: 0, gW: 0, tel: false,
  fine: null, grafici: null, zoom: null, ripeti: null, mod: null, occ: {},   // grafici, spostamento e comandi
  confronto: false, comeAperti: new Set(), dpag: null, fsvAperti: new Set(), clPlugin: '', opt: {}, meteoAperto: false, finScegli: 0, finSel: null,
  fuori: false, sporco: false, ricarica: false,
  fsvMod: null, fsvVal: '', fsvErr: '', fsvOcc: false, reg: null, regMod: null, regVal: '', regErr: '', regOcc: false,
  boostMod: false, boostVal: '', boostErr: '', boostOcc: false,
};
const ora = () => Math.floor(Date.now() / 1000) + S.off;

// ---------- struttura ----------
function costruisci() {
  $('#app').innerHTML = `
  <div class="shell">
    <nav class="nav">
      <div class="brand"><img src="${document.querySelector('link[rel=apple-touch-icon]').href}" alt=""><span>Pompa di calore</span></div>
      ${Object.keys(PAGINE).map(p => `<a href="#/${p}" data-p="${p}">${ICONE[p]}<span>${PAGINE[p]}</span></a>`).join('')}
      <div class="sp"></div>
      <a href="#/changelog" data-p="changelog" class="mini">${ICONE.changelog}<span>Changelog</span></a>
      <form method="post" action="/logout"><button class="esci" type="submit">${ICONE.esci}<span>Esci</span></button></form>
    </nav>
    <main>
      <header class="top">
        <h1 id="titolo"></h1>
        <div class="stato"><span class="dot" id="dot"></span><span id="agg"></span></div>
        <div class="chips" id="chips"></div>
      </header>
      <div class="custom" id="custom" hidden>
        <label>Da<input type="datetime-local" id="c-da"></label>
        <label>A<input type="datetime-local" id="c-a"></label>
        <button id="c-ok" type="button">Applica</button>
      </div>
      <div class="custom" id="indietro" hidden><span id="i-t"></span><button id="c-adesso" type="button">↺ Adesso</button></div>
      <div id="avvisi"></div>
      <section id="pagina"></section>
    </main>
  </div>`;
  $('#chips').addEventListener('click', e => {
    const menu = e.target.closest('[popovertarget]');
    if (menu) {   // il menu sta nel livello sopra la pagina: va messo sotto il suo tasto
      const q = menu.getBoundingClientRect();
      Object.assign($('#esporta').style, {top: `${q.bottom + 6}px`, right: `${document.documentElement.clientWidth - q.right}px`});
      return;
    }
    const {conf, r} = e.target.dataset;
    if (conf) { S.confronto = !S.confronto; ricarica(); }   // non si ricorda: a ogni apertura e' spento
    else if (r) scegliPeriodo(r);
  });
  $('#c-adesso').addEventListener('click', () => { S.fine = null; S.zoom = null; ricarica(); });
  $('#c-ok').addEventListener('click', () => {
    const da = leggiData('#c-da'), a = leggiData('#c-a');
    if (!isFinite(da) || !isFinite(a) || a <= da) { alert('Controlla le date: "A" deve venire dopo "Da".'); return; }
    S.custom = {da: Math.floor(da), a: Math.floor(a)}; S.zoom = null; S.fine = null; ls.set('custom', S.custom); carica();
  });
}

function ricarica() { chips(); carica(); }
function scegliPeriodo(r) {
  if (S.pagina === 'efficienza') { S.rangeEff = r; ls.set('rangeEff', r); ricarica(); return; }
  S.range = r; S.zoom = null; S.fine = null; ls.set('range', r); ricordaFinestra(); chips();
  if (r === 'custom') apriCustom(); else { $('#custom').hidden = true; carica(); }
}

function loc(t) { const d = new Date(t * 1000); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); }
const leggiData = sel => new Date($(sel).value).getTime() / 1000;
function apriCustom() {
  const c = S.custom || {da: ora() - 86400, a: ora()};
  $('#c-da').value = loc(c.da); $('#c-a').value = loc(c.a); $('#custom').hidden = false;
  S.custom = c; ls.set('custom', c); carica();
}
const conPeriodo = () => S.pagina === 'dashboard' || S.pagina === 'analisi';
const RANGE_EFF = {'1g': 1, '3g': 3, '7g': 7, '28g': 28};
const PERIODI = {efficienza: Object.entries(RANGE_EFF).map(([r, g]) => [r, g === 1 ? '1 giorno' : `${g} giorni`]),
  altre: [['6h', '6h'], ['24h', '24h'], ['custom', 'Personalizzato']]};
function chips() {
  const el = $('#chips');
  el.hidden = !(conPeriodo() || S.pagina === 'efficienza');
  const eff = S.pagina === 'efficienza';
  const lista = eff ? PERIODI.efficienza : PERIODI.altre;
  const sel = eff ? S.rangeEff : S.range;
  const ind = $('#indietro'), dietro = !!S.fine && S.pagina === 'analisi';   // finestra spostata indietro: riga con l'intervallo e il tasto per tornare in diretta
  ind.hidden = !dietro;
  if (dietro) $('#i-t').innerHTML = `Stai guardando <b>${dm(S.fine - (S.range === '6h' ? 6 : 24) * 3600)} → ${dm(S.fine)}</b>`;
  const confronta = `<button data-conf="1" class="conf-btn ${S.confronto ? 'on' : ''}" aria-pressed="${!!S.confronto}"
    title="Confronta con un periodo della stessa durata subito prima">Confronta</button>`;
  el.innerHTML = lista.map(([r, t]) => `<button data-r="${r}" class="${sel === r ? 'on' : ''}">${t}</button>`).join('') + (eff ? confronta + menuEsporta(RANGE_EFF[S.rangeEff] || 7) : '');
}

function mostraPagina() {
  $('#titolo').textContent = TITOLI[S.pagina];
  document.querySelectorAll('.nav a').forEach(a => a.classList.toggle('on', a.dataset.p === S.pagina));
  S.fine = null; chips(); S.dati = null; S.dpag = null; S.zoom = null;
  const stato = document.querySelector('.stato');
  if (stato) stato.hidden = S.pagina === 'changelog';
  $('#custom').hidden = !(conPeriodo() && S.range === 'custom');
  S.sporco = false; S.mod = {};
  $('#pagina').innerHTML = (VUOTE[S.pagina] || VUOTE.efficienza)();
  if (S.pagina === 'impostazioni') vistaImp();
  if (S.pagina === 'changelog') { clDati = null; vistaChangelog(); }
}

// cosa si vede di ogni pagina prima che arrivino i dati
const inAttesa = (id, testo = 'Carico…') => `<div id="${id}"><div class="card vuoto">${testo}</div></div>`;
const VUOTE = {
  dashboard: () => scheletro(),
  analisi: () => scheletroAnalisi(),
  impostazioni: () => `<div id="imp-tabs"></div>${inAttesa('imp')}<div id="reg" hidden></div>`,
  dispositivi: () => inAttesa('dsp'),
  changelog: () => $('#pagina').innerHTML,
  efficienza: () => inAttesa('eff', 'Calcolo in corso…'),
};

function scheletro() {
  const sc = (id, cls, acc, et, extra, fine = '') => `
  <article class="card acc" style="--acc:var(--${acc})">
    <div class="ch ch-st"><span class="et" id="${id}-et">${et}</span><span class="badge" id="${id}-b"></span></div>
    <div class="val"><div class="n"><span id="${id}-t">—</span><i>${cls}</i></div><div class="spark" id="${id}-sp"></div></div>
    <div class="sub">${extra}</div><div class="nota" id="${id}-n"></div>${fine}
  </article>`;
  return `
  <div class="cards">
    ${sc('r', '°C', 'casa', 'Riscaldamento', '<span>Target <b id="r-tg">—</b></span><span>Ritorno <b id="r-rt">—</b></span><span>ΔT <b id="r-dt">—</b></span>')}
    ${sc('a', '°C', 'acs', 'Acqua calda', '<span>Target <b id="a-tg">—</b></span><span>Modo <b id="a-md">—</b></span>')}
    ${sc('e', '°C', 'est', 'Esterna',
      '<span>Min <b id="e-mn">—</b></span><span>Max <b id="e-mx">—</b></span>',
      '<button type="button" class="mt-bl" id="e-mt" data-meteo hidden aria-label="Dettaglio meteo"></button>')}
    ${sc('w', 'kWh', 'en', 'Energia', '<span id="w-per">Periodo</span><span>Ora <b id="w-pw">—</b></span><span id="w-eur-s" hidden>Costo <b id="w-eur">—</b></span>')}
    ${sc('c', '°C', 'amb', 'Casa · Smarther', '<span>Umidità <b id="c-um">—</b></span><span>Target <b id="c-tg">—</b></span>')}
  </div>
  <article class="card">
    <div class="ch"><h2>Modo di funzionamento</h2><div class="riep" id="tl-riep"></div></div>
    <div class="tlw" id="tlw"><div id="tl"></div><div class="tip" id="tip" hidden></div></div>
    <div class="assi" id="assi"></div>
  </article>
  <div class="grid2">
    <div class="colonna">
      <article class="card"><div class="ch"><h2>Stato del sistema</h2><span id="cmd-lock"></span></div><div class="righe" id="sistema"></div></article>
      <article class="card"><div class="ch"><h2>Compressore e circuito</h2><span class="et" id="prest-et"></span></div><div class="tiles" id="prest"></div>`
      + `<div class="nota-sez" id="prest-rit"></div></article>
    </div>
    <article class="card curva"><div class="ch"><h2>Curva climatica</h2><span class="et" id="curva-zona">Zona 1</span></div><div id="curva"></div></article>
  </div>`;
}

// ---------- aiutanti usati da più pagine ----------
// riga con la barretta di stato a sinistra: prima = colonna dell'ora, az = controlli a destra
const voce = ({cl, titolo, sotto, stato, prima = '', az, attr = ''}) => `<div class="voce ${cl}" ${attr}><i></i>${prima}<div>`
  + `<b>${titolo}</b>${sotto == null ? '' : `<small>${sotto}</small>`}${stato ? `<em>${stato}</em>` : ''}</div>${az == null ? '' : `<div class="az">${az}</div>`}</div>`;
// righe raggruppate per giorno (l'anno solo se non è quello in corso)
function perGiorno(lista, rigaDi, giornoDi) {
  const giorni = new Map(), anno = new Date(ora() * 1000).getFullYear();
  const nome = v => data(v.ts, {weekday: 'long', day: 'numeric', month: 'long', year: new Date(v.ts * 1000).getFullYear() === anno ? undefined : 'numeric'});
  for (const v of lista) { const g = (giornoDi || nome)(v); giorni.set(g, (giorni.get(g) || '') + rigaDi(v)); }
  return [...giorni].map(([g, voci]) => `${g ? `<h3 class="et reg-g">${g}</h3>` : ''}${voci}`).join('');
}
// ---------- Dispositivi ----------
// etichette al cursore, tutte uguali: il «quando», poi le voci [testo, colore del quadratino]
function etichettaHtml([quando, ...voci]) {
  return `<b>${quando}</b>` + voci.map(([t, c]) => `<span>${c ? `<i style="color:${c}">■</i> ` : ''}${t}</span>`).join('');
}
function etichettaSvg(txt, [quando, ...voci]) {
  const pezzo = (testo, attributi) => {
    const ts = document.createElementNS('http://www.w3.org/2000/svg', 'tspan');
    for (const [k, v] of Object.entries(attributi)) ts.setAttribute(k, v);
    ts.textContent = testo; txt.appendChild(ts);
  };
  txt.textContent = '';
  pezzo(quando, {class: 'q'});
  for (const [t, c] of voci) {
    if (c) pezzo('■', {dx: 9, style: `fill:${c}`});
    pezzo(t, {dx: c ? 4 : 9});
  }
}
const dataLunga = t => new Date(t * 1000).toLocaleString('it-IT', {day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit'});
const MESI_IT = ['gennaio', 'febbraio', 'marzo', 'aprile', 'maggio', 'giugno', 'luglio', 'agosto', 'settembre', 'ottobre', 'novembre', 'dicembre'];
// ---------- Efficienza ----------
const euro = v => v == null ? '—' : v.toLocaleString('it-IT', {style: 'currency', currency: 'EUR'});
async function copiaTesto(t) {
  try { if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(t); return true; } } catch { /* si prova l'altro metodo */ }
  try {
    const a = document.createElement('textarea'); a.value = t; a.setAttribute('readonly', '');
    a.style.cssText = 'position:fixed;top:0;left:0;opacity:0;font-size:16px'; document.body.appendChild(a);
    a.select(); a.setSelectionRange(0, t.length); const ok = document.execCommand('copy'); a.remove(); return ok;
  } catch { return false; }
}
document.addEventListener('click', async e => {
  const b = e.target.closest && e.target.closest('.copia'); if (!b) return;
  const ok = await copiaTesto(b.dataset.copia); toast(ok ? 'Copiato' : 'Non riesco a copiare', !ok);
});
const idCampo = c => `f-${c.chiave.replace(/\./g, '_')}`;
function toast(t, cattivo) {
  let el = $('#toast'); if (!el) { el = document.createElement('div'); el.id = 'toast'; document.body.appendChild(el); }
  el.textContent = punto(t); el.className = `on${cattivo ? ' bad' : ''}`; clearTimeout(toast.t); toast.t = setTimeout(() => el.className = '', cattivo ? 12000 : 4200);
}
function loginProxyScaduto(r) {   // login del reverse proxy scaduto: la richiesta finisce sulle sue pagine /auth -> ricarico
  if (!r.redirected || !new URL(r.url).pathname.startsWith('/auth')) return false;
  location.reload(); return true;
}
async function leggiJson(url) {         // GET con sessione; se e' scaduta torna al login e ridà null
  const r = await fetch(url, {credentials: 'same-origin', cache: 'no-store'});
  if (loginProxyScaduto(r)) return null;
  if (r.status === 401) { location.href = '/login'; return null; }
  return r;
}
async function inviaPost(url, corpo) {
  const r = await fetch(url, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'X-Pdc': '1'}, body: JSON.stringify(corpo)});
  if (loginProxyScaduto(r)) return {};
  if (r.status === 401) { location.href = '/login'; return {}; }
  return r.json();
}
// ---------- disegno ----------
function set(id, t) {
  const e = document.getElementById(id); if (!e) return;
  if (e.textContent !== t) {
    if (e.dataset.v) { e.classList.remove('flash'); void e.offsetWidth; e.classList.add('flash'); }
    e.textContent = t; e.dataset.v = '1';
  }
}
function badge(id, t, cls, tip) { const e = document.getElementById(id); if (e) {
  e.textContent = t || ''; e.className = `badge ${cls || ''}`;
  if (tip) e.title = tip; else e.removeAttribute('title');
  } }
function html(id, h) { const e = document.getElementById(id); if (e && e.dataset.h !== h) { e.innerHTML = h; e.dataset.h = h; } }

function spark(pts, w = 120, h = 40) {
  if (!pts || pts.length < 2) return '';
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys), dy = (y1 - y0) || 1;
  const P = pts.map(p => `${(((p[0] - x0) / ((x1 - x0) || 1)) * w).toFixed(1)},${(h - 4 - ((p[1] - y0) / dy) * (h - 8)).toFixed(1)}`);
  return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none"><path d="M${P[0]} L${P.slice(1).join(' L')} L${w},${h} L0,${h}Z" fill="currentColor" fill-opacity=".14"/>
    <path d="M${P[0]} L${P.slice(1).join(' L')}" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/></svg>`;
}

function periodo(d) {
  if (S.range === 'custom') return `${dm(d.da)} → ${dm(d.a)}`;
  return S.range === '6h' ? 'ultime 6 ore' : 'ultime 24 ore';
}

const DISEGNI = {analisi: d => disegnaAnalisi(d), efficienza: d => disegnaEfficienza(d), impostazioni: d => disegnaImpostazioni(d), dispositivi: d => disegnaDispositivi(d)};
function disegna() {
  const d = S.dati; if (!d || S.dpag !== S.pagina) return;
  statoDati(); avvisi();
  (DISEGNI[S.pagina] || disegnaDashboard)(d);
}
function disegnaDashboard(d) {
  cardRiscaldamento(d.riscaldamento);
  cardAcqua(d.acs);
  cardEsterna(d);
  cardEnergia(d);
  cardCasa(d);
  timeline(d.modi, d.da, d.a);
  sistema(d);
  prestazioni(d);
  curva(d.curva);
}

// stato -> [scritta del badge, classe, spiegazione al passaggio]
const STATI_RISC = {
  attivo: ['In funzione', 'acceso', 'Il compressore è in funzione per i termosifoni/pavimento'],
  riposo: ['Standby', 'riposo', 'Pompa accesa ma compressore fermo: la casa non chiede calore'],
  spento: ['Spento', 'spento', 'La pompa di calore è spenta'],
  sbrinamento: ['Sbrinamento', 'warn', "Sta sciogliendo il ghiaccio dall'unità esterna"],
};
const STATI_ACS = {
  attivo: ['In riscaldamento', 'acceso', 'Il compressore sta scaldando il bollitore'],
  standby: ['Standby', 'riposo', 'Acqua calda attiva ma non sta scaldando: è già alla temperatura impostata'],
  spento: ['Spento', 'spento', 'La produzione di acqua calda è spenta'],
};
function cardRiscaldamento(r) {
  set('r-t', num(r.temp)); set('r-tg', gr(r.target)); set('r-rt', gr(r.ritorno)); set('r-dt', gr(r.delta));
  badge('r-b', ...(STATI_RISC[r.stato] || []));
  html('r-sp', spark(r.spark));
}
function cardAcqua(a) {
  set('a-t', num(a.temp)); set('a-tg', gr(a.target)); set('a-md', a.modo || '—');
  badge('a-b', ...(STATI_ACS[a.stato] || []));
  html('a-sp', spark(a.spark));
}
// sotto la temperatura esterna: l'avviso, quando c'è, prende il posto dell'umidità
function notaEsterna(e, adesso) {
  if (e.ts && adesso - e.ts > 7200) return avviso(`Dato delle ${hhmm(e.ts)} (PdC ferma)`, 'warn');
  if (e.umidita == null) return '';
  return `<span class="um-n" title="Umidità dell'aria esterna (stazione meteo vicina)">Umidità <b>${num(e.umidita, 0)}%</b></span>`;
}
function cardEsterna({esterna: e, ora: adesso, meteo}) {
  set('e-t', num(e.temp)); set('e-mn', gr(e.min)); set('e-mx', gr(e.max)); html('e-sp', spark(e.spark)); meteoRiga(meteo);
  badge('e-b', 'Temperatura', 'tema', "Temperatura dell'aria esterna");
  html('e-n', notaEsterna(e, adesso));
}
function cardEnergia(d) {
  const w = d.energia;
  set('w-t', num(w.kwh, w.kwh != null && w.kwh < 10 ? 2 : 1)); set('w-per', periodo(d)); set('w-pw', w.potenza_w == null ? '—' : `${num(w.potenza_w, 0)} W`);
  costo(w);
  badge('w-b', 'Consumo', 'tema', 'Energia elettrica consumata dalla pompa nel periodo scelto');
  html('w-sp', spark(w.spark));
}
function costo(w) {
  const eu = document.getElementById('w-eur-s'); if (!eu) return;
  eu.hidden = !(w.prezzo_kwh > 0 && w.kwh != null);
  set('w-eur', w.kwh != null ? euro(w.kwh * w.prezzo_kwh) : '—');
  const d = w.dettaglio;
  eu.title = d ? `Riscaldamento ${euro(d.casa)} · Acqua calda ${euro(d.acs)} · Sbrinamento ${euro(d.sbr)} · Standby ${euro(d.riposo)}` : '';
}
function notaCasa(c, adesso) {
  if (c.temp == null) return avviso('Smarther non collegato', 'bad');
  if (c.ts && adesso - c.ts > 900) return avviso(`Ultimo dato delle ${hhmm(c.ts)}`, 'warn');
  if (c.vent) return ventBox(c.vent);
  return c.riparte ? `<span class="ora-n"><i class="ck"></i><span class="badge on">Riparte intorno alle ${hhmm(c.riparte)}</span></span>` : '';
}
function badgeCasa(c) {
  if (c.temp == null) return ['', 'riposo'];
  return c.richiesta ? ['Richiesta calore', 'caldo', 'Lo Smarther sta chiedendo di scaldare la casa']
    : ['Nessuna richiesta', 'riposo', 'Lo Smarther non chiede calore: casa a temperatura o fuori fascia oraria'];
}
function cardCasa(d) {
  const c = d.casa, soglie = c.soglie_umidita, um = $('#c-um');
  set('c-t', num(c.temp)); set('c-um', c.umidita == null ? '—' : `${num(c.umidita, 0)}%`); set('c-tg', gr(c.target));
  if (um) um.className = c.umidita == null ? '' : c.umidita > soglie[1] ? 'um-rosso' : c.umidita > soglie[0] ? 'um-giallo' : '';
  logoTitolo(d);
  badge('c-b', ...badgeCasa(c));
  html('c-sp', spark(c.spark));
  html('c-n', notaCasa(c, d.ora));
}

function timeline(m, da, a) {
  const W = 1000, H = 46, span = Math.max(1, a - da);
  const rects = [...m.segmenti].sort((x, y) => (x[2] === 'sbr') - (y[2] === 'sbr')).map(([s0, s1, mo]) =>   // sbrinamenti disegnati per ultimi: uno breve non viene coperto
    `<rect x="${((s0 - da) / span * W).toFixed(2)}" width="${Math.max(1.5, (s1 - s0) / span * W).toFixed(2)}" height="${H}" fill="${COL[mo]}"/>`).join('');
  html('tl', `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><defs><pattern id="tratti" width="12" height="12" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">`
    + `<rect width="12" height="12" fill="#211d19"/><rect width="5" height="12" fill="#3a332b"/></pattern></defs>${rects}</svg>`);
  const f = span > 36 * 3600 ? dm : hhmm;
  html('assi', [0, 1, 2, 3, 4, 5].map(i => `<span>${f(da + span * i / 5)}</span>`).join(''));
  const mi = m.minuti;
  // legenda e totali in una riga sola; «Sbrinamento» e «Nessun dato» solo se compaiono nella barra
  const pres = new Set(m.segmenti.map(s => s[2]));
  const chiavi = ['casa', 'acs', 'sbr', 'riposo', 'nodati'].filter(k => k === 'riposo' || (k === 'nodati' ? pres.has(k) : mi[k]));
  const nome = chiavi.length < 4 ? nomeIntero : nomeModo;   // fino a tre voci i nomi interi stanno su una fila anche su iPhone
  html('tl-riep', chiavi.map(k => `<span><i style="background:${k === 'nodati' ? '#26211d' : COL[k]}"></i>${nome(k)}${k === 'nodati' ? '' : ` <b>${durata(mi[k] || 0)}</b>`}</span>`).join(''));
  const w = $('#tlw');
  w._m = {m, da, span};
}

// «puoi chiudere» dopo una finestra aperta
const VENT_COL = {corso: 'on', chiudi: 'acceso'};      // colori dei badge esistenti: tinta come la ripartenza = in corso, verde pieno = puoi chiudere
function ventBox(v) {
  const ic = `<svg viewBox="-8 -6.5 16 13" width="16" height="13" fill="none" stroke="#fff" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">`
    + `<path d="${FIN_PATH}"/></svg>`;
  const t = v.s === 'chiudi' ? 'Puoi chiudere' : 'Finestre aperte';      // senza la percentuale: c'e' gia' sopra, nella card
  const tip = v.s === 'chiudi' ? `L'umidità in casa (−${v.calo} punti da quando hai aperto) ormai scende molto più piano di prima: `
    + `stare aperti serve a poco.` : `Umidità in casa ${num(v.um, 0)}%, −${v.calo} punti da quando hai aperto: sta ancora scendendo.`;
  return `<span class="ora-n" title="${tip}">${ic}<span class="badge ${VENT_COL[v.s]}">${t}</span></span>`;
}

// centra il tooltip su x senza farlo uscire da un riquadro largo «larg» (serve la larghezza vera, quindi va reso visibile prima)
function centraTip(tip, x, larg) { const mezzo = tip.offsetWidth / 2 + 2; tip.style.left = `${Math.max(mezzo, Math.min(larg - mezzo, x))}px`; }
// l'etichetta della barra dei modi non copre la legenda: va nel vuoto tra titolo e legenda, se non ci sta sotto la barra
function piazzaTipModi(tip, w, x) {
  const r = w.getBoundingClientRect(), testa = w.closest('.card').querySelector('.ch');
  const titolo = testa.querySelector('h2').getBoundingClientRect(), leg = testa.querySelector('.riep').getBoundingClientRect();
  const da = titolo.right - r.left + 8, a = (leg.top < titolo.bottom ? leg.left : r.right) - r.left - 8;
  const sopra = tip.offsetWidth <= a - da, mezzo = tip.offsetWidth / 2;
  tip.style.top = sopra ? `${titolo.top + titolo.height / 2 - r.top + tip.offsetHeight / 2}px` : `${r.height + 2}px`;
  tip.style.transform = sopra ? '' : 'translate(-50%,0)';
  if (sopra) tip.style.left = `${Math.max(da + mezzo, Math.min(a - mezzo, x))}px`;
  else centraTip(tip, x, r.width);
}
function tooltipTimeline(e) {
  const w = $('#tlw'); if (!w || !w._m) return;
  const {m, da, span} = w._m, r = w.getBoundingClientRect();
  const f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)), t = da + f * span;
  const i = m.segmenti.findIndex(x => t >= x[0] && t <= x[1]); if (i < 0) return;
  const s = m.segmenti[i], re = (m.reali || [])[i] || [s[0], s[1]], tip = $('#tip');   // orario e durata veri: il primo e l'ultimo tratto possono iniziare prima / finire dopo la finestra
  const g = (m.gruppi || [])[i];   // riscaldamento ripreso dopo l'acqua calda (compressore mai fermo): le info sono quelle totali, col primo tratto
  if (s[2] === 'nodati') { tip.hidden = true; return; }
  const [dalle, alle, minuti] = g || [re[0], re[1], Math.round((re[1] - re[0]) / 60)];
  tip.innerHTML = etichettaHtml([`${hhmm(dalle)}–${hhmm(alle)}`, [durata(minuti), s[2] === 'riposo' ? 'var(--mut)' : COL[s[2]]]]);
  tip.hidden = false;
  piazzaTipModi(tip, w, f * r.width);
}

function riga(k, v) { return `<div class="riga"><span>${k}</span><b>${v}</b></div>`; }
const tile = (et, val, dopo = '', cl = '', clVal = '') => `<div class="tile${cl && ` ${cl}`}"><small>${et}</small><b${clVal ? ` class="${clVal}"` : ''}>${val}</b>${dopo}</div>`;
function tileHtml(et, val, sub, cf) { return tile(et, val, (sub ? `<small>${sub}</small>` : '') + (cf || '')); }
const pallino = (cls, t) => `<span class="pill ${cls}">${t}</span>`;
// fila che scorre di lato: sfumatura e freccetta dove c'è altro da vedere
const scorrevole = html => `<div class="scorri-w"><div class="scorri">${html}</div></div>`;
function segnaScorri(el) {
  if (!el) return;
  el.parentElement.classList.toggle('sx', el.scrollLeft > 1);
  el.parentElement.classList.toggle('dx', el.scrollLeft + el.clientWidth < el.scrollWidth - 1);
}
document.addEventListener('scroll', e => { const t = e.target; if (t.classList && t.classList.contains('scorri')) segnaScorri(t); }, true);
window.addEventListener('resize', () => document.querySelectorAll('.scorri').forEach(segnaScorri));
// voci: [[sotto-pagina, nome]]; la prima è la predefinita (sotto-pagina vuota)
const subTabs = (base, voci, cur, cls = '') => `<nav class="sub-tabs${cls && ` ${cls}`}" aria-label="Sezioni">${
  voci.map(([k, t]) => `<a href="#/${base}${k ? `/${k}` : ''}" class="${k === cur ? 'on' : ''}">${t}</a>`).join('')}</nav>`;
// lucchetto delle modifiche: resta aperto 30 s dall'ULTIMA azione (ogni azione lo riarma)
function lucchetto(allaScadenza) {
  let fino = 0, timer;
  const l = {
    aperto: () => Date.now() < fino,
    arma() { clearTimeout(timer); fino = Date.now() + 30000; timer = setTimeout(() => { fino = 0; allaScadenza(); }, 30200); },
    alterna() { if (l.aperto()) { clearTimeout(timer); fino = 0; } else l.arma(); return l.aperto(); },
  };
  return l;
}
// pannellino sospeso: largo al massimo «largo», centrato sotto r; l'altezza la decide «alto»
function posaPannello(p, r, largo, alto) {
  const w = Math.min(largo, window.innerWidth - 20); p.style.width = `${w}px`;
  p.style.left = `${Math.max(10, Math.min(window.innerWidth - w - 10, r.left + r.width / 2 - w / 2))}px`;
  p.style.top = `${alto(p.offsetHeight)}px`;
}
const online = b => pallino(b == null ? 'no' : b ? 'si' : 'off', b == null ? '—' : b ? 'Online' : 'Offline');
const sino = b => pallino(b ? 'si' : 'off', b ? 'Acceso' : 'Spento');
// ---- comandi: accendi/spegni (sbloccabili per 30 secondi) ----
const lockCmd = lucchetto(() => ridisegnaComandi());
function statoCmd(cosa, s) {
  const reale = cosa === 'riscaldamento' ? s.riscaldamento_acceso : cosa === 'acqua' ? s.pdc_accesa
    : (s.smarther_modo ? !(['off', 'hg'].includes(s.smarther_modo) || s.smarther_modo_casa === 'hg') : null);
  const o = S.opt[cosa];
  if (o) { if (reale === o.v || Date.now() > o.fino) delete S.opt[cosa]; else return o.v; }
  return reale;
}
function interruttore(cosa, nome, acceso, libero) {
  const muto = cosa !== 'smarther' && !S.dati.fonte.comanda;   // lo Smarther si comanda sempre; la pompa solo se la fonte dei dati sa scrivere
  const titolo = muto ? `title="Con ${esc(S.dati.fonte.nome)} la pompa non si comanda"` : '';
  return `<label class="sw ${libero && !muto ? '' : 'bloccato'}" ${titolo}>`
    + `<input type="checkbox" data-cmd="${cosa}" aria-label="${nome}" ${acceso ? 'checked' : ''} ${libero && !muto ? '' : 'disabled'}><span></span></label>`;
}
function rigaCmd(cosa, nome, s) {
  const v = statoCmd(cosa, s);
  if (v == null) return riga(nome, '<span class="mut">—</span>');
  const occupato = !!S.occ[cosa];
  const modo = s.smarther_modo_casa === 'hg' ? 'hg' : s.smarther_modo;
  const nota = cosa === 'smarther' && modo ? ` <small class="mut">· ${esc(S.dati.fonte.modi_smarther[modo] || modo)}</small>` : '';
  return `<div class="riga"><span>${nome}${nota}</span><b class="cmd">${occupato ? pallino('warn', 'Attendi…') : sino(v)}${interruttore(cosa, nome, v, lockCmd.aperto() && !occupato)}</b></div>`;
}
function ridisegnaComandi() { if (S.dati && S.pagina === 'dashboard' && S.dati.sistema) sistema(S.dati); }
document.addEventListener('click', e => {
  if (!(e.target.closest && e.target.closest('#b-lock'))) return;
  lockCmd.alterna();
  ridisegnaComandi();
});
document.addEventListener('change', async e => {
  const i = e.target.closest && e.target.closest('input[data-cmd]'); if (!i) return;
  const cosa = i.dataset.cmd, acceso = i.checked, nome = S.dati.fonte.comandi[cosa];
  if (!acceso && !window.confirm(`Spegnere: ${nome}?`)) { i.checked = true; lockCmd.arma(); ridisegnaComandi(); return; }
  lockCmd.arma();
  S.occ[cosa] = true; S.opt[cosa] = {v: acceso, fino: Date.now() + 120000};
  ridisegnaComandi();  // badge giallo "Attendi…" finche' il comando non e' finito
  try {
    const r = await inviaPost('/api/controlli', {cosa, acceso});
    if (r.ok) toast(`${nome}: comando inviato`);
    else { delete S.opt[cosa]; toast(r.errore || 'Comando non riuscito', true); }
  } catch { delete S.opt[cosa]; toast('Comando non riuscito: il pannello non risponde', true); }
  delete S.occ[cosa];
  lockCmd.arma(); ridisegnaComandi();
});

function sistema(d) {
  const s = d.sistema, sbl = lockCmd.aperto();
  html('cmd-lock', `<button type="button" class="sec piccolo ${sbl ? 'sbloccato' : ''}" id="b-lock">${sbl ? 'Comandi sbloccati · Blocca' : 'Sblocca comandi'}</button>`);
  html('sistema', [
    ...Object.entries(S.dati.fonte.comandi).map(([k, n]) => rigaCmd(k, n, s)),
    riga('Modo acqua calda', esc(d.acs.modo || '—')),
    riga('Valvola deviatrice', s.valvola === 'room' ? 'Verso il riscaldamento' : s.valvola ? 'Verso il bollitore' : '—'),
    riga('Sbrinamento', s.sbrinamento ? pallino('warn', 'In corso') : 'No'),
    riga(`Collegamento ${esc(S.dati.fonte.nome)}`, online(s.salute === 'online' ? true : s.salute ? false : null)),
    riga('Collegamento Smarther', online(s.smarther === 'si' ? true : s.smarther ? false : null)),
  ].join(''));
}

// [frase accanto al bollino, avviso sotto i riquadri]
function notaRefresh(f) {
  if (!f || !f.attivo) return ['', ''];
  if (f.stato === 'permesso') return ['', boxAvviso('Refresh fermo', esc(f.messaggio || 'manca il permesso di comando'))];
  if (f.stato === 'errore') return ['', boxAvviso('Refresh in pausa', esc(f.messaggio || 'errore'))];
  return [f.stato === 'attivo' ? `Refresh ogni <b>${f.ogni} s</b>` : 'Refresh pronto', ''];
}
function etaDato(minuti, attivo) {
  if (minuti == null || (!attivo && minuti <= 20)) return '';
  if (minuti < 2) return 'dato aggiornato';
  return `dato di ${minuti < 90 ? `${minuti} min` : `${Math.round(minuti / 60)} ore`} fa`;
}
// riga sopra i riquadri: bollino e frase; lascia aperto .fermo-w
const testata = ([stato, cls], frase, sotto = '') => `<div class="fermo-w"><div class="fermo-t"><span class="badge ${cls}">${stato}</span>${frase ? `<span class="fermo-q">${frase}</span>` : ''}</div>${sotto}</div>`;
// compressore fermo: invece di una fila di zeri, una riga sull'ultimo ciclo
function ultimoCiclo(u, adesso) {
  const fermo = (frase, sotto) => testata(STATI_RISC.riposo, frase, sotto);
  if (!u) return fermo('Nessun ciclo negli ultimi 3 giorni');
  const usi = (u.modo || 'casa').split('+'), testo = (et, v) => tile(et, v, '', '', 't-txt');
  const per = usi.map((x, k) => (k ? nomeIntero(x).toLowerCase() : nomeIntero(x))).join(' + ');
  const giorno = stessoGiorno(u.inizio, adesso) ? '' : ` il ${giornoMese(u.inizio)}`;
  const tessere = testo('Per', per) + testo('Durata', durata(Math.max(1, Math.round((u.fine - u.inizio) / 60))).replace(/ (.+)/, ' <i>$1</i>'))
    + (u.kwh != null ? testo('Energia', `${num(u.kwh, 1)} <i>kWh</i>`) : '');
  return fermo(`Ultimo ciclo${giorno} dalle <b>${hhmm(u.inizio)}</b> alle <b>${hhmm(u.fine)}</b>`, `<div class="fermo-g${usi.length > 1 ? ' due' : ''}">${tessere}</div>`);
}
function prestazioni(d) {
  const p = d.prestazioni, vecchio = !d.prestazioni_ts || d.ora - d.prestazioni_ts > 900;
  const attivo = (p.freq_compressore || 0) > 0;
  const rt = document.getElementById('prest-rit'), eta = document.getElementById('prest-et');
  const m = d.prestazioni_ts ? Math.round((d.ora - d.prestazioni_ts) / 60) : null;
  if (eta) {
    eta.textContent = etaDato(m, attivo);
    eta.className = `et${m != null && m > 20 ? ' vecchio-et' : ''}`;
  }
  if (!attivo) {
    html('prest', ultimoCiclo(d.ultimo_ciclo, d.ora));
    if (rt) rt.textContent = '';
    return;
  }
  const [frase, nota] = notaRefresh(d.refresh);
  if (rt) rt.innerHTML = nota;
  const t = (et, v, u, dec = 0) => tile(et, `${v == null ? '—' : num(v, dec)} <i>${u}</i>`, '', vecchio ? 'vecchio' : '');
  html('prest', testata(STATI_RISC.attivo, frase) + t('Compressore', p.freq_compressore, 'Hz') + t('Pompa', p.vel_pompa, '%') + t('Portata', p.portata, 'L/min', 1) +
    (p.scarico == null ? '' : t('Gas di scarico', p.scarico, '°C')) + tile('Potenza', `${d.energia.potenza_w == null ? '—' : num(d.energia.potenza_w, 0)} <i>W</i>`));
}

function nice(a, b, step) { const o = []; for (let v = Math.ceil(a / step) * step; v <= b + 1e-9; v += step) o.push(v); return o; }
function grigliaCurva({X, Y, x0, x1, y0, y1, W, H, L, R, T, B}) {
  const linea = (xa, xb, ya, yb) => `<line x1="${xa}" x2="${xb}" y1="${ya}" y2="${yb}" stroke="rgba(255,255,255,.06)"/>`;
  const ascisse = nice(x0, x1, 5).map(v => `${linea(X(v), X(v), T, H - B)}<text class="ass" x="${X(v)}" y="${H - B + 16}" text-anchor="${X(v) > W - 12 ? 'end' : 'middle'}">${v}°</text>`);   // l'ultimo numero finisce sul bordo, non sporge
  const ordinate = nice(y0, y1, 10).map(v => `${linea(L, W - R, Y(v), Y(v))}<text class="ass" x="${L - 8}" y="${Y(v) + 4}" text-anchor="end">${v}°</text>`);
  return ascisse.join('') + ordinate.join('');
}
function segnoAdesso({esterna, mandata}, {X, Y, x0, x1, W, H, T, B}) {
  if (esterna == null || mandata == null) return '';
  const x = X(Math.max(x0, Math.min(x1, esterna))), y = Y(mandata), aDestra = x > W - 70;
  return `<line x1="${x}" x2="${x}" y1="${T}" y2="${H - B}" stroke="#fff" stroke-opacity=".35" stroke-dasharray="3 4"/>
    <circle cx="${x}" cy="${y}" r="6" fill="#12100e" stroke="#fff" stroke-width="2"/>
    <text x="${x}" y="${T + 11}" text-anchor="${aDestra ? 'end' : 'start'}" dx="${aDestra ? -6 : 6}" fill="#fff">Ora</text>`;
}
// le tre schede sotto il grafico: i due estremi della curva e il punto di adesso
function schedeCurva(c) {
  const gradi = (v, d) => `${num(v, d)}°C`;
  const scheda = (cls, et, grande, testo) => `<div class="bx tn c-${cls}"><small class="eti">${et}</small><p><b>${grande}</b><span>${testo}</span></p></div>`;
  const estremo = (cls, et, p) => scheda(cls, et, gradi(p.mandata, 0), `mandata a <strong>${gradi(p.esterna, 0)}</strong> esterni`);
  const adesso = c.ora.esterna == null ? '' : scheda('casa', 'Adesso', gradi(c.ora.mandata),
    `${c.ora.vera ? 'obiettivo della pompa con' : 'mandata prevista a'} <strong>${gradi(c.ora.esterna)}</strong> esterni`);
  return `<div class="box2">${estremo('acs', 'Freddo', c.basso)}${estremo('est', 'Mite', c.alto)}${adesso}</div>`;
}
function nomeZona(c) {
  const zn = $('#curva-zona'); if (!zn) return;
  zn.textContent = c.zona === 2 ? 'Zona 2' : 'Zona 1 · pavimento';
  zn.title = c.zona_fonte ? `Zona dedotta da: ${c.zona_fonte}` : '';
}
function curva(c) {
  if (!c) { html('curva', '<div class="vuoto">Le impostazioni della curva non sono ancora state lette dalla PdC.</div>'); return; }
  nomeZona(c);
  const W = Math.min(480, $('#curva').clientWidth || 480), H = Math.round(W * .625), L = 46, R = 0, T = 16, B = 44;   // R = 0: la fine del grafico sta sul bordo dei riquadri sotto (l'ultimo numero dell'asse finisce sul bordo)
  const A = c.basso, Z = c.alto;
  const xs = [A.esterna - 3, Z.esterna + 3, ...c.punti.map(p => p[0])];
  const ys = [Z.mandata - 4, A.mandata + 6, ...c.punti.map(p => p[1])];
  const x0 = Math.floor(Math.min(...xs) / 5) * 5, x1 = Math.ceil(Math.max(...xs) / 5) * 5;
  const y0 = Math.floor(Math.min(...ys) / 10) * 10, y1 = Math.ceil(Math.max(...ys) / 10) * 10;
  const X = v => L + (v - x0) / (x1 - x0) * (W - L - R), Y = v => T + (1 - (v - y0) / (y1 - y0)) * (H - T - B);
  const scala = {X, Y, x0, x1, y0, y1, W, H, L, R, T, B};
  const punti = c.punti.map((p, i) => `<circle data-pc="${i}" cx="${X(p[0]).toFixed(1)}" cy="${Y(p[1]).toFixed(1)}" r="2.6" fill="${COL.casa}" fill-opacity=".38"/>`).join('');
  const piatto = (da, a, p, col) => `<path d="M${X(da)},${Y(p.mandata)} L${X(a)},${Y(p.mandata)}" stroke="${col}" stroke-opacity=".5" stroke-width="2.4" stroke-dasharray="5 5" fill="none"/>`;
  const estremo = (p, col) => `<circle cx="${X(p.esterna)}" cy="${Y(p.mandata)}" r="6" fill="${col}" stroke="#12100e" stroke-width="2"/>`
    + `<text x="${X(p.esterna)}" y="${Y(p.mandata) - 12}" text-anchor="middle" fill="#efe8df" class="cv-lab">${num(p.mandata, 0)}°C</text>`;
  html('curva', `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Curva climatica">${grigliaCurva(scala)}${punti}
    ${piatto(x0, A.esterna, A, COL.acs)}
    ${piatto(Z.esterna, x1, Z, COLS.est)}
    <path d="M${X(A.esterna)},${Y(A.mandata)} L${X(Z.esterna)},${Y(Z.mandata)}" stroke="url(#gc)" stroke-width="3.2" fill="none" stroke-linecap="round"/>
    <defs><linearGradient id="gc" x1="0" x2="1"><stop offset="0" stop-color="${COL.acs}"/><stop offset="1" stop-color="${COLS.est}"/></linearGradient></defs>
    ${segnoAdesso(c.ora, scala)}${estremo(A, COL.acs)}${estremo(Z, COLS.est)}
    <text x="${(L + W - R) / 2}" y="${H - 6}" text-anchor="middle">Temperatura esterna (°C)</text>
    <text transform="translate(10.5 ${(T + H - B) / 2}) rotate(-90)" text-anchor="middle">Mandata (°C)</text>
</svg><div class="tip" id="tipc" hidden></div>
    ${schedeCurva(c)}
    <ul class="nota-cv zone">
      <li><i class="lg"></i>Curva impostata</li>
      <li><i class="pt"></i>Mandata misurata</li>
    </ul>`);
  const cw = $('#curva'); if (cw) cw._cv = {W, X, Y, pts: c.punti, lungo: !!c.lungo, sel: null};
}

// Tooltip dei puntini della curva: ora (o giorno e ora se il periodo supera le 24 ore) e valori del puntino più vicino
function sceltaCurva(m, c) {
  if (m.sel && m.sel !== c) { m.sel.setAttribute('r', '2.6'); m.sel.setAttribute('fill-opacity', '.38'); }
  m.sel = c;
  if (c) { c.setAttribute('r', '4.2'); c.setAttribute('fill-opacity', '1'); }
}
function togliTipCurva() {
  const w = $('#curva'), t = $('#tipc'); if (t) t.hidden = true;
  if (w && w._cv) sceltaCurva(w._cv, null);
}
function tooltipCurva(e) {
  const w = $('#curva'), svg = w && w.querySelector('svg'), tip = $('#tipc'); if (!w || !w._cv || !svg || !tip) return;
  const m = w._cv, r = svg.getBoundingClientRect(), k = r.width / m.W;
  let best = -1, bd = 18 * 18;   // raggio di 18 px: comodo anche col dito
  m.pts.forEach((p, i) => { const dx = r.left + m.X(p[0]) * k - e.clientX, dy = r.top + m.Y(p[1]) * k - e.clientY, d = dx * dx + dy * dy; if (d < bd) { bd = d; best = i; } });
  if (best < 0) { togliTipCurva(); return; }
  const p = m.pts[best];
  sceltaCurva(m, svg.querySelector(`[data-pc="${best}"]`));
  const quando = m.lungo ? `${giornoMese(p[2])} ${hhmm(p[2])}` : hhmm(p[2]);
  tip.innerHTML = etichettaHtml([quando, [`fuori ${num(p[0])} °C`], [`mandata ${num(p[1])} °C`]]);
  tip.hidden = false;
  const wr = w.getBoundingClientRect(), x = r.left + m.X(p[0]) * k - wr.left, y = r.top + m.Y(p[1]) * k - wr.top;
  centraTip(tip, x, wr.width);
  tip.style.top = `${y < 56 ? y + 14 : y - 8}px`;           // vicino al bordo alto compare sotto il puntino
  tip.style.transform = y < 56 ? 'translate(-50%,0)' : '';
}

// i titoli brevi degli avvisi arrivano dal server
function avvisi() {
  html('avvisi', (S.dati.eventi || []).map(e => {
    const t = S.dati.fonte.avvisi[e.codice];   // senza titolo noto, il testo intero fa da titolo
    return `<div class="av2 ${e.livello === 'errore' ? '' : 'warn'}"><i>!</i><div class="t"><b>${esc(t || e.testo)}</b>${t ? `<small>${esc(e.testo)}</small>` : ''}</div>`
      + `<small class="o">dalle ${hhmm(e.ts)}</small></div>`;
  }).join(''));
}

function statoDati() {
  const d = S.dati; if (!d) return;
  const et = ora() - (d.ultimo_ok || 0);
  let cls = 'ok', t = d.ultimo_ok ? `Aggiornato ${hhmm(d.ultimo_ok)}` : 'In attesa dei primi dati';
  if ((d.eventi || []).some(e => e.livello === 'errore')) cls = 'bad';
  else if (!d.ultimo_ok || et > Math.max(240, d.intervallo * 3) || !S.sse) cls = 'warn';
  if (!S.sse) t += ' · tempo reale non collegato';
  if (d.demo) t = `DEMO · ${t}`;
  $('#dot').className = `dot ${cls}`; $('#agg').textContent = t;
}

// ---------- grafici (Analisi) ----------
const COLS = {casa: COL.casa, acs: COL.acs, sbr: COL.sbr, fin: '#6cbf6c', est: '#2f9e74', en: '#c99321', amb: '#ad7cc4', ritorno: '#d9a0d9', umid: '#5fb0bd'};
// i target sono un riferimento, non una misura: tratteggiati in crema, uguali in tutti i grafici
const coloreLinea = l => l.tratti ? 'var(--txt)' : COLS[l.col];
const tz = () => -new Date().getTimezoneOffset() * 60;

function scalaNice(lo, hi, nmax = 4) {
  if (!isFinite(lo) || !isFinite(hi)) return {lo: 0, hi: 1, tick: [0, 1]};
  if (hi - lo < 1e-9) { lo -= 1; hi += 1; }
  const pad = (hi - lo) * 0.08; lo -= pad; hi += pad;
  const grezzo = (hi - lo) / nmax, mag = 10**Math.floor(Math.log10(grezzo));
  const passo = [1, 2, 2.5, 5, 10].map(f => f * mag).find(s => s >= grezzo) || 10 * mag;
  const tick = []; for (let v = Math.ceil(lo / passo) * passo; v <= hi + 1e-9; v += passo) tick.push(+v.toFixed(6));
  return {lo, hi, tick, passo};
}
function tickTempo(da, a, max) {
  const passi = [600, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800];
  const step = passi.find(s => (a - da) / s <= max) || 604800, off = tz(), out = [];
  for (let t = Math.ceil((da + off) / step) * step - off; t <= a; t += step) out.push(t);
  return {step, tick: out};
}
function etTempo(t, step) {
  if (step >= 86400) return giornoMese(t);
  const h = hhmm(t);
  return h === '00:00' ? giornoMese(t) : h;
}
function percorso(punti, X, Y, buco) {
  let s = '', prec = null;
  for (const [t, v] of punti) {
    s += `${(prec === null || t - prec > buco ? 'M' : 'L') + X(t).toFixed(1)} ${Y(v).toFixed(1)} `;
    prec = t;
  }
  return s;
}
// rettangolo dal tempo t0 al t1 dentro l'area [da, a] del grafico
function rettTempo([t0, t1], da, a, X, {y, h, extra, min = 1}) {
  const x0 = X(Math.max(t0, da)), x1 = X(Math.min(t1, a));
  return `<rect x="${x0.toFixed(1)}" y="${y}" width="${Math.max(min, x1 - x0).toFixed(1)}" height="${h}" ${extra}/>`;
}
const lineaVerticale = (x, y0, h, cls = 'bordo-vuoto fin') => `<line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${y0}" y2="${y0 + h}" class="${cls}"/>`;
function fasce(modi, da, a, X, y0, h) {
  return (modi || []).filter(s => s[2] === 'casa' || s[2] === 'acs').map(s => rettTempo(s, da, a, X, {y: y0, h, extra: `fill="${COLS[s[2]]}" opacity=".10"`})).join('');
}
function fasceRichiesta(r, da, a, X, y0, h, op = .13) {
  const iv = [];     // intervalli di richiesta; i campioni consecutivi si fondono in un blocco solo
  r.forEach(([t0, v], i) => {
    if (v < 0.5) return;
    const t1 = i + 1 < r.length ? Math.min(r[i + 1][0], t0 + 900) : t0 + 300, ult = iv[iv.length - 1];
    if (ult && t0 <= ult[1] + 1) ult[1] = Math.max(ult[1], t1); else iv.push([t0, t1]);
  });
  const extra = `fill="${COLS.casa}" opacity="${op}"${op > .5 ? ' rx="2"' : ''}`;
  return iv.map(x => rettTempo(x, da, a, X, {y: y0, h, extra, min: 1.5})).join('');
}

// finestre aperte: fascia dietro le linee (come le altre fasce) e iconcina in alto per toccarla; indice = posizione in d.finestre
function fasceFinestre(fin, da, a, X, y0, h) {
  return fin.filter(f => f.a > da && f.da < a).map(f => {      // confermata: piena; da confermare: tenue con i bordi tratteggiati
    const ok = f.stato === 'si';
    const bordi = ok ? '' : [f.da, f.a].filter(t => t > da + 1 && t < a - 1).map(t => lineaVerticale(X(t), y0, h)).join('');
    return rettTempo([f.da, f.a], da, a, X, {y: y0, h, extra: `fill="${COLS.fin}" opacity="${ok ? .2 : .08}"`, min: 2}) + bordi;
  }).join('');
}
// scelta a mano di una finestra: due clic sul grafico della temperatura ambiente (S.finScegli: 0 spento, 1 aspetta l'inizio, 2 aspetta la fine)
function finSelSvg(sel, da, a, X, y0, h) {
  if (!sel) return '';
  return rettTempo(sel, da, a, X, {y: y0, h, extra: `fill="${COLS.fin}" opacity=".12"`, min: 2}) + sel.filter(t => t > da && t < a).map(t => lineaVerticale(X(t), y0, h)).join('');
}
function finSelAgg() {      // aggiorna la fascia senza ridisegnare il grafico
  const svg = document.querySelector('#grafici svg[data-id="casa"]'), d = S.dati; if (!svg || !d) return;
  const L = +svg.dataset.l, pw = +svg.dataset.pw, g = svg.querySelector('.fin-sel'); if (!g) return;
  g.innerHTML = finSelSvg(S.finSel, d.da, d.a, t => L + (t - d.da) / (d.a - d.da) * pw, +svg.dataset.t0, +svg.dataset.ph);
}
const FIN_AIUTO = {
  inizio: 'Clicca sul grafico Temperatura ambiente l’inizio della finestra.',
  fine: 'Ora clicca la fine della finestra.',
  fatto: 'Fatto: correggi con i campi se serve e premi «Segnala finestra». Un nuovo clic sul grafico ricomincia.',
};
function finHint() {
  const h = $('#fin-hint'); if (!h) return;
  h.textContent = !S.finScegli ? '' : S.finScegli === 2 ? FIN_AIUTO.fine : S.finSel ? FIN_AIUTO.fatto : FIN_AIUTO.inizio;
}
function finScegliChiudi() { S.finScegli = 0; S.finSel = null; document.body.classList.remove('fin-scegli'); finSelAgg(); finHint(); }
function iconeFinestre(fin, da, a, X, xmin, xmax, y) {
  if (S.tel || a - da > 7 * 86400) return '';      // su telefono solo le fasce (si guarda e basta); su periodi lunghi le icone si accavallano: restano le fasce
  return fin.map((f, i) => {
    if (f.a <= da || f.da >= a) return '';
    const x = Math.min(Math.max(X((Math.max(f.da, da) + Math.min(f.a, a)) / 2), xmin), xmax), ok = f.stato === 'si';
    return `<g data-fin="${i}" role="button" tabindex="0" aria-label="${ok ? 'Finestra aperta' : 'Possibile finestra aperta'}" transform="translate(${x.toFixed(1)} ${y})">`
      + `<circle r="13" fill="transparent"/><circle r="12" fill="${ok ? COLS.fin : 'var(--card)'}" stroke="${COLS.fin}" stroke-width="1.2"/>`
      + `<g transform="scale(1.2)" fill="none" stroke="${ok ? '#12100e' : COLS.fin}" stroke-width="1.15" stroke-linecap="round" stroke-linejoin="round"><path d="${FIN_PATH}"/></g></g>`;
  }).join('');
}

function scheletroAnalisi() {
  S.finScegli = 0; S.finSel = null; document.body.classList.remove('fin-scegli');   // la barra nasce chiusa
  return `<div class="card"><div class="ch"><h2>Modo di funzionamento</h2><div class="riep" id="tl-riep"></div></div>
    <div class="tlw" id="tlw"><div id="tl"></div><div class="tip" id="tip" hidden></div></div><div class="assi" id="assi"></div></div>
    <div class="custom" id="fin-man" hidden>
      <label>Da<input type="datetime-local" id="fin-da"></label>
      <label>A<input type="datetime-local" id="fin-a"></label>
      <button id="fin-ok" type="button">Segnala finestra</button>
      <span class="mut" id="fin-hint"></span>
    </div>
    <div id="grafici"></div>
    <ul class="nota-cv zone">${['casa', 'acs', 'nodati'].map(k => `<li><i class="zn ${k}"></i>${nomeModo(k)}</li>`).join('')}<li><i class="zn fin"></i>Finestra aperta</li>
      <li><button type="button" class="come-b" data-come="graf" aria-expanded="false">Come si usa</button></li></ul>
    <p class="come-t graf" id="come-graf" hidden><span>Tocca o passa il mouse su un grafico per leggere i valori: i grafici vanno insieme.</span>`
      + `<span class="pc">Pizzica sul trackpad per ingrandire il tempo, scorri di lato con due dita per spostarti, doppio clic per tornare indietro.</span>`
      + `<span class="tt">Pizzica con due dita per ingrandire il tempo, trascina con un dito per spostarti, doppio tocco per tornare indietro.</span>`
      + `<span>Finestra aperta: piena = confermata da te; tenue e tratteggiata = da confermare (da computer, toccando l’iconcina).</span></p>`;
}

// zoom sul tempo (due dita): finestra [da, a] dentro i dati gia' scaricati; ogni linea tiene un punto in piu' per lato
function vistaZoom(o) {
  const z = S.zoom;
  if (!z || z.da < o.da - 1 || z.a > o.a + 1 || z.a - z.da >= (o.a - o.da) * 0.98) { S.zoom = null; return o; }
  const m = Math.max((o.passo || 60) * 4, 1000);
  return {...o, pieno: o, da: z.da, a: z.a, grafici: o.grafici.map(g => ({...g, linee: g.linee.map(l => ({...l, punti: l.punti.filter(p => p[0] >= z.da - m && p[0] <= z.a + m)}))}))};
}
function disegnaAnalisi(p) {
  if (gesto) return;   // durante il pizzico non si ricostruisce niente (vedi zoomaGesto)
  const d = vistaZoom(p.pieno || p); S.dati = d;
  timeline(d.modi, d.da, d.a);
  const box = $('#grafici');
  const firma = `${d.da}:${d.a}:${d.ora}:${box.clientWidth}:${S.zoom ? 'z' : ''}`;
  if (box.dataset.f === firma) return;
  box.dataset.f = firma;
  const y0 = window.scrollY;
  const W = Math.max(280, box.clientWidth || 600), H = 168, tel = W < 480, Ws = tel ? W - 11 : W - 32;   // telefono: il grafico esce dal padding della card
  S.tel = tel;
  box.innerHTML = d.grafici.filter(g => g.linee.length).map(g => `
    <article class="card gr" data-g="${g.id}">
      <div class="ch"><h2>${g.titolo}</h2><div class="legg" data-l="${g.id}"></div>${
        g.id === 'casa' && !tel ? '<button type="button" class="sec piccolo" id="fin-add" title="Segna a mano una finestra aperta">Segnala finestra</button>' : ''}</div>
      <div class="grw${tel ? ' tel' : ''}">${graficoLineare(g, d, Ws, H)}</div>
    </article>`).join('') || '<div class="card vuoto">Nessun dato in questo periodo.</div>';
  S.grafici = d.grafici; S.gW = Ws;
  d.grafici.forEach(g => legenda(g, null));
  if (window.scrollY !== y0) window.scrollTo(0, y0);
}

// linea a gradini: ogni valore dura fino a meta' strada dal punto successivo; dove c'e' un buco i pezzi si staccano
function segmentiGradini(punti, buco, mezzo) {
  const segs = []; let cur = null, prec = null;
  for (let i = 0; i < punti.length; i++) {
    const [t, v] = punti[i];
    if (prec === null || t - prec > buco) { cur = []; segs.push(cur); cur.push([t - mezzo, v]); }
    else cur.push([(t + prec) / 2, v]);
    const succ = punti[i + 1];
    if (!succ || succ[0] - t > buco) cur.push([t + mezzo, v]);
    prec = t;
  }
  return segs;
}
function percorsoGradini(punti, X, Y, buco, mezzo, area, base) {
  let s = '';
  segmentiGradini(punti, buco, mezzo).forEach(seg => {
    let ultY = null, x0 = null, x1 = null, p = '';
    seg.forEach(([t, v], i) => {
      const x = X(t).toFixed(1), y = Y(v).toFixed(1);
      p += (i === 0 ? `M${x} ${y} ` : `L${x} ${ultY} L${x} ${y} `);
      if (i === 0) x0 = x; ultY = y; x1 = x;
    });
    if (seg.length === 1) p += `L${x0} ${ultY} `;
    s += area ? `${p}L${x1} ${base} L${x0} ${base} Z ` : p;
  });
  return s;
}

let cvTesto = null;
function largTesto(t) {   // larghezza vera di un testo dei grafici (11 px, stesso font della pagina) misurata dal browser
  try {
    if (!cvTesto) { cvTesto = document.createElement('canvas').getContext('2d'); cvTesto.font = `11px ${getComputedStyle(document.body).fontFamily}`; }
    return cvTesto.measureText(t).width;
  } catch { return t.length * 6.5; }
}
// colonna dei numeri dell'asse verticale, larga quanto serve. Telefono: stima (2 cifre ≈ 21 px); PC: misura vera col font della pagina,
// cosi' la prima cifra cade sulla prima lettera del titolo
// asse Y dei grafici di Efficienza: larghezza della colonna dei numeri e righe orizzontali con i valori (solo da zero in su)
const larghezzaNumeriY = (sc, tel) => colonnaNumeri(sc.tick.filter(v => v >= 0).map(v => num(v, decimali(sc))), tel);
const grigliaY = (tick, Y, L, W, R, dec = 0) => tick.map(v => `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" class="gl"/>`
  + `<text x="${L - 4}" y="${(Y(v) + 4).toFixed(1)}" text-anchor="end">${num(v, dec)}</text>`).join('');
function colonnaNumeri(et, tel) {
  return tel ? Math.ceil(Math.max(...et.map(t => t.length)) * 6.5) + 8 : Math.ceil(Math.max(...et.map(largTesto))) + 4;
}
const decimali = sc => (Math.round(sc.passo * 100) % 10 ? 2 : sc.passo % 1 ? 1 : 0);   // passi 0,25 e 2,5: senza, i numeri dell'asse escono arrotondati
// minimo e massimo dei valori di un asse (0 = sinistra, 1 = destra)
function estremi(g, asse) {
  let lo = Infinity, hi = -Infinity;
  g.linee.filter(l => (l.asse || 0) === asse).forEach(l => l.punti.forEach(p => { if (p[1] < lo) lo = p[1]; if (p[1] > hi) hi = p[1]; }));
  return [lo, hi];
}
// scale dei due assi e linee delle soglie di umidità (queste solo se i dati ci si avvicinano)
function scaleGrafico(g, d) {
  let [lo, hi] = estremi(g, 0);
  if (g.id === 'circuito' || g.id === 'pot') lo = Math.min(lo, 0);
  const soglie = g.id === 'umid' ? (d.soglie_umidita || []).filter(v => hi > v - 10 && v > 0) : [];
  soglie.forEach(v => { if (v > hi) hi = v; });
  if (!g.linee.some(l => l.asse === 1)) return {sc: scalaNice(lo, hi, 4), sc1: null, soglie};
  const [lo1, hi1] = estremi(g, 1);
  return {sc: scalaNice(lo, hi, 4), sc1: scalaNice(Math.min(0, lo1), hi1, 4), soglie};
}
// periodi senza dati: dove le linee di questo grafico si interrompono E la pompa risulta senza dati (così i grafici che hanno dati solo
// quando il compressore lavora, come il gas, non segnano come «nessun dato» le pause normali)
function periodiVuoti(g, d, buco, mz) {
  const ts = [...new Set(g.linee.flatMap(l => l.punti.map(p => p[0])))].sort((a, b) => a - b), buchi = [];
  if (!ts.length || ts[0] - d.da > buco) buchi.push([d.da, ts.length ? ts[0] - mz : d.a]);
  for (let k = 1; k < ts.length; k++) if (ts[k] - ts[k - 1] > buco) buchi.push([ts[k - 1] + mz, ts[k] - mz]);
  if (ts.length && d.a - ts[ts.length - 1] > buco) buchi.push([ts[ts.length - 1] + mz, d.a]);
  const senzaDati = ((d.modi || {}).segmenti || []).filter(m => m[2] === 'nodati');
  return buchi.flatMap(([a, b]) => senzaDati.filter(([s0, s1]) => Math.min(b, s1) > Math.max(a, s0))
    .map(([s0, s1]) => [Math.max(a, s0 - buco), Math.min(b, s1 + buco)]).filter(([x0, x1]) => x1 > x0));
}
// i periodi vuoti: righe oblique sottili, bordi = buco della linea
function disegnaVuoti(vuoti, id, da, a, X, T, ph) {
  const motivo = `<defs><pattern id="tr-${id}" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">`
    + `<line x1="0" y1="0" x2="0" y2="8" stroke="#958a7d" stroke-opacity=".22" stroke-width="1"/></pattern></defs>`;
  return motivo + vuoti.map(v => {
    const bordi = v.filter(u => u > da + 1 && u < a - 1).map(u => lineaVerticale(X(u), T, ph, 'bordo-vuoto')).join('');
    return rettTempo(v, da, a, X, {y: T, h: ph, extra: 'fill="rgba(135,147,168,.05)"'}) + rettTempo(v, da, a, X, {y: T, h: ph, extra: `fill="url(#tr-${id})"`}) + bordi;
  }).join('');
}
// fasce colorate dietro le linee
function sfondoGrafico(g, d, X, T, ph) {
  if (g.id !== 'casa') return fasce(d.modi.segmenti, d.da, d.a, X, T, ph);
  const richiesta = d.richiesta || [];
  return fasceRichiesta(richiesta, d.da, d.a, X, T, ph)
    + `${fasceFinestre(d.finestre || [], d.da, d.a, X, T, ph)}<g class="fin-sel">${finSelSvg(S.finSel, d.da, d.a, X, T, ph)}</g>`
    + fasceRichiesta(richiesta, d.da, d.a, X, T + ph - 7, 7, .9);   // striscia piena in basso: quando lo Smarther chiede caldo
}
// i punti in cui la linea si scosta da quella di riferimento (oltre 1), a tratti continui
function doveDiversa(punti, rif) {
  const m = new Map(rif), corse = [[]];
  punti.forEach(p => { if (!(Math.abs(p[1] - m.get(p[0])) <= 1)) corse.at(-1).push(p); else if (corse.at(-1).length) corse.push([]); });
  return corse.filter(c => c.length);
}
function disegnaLinea(l, g, X, Y, buco, mezzo) {
  const col = coloreLinea(l);
  const stile = `fill="none" stroke="${col}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"${l.tratti ? ' stroke-dasharray="5 4" opacity=".75"' : ''}`;
  // `tratti` col nome di un'altra linea: target disegnato solo dove il valore vero se ne scosta
  const rif = g.linee.find(x => x.id === l.tratti), corse = rif ? doveDiversa(l.punti, rif.punti) : [l.punti];
  if (g.gradini) {
    const area = l.area ? `<path d="${percorsoGradini(l.punti, X, Y, buco, mezzo, true, Y(0).toFixed(1))}" fill="${col}" opacity=".22" stroke="none"/>` : '';
    return `${area}<path d="${corse.map(c => percorsoGradini(c, X, Y, buco, mezzo, false)).join('')}" ${stile}/>`;
  }
  const solo = l.punti.length === 1 ? `<circle cx="${X(l.punti[0][0]).toFixed(1)}" cy="${Y(l.punti[0][1]).toFixed(1)}" r="3" fill="${col}"/>` : '';
  return `<path d="${corse.map(c => percorso(c, X, Y, buco)).join('')}" ${stile}/>${solo}`;
}
// linea verticale, puntini ed etichetta che seguono il dito, piu' l'area che cattura i tocchi
function cursoreGrafico(g, L, pw, T, ph) {
  const punti = g.linee.map((l, i) => `<circle class="cur-d" data-i="${i}" data-a="${l.asse || 0}" r="4.5" `
    + `cx="0" cy="0" fill="${coloreLinea(l)}" stroke="var(--card)" stroke-width="2" visibility="hidden"/>`).join('');
  return `${punti}<line class="cur" x1="0" x2="0" y1="${T}" y2="${T + ph}" visibility="hidden"/>
    <g class="cur-t" visibility="hidden"><rect class="cur-bg" rx="7" height="21"/><text class="cur-tx"></text></g>
    <rect class="cattura" x="${L}" y="${T}" width="${pw}" height="${ph}" fill="transparent"/>`;
}
function graficoLineare(g, d, W, H) {
  const tel = W < 480, T = 8, B = 22, ph = H - T - B;
  const {sc, sc1, soglie} = scaleGrafico(g, d);
  // colonna dei numeri larga quanto serve: la prima cifra cade sulla prima lettera del titolo
  const larg = s => colonnaNumeri(s.tick.map(v => num(v, decimali(s))), tel);
  const L = larg(sc), R = sc1 ? larg(sc1) : tel ? 7 : 8, pw = W - L - R;
  const X = t => L + (t - d.da) / (d.a - d.da) * pw;
  const scalaY = s => v => T + ph - (v - s.lo) / (s.hi - s.lo) * ph;
  const Y = scalaY(sc), Y1 = sc1 && scalaY(sc1);
  const tt = tickTempo(d.da, d.a, tel ? 4 : 7), buco = g.id === 'pot' ? 3600 : Math.max(d.passo * 4, 1000);
  const mezzo = Math.max(d.passo, 120) / 2, mz = g.gradini ? mezzo : 0;
  const vuoti = periodiVuoti(g, d, buco, mz);
  const dati1 = sc1 ? ` data-lo1="${sc1.lo}" data-hi1="${sc1.hi}"` : '';
  const orizzontale = (v, col) => `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="${col}" stroke-width="1.2" stroke-dasharray="2 4" opacity=".8"/>`;
  const asseDestro = () => {
    const col = COLS[(g.linee.find(l => l.asse === 1) || {}).col];
    return sc1.tick.map(v => `<text x="${W - R + 4}" y="${(Y1(v) + 4).toFixed(1)}" text-anchor="start" fill="${col}">${num(v, decimali(sc1))}</text>`).join('');
  };
  return [
    `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" data-l="${L}" data-pw="${pw}" data-id="${g.id}" `
      + `data-t0="${T}" data-ph="${ph}" data-lo="${sc.lo}" data-hi="${sc.hi}"${dati1} data-buco="${buco}" data-mezzo="${mz}">`,
    disegnaVuoti(vuoti, g.id, d.da, d.a, X, T, ph),
    sfondoGrafico(g, d, X, T, ph),
    grigliaY(sc.tick, Y, L, W, R, decimali(sc)),
    sc1 ? asseDestro() : '',
    ...tt.tick.map(t => `<line x1="${X(t).toFixed(1)}" x2="${X(t).toFixed(1)}" y1="${T}" y2="${T + ph}" class="gv"/>`
      + `<text x="${X(t).toFixed(1)}" y="${H - 6}" text-anchor="${X(t) > W - 17 ? 'end' : 'middle'}">${etTempo(t, tt.step)}</text>`),
    ...soglie.map((v, i) => (v >= sc.lo && v <= sc.hi ? orizzontale(v, i ? 'var(--bad)' : 'var(--warn)') : '')),
    ...g.linee.map(l => disegnaLinea(l, g, X, l.asse === 1 ? Y1 : Y, buco, mezzo)),
    cursoreGrafico(g, L, pw, T, ph),
    g.id === 'casa' ? iconeFinestre(d.finestre || [], d.da, d.a, X, L + 13, W - R - 13, T + ph - 24) : '',
    '</svg>',
  ].join('');
}

// posizione del primo punto con tempo >= t (i punti sono in ordine di tempo; con l'elenco vuoto torna 0)
function primoDa(punti, t) {
  let lo = 0, hi = punti.length - 1;
  while (lo < hi) { const m = (lo + hi) >> 1; if (punti[m][0] < t) lo = m + 1; else hi = m; }
  return lo;
}
// l'indice del punto piu' vicino a t (la lista non e' vuota)
function piuVicino(punti, t) {
  const lo = primoDa(punti, t);
  return lo > 0 && Math.abs(punti[lo - 1][0] - t) < Math.abs(punti[lo][0] - t) ? lo - 1 : lo;
}
function valoreA(punti, t, tol) {
  if (!punti.length) return null;
  const best = punti[piuVicino(punti, t)];
  return Math.abs(best[0] - t) <= tol ? best[1] : null;
}
// legenda della richiesta di calore: lo Smarther chiede caldo si/no (all'ora scelta, o adesso)
function richiestaLegenda(r, t) {
  if (!r.length) return '';
  let v = null;
  if (t == null) v = r[r.length - 1][1];
  else for (let i = r.length - 1; i >= 0; i--) if (r[i][0] <= t) { v = t - r[i][0] <= 1200 ? r[i][1] : null; break; }
  return `<span><i style="background:${COLS.casa}"></i>Richiesta caldo <b>${v == null ? '—' : v >= 0.5 ? 'sì' : 'no'}</b></span>`;
}
function legenda(g, t) {
  const el = document.querySelector(`[data-l="${g.id}"].legg`); if (!el) return;
  const d = S.dati, tol = Math.max(d.passo * 3, 900);
  el.innerHTML = g.linee.map(l => {
    const v = !l.punti.length ? null : t == null ? l.punti[l.punti.length - 1][1] : valoreA(l.punti, t, tol);
    const u = l.u != null ? l.u : g.unita;
    return `<span><i style="background:${coloreLinea(l)};${l.tratti ? 'opacity:.7' : ''}">`
      + `</i>${l.nome} <b>${v == null ? '—' : num(v, u === 'W' || u === 'Hz' || u === '%' ? 0 : 1)}${u ? ` ${u}` : ''}</b></span>`;
  }).join('') + (g.id === 'casa' ? richiestaLegenda(d.richiesta || [], t) : '');
}
// valore sulla linea al tempo t (interpolato fra i due punti vicini; null se lì c'e' un buco)
function valoreInterp(punti, t, buco) {
  const hi = punti.length - 1;
  if (hi < 0 || t < punti[0][0] - buco / 2 || t > punti[hi][0] + buco / 2) return null;
  const lo = primoDa(punti, t);
  const b = punti[lo], a = lo > 0 ? punti[lo - 1] : null;
  if (!a || b[0] === t) return Math.abs(b[0] - t) <= buco / 2 ? b[1] : null;
  if (b[0] - a[0] > buco) return Math.abs(t - a[0]) <= Math.abs(b[0] - t) && t - a[0] <= buco / 2 ? a[1] : (b[0] - t <= buco / 2 ? b[1] : null);
  return a[1] + (b[1] - a[1]) * (t - a[0]) / (b[0] - a[0]);
}
// valore di una linea a gradini al tempo t: quello del punto piu' vicino, se non c'e' un buco
function valoreGradino(punti, t, buco, mezzo) {
  if (!punti.length) return null;
  const i = piuVicino(punti, t);
  const dist = Math.abs(punti[i][0] - t);
  if (dist <= mezzo) return punti[i][1];
  const vic = punti[i + (t > punti[i][0] ? 1 : -1)];
  return vic && Math.abs(vic[0] - punti[i][0]) <= buco ? punti[i][1] : null;
}
// etichetta del cursore (riquadro + testo): centrata su x, senza uscire dall'area del grafico
function piazzaEtichetta(tx, x, L, pw, T) {
  const txt = tx.querySelector('.cur-tx'), bg = tx.querySelector('.cur-bg');
  const w = txt.getBBox().width + 18, bx = Math.max(L, Math.min(L + pw - w, x - w / 2));
  bg.setAttribute('x', bx.toFixed(1)); bg.setAttribute('y', T + 2); bg.setAttribute('width', w.toFixed(1));
  txt.setAttribute('x', (bx + 9).toFixed(1)); txt.setAttribute('y', T + 17);
}
const scritto = (el, attributi) => Object.entries(attributi).forEach(([k, v]) => el.setAttribute(k, v));
// puntini del cursore sulle linee di un grafico
function puntiniCursore(svg, g, t, x) {
  const T = +svg.dataset.t0, ph = +svg.dataset.ph, buco = +svg.dataset.buco, mezzo = +svg.dataset.mezzo;
  svg.querySelectorAll('.cur-d').forEach(pu => {
    const pt = g.linee[+pu.dataset.i].punti, v = mezzo ? valoreGradino(pt, t, buco, mezzo) : valoreInterp(pt, t, buco);
    if (v == null) { pu.setAttribute('visibility', 'hidden'); return; }
    const destro = pu.dataset.a === '1', lo = +svg.dataset[destro ? 'lo1' : 'lo'], hi = +svg.dataset[destro ? 'hi1' : 'hi'];
    scritto(pu, {cx: x.toFixed(1), cy: (T + ph - (v - lo) / (hi - lo) * ph).toFixed(1), visibility: 'visible'});
  });
}
function cursoreSvg(svg, t, d) {
  const L = +svg.dataset.l, pw = +svg.dataset.pw, T = +svg.dataset.t0, x = L + (t - d.da) / (d.a - d.da) * pw;
  const linea = svg.querySelector('.cur'), etichetta = svg.querySelector('.cur-t');
  scritto(linea, {x1: x, x2: x, y1: T + 24, visibility: 'visible'});
  const g = (S.grafici || []).find(gr_ => gr_.id === svg.dataset.id);
  if (g) puntiniCursore(svg, g, t, x);
  etichettaSvg(etichetta.querySelector('.cur-tx'), [`${giornoMese(t)} ${hhmm(t)}`]);
  etichetta.setAttribute('visibility', 'visible');
  piazzaEtichetta(etichetta, x, L, pw, T);
}
function cursore(t) {
  const d = S.dati; if (!d || S.dpag !== 'analisi') return;
  document.querySelectorAll('#grafici svg').forEach(svg => cursoreSvg(svg, t, d));
  (S.grafici || []).forEach(g => legenda(g, t));
}
function togliCursore() {
  togliCursoreEf();
  document.querySelectorAll('#grafici .cur, #grafici .cur-t, #grafici .cur-d').forEach(e => e.setAttribute('visibility', 'hidden'));
  (S.grafici || []).forEach(g => legenda(g, null));
}
function muoviCursore(e) {
  const ef = e.target.closest && e.target.closest('#eff svg[data-ef]'); if (ef) { cursoreEf(ef, e); return true; }
  const svg = e.target.closest && e.target.closest('#grafici svg'); const d = S.dati;
  if (!svg || !d || S.dpag !== 'analisi') return false;
  cursore(d.da + unita(frazSvg(svg, e.clientX)) * (d.a - d.da)); return true;
}


// ---------- spostarsi indietro nel tempo col mouse (6h / 24h): si trascina un grafico, al rilascio si caricano le ore di quel periodo ----------
let sposta = null;
function spostaGiu(e) {
  if (e.pointerType !== 'mouse' || e.button !== 0 || S.pagina !== 'analisi' || !S.dati || S.range === 'custom' || S.zoom || S.finScegli) return;
  const el = sulGrafico(e); if (!el) return;
  const svg = document.querySelector('#grafici svg'), pw = el.id === 'tlw' || !svg ? el.getBoundingClientRect().width : +svg.dataset.pw;
  sposta = {x0: e.clientX, dx: 0, on: false, sec: (S.dati.a - S.dati.da) / Math.max(1, pw)};
}
function spostaMuovi(e) {
  if (!sposta) return false;
  if (!(e.buttons & 1)) { spostaSu(); return false; }   // tasto rilasciato fuori dalla finestra: si chiude qui
  const dx = e.clientX - sposta.x0;
  if (!sposta.on && Math.abs(dx) < 6) return false;
  if (!sposta.on) { sposta.on = true; togliCursore(); const t = $('#tip'); if (t) t.hidden = true; }
  sposta.dx = dx; document.querySelectorAll('#grafici svg, #tlw').forEach(x => { x.style.transform = `translateX(${dx}px)`; x.style.opacity = '.55'; });
  return true;
}
function spostaSu() {
  if (!sposta) return;
  const s = sposta; sposta = null;
  document.querySelectorAll('#grafici svg, #tlw').forEach(x => { x.style.transform = x.style.opacity = ''; });
  if (!s.on) return;
  // trascinare verso destra = andare indietro nel tempo
  const adesso = ora(), fine = Math.min(adesso, Math.round((S.fine || adesso) - s.dx * s.sec));
  S.fine = fine > adesso - 60 ? null : fine; S.zoom = null;
  chips(); carica();
}

// ---------- zoom con due dita sui grafici di Analisi (telefono); doppio tocco = vista intera ----------
const dita = new Map();
let pizzico = null, tocco = null, mossoPizzico = false, trascina = null;
const unita = x => Math.max(0, Math.min(1, x));
// frazione (0…1 dentro l'area disegnata) di una posizione orizzontale su un grafico
const frazSvg = (svg, x) => (x - svg.getBoundingClientRect().left - +svg.dataset.l) / +svg.dataset.pw;
function fraz(el, x) {
  const svg = document.querySelector('#grafici svg');
  if (el.id === 'tlw' || !svg) { const r = el.getBoundingClientRect(); return (x - r.left) / r.width; }
  return frazSvg(svg, x);
}
function zoomaGiu(e) {
  if (e.pointerType !== 'touch' || S.pagina !== 'analisi' || !S.dati) return;
  const el = sulGrafico(e); if (!el) return;
  if (!dita.size) { mossoPizzico = false; trascina = null; tocco = tocco && Date.now() - tocco.t < 320 ? tocco : null; }
  dita.set(e.pointerId, {x: e.clientX, y: e.clientY, x0: e.clientX, y0: e.clientY, el});
  if (dita.size === 2 && !pizzico) {
    const [a, b] = [...dita.values()], v = S.dati;
    pizzico = {el, dist0: Math.max(30, Math.abs(a.x - b.x)), span0: v.a - v.da, tc: v.da + unita(fraz(el, (a.x + b.x) / 2)) * (v.a - v.da)};
    try { dita.forEach((_, id) => el.setPointerCapture(id)); } catch { /* dito gia' alzato */ }
    togliCursore();
  }
}
// finestra di tempo [da, a] larga `span`, con l'istante `tc` sotto la frazione `f` del grafico (comune a dita, trackpad e rotella)
function calcolaZoom(span, tc, f) {
  const o = S.dati.pieno || S.dati, pieno = o.a - o.da, minimo = Math.max(900, (o.passo || 60) * 8);
  span = Math.min(pieno, Math.max(minimo, span));
  const da = Math.min(o.a - span, Math.max(o.da, tc - f * span));
  return {span, zoom: span >= pieno * 0.98 ? null : {da: Math.round(da), a: Math.round(da + span)}};
}
let daRidisegnare = 0;
const ridisegnaPresto = () => { daRidisegnare = daRidisegnare || requestAnimationFrame(() => { daRidisegnare = 0; disegna(); }); };
function impostaZoom(span, tc, f) {
  S.zoom = calcolaZoom(span, tc, f).zoom;
  ridisegnaPresto();
}
// con lo zoom attivo, un dito che scorre in orizzontale sposta la finestra di tempo
function trascinaZoom(e, p) {
  if (!trascina) {
    if (Math.abs(p.x - p.x0) < 8 || Math.abs(p.x - p.x0) < Math.abs(p.y - p.y0)) return false;
    trascina = {da: S.zoom.da, span: S.zoom.a - S.zoom.da, x0: p.x0};
    try { p.el.setPointerCapture(e.pointerId); } catch { /* dito gia' alzato */ }
    togliCursore(); tocco = null;
  }
  const o = S.dati.pieno || S.dati;
  const da = Math.min(o.a - trascina.span, Math.max(o.da, trascina.da + (fraz(p.el, trascina.x0) - fraz(p.el, p.x)) * trascina.span));
  S.zoom = {da: Math.round(da), a: Math.round(da + trascina.span)};
  ridisegnaPresto();
  return true;
}
function zoomaMuovi(e) {
  const p = dita.get(e.pointerId); if (!p) return false;
  p.x = e.clientX; p.y = e.clientY;
  if (!pizzico && dita.size === 1 && S.zoom && !mossoPizzico) return trascinaZoom(e, p);
  if (!pizzico || dita.size < 2) return false;
  const [a, b] = [...dita.values()], dist = Math.max(30, Math.abs(a.x - b.x));
  impostaZoom(pizzico.span0 * pizzico.dist0 / dist, pizzico.tc, unita(fraz(pizzico.el, (a.x + b.x) / 2)));
  mossoPizzico = true;
  return true;
}
// Mac: pizzico sul trackpad = rotella con Ctrl (Chrome) o gesture* (Safari); due dita in orizzontale = sposta; doppio clic = vista intera
function sulGrafico(e) { return S.pagina === 'analisi' && S.dati && e.target.closest && e.target.closest('#grafici, #tlw'); }
function zoomaRuota(e) {
  const el = sulGrafico(e); if (!el) return;
  const v = S.dati, span = v.a - v.da;
  if (e.ctrlKey) { e.preventDefault(); const f = unita(fraz(el, e.clientX)); impostaZoom(span * Math.exp(e.deltaY * 0.015), v.da + f * span, f); }
  else if (S.zoom && Math.abs(e.deltaX) > Math.abs(e.deltaY)) { e.preventDefault(); impostaZoom(span, v.da + e.deltaX / (el.clientWidth || 600) * span, 0); }
}
// Safari (pizzico sul trackpad): gli eventi gesture* vanno all'elemento sotto le dita, e disegna() ricostruisce i grafici: se lo facessimo a ogni passo
// quell'elemento sparirebbe e Safari smetterebbe di mandare il gesto (ogni pizzico = un solo scatto minuscolo). Quindi durante il gesto si stira solo
// l'immagine (anteprima CSS) e il vero ridisegno si fa alla fine (gestureend).
let gesto = null;
const anteprimaZoom = s => document.querySelectorAll('#grafici .grw, #tl').forEach(x => {
  x.style.transformOrigin = gesto ? `${gesto.f * 100}% 50%` : '';
  x.style.transform = s == null ? '' : `scaleX(${s})`;
  });
function zoomaGesto(e) {
  const el = sulGrafico(e) || (gesto && e.type !== 'gesturestart' ? gesto.el : null); if (!el || dita.size) return;   // con le dita sullo schermo comanda il pizzico del telefono
  e.preventDefault();
  if (e.type === 'gesturestart') {
    const v = S.dati, f = unita(fraz(el, e.clientX));
    gesto = {span: v.a - v.da, tc: v.da + f * (v.a - v.da), f, el, fin: null};
    document.body.classList.add('gesto'); togliCursore();
  } else if (gesto && e.type === 'gesturechange') {
    gesto.fin = calcolaZoom(gesto.span / Math.max(0.1, e.scale), gesto.tc, gesto.f);
    anteprimaZoom(gesto.span / gesto.fin.span);
  } else if (gesto && e.type === 'gestureend') {
    const g = gesto; gesto = null;
    if (g.fin) { S.zoom = g.fin.zoom; ridisegnaPresto(); }
    requestAnimationFrame(() => { anteprimaZoom(null); document.body.classList.remove('gesto'); });   // dopo il ridisegno (stesso frame, callback successiva)
  }
}
function zoomaSu(e) {
  const p = dita.get(e.pointerId); if (!p) return;
  dita.delete(e.pointerId);
  if (dita.size < 2) pizzico = null;
  if (dita.size) return;
  trascina = null;
  const fermo = Math.hypot(e.clientX - p.x0, e.clientY - p.y0) < 12;
  if (mossoPizzico || !fermo || e.type === 'pointercancel') { tocco = null; return; }
  const ora_ = Date.now();
  if (tocco && ora_ - tocco.t < 320 && Math.hypot(e.clientX - tocco.x, e.clientY - tocco.y) < 40) {
    tocco = null;
    if (S.zoom) { S.zoom = null; disegna(); togliCursore(); }
  } else tocco = {t: ora_, x: e.clientX, y: e.clientY};
}

// ---------- Impostazioni > Registro ----------
const TAB_IMP = [['', 'Stato'], ['collegamenti', 'Collegamenti'], ['avvisi', 'Avvisi'], ['integrazioni', 'Integrazioni'], ['accesso', 'Accesso'], ['dati', 'Dati'], ['registro', 'Registro']];
function vistaImp() {
  const tab = $('#imp-tabs'); if (!tab) return;
  const cur = TAB_IMP.some(([k]) => k === S.sub) ? S.sub : '';
  const prima = tab.querySelector('.scorri'), x = prima ? prima.scrollLeft : 0;
  tab.innerHTML = scorrevole(subTabs('impostazioni', TAB_IMP, cur));
  tab.querySelector('.scorri').scrollLeft = x;
  const reg = cur === 'registro';
  const att = tab.querySelector('a.on'); if (att && att.scrollIntoView) att.scrollIntoView({inline: 'nearest', block: 'nearest'});
  segnaScorri(tab.querySelector('.scorri'));
  $('#imp').hidden = reg; $('#reg').hidden = !reg;
  document.querySelectorAll('#imp .imp-tab').forEach(g => { g.hidden = g.dataset.t !== (cur || 'stato'); });
  if (reg) caricaRegistro();
}
// Impostazioni > Registro: gli avvisi (predefinito) oppure il log del programma
const tastoRegistro = (log, nome) => `<button type="button" class="sec" data-log="${log}">${nome}</button>`;
// il nome del servizio resta solo nel titolo; il corpo JSON della risposta non si mostra
function dettaglio(testo, titolo) {
  const t = testo.replace(/\s*\{.*$/s, ''), [, da, resto] = t.match(/^([^:]+): (.*)$/s) || [];
  return da && titolo.includes(da) ? resto : t;
}
function voceAvviso(v) {
  const inCorso = v.min == null;
  let colore = 'acs', titolo = esc(v.titolo), sotto, stato;
  if (!v.livello) titolo += ` <span>· ${inCorso ? 'in corso' : durata(v.min)}</span>`;   // sbrinamento
  else {
    colore = !inCorso ? 'ok' : v.livello === 'errore' ? 'bad' : 'en';
    stato = inCorso ? 'In corso'
      : `Rientrato ${stessoGiorno(v.ts, v.fine) ? `alle ${hhmm(v.fine)}` : `il ${dm(v.fine)}`}, dopo ${durata(v.min)}`;
    sotto = punto(esc(dettaglio(v.testo, v.titolo)));
  }
  return voce({cl: `c-${colore}`, prima: `<time>${hhmm(v.ts)}</time>`, titolo, sotto, stato});
}
function disegnaAvvisi(d) {
  $('#reg').innerHTML = `<article class="card"><div class="ch"><h2>Avvisi degli ultimi ${d.giorni} giorni</h2><div class="azioni-t">${tastoRegistro('1', 'Log')}</div>`
    + `</div>${perGiorno(d.voci, voceAvviso) || '<div class="vuoto">Niente da segnalare.</div>'}</article>`;
}
async function caricaRegistro() {
  const box = $('#reg'); if (!box) return;
  try {
    const log = S.log, r = await leggiJson(log ? '/api/registro?righe=150' : '/api/storico'); if (!r) return;
    const d = await r.json(); if (log !== S.log) return;   // scheda cambiata mentre si leggeva
    if (log) { S.reg = d; disegnaRegistro(); } else disegnaAvvisi(d);
  } catch { box.innerHTML = '<article class="card"><div class="vuoto">Non riesco a leggere il registro: il pannello non risponde.</div></article>'; }
}
const pesoTxt = b => b >= 1e6 ? `${num(b / 1e6, 1)} MB` : `${num(b / 1e3, 0)} KB`;
const righeRegistro = d => d.righe.filter(r => !S.solo || ['WARNING', 'ERROR', 'CRITICAL'].includes(r.livello));   // con «Solo avvisi ed errori» spuntato
// «gg/mm hh:mm:ss LIVELLO messaggio» -> [tutto, giorno, orario, messaggio]; le righe di un errore lungo restano come sono
const RIGA_LOG = /^(\d\d\/\d\d) (\d\d:\d\d:\d\d) \w+ ([\s\S]*)$/;
function voceLog(r) {
  const [, , alle = '', msg = r.testo] = r.testo.match(RIGA_LOG) || [];
  const colore = r.livello === 'WARNING' ? 'en' : ['ERROR', 'CRITICAL'].includes(r.livello) ? 'bad' : 'no';
  return voce({cl: `log c-${colore}`, prima: `<time>${alle}</time>`, titolo: esc(msg)});
}
function statoBackup(d) {
  if (!d.backup_attivo) return 'spento';
  const dove = d.backup_bucket ? `nel bucket${d.backup_copie ? ` · ${d.backup_copie} in attesa` : ''}` : `${d.backup_copie} copie`;
  const ultimo = d.backup_ts ? `${esc(dataLunga(d.backup_ts))} · ${dove}` : 'ancora nessuno';
  return ultimo + (d.backup_errore ? ` · <b>NON riuscito ${esc(dataLunga(d.backup_errore))}</b>` : '');
}
const coloreBackup = d => (d.backup_errore ? 'bad' : d.backup_attivo && d.backup_ts ? 'ok' : 'no');
const giornoLog = r => (r.testo.match(RIGA_LOG) || [])[1] || '';
function disegnaRegistro() {
  const box = $('#reg'), d = S.reg; if (!box || !d) return;
  const righe = perGiorno(righeRegistro(d), voceLog, giornoLog) || '<div class="vuoto">Nessuna riga da mostrare.</div>';
  const sc = box.querySelector('.reg-log'), inFondo = !sc || sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 24;
  box.innerHTML = `<article class="card"><div class="ch"><h2>Registro del pannello</h2>
      <div class="azioni-t">${tastoRegistro('', 'Avvisi')}<button type="button" class="sec" id="reg-agg">Aggiorna</button><button type="button" class="sec" id="reg-copia">Copia</button></div></div>
    ${rigaImp('no', 'File del registro', pesoTxt(d.log_byte))}
    ${rigaImp(coloreBackup(d), 'Ultimo backup', statoBackup(d))}
    <label class="reg-filtro"><input type="checkbox" id="reg-solo" ${S.solo ? 'checked' : ''}> Solo avvisi ed errori</label>
    <div class="reg-log" tabindex="0">${righe}</div>
    <p class="nota f reg-fine">Ultime ${d.righe.length} righe di <code>pdc_pannello.log</code>. I token e le password vengono nascosti, `
      + `ma controlla comunque prima di incollare il testo in giro.</p></article>`;
  const n = box.querySelector('.reg-log'); if (n && inFondo) n.scrollTop = n.scrollHeight;
}
document.addEventListener('click', async e => {
  const t = e.target; if (!t.closest) return;
  const scheda = t.closest('[data-log]');
  if (scheda) { S.log = !!scheda.dataset.log; caricaRegistro(); return; }
  if (t.closest('#reg-agg')) { caricaRegistro(); return; }
  if (t.closest('#reg-copia')) {
    const d = S.reg; if (!d) return;
    const ok = await copiaTesto(righeRegistro(d).map(r => r.testo).join('\n'));
    toast(ok ? 'Registro copiato' : 'Non riesco a copiare', !ok);
  }
});
document.addEventListener('change', e => { if (e.target && e.target.id === 'reg-solo') { S.solo = e.target.checked; disegnaRegistro(); } });
setInterval(() => { if (S.pagina === 'impostazioni' && S.sub === 'registro' && !document.hidden) caricaRegistro(); }, 15000);

// ---------- Meteo (riga nella scheda Esterna) ----------
// Icone a tratto, 32x32, nello stesso stile del resto dell'app. Ogni colore e' una variabile CSS (vedi .mt-*).
const NUV = 'd="M10 24a5 5 0 0 1-.5-9.97A7 7 0 0 1 23 13.2 5.4 5.4 0 0 1 22.4 24z"/>';   // il contorno della nuvola, uguale in tutte le icone
const NUV_PIOGGIA = `<path class="mt-n" transform="translate(5 1) scale(.8)" ${NUV}<path class="mt-p" d="M14.4 24.4l-1.2 2.6M19 24.4l-1.2 2.6M23.6 24.4l-1.2 2.6"/>`;
const MT = {
  nuvola: `<path class="mt-n" ${NUV}`,
  nuvolaP: `<path class="mt-n" transform="translate(6.5 7.5) scale(.72)" ${NUV}`,
  nuvolaAlta: `<path class="mt-n" transform="translate(0 -3)" ${NUV}`,
  sole: (cx, cy, r, ray) => `<circle class="mt-s" cx="${cx}" cy="${cy}" r="${r}"/>${[0, 45, 90, 135, 180, 225, 270, 315].map(a => {
    const t = a * Math.PI / 180, c = Math.cos(t), n = Math.sin(t);
    return `<path class="mt-s" d="M${(cx + c * (r + 2.6)).toFixed(1)} ${(cy + n * (r + 2.6)).toFixed(1)}L${(cx + c * (r + 2.6 + ray)).toFixed(1)} ${(cy + n * (r + 2.6 + ray)).toFixed(1)}"/>`;
  }).join('')}`,
  luna: (tr) => `<path class="mt-l" ${tr || ''} d="M23.5 19.5A9 9 0 0 1 12.5 8.5 9 9 0 1 0 23.5 19.5z"/>`,
  gocce: '<path class="mt-p" d="M12 26.2l-1.4 3M17.4 26.2L16 29.2M22.8 26.2l-1.4 3"/>',
  fulmine: '<path class="mt-f" d="M17.6 21.2l-3.4 5h4.4l-2.4 4.6"/>',
};
const ICONE_METEO = {
  sole: MT.sole(16, 16, 5.6, 3.2),
  luna: MT.luna('transform="translate(-.5 .5)"'),
  'sole-nuvola': MT.sole(10.5, 10.5, 3.6, 2.2) + MT.nuvolaP,
  'luna-nuvola': MT.luna('transform="translate(-2.6 -2.5) scale(.74)"') + MT.nuvolaP,
  nuvola: MT.nuvola,
  pioggia: MT.nuvolaAlta + MT.gocce,
  'sole-pioggia': MT.sole(10, 9.5, 3.2, 2) + NUV_PIOGGIA,
  'luna-pioggia': MT.luna('transform="translate(-2 -3) scale(.68)"') + NUV_PIOGGIA,
  temporale: MT.nuvolaAlta + MT.fulmine,
  neve: `${MT.nuvolaAlta}<path class="mt-v" d="M12 26.5v.01M16.5 28.5v.01M21 26.5v.01"/>`,
  nebbia: '<path class="mt-n" d="M7 11h14M5 16h20M9 21h16M7 26h10"/>',
};
const iconaMeteo = (nome, px) => `<svg class="mt-i" viewBox="0 0 32 32" width="${px}" height="${px}" fill="none" stroke-width="1.9" `
  + `stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONE_METEO[nome] || ICONE_METEO.nuvola}</svg>`;

const gradi = v => v == null ? '—' : `${Math.round(v)}°`;     // gradi interi del meteo
function meteoRiga(m) {
  const el = document.getElementById('e-mt');
  if (!el) return;
  if (!m) { el.hidden = true; chiudiMeteo(); return; }
  el.hidden = false;
  const breve = (m.breve || '').replace(/(\d)–(\d)/g, '$1⁠–⁠$2');
  el.title = m.testo ? m.testo.charAt(0).toUpperCase() + m.testo.slice(1) : '';
  html('e-mt', `${iconaMeteo(m.icona, 26)}<b class="mt-g">${gradi(m.tmin)}–${gradi(m.tmax)}</b>${ 
    breve ? `<span class="mt-pi ${m.livello}">${esc(breve)}</span>` : ''}`);
  if (S.meteoAperto) disegnaPannelloMeteo(m);
}
function pannelloMeteoHtml(m) {
  const righe = (m.ore || []).map(o => {
    const mm = o.mm > 0 ? `${o.mm < 0.1 ? '<0,1' : num(o.mm)} mm` : '';
    const pioggia = o.p === 'certa' ? (mm || 'pioggia') : o.p === 'possibile' ? `possibile${mm ? ` · ${mm}` : ''}` : 'asciutto';
    return `<div class="mt-r ${o.p || 'nessuna'}">${iconaMeteo(o.i || 'nuvola', 20)}<span class="mt-h">${String(o.h).padStart(2, '0')}:00</span><b>${gradi(o.t)}</b>`
      + `<span class="mt-mm">${pioggia}</span></div>`;
  }).join('');
  const MODELLI = {italia_meteo_arpae_icon_2i: 'ICON-2I', ecmwf_ifs025: 'ECMWF'};
  const mod = (m.modelli_nomi || []).map(n => MODELLI[n] || n).join(' + ');
  const agg = m.agg ? hhmm(m.agg) : '';
  return `<div class="eti">${esc(m.giorno)} · ogni 3 ore</div>${righe || '<div class="mt-r"><span class="mt-h">Nessun dettaglio orario</span></div>'}` +
    `<div class="mt-fo"><span>${esc(mod)}${agg ? ` · agg. ${agg}` : ''}</span><span>Dati: <a href="https://open-meteo.com/" target="_blank" rel="noopener">Open-Meteo</a> (CC BY 4.0)</span></div>`;
}
// Pannello sospeso (fuori dalla scheda, cosi' non la allunga): si chiude toccando fuori, con Esc o scorrendo la pagina.
function disegnaPannelloMeteo(m) {
  let p = document.getElementById('mt-pan');
  if (!p) { p = document.createElement('div'); p.id = 'mt-pan'; p.className = 'mt-pan'; document.body.appendChild(p); }
  p.innerHTML = pannelloMeteoHtml(m);
  const ref = document.getElementById('e-mt'); if (!ref) return;
  const r = ref.closest('article').getBoundingClientRect(), sotto = r.bottom + 8;
  posaPannello(p, r, 290, h => sotto + h > window.innerHeight - 90 && r.top - h - 8 > 10 ? r.top - h - 8 : Math.max(10, sotto));
}
function chiudiMeteo() { S.meteoAperto = false; const p = document.getElementById('mt-pan'); if (p) p.remove(); }
document.addEventListener('click', ev => {
  if (ev.target.closest && ev.target.closest('[data-meteo]')) {
    if (S.meteoAperto) return chiudiMeteo();
    if (S.dati && S.dati.meteo) { S.meteoAperto = true; disegnaPannelloMeteo(S.dati.meteo); }
  } else if (S.meteoAperto && !(ev.target.closest && ev.target.closest('#mt-pan'))) chiudiMeteo();
});

// finestre aperte: tocco sull'icona -> pannellino per confermare; «＋ Finestra» per segnarne una a mano
function finRidisegna() { const b = $('#grafici'); if (b) b.dataset.f = ''; carica(); }
async function finInvia(url, corpo) {
  const r = await inviaPost(url, corpo);
  if (!r.ok) { toast(r.errore || 'Non sono riuscito a salvare.', true); return false; }
  return true;
}
const segno = v => (Math.abs(v) < 0.05 ? '' : v > 0 ? '+' : '−');
function testoFinestra(f, info) {
  const ok = f.stato === 'si';
  const bottone = (az, testo) => `<button type="button" class="sec" data-az="${az}">${testo}</button>`;
  const domanda = ok ? (f.manuale ? 'Segnalata da te.' : 'Confermata da te.') : 'Era una finestra aperta?';
  const tasti = ok ? bottone('annulla', f.manuale ? 'Elimina' : 'Togli la conferma') : bottone('si', 'Sì') + bottone('no', 'No');
  const taratura = info.tarato ? `Soglie tarate su ${info.n} risposte.` : `Risposte date: ${info.risposte || 0}<br>Per tarare servono 2 «sì» e 2 «no».`;
  return `<div class="eti">${ok ? 'Finestra aperta' : 'Possibile finestra aperta'}</div>
    ${riga('Orario', `${hhmm(f.da)}–${hhmm(f.a)}`)}
    ${f.calo != null ? riga('Calo di temperatura', `−${num(f.calo, 1)} °C`) : ''}
    ${f.ah != null ? riga('Umidità assoluta', `${segno(f.ah)}${num(Math.abs(f.ah), 1)} g/m³`) : ''}
    <div class="riga rg-az"><span>${domanda}</span>
      <div class="azioni-t" id="fin-az">${tasti}</div></div>
    <div class="mt-fo">${taratura}</div>`;
}
const ESITO_FIN = {si: 'Segnata come finestra aperta.', no: 'Ok, non era una finestra.'};
async function finRispondi(f, az, pannello) {
  const fatto = az === 'annulla' ? await finInvia('/api/finestre/annulla', {da: f.da})
    : await finInvia('/api/finestre/giudica', {da: f.da, a: f.a, calo: f.calo, ah: f.ah, stato: az});
  pannello.remove();
  if (fatto) { finRidisegna(); toast(ESITO_FIN[az] || 'Fatto.'); }
}
function finPannello(ic) {
  const f = ((S.dati || {}).finestre || [])[+ic.dataset.fin]; if (!f) return;
  const p = document.createElement('div'); p.id = 'fin-pan'; p.className = 'mt-pan';
  p.innerHTML = testoFinestra(f, (S.dati || {}).finestre_info || {});
  document.body.appendChild(p);
  const r = ic.getBoundingClientRect(), sotto = window.innerHeight - 70;      // 70: la barra in basso del telefono
  posaPannello(p, r, 280, h => Math.max(10, r.bottom + 8 + h > sotto ? r.top - h - 8 : r.bottom + 8));
  p.addEventListener('click', ev => { const az = ev.target.dataset && ev.target.dataset.az; if (az) finRispondi(f, az, p); });
}
// «Segnala finestra»: apre o chiude la barra con Da/A, dove si puo' anche scegliere con due clic sul grafico
function finApriSegnala() {
  const barra = $('#fin-man'), a = ora();
  $('#fin-da').value = loc(a - 3600); $('#fin-a').value = loc(a); barra.hidden = !barra.hidden;
  if (barra.hidden) { finScegliChiudi(); return; }
  S.finSel = null; S.finScegli = 1; document.body.classList.add('fin-scegli'); finHint();
  barra.scrollIntoView({block: 'center', behavior: 'smooth'});
}
async function finSalva() {
  const da = leggiData('#fin-da'), a = leggiData('#fin-a');
  if (!isFinite(da) || !isFinite(a) || a <= da || a - da > 86400) { toast('Controlla le date: "A" deve venire dopo "Da" (al massimo 24 ore).', true); return; }
  if (!await finInvia('/api/finestre/manuale', {da: Math.floor(da), a: Math.floor(a)})) return;
  $('#fin-man').hidden = true; finScegliChiudi(); finRidisegna(); toast('Finestra segnata.');
}
// un clic sul grafico: prima l'inizio, poi la fine (se vengono al contrario si scambiano)
function finClicGrafico(svg, x) {
  const d = S.dati, t = Math.round((d.da + unita(frazSvg(svg, x)) * (d.a - d.da)) / 60) * 60;
  if (S.finScegli === 1) { S.finSel = [t, t]; S.finScegli = 2; } else { S.finSel = [Math.min(S.finSel[0], t), Math.max(S.finSel[0], t)]; S.finScegli = 1; }
  $('#fin-da').value = loc(S.finSel[0]); $('#fin-a').value = loc(S.finSel[1]); finSelAgg(); finHint();
}
document.addEventListener('click', ev => {
  const t = ev.target;
  if (t.id === 'fin-add') return finApriSegnala();
  if (t.id === 'fin-ok') return finSalva();
  const vecchio = document.getElementById('fin-pan'), ic = t.closest && t.closest('[data-fin]');
  const grafico = S.finScegli && !ic && t.closest && t.closest('#grafici svg[data-id="casa"]');
  if (grafico && S.dati && S.dpag === 'analisi') return finClicGrafico(grafico, ev.clientX);
  if (vecchio && (ic || !(t.closest && t.closest('#fin-pan')))) vecchio.remove();
  if (ic) finPannello(ic);
});
document.addEventListener('change', ev => {
  if (!S.finScegli || (ev.target.id !== 'fin-da' && ev.target.id !== 'fin-a')) return;
  const da = leggiData('#fin-da'), a = leggiData('#fin-a');
  if (isFinite(da) && isFinite(a) && a > da) { S.finSel = [da, a]; S.finScegli = 1; finSelAgg(); finHint(); }
});
// Esc o lo scorrimento della pagina chiudono i pannellini sospesi (meteo e finestra)
function chiudiPannelli() { if (S.meteoAperto) chiudiMeteo(); const v = document.getElementById('fin-pan'); if (v) v.remove(); }
document.addEventListener('keydown', ev => { if (ev.key === 'Escape') chiudiPannelli(); });
window.addEventListener('scroll', chiudiPannelli, {passive: true});

// ---------- Changelog ----------
// Una voce per ogni versione, la piu' recente in alto; le sotto-versioni stanno nella versione madre.
// Ogni riga: [tipo, titoletto, frase]  con tipo n = Novità, m = Migliorato, s = Sistemato. Una frase sola.
const CL_TIPI = {n: 'Novità', m: 'Migliorato', s: 'Sistemato'};
const CL = {"breve":[["reg","Pannello rimesso in ordine","Impostazioni, Registro, Dispositivi e Changelog a righe con una barretta che dice lo stato: un tocco per aprire."],["avviso","Notifiche sul telefono","Gli stessi avvisi di Telegram arrivano anche come notifiche push: si attivano in Impostazioni → Avvisi."],["server","Il pannello su un server","Non serve più un PC acceso in casa: gira su un server Linux, senza tunnel Cloudflare, e le regolazioni della pompa si cambiano solo dal tunnel SSH."],["webhook","Smarther in tempo reale","Netatmo avvisa il pannello appena lo Smarther cambia: i valori arrivano in circa un secondo e le letture a vuoto spariscono."]],"versioni":[{"v":"0.32.7","quando":"23 dicembre 2026","titolo":"Riquadri più ordinati","righe":[["m","Cicli di funzionamento e Salute del bollitore","Testi centrati e titoletti più evidenti; nei Cicli le due righe hanno le stesse colonne."]]},{"v":"0.32.6","quando":"22 dicembre 2026","titolo":"Etichetta del COP","righe":[["m","COP e temperatura","Via la parola «lavoro»: restano le ore di ogni modo, senza «,0»."]]},{"v":"0.32.5","quando":"22 dicembre 2026","titolo":"Etichette più chiare","righe":[["m","Etichette dei grafici","Stesso aspetto ovunque, una riga sola e solo il dato che la legenda non dice: toccando una fetta si vede quella."],["m","Modo di funzionamento","L’etichetta non copre più la legenda."]]},{"v":"0.32.4","quando":"22 dicembre 2026","titolo":"Ritocco al grafico dell’energia","righe":[["m","Grafico dell’energia","«kWh» ora sta a sinistra della scala."]]},{"v":"0.32.3","quando":"22 dicembre 2026","titolo":"Grafici e Registro più chiari","righe":[["m","Grafici di Efficienza","La scala arriva sempre sopra il valore più alto e l’asse dell’energia dice che sono kWh."],["m","Registro","Righe più compatte e orario con i secondi."]]},{"v":"0.32.2","quando":"22 dicembre 2026","titolo":"Meno cose inutili","righe":[["m","Via gli avanzi","Tolti il comando meteo-prova, le credenziali Telegram lette da un file e una vecchia diagnostica della portata."]]},{"v":"0.32.1","quando":"22 dicembre 2026","titolo":"Correzioni e riordino","righe":[["s","«Salva» in Impostazioni","Il tasto Salva, gli interruttori e i campi dei plugin tornano a funzionare."],["s","«Personalizzato»","Scegliendolo con un periodo già salvato i dati si ricaricano subito."],["s","Avvisi","Si chiudono anche se spegni l’impianto o l’allarme mentre sono aperti, le anomalie vecchie ancora aperte non spariscono e una regola in errore non ferma le altre."],["s","Copie di sicurezza","Ci sono anche le iscrizioni alle notifiche, e il ripristino funziona pure con un database rotto."],["m","Tastiera","Si aprono anche «Dettaglio», «Costo stimato», gli sbrinamenti e l’iconcina della finestra."],["m","Sotto il cofano","Codice riordinato; l’aspetto non cambia."]]},{"v":"0.32.0","quando":"22 dicembre 2026","titolo":"Più ordinato, dentro e fuori","righe":[["m","Un grafico solo in Efficienza","Energia a barre con il COP sopra, un giorno per barra; con il periodo di un giorno, un’ora per barra."],["m","Esporta per Excel","Un tasto accanto ai periodi, al posto del riquadro in fondo a Efficienza."],["m","Grafici più leggibili","Scale adattate ai valori (curva climatica, COP, consumi ora per ora) e lineette della Dashboard a tutta larghezza."],["m","Cronologie richiudibili","Le schede dei dispositivi, le cronologie e Consegna partono chiusi, Stato aperto, e ricordano la tua scelta; la curva climatica nelle regolazioni parte chiusa."],["m","Efficienza più compatta","Riquadri più bassi e allineati; Cicli di funzionamento e Salute del bollitore affiancati, con la stessa grafica."],["m","Colori e carattere","Palette scura sui toni caldi, carattere Geist incluso nel pannello, stati in corso più evidenti."],["m","Impostazioni a righe","Ogni voce è una riga con la barretta del suo stato e si apre con un tocco; niente più due colonne."],["m","Stesso stile ovunque","Registro, Dispositivi, Regolazioni e Changelog usano le stesse righe, con comandi e cronologie divisi per giorno."],["m","Schede che scorrono","Dove c’è altro da vedere di lato compaiono la sfumatura e la freccia."],["m","Codice rivisto da capo","Pannello, strumenti e plugin riscritti più semplici, senza doppioni; serve Python 3.11 o più recente."],["s","Durate e nomi","«2 ore» invece di «2,0 ore», e sulle barre dell’energia i nomi per intero."],["s","Bollitore e compattazione","L’analisi usa i litri impostati; la media dei dati vecchi non può più girare all’infinito."],["s","Letture più robuste","Una funzione della pompa che non si legge non ferma più le altre; chi è «da casa» si controlla allo stesso modo anche nel plugin Analisi."]]},{"v":"0.31.6","quando":"21 dicembre 2026","titolo":"Finestre aperte: riconosciute prima","righe":[["m","Anche dall’umidità","Se l’aria di casa si asciuga di colpo, la finestra viene segnata senza aspettare che scenda la temperatura, per esempio quando il sole la tiene su."],["m","La taratura vale per entrambe","Le tue risposte spostano sia la soglia della temperatura sia quella dell’umidità: tanti «No» la alzano o la spengono."],["s","Ripristino più sicuro","Rimette anche i plugin e i loghi che mancano, e non tocca il database finché la copia non è pronta."],["s","Un solo «Puoi chiudere»","Un messaggio per apertura anche quando il suo orario d’inizio viene corretto all’indietro."]]},{"v":"0.31.5","quando":"20 dicembre 2026","titolo":"Avvisi: Telegram e notifiche separati","righe":[["m","Impostazioni → Avvisi rifatta","Righe come nel Registro: i canali (Telegram e questo dispositivo, con stato e prova), gli avvisi, e la consegna (silenzio notturno, promemoria, limite all’ora, riepilogo) una regola per riga. Le soglie dell’umidità stanno dentro i due avvisi sull’umidità."],["m","Telegram in Collegamenti","Token, chat e file delle credenziali si impostano in Impostazioni → Collegamenti; in Avvisi resta l’interruttore."],["s","Regole comuni","Silenzio notturno, promemoria, limite all’ora, riepilogo e testi non stanno più sotto «telegram» in config.json ma in «avvisi»: al primo avvio il pannello sposta da solo i tuoi valori."]]},{"v":"0.31.4","quando":"20 dicembre 2026","titolo":"Token scaduto: un solo «rientrato»","righe":[["s","Token SmartThings","Se il token scade, l’avviso «sta per scadere» si chiude da solo senza notifiche."],["s","Durate","Niente più «2,0 h»: si legge «2 h»."]]},{"v":"0.31.3","quando":"20 dicembre 2026","titolo":"«Puoi chiudere» più stabile e puntuale","righe":[["s","Finestre ancora aperte","L’indicazione non sparisce più per un breve rialzo della temperatura: deve durare 5 minuti."],["s","Niente ripensamenti","Dopo «Puoi chiudere» si torna a «Finestre aperte» solo se l’aria riprende ad asciugarsi molto più in fretta, come quando apri un’altra finestra."],["s","Notifiche subito","«Puoi chiudere» e sbrinamento (inizio e fine) partono appena arriva il dato, senza aspettare il controllo del minuto."]]},{"v":"0.31.2","quando":"19 dicembre 2026","titolo":"Storico degli avvisi ridisegnato","righe":[["s","Elenco degli avvisi","Una riga per voce, con il colore a sinistra: rosso o giallo in corso, verde rientrato, blu sbrinamento."],["s","Registro","Il log si apre dal pulsante «Log» nell’angolo del riquadro."]]},{"v":"0.31.1","quando":"19 dicembre 2026","titolo":"Avvisi: si vede cosa è rientrato","righe":[["s","Storico degli avvisi","Un problema rientrato ora è verde e dice a che ora è finito. Rosso o giallo restano solo quelli ancora in corso."],["s","Avvisi in cima, sul telefono","Il «!» resta accanto al testo anche quando la frase è lunga."],["s","Registro","Niente avvisi in cima: sarebbero doppi rispetto all’elenco."]]},{"v":"0.31.0","quando":"19 dicembre 2026","titolo":"Notifiche sul telefono","righe":[["n","Notifiche push","Gli avvisi arrivano anche come notifiche del telefono o del computer, con le stesse regole di Telegram. Si attivano in Impostazioni → Avvisi; su iPhone serve il pannello aggiunto alla Home."]]},{"v":"0.30.9","quando":"19 dicembre 2026","titolo":"Tessera dell’energia più bassa","righe":[["s","Energia elettrica","Nomi corti in questa tessera e «Sbrin.» solo quando c’è stato: la riga delle tessere non si allunga più."],["m","Costo stimato","Ora conta anche l’energia dello sbrinamento, anche nel dettaglio e nel confronto col periodo precedente."],["n","Storico degli avvisi","In Impostazioni → Registro: anomalie, col loro testo, e sbrinamenti degli ultimi 30 giorni."]]},{"v":"0.30.8","quando":"19 dicembre 2026","titolo":"Meno vuoto sotto gli avvisi","righe":[["s","Riquadro in fondo a una scheda","Lo spazio sotto è dimezzato; nei riquadri di modifica niente più vuoto doppio."]]},{"v":"0.30.6","quando":"19 dicembre 2026","titolo":"Avvisi tutti uguali","righe":[["s","Riquadro per i problemi","Avvisi ed errori con un testo hanno ora lo stesso riquadro in tutto il pannello: titolo colorato e motivo sotto, senza ripetere il nome. Le frasi finiscono col punto."],["s","Compressore e circuito","Gli avvisi del refresh sono più corti e, se vanno a capo, si dividono in righe equilibrate col pallino sulla prima."]]},{"v":"0.30.5","quando":"19 dicembre 2026","titolo":"Nomi interi su computer","righe":[["s","Riquadro «Per» sul telefono","In «Compressore e circuito», «Riscaldamento + acqua calda» usciva dalla casella: ora sta su una riga sua."],["s","Legende e riepiloghi","Su computer i nomi sono scritti per intero (Riscaldamento, Acqua calda, Sbrinamento); sul telefono restano corti."]]},{"v":"0.30.4","quando":"19 dicembre 2026","titolo":"Sbrinamenti brevi sulla barra","righe":[["s","Modo di funzionamento","Uno sbrinamento corto non compariva sulla barra: ora è disegnato in giallo con i suoi orari veri. Energia e COP si calcolano come prima."]]},{"v":"0.30.3","quando":"17 dicembre 2026","titolo":"Legenda dei modi su una riga","righe":[["s","Zoom da trackpad molto più veloce","In Safari il pizzico faceva un solo scatto minuscolo a ogni gesto, perché il grafico veniva ridisegnato a metà del gesto. Ora durante il pizzico il grafico si ingrandisce in anteprima e il ridisegno vero arriva a fine gesto."],["s","Legenda sotto la barra","Nomi corti, e «Sbrinamento» e «Nessun dato» compaiono solo se nel periodo ci sono davvero: sull’iPhone la legenda sta su una riga."]]},{"v":"0.30.2","quando":"17 dicembre 2026","titolo":"Legende su una riga","righe":[["s","Legende più corte sul telefono","Con la voce «Sbrin.» la legenda dei consumi e il riepilogo dei modi di funzionamento andavano a capo sull’iPhone: ora la legenda mostra solo i colori (i valori sono nell’etichetta toccando il grafico) e il riepilogo usa nomi corti."]]},{"v":"0.30.1","quando":"17 dicembre 2026","titolo":"Zoom col trackpad e sbrinamento","righe":[["n","Sbrinamento come modalità","Nella barra del tempo lo sbrinamento ha il suo colore (giallo) e la sua energia è una voce a parte: esce dal riscaldamento e dal COP, il totale non cambia. Anche nel CSV, nel costo diviso e nei grafici dei consumi."],["n","Zoom sui grafici da Mac","In Analisi pizzica sul trackpad per ingrandire il tempo, scorri con due dita in orizzontale per spostarti, doppio clic per tornare alla vista intera."]]},{"v":"0.30.0","quando":"13 dicembre 2026","titolo":"Il diario dell’ESP32","righe":[["n","Diario dettagliato","Con la fonte ESP32 il Registro racconta tutto ciò che di strano arriva: dati recuperati, buchi, righe scartate, riavvii, memoria e Wi-Fi. Si spegne dalle impostazioni della fonte."],["n","Dati persi in vista","Se la memoria dell’ESP32 si riempie e sovrascrive i dati più vecchi, il Registro lo scrive sempre."],["s","Valori vecchi ripetuti","Dopo un’interruzione un valore superato poteva restare sullo schermo: ora l’ESP32 manda tutto in ordine di tempo."],["m","Registro più corto","Tolta la riga oraria con le letture riuscite, fallite e i valori cambiati di ogni fonte. Guasti, ripristini e dati che smettono di arrivare si scrivono come prima."]]},{"v":"0.29.2","quando":"12 dicembre 2026","titolo":"Con l’ESP32 si salva tutto","righe":[["n","Storico completo","Con la fonte ESP32 ora si salvano anche pressioni, temperature del compressore, ventilatore, corrente, resistenze e gli altri valori letti dalla pompa. Non hanno ancora un grafico."]]},{"v":"0.29.1","quando":"12 dicembre 2026","titolo":"Torna il viola","righe":[["s","Scheda Casa","Con la 0.29.0 la barra viola in alto era sparita e il grafico era diventato bianco."]]},{"v":"0.29.0","quando":"12 dicembre 2026","titolo":"Pronto per l’ESP32","righe":[["n","Fonte ESP32 completata","Legge anche numero di serie, versioni software e scambiatore interno dal bus della pompa. I dati fissi già letti restano visibili dopo il cambio di fonte, con scritto da dove vengono. Manca solo la prova con l’apparecchio vero."],["m","Strumenti di ogni fonte","I comandi di diagnostica che valgono per una sola fonte stanno nella sua cartella; «pdc_strumenti.py» si costruisce insieme al pannello."],["s","Analisi dei dati","Il comando «analisi» torna a calcolare efficienza e bollitore (con la 0.28.0 quelle parti davano errore)."],["m","Ricircolo nelle impostazioni","Le fasce a ricircolo spento non sono più scritte nel programma: si mettono in config.json → bollitore. Senza, quel calcolo si salta."],["m","Registro più pulito","Un guasto che si ripete viene scritto una volta sola, non a ogni tentativo."],["m","Date nei nomi dei file","Esportazioni e analisi con giorno-mese-anno."]]},{"v":"0.28.0","quando":"12 dicembre 2026","titolo":"La fonte dei dati si sceglie","righe":[["n","Fonti dei dati separate","Tutto ciò che dipende da dove arrivano i dati della pompa (lettura, comandi, impostazioni, avvisi, tempi) sta in una cartella a parte, una per fonte. Si sceglie con «fonte» nelle impostazioni generali di config.json. Per ora la fonte completa è SmartThings, e con quella il pannello si comporta come prima."],["n","Dato vero al posto della stima","Quando la fonte manda il calore prodotto, la mandata obiettivo o un contatore elettrico fitto, il pannello usa quelli; dove mancano continua a stimarli."],["n","Salute della fonte nel Registro","Una riga all’ora con letture riuscite, fallite e valori cambiati; una riga quando un dato smette di arrivare e quando torna."]]},{"v":"0.27.2","quando":"9 dicembre 2026","titolo":"Avvisi più leggibili","righe":[["m","Avvisi della Dashboard","Ogni avviso ha un titolo corto in grassetto (per esempio «Pompa di calore offline»), la spiegazione in grigio sotto e l’ora a destra. Barretta colorata, icona col «!» e sfondo rosso o giallo più marcati ma meno «urlati» di prima. Testi in italiano corretto."]]},{"v":"0.27.1","quando":"26 novembre 2026","titolo":"Registro più chiaro","righe":[["m","Backup più piccoli, anche nel cloud","Il backup notturno è un solo pacchetto .tar.xz (database, impostazioni, plugin e loghi), grande circa un decimo del database. Si può indicare un bucket (con rclone): il pacchetto va lì, il primo del mese anche in «mensili», e la copia sul disco si cancella; se non riesce resta e si riprova. Registro e pagina Registro dicono dove è finito o perché non è riuscito. Anche le copie fatte prima di un reset o di un ripristino sono compresse. Le copie .db di prima non si ripristinano più da qui (28 novembre)."],["s","Finto «Riposo» nella barra","Quando la pompa passava dall’acqua calda al riscaldamento, il pannello poteva scartare un dato buono del compressore e mostrare 5 minuti di riposo mai avvenuti. Corretto anche nei giorni passati (28 novembre)."],["m","Righe di avvio","Via il blocco senza data con «localhost»: l’avvio finisce con una sola riga, «Pannello pronto», con l’indirizzo pubblico (o quello locale se non c’è). I plugin avviati stanno in una riga sola."],["s","Iscrizione ai webhook","All’avvio il registro dice anche quando l’iscrizione a Netatmo c’è già («iscrizione già presente»): prima scriveva qualcosa solo quando doveva iscriversi."]]},{"v":"0.27.0","quando":"26 novembre 2026","titolo":"Versione per il server","righe":[["m","Niente più tunnel Cloudflare","Il pannello gira su un server dietro un reverse proxy: tolti la procedura guidata, i comandi del tunnel e il programma cloudflared."],["m","IP e MAC scritti a mano","Il server non è nella rete di casa: il MAC non si cerca più, si scrive in Impostazioni → Dispositivi accanto all’IP."],["n","Login del reverse proxy","Se il proxy ha già controllato il tuo accesso (riga «chiave_proxy» di config.json), il pannello non ti richiede la sua password; i comandi di casa restano chiusi."],["m","Indirizzo pubblico","Webhook Netatmo e indirizzi dei plugin usano la riga «indirizzo_pubblico» di config.json (sezione generale)."],["m","Testi per il server","Gli avvisi dicono «tunnel SSH» invece di «rete di casa», e per il riavvio indicano RunWisp."],["s","Spegnimento pulito su Linux","Quando il sistema ferma il pannello (Stop), si chiude come con Ctrl+C: ferma raccolta e plugin e lo scrive nel registro."],["s","Indirizzi dei plugin","In Integrazioni, dopo qualche secondo, gli indirizzi non diventano più quelli del browser (per esempio «localhost»): resta quello pubblico."],["m","Meteo da impostare","Nelle installazioni nuove le coordinate del meteo partono vuote: si scrivono in config.json (sezione meteo). Chi le ha già non nota niente."],["s","File per le analisi","Il file del comando «analisi» non contiene più il numero di serie della pompa né gli identificativi Netatmo di casa e stanza."]]},{"v":"0.26.2","quando":"26 novembre 2026","titolo":"Aggiornamenti senza aprire la pagina","righe":[["m","Aggiornamento a caldo da script","Su Linux lo script che pubblica i file nuovi può chiedere al pannello di applicarli a caldo e ricaricare i plugin, senza login e senza aprire la pagina; l’esito finisce nel registro. Su Windows non cambia niente."]]},{"v":"0.26.1","quando":"19 novembre 2026","titolo":"Riprese del riscaldamento","righe":[["s","Riscaldamento dopo l’acqua calda","Quando l’acqua calda parte a compressore acceso e, finita, il riscaldamento riprende senza che la pompa si sia fermata, quel secondo tratto non è più contato come un avvio nuovo: in Efficienza il numero di cicli, la durata media e i cicli brevi lo uniscono al riscaldamento di prima, e l’avviso «Cicli troppo brevi» non scatta più per queste riprese."],["s","Tooltip del grafico Modo di funzionamento","Passando sul riscaldamento che riprende dopo l’acqua calda, il tooltip mostra l’inizio del primo tratto, la fine dell’ultimo e la durata totale del riscaldamento, invece del solo secondo tratto."],["s","Scheda «Ultimo ciclo» a pompa ferma","Mostra l’intera corsa del compressore, dall’accensione allo spegnimento: se in mezzo c’è stata l’acqua calda, orario, durata ed energia sono quelli di tutta la corsa e il tipo diventa «Riscaldamento + acqua calda». Prima compariva solo l’ultimo tratto."]]},{"v":"0.26.0","quando":"13 novembre 2026","titolo":"Webhook Netatmo","righe":[["n","Webhook Netatmo","Con il tunnel Cloudflare collegato, il pannello si fa avvisare da Netatmo appena lo Smarther cambia (temperatura, setpoint, caldaia): i valori arrivano dopo circa un secondo e lo Smarther si legge davvero solo ogni 15 minuti. Se il tunnel è spento, la registrazione salta o i dati non tornano, legge a intervalli come prima. Si spegne in Impostazioni → Netatmo. Non salviamo più «finestra aperta» e «richiesta di calore in %», che i webhook non portano e che non servivano. Nella pagina Dispositivi, scheda Termostato, una riga dice se sono attivi e perché no."]]},{"v":"0.25.9","quando":"13 novembre 2026","titolo":"Telegram, COP e radiazione solare","righe":[["n","Messaggio «Puoi chiudere»","Quando dopo una finestra aperta nella Dashboard compare «Puoi chiudere», ti arriva anche un messaggio Telegram, con suoneria, una sola volta per apertura. Lo spegni o ne cambi il testo dalle impostazioni, in «Quando avvisarti»."],["n","Tilde sul COP","Quando il salto tra mandata e ritorno è piccolo (sotto i 5 °C) il COP si legge a gradini di 1 °C e può sbagliare fino al 20%: in Efficienza, nel grafico giornaliero e nel riepilogo Telegram il numero ha una «~» davanti. Con acqua calda e curva alta non compare."],["m","Sole dalla stazione","La radiazione solare ora è quella misurata dalla stazione meteo vicina, ogni 10 minuti, e non più la stima di Open-Meteo del giorno dopo. Si salva col nome «esterna.radsolare»: al primo avvio i giorni già salvati, anche quelli di Open-Meteo, passano al nome nuovo e lo storico resta in un unico campo. Non cambia niente di visibile: serve alle analisi."],["m","Impostazioni → Collegamenti","La sezione della stazione meteo ora dice che legge umidità e sole, non solo l’umidità."],["m","Due clic sul grafico","Premendo «Segnala finestra» ora basta cliccare sul grafico Temperatura ambiente l’inizio e poi la fine: una fascia verde mostra cosa stai segnando e i campi Da e A si riempiono da soli. A mano si può ancora correggere."]]},{"v":"0.25.8","quando":"12 novembre 2026","titolo":"Target della mandata","righe":[["s","Target del riscaldamento giusto","Il «Target» della scheda Riscaldamento era sempre 25°: è il setpoint della modalità a temperatura fissa, che la pompa non usa. Ora è la mandata che chiede la curva climatica alla temperatura esterna di adesso."],["s","Linea «Target mandata» in Analisi","Da adesso la linea tratteggiata segue la curva climatica, con i valori FSV di quel momento: se cambi la curva si vede un gradino. I giorni già registrati restano com’erano (25° fissi)."]]},{"v":"0.25.7","quando":"12 novembre 2026","titolo":"Finestre e analisi","righe":[["s","«Finestre aperte» dopo aver chiuso","Dopo aver chiuso, la stanza si scalda e l’umidità cala ancora un po’: l’indicazione tornava su «Finestre aperte». Ora sparisce quando la temperatura di casa risale, e un «Puoi chiudere» già comparso non torna più indietro."],["s","Indicazione che spariva a metà","Mentre aeravi, una breve risalita dell’umidità faceva sparire l’indicazione per un attimo: una risalita conta come «hai chiuso» solo dopo che è comparso «Puoi chiudere»."],["n","Plugin «Analisi dei dati»","Plugin opzionale: un indirizzo di sola lettura, solo dalla rete di casa e con token, con i dati dell’analisi completa, per leggerli senza esportare il file a mano (vedi la documentazione dei plugin)."],["m","Strumenti","Il comando «analisi» ha l’opzione --uscita, per scrivere il file dove vuoi."]]},{"v":"0.25.6","quando":"11 novembre 2026","titolo":"Controllo generale","righe":[["s","Esci con la sessione scaduta","Premere «Esci» quando la sessione era già scaduta dava «errore interno»: ora porta alla pagina di accesso."],["s","Modelli dei messaggi Telegram","Un modello scritto male (per esempio {testo.x}) bloccava la coda dei messaggi, che riprovava all’infinito: ora viene rifiutato quando salvi, con il motivo."],["s","Richieste con il corpo non letto","Dopo una richiesta rifiutata prima di leggerne il contenuto la connessione si chiude: la richiesta successiva non si confonde più (contava soprattutto da fuori casa)."],["s","Dopo un errore del server","Se il pannello rispondeva con un errore, la pagina poteva smettere di aggiornarsi fino al ricaricamento: ora tiene gli ultimi dati buoni e riprende da sola."],["s","Editor del Boost","Bloccando le modifiche con l’editor del Boost aperto, al prossimo sblocco ricompariva da solo: ora si chiude, e in Regolazioni resta aperto un editor alla volta."],["s","Neve a zero gradi","Con 0,0 °C esatti e pioggia l’icona del meteo non mostrava la neve."],["m","Accesso da internet più leggero","Lo stato del tunnel si rilegge ogni 5 secondi solo mentre guardi la scheda Accesso, non in tutte le Impostazioni."],["m","Qualche controllo in più","L’ID della zona Cloudflare e l’indirizzo dei dispositivi si controllano prima di usarli, e il limite di richieste dei plugin regge anche con più richieste insieme."],["m","Analisi completa più veloce","Il comando «analisi» degli strumenti ricalcolava gli stessi dati per ogni giorno: sul database di prova passa da 1,6 a 0,6 secondi, con lo stesso identico risultato."],["m","Alexa 1.4.2","Una richiesta scritta male riceve la risposta giusta invece di un errore interno nel registro."],["m","Codice più snello","Uniti i pezzi doppi di Python, JavaScript e CSS (icona del meteo, cursore dei grafici, editor delle regolazioni, elenchi a pagine): a vista non cambia niente."]]},{"v":"0.25.5","quando":"11 novembre 2026","titolo":"Puoi chiudere le finestre","righe":[["n","Finestre aperte: «Puoi chiudere»","Nella card Smarther, durante e dopo una finestra aperta, un riquadro con l’iconcina della finestra dice «Finestre aperte» mentre l’umidità scende e «Puoi chiudere» quando è ferma da qualche minuto (o quando fuori c’è la stessa acqua che in casa). Sta nello stesso posto della ripartenza e la sostituisce solo finché serve."],["s","Anche dopo la fine rilevata","Il calo di temperatura finisce prima di quando chiudi davvero: l’indicazione resta per 45 minuti dopo la fine della finestra rilevata."]]},{"v":"0.25.4","quando":"9 novembre 2026","titolo":"Controllo generale","righe":[["m","Umidità esterna nello storico","Il pannello ora salva anche l’umidità letta dalla stazione meteo vicina: così, in Analisi completa, si può confrontare con quella di casa e capire da dove arriva l’umidità. Lo storico parte da adesso."],["m","Radiazione solare nello storico","Ogni notte il pannello salva da Open-Meteo la radiazione solare oraria del giorno appena finito (e rilegge gli ultimi 8 giorni, quando Open-Meteo sostituisce i dati provvisori con quelli definitivi). Non si vede in Dashboard: serve solo in Analisi completa, per capire quanto il sole scalda casa. Parte da adesso."],["s","Una finestra, non due","Se la temperatura fa un piccolo calo, risale un attimo e poi scende di nuovo, il pannello lo segna come un’unica finestra aperta: prima ne proponeva due di fila."],["s","Durata vera nel tooltip","Passando sulla barra dei cicli in Analisi, il primo e l’ultimo tratto mostrano orario e durata veri anche se iniziano prima (o finiscono dopo) la finestra: prima si vedeva solo il pezzo tagliato."],["s","Icona finestra in basso","Nel grafico della temperatura ambiente l’iconcina della finestra aperta sta ora in basso, sopra le barrette della richiesta caldo: prima in alto copriva l’etichetta dell’orario quando ci passavi sopra."],["s","Numeri strani nei campi","Scrivere «nan», «inf» o un numero enorme in un campo di FSV, regolazioni o Boost dava «errore interno»: ora risponde con il solito messaggio, senza mandare nulla alla pompa."],["s","Tunnel che si ferma di continuo","Se cloudflared non riusciva a ripartire, Avvia, Ferma e Riavvia restavano bloccati fino a 5 minuti: ora rispondono subito."],["s","Boost non ripristinato","Se dopo 30 tentativi il Boost non riesce a rimettere i valori di prima, il pannello apre un’anomalia (con avviso Telegram) invece di rinunciare in silenzio."],["s","Richieste rifiutate","Dopo una richiesta rifiutata (non consentita, troppo grande, login bloccato) la connessione si chiude: niente più errori 400 a caso sulla richiesta successiva."],["s","Pulsanti che restavano spenti","Se il server non rispondeva, i pulsanti di Accesso da internet e della password restavano disabilitati: ora tornano attivi e compare l’avviso."],["s","Password da config.json","Una password scritta a mano in config.json ora deve avere almeno 10 caratteri, come quella cambiata dal pannello (prima ne bastavano 8)."],["m","Password più robuste","Le nuove password si proteggono con 600.000 passaggi invece di 200.000. Quelle già impostate continuano a funzionare."],["m","Registro senza segreti","Gli errori delle rotte dei plugin non scrivono più l’indirizzo segreto nel registro, e il registro mostrato in Impostazioni lo nasconde comunque."],["m","cloudflared scaricato con controllo","Il programma si confronta con l’impronta SHA-256 pubblicata da GitHub: se non corrisponde viene scartato."],["m","Telegram spento","Con Telegram spento i messaggi in coda più vecchi di un’ora si buttano: alla riaccensione non arriva più una raffica di avvisi vecchi."],["m","Alexa 1.4.1","Con la verifica firma su «Attiva», una richiesta la cui firma non si può controllare ora viene rifiutata."],["m","Grafici più fluidi","Trascinando o toccando un grafico, il pannello aggiorna una volta per fotogramma invece che a ogni minimo movimento."],["m","Integrazioni più leggere","La scheda Integrazioni, che si aggiorna ogni 5 secondi, ora chiede solo lo stato dei plugin e non tutte le impostazioni."],["m","Python 3.10","Ora serve Python 3.10 o più recente: se è più vecchio, il pannello lo dice subito all’avvio invece di rompersi più avanti."]]},{"v":"0.25.3","quando":"9 novembre 2026","titolo":"Puntini della curva","righe":[["n","Ora sui puntini della curva","Nella Dashboard, passando il mouse o toccando un puntino della curva climatica compaiono l’ora (il giorno e l’ora se il periodo supera le 24 ore), la temperatura esterna e la mandata di quella misura."],["m","Portata a 36 byte","Anche il formato a 36 byte legge la portata dai byte 6 e 7 insieme, come da guida; vale solo per le installazioni nuove."]]},{"v":"0.25.2","quando":"8 novembre 2026","titolo":"Portata e COP","righe":[["s","Portata dei cicli","La portata sta nei byte 6 e 7 insieme (un numero a 16 bit), non nel solo byte 7. Dal 5 novembre la pompa rimanda a volte lo stesso istante con il valore corrotto (17-24 L/min senza senso): il COP sembrava peggiorare ma era solo il dato. Ora si leggono i due byte e tutto sopra 60 L/min si scarta. Per rimettere a posto i giorni passati: backup e ridecodifica."],["n","Diagnostica delle versioni","Quando la pompa rimanda lo stesso istante con byte diversi, il pannello lo scrive (una riga per versione) in dati/diag_versioni_ciclo.txt, senza toccare nessun dato."]]},{"v":"0.25.1","quando":"8 novembre 2026","titolo":"Avvisi finti e dati esterni","righe":[["s","Browser che si stacca","Se il browser chiudeva la connessione a metà risposta (ricaricando la pagina, per esempio), il registro mostrava un errore con tutta la traccia anche se non c’era niente da correggere: ora viene ignorato, come già succedeva per gli altri distacchi."],["s","Meteo e stazione sempre aggiornati","La previsione e l’umidità della stazione vicina si leggono ora anche con la Dashboard chiusa, da un solo lavoro di fondo: niente buco alla riapertura (nemmeno per Alexa e il widget) e niente avvisi finti di «dato vecchio»."],["s","Lampo bianco all’apertura","Aprendo dall’icona nella Home non compare più il lampo bianco: subito lo sfondo scuro con il simbolo. Per vederlo togli l’icona dalla Home e rimettila."],["m","Avviso «mandata lontana» più giusto","Ora ha due soglie: 12 °C sopra la curva, dove la PdC sta spesso, e 8 °C sotto, che di solito è un problema vero. Le cambi in Impostazioni → Avvisi, nel riquadro «Mandata lontana dalla curva»."],["m","MAC dei dispositivi","Un MAC trovato si ricorda per una settimana, invece di 10 minuti; se non c’è (dispositivo spento) si riprova dopo 2 minuti."],["m","Apertura più veloce","I file restano nel browser senza ricontrolli e la Dashboard arriva già dentro la pagina: due richieste in meno all’apertura, soprattutto da fuori casa."]]},{"v":"0.25","quando":"7 novembre 2026","titolo":"Finestre aperte","righe":[["n","Finestre aperte sul grafico","In Analisi, nel grafico della temperatura ambiente, il pannello cerca i cali più rapidi di quelli naturali, guardando anche l’umidità assoluta, che con la finestra aperta scende. Li segna con una fascia verde, anche sui giorni già registrati."],["n","Confermate e da confermare","La fascia piena è una finestra confermata da te; quella tenue, con i bordi tratteggiati, è ancora da confermare. Su computer c’è anche una iconcina (piena o vuota): toccala e rispondi Sì o No. I «No» spariscono, i «Sì» si possono togliere."],["n","Segnala finestra","Il tasto sotto il grafico, da computer, segna a mano una finestra scegliendo da quando a quando. Da telefono le finestre si vedono soltanto, senza icone."],["n","Impara dalle risposte","Dopo 10 risposte il pannello sceglie da solo le soglie (calo minimo e umidità) che sbagliano meno rispetto a quello che gli hai detto. Per ora le finestre le mostra soltanto: le statistiche non le escludono ancora."]]},{"v":"0.24","quando":"5 novembre 2026","titolo":"Grafici indietro nel tempo e «1 giorno»","righe":[["n","Costo diviso","In Efficienza, toccando «Costo stimato» compare il costo di riscaldamento, acqua calda e standby; nella scheda del mese lo stesso con «Dettaglio». In Dashboard, il mouse su «Costo» (card Energia) mostra lo stesso. La somma fa sempre il totale."],["n","«1 giorno» in Efficienza","Accanto a 3, 7 e 28 giorni c’è «1 giorno»: la giornata di oggi."],["n","Trascina per tornare indietro","Analisi, da computer, con 6h o 24h: tieni premuto il mouse su un grafico (o sulla barra dei modi) e trascinalo verso destra per vedere le ore prima, verso sinistra per tornare avanti. Quando rilasci il pannello carica quel periodo; finché sei indietro non si aggiorna da solo, e «Torna ad adesso» in alto rimette la diretta. Da telefono resta lo zoom."]]},{"v":"0.23","quando":"5 novembre 2026","titolo":"Bollitore anche di giorno","righe":[["n","Perdita a riposo di giorno","Nella «Salute del bollitore» accanto alla perdita di notte c’è quella di giorno (dalle 6 alle 23): si guardano solo i tratti tranquilli di almeno un’ora, senza riscaldo dell’acqua e senza prelievi. Utile per confrontare le ore con e senza ricircolo."],["m","Codice più snello","Tolti pezzi di codice e di stile duplicati o mai usati: a vista non cambia niente, ma il file è più corto e più facile da correggere."]]},{"v":"0.22.2","quando":"5 novembre 2026","titolo":"Gas di scarico","righe":[["m","Gas di scarico finalmente letto","La temperatura del gas di scarico del compressore stava in un byte diverso da quello che il pannello leggeva (sempre vuoto): ora viene letta e compare nella scheda Ciclo. Per averla anche nei giorni passati: python pdc_pannello.py ridecodifica."]]},{"v":"0.22.1","quando":"5 novembre 2026","titolo":"Limite del codice 4013","righe":[["m","FSV 4013 fino a 45 °C","La temperatura esterna oltre la quale il riscaldamento si ferma può arrivare a 45 °C: prima oltre 35 °C compariva «fuori limiti», anche se la pompa li accetta."]]},{"v":"0.22","quando":"5 novembre 2026","titolo":"Modifica delle impostazioni installatore","righe":[["n","Modifiche solo da casa","Tutte le modifiche della scheda Regolazioni (FSV, temperatura e modo dell’acqua calda, Boost, modo della pompa) si fanno solo dalla rete di casa: da fuori (tunnel Cloudflare) non compare nemmeno «Sblocca modifiche» e il pannello rifiuta la richiesta."],["m","Testi degli FSV rivisti","Nomi e scelte dei codici FSV riscritti in modo più chiaro e controllati sul manuale Samsung: «mandata» per l’acqua dell’impianto, «Fuori casa» per le impostazioni di assenza, «Miscelatrice» davanti ai codici della valvola. Premendo la matita compare una spiegazione breve del codice."],["m","Box chiusi centrati","Nei box chiusi del pannello Regolazioni il testo ora è centrato in verticale, e i valori stanno sempre a destra accanto alla matita."],["n","Boost acqua calda","Nella scheda Regolazioni → Acqua calda: ⚡ avvia un boost come Dwellsee (setpoint all’obiettivo scelto, poi modo «Forzato»). Finisce quando l’acqua arriva all’obiettivo o dopo 2 ore, e rimette modo e setpoint di prima; se il pannello si riavvia, il ripristino riparte da solo. ■ lo ferma a mano."],["n","Modifica degli FSV dal pannello","In Dispositivi → Installatore: «Sblocca modifiche» (30 secondi, come i comandi), la matita sulla riga, il nuovo valore e una conferma. Si accettano solo i codici e i limiti del manuale, e un valore alla volta."],["n","Scheda «Regolazioni»","La scheda Installatore si chiama ora Regolazioni: in alto temperatura e modo dell’acqua calda e modo della pompa (Riscaldamento, Raffrescamento, Automatico), con lo stesso lucchetto e le stesse conferme; sotto, gli FSV."],["n","Cronologia delle modifiche","In fondo alla scheda: ogni cambio visto, con il valore di prima e quello di dopo, e se l’ha fatto il pannello o è stato letto dalla pompa."],["m","Zona della curva climatica","La scheda «Curva climatica» dice se è la zona 1 (pavimento) o la 2: la prende dal codice 2041 se SmartThings lo comunica, altrimenti assume la zona 1."],["m","Rilettura con calma","Dopo una modifica la riga dice «in attesa» finché la pompa non conferma il valore nuovo: SmartThings può metterci un po’ ad aggiornarlo."],["s","Prudenza","Il comando per scrivere un FSV lo chiede il pannello a SmartThings: se non lo capisce non scrive niente e mostra cosa ha trovato."]]},{"v":"0.21.3","quando":"4 novembre 2026","titolo":"Ripartenza più stabile","righe":[["m","Ripartenza prevista ferma","L’orario non salta più avanti e indietro a ogni decimo di grado del sensore: cambia solo se la stima si sposta davvero (oltre 30 minuti da lontano, sempre meno man mano che la ripartenza si avvicina)."]]},{"v":"0.21.2","quando":"4 novembre 2026","titolo":"Ritocchi","righe":[["m","Icona della scheda","Nel browser (Safari, Chrome) l’icona è solo il simbolo, più grande e senza il quadrato scuro; quella della Home dell’iPhone non cambia."],["m","Messaggi Telegram di sbrinamento","Anche gli avvisi di inizio e fine sbrinamento hanno la riga «Pompa di calore» in grassetto, come tutti gli altri messaggi."]]},{"v":"0.21.1","quando":"4 novembre 2026","titolo":"Changelog dei plugin","righe":[["n","Tab «Plugin» nel Changelog","Il Changelog ha due tab: Pannello (come prima) e Plugin, con la cronologia di ogni plugin, tutti insieme in ordine di data o uno alla volta con il filtro. La versione che hai installata è segnata «Installato»."],["m","Pannello più veloce da fuori","Le pagine (app.js e app.css) si scaricano una volta sola e, se non cambiano, il browser riceve soltanto «invariato»: meno dati sul tunnel e caricamento più rapido, soprattutto da telefono."],["m","Indirizzi dei plugin più protetti","Anche gli indirizzi sbagliati hanno un limite di tentativi al minuto, come quelli giusti."],["m","Plugin nuovi senza lavoro in più","Ogni plugin porta la sua cronologia nel proprio file (lista CHANGELOG): un plugin nuovo compare da solo nella tab."]]},{"v":"0.21","quando":"4 novembre 2026","titolo":"Umidità esterna","righe":[["n","Umidità esterna","Nella card Esterna, sotto Min/Max, compare «Umidità 78%», letta da una stazione meteo vicina (WeatherLink). Sta nella riga degli avvisi: se appare «Dato delle… (PdC ferma)» prende il suo posto. Le dimensioni della Dashboard non cambiano. Si accende incollando l’indirizzo dei dati in Impostazioni → Collegamenti; senza indirizzo o senza dato la riga non compare."]]},{"v":"0.20","quando":"4 novembre 2026","titolo":"Integrazioni e Alexa","righe":[["n","Integrazioni a plugin","Impostazioni → Integrazioni: i collegamenti opzionali sono file nella cartella «plugin», con interruttore, campi e stato. Un plugin nuovo parte spento, si ricarica con un tasto e, se si rompe, non ferma mai il pannello."],["n","Alexa","Il primo plugin: con le Routine di Alexa chiedi temperatura e umidità, se il riscaldamento è acceso e quando riparte, cosa fa la PdC, acqua calda e mandata, oppure accendi e spegni lo Smarther. Non devi pronunciare il nome della skill."],["n","Indirizzo protetto per Alexa","L’indirizzo che dai ad Amazon contiene un segreto, accetta solo la tua skill e richieste fresche e uniche; con «Verifica firma Amazon» controlla anche che arrivino davvero da Amazon."],["m","Stato dei plugin in diretta","Stato, contatore e ultima richiesta si aggiornano da soli ogni pochi secondi, senza toccare quello che stai scrivendo."],["m","Indirizzo da fuori casa","Gli indirizzi pubblici dei plugin si mostrano già con il tuo indirizzo Cloudflare, pronti da copiare."]]},{"v":"0.19","quando":"3 novembre 2026","titolo":"Ripartenza prevista e giorni tipici","righe":[["n","Ripartenza prevista","Nella card Smarther: l’ora in cui il riscaldamento dovrebbe ripartire, stimata dallo storico della casa."],["n","Giorni tipici","Efficienza → Confronta: nei grafici dei giorni compaiono consumo e COP normali per quel freddo, e un puntino sui giorni peggiori del normale."],["n","Avviso se il pannello non si apre da fuori","Telegram ti scrive se da internet il pannello non risponde per qualche minuto; quando torna tutto a posto lo chiude da solo."],["n","Programma dello Smarther","In Dispositivi: il programma orario che il termostato ha in memoria, a fasce oppure sempre fisso."],["n","Zoom sui grafici","Analisi, da telefono: pizzica con due dita per ingrandire il tempo (tutti i grafici insieme), trascina con un dito per spostarti, doppio tocco per tornare alla vista intera. In più i grafici sono più larghi, con i numeri degli assi in una colonna stretta."],["n","Elenco degli sbrinamenti","In Efficienza → Cicli di funzionamento: il riquadro «Sbrinamenti» dice anche quanta energia hanno usato; toccalo per l’elenco a scomparsa con ora, durata, consumo approssimato e temperatura esterna."],["n","Cursore nei grafici di Efficienza","Passando il mouse o toccando un grafico di Efficienza compare, come in Analisi, la linea con i puntini e l’etichetta in alto; i valori di quel giorno (o di quella fascia di temperatura) si leggono nella legenda."],["n","Avvisi Telegram di sbrinamento","Un messaggio senza suoneria quando la PdC entra in sbrinamento e uno quando finisce (durata e consumo). Si accendono e si spengono a parte in Impostazioni → Avvisi, e i testi si possono cambiare."],["m","Avvisi di Efficienza in alto","Dati incompleti e l’avviso di Confronta ora stanno subito sotto «Aggiornato», così li vedi appena premi il tasto."],["m","Note e legende più ordinate","In Analisi le note sono un elenco con icona e la legenda di «Modo di funzionamento» sta su una riga; l’icona «i» è la stessa dappertutto."],["m","Riquadri di Impostazioni","Quando sono aperti hanno meno spazio vuoto, uguale sopra e sotto."],["m","Avvisi nelle card","«Smarther non collegato» in rosso, «Ultimo dato delle…» in giallo, nello stesso box della ripartenza (anche per la PdC ferma nella card Esterna)."],["m","Meteo sempre di oggi","Il dettaglio mostra 3 righe da 3 ore a partire da adesso, sempre con «Oggi», mai «Domani»."],["m","Card Smarther stabile","Su PC la card ha sempre la stessa altezza, con o senza la riga della ripartenza: niente più saltelli."],["s","Password chiesta a ogni apertura","Su iPhone, se l’icona della Home era stata salvata mentre eri sulla pagina di accesso, ogni apertura mostrava il modulo di login anche con la sessione ancora valida (30 giorni). Ora, se sei già dentro, «/login» ti porta subito alla dashboard. Il login, i tentativi massimi e la sicurezza dei cookie non sono cambiati."]]},{"v":"0.18","quando":"3 novembre 2026","titolo":"Meteo, costo del mese e dati più freschi","righe":[["n","Meteo","Nella scheda Esterna: icona e forchetta di oggi, due modelli a confronto; toccala per il dettaglio ogni 3 ore."],["n","Costo del mese","In Efficienza: speso finora, stima a fine mese e confronto col mese scorso."],["n","Refresh dei dati","Impostazioni → Collegamenti: la pompa viene interrogata ogni minuto mentre lavora, per dati meno in ritardo."],["n","Azzera il database","Impostazioni → Dati: riparte da zero, tenendo impostazioni e password, dopo una copia di sicurezza."],["m","Curva climatica","Riquadri Freddo, Mite e Adesso allineati, note brevi con il loro simbolo."],["m","Efficienza ordinata","Cicli a gruppi colorati, note brevi con il loro simbolo, formule a scomparsa e pulsanti per l’Excel."],["m","Ritocchi ai testi","Più coerenti in tutto il pannello e nei messaggi Telegram."],["m","Impostazioni rifatte","Campi corti in linea, aiuto sotto ogni campo, riquadri chiusi su due colonne che si ricordano come li hai lasciati."],["m","Più leggero e leggibile","Pagine e dati compressi (da 124 a circa 40 KB); nei grafici i periodi senza dati hanno le righe oblique."],["s","Stato più pronto","«A riposo» e «Riscaldamento» si aggiornano in 1–2 minuti. Tolto l’avviso «Resistenza elettrica»: non c’è nell’impianto."]]},{"v":"0.17","quando":"3 novembre 2026","titolo":"Aggiornare senza fermare i dati","righe":[["n","Applica aggiornamento","Impostazioni → Stato: le parti di interfaccia entrano a caldo e la lettura dei dati non si ferma mai."],["m","Più chiaro","Se è cambiato il nucleo (dati, Telegram, tunnel, backup) il pannello lo dice, e il riavvio serve come prima."],["s","File con errori","Se il file nuovo ha un errore non cambia niente: continua il codice di prima, col motivo scritto in chiaro."]]},{"v":"0.16","quando":"3 novembre 2026","titolo":"Cartelle in ordine","righe":[["m","Ogni cosa al suo posto","Database in «dati», backup in «dati/backup», loghi in «dati/loghi», registro in «log»; in radice solo i file che usi."],["m","Si sistema da solo","Al primo avvio sposta i file vecchi (non copia né cancella) e, se qualcosa non torna, rimette tutto com’era."],["m","Documenti","README e PIANO vanno nella cartella «docs»."]]},{"v":"0.15","quando":"3 novembre 2026","titolo":"Un solo grafico per compressore, portata e pompa","righe":[["n","Grafico unico","Analisi: compressore, pompa e portata insieme, a gradini come arrivano i dati, con i valori al passaggio del mouse."],["n","Richiesta di caldo","Una striscia rossa sotto il grafico dello Smarther, con «sì/no» all’ora scelta."],["m","Compressore da fermo","Dashboard: stato «Fermo» e tre riquadri sull’ultimo ciclo: per cosa, quanto dura, quanta energia."],["m","Nota sul ritardo","Su una riga ordinata, senza «min» rimasto a capo."],["s","Gas di scarico","Compare solo se la pompa lo manda davvero."]]},{"v":"0.14","quando":"3 novembre 2026","titolo":"Umidità in casa: soglie e avvisi","righe":[["n","Avvisi sull’umidità","Telegram avvisa sopra il 60 % e il 70 %; soglie e attese si cambiano in Impostazioni → Avvisi."],["n","Riepilogo con la notte","Il riepilogo del mattino racconta anche la notte, ma solo se è successo qualcosa di nuovo."],["m","Colori e soglie","L’umidità diventa gialla e rossa in Dashboard, e due linee tratteggiate la accompagnano nel grafico."],["m","Grafici","La potenza è una linea a gradini, e passando il mouse ogni linea ha il suo puntino."]]},{"v":"0.13","quando":"3 novembre 2026","titolo":"Impostazioni in tab","righe":[["n","Sei tab","Stato, Collegamenti, Avvisi, Accesso, Dati e Registro; i riquadri restano aperti o chiusi come li lasci."],["n","Nuovi riquadri","In Dati: litri del bollitore e backup. In Cloudflare: «Invia il link su Telegram»."],["m","Errori chiari","Un valore non valido apre il riquadro giusto, segnato in rosso."],["m","Telefono","Dispositivi più ordinato; grafici Smarther rinominati «Temperatura ambiente» e «Umidità»; «acceso da 2 minuti»."]]},{"v":"0.12","quando":"3 novembre 2026","titolo":"Confronto, bollitore, registro e ripristino","righe":[["n","Confronta","Efficienza: il periodo accanto al precedente, di pari durata: COP, energia, calore e cicli di funzionamento."],["n","Salute del bollitore","Quanto calore perde di notte e quanto ci mette a scaldarsi."],["n","Registro e ripristino","Impostazioni → Registro, e il comando «ripristina» per rimettere un backup salvato."],["s","Più robusto","Disco pieno o database non scrivibile non fermano più la raccolta: riprova da sola e lo scrive nel registro."],["s","Più sicuro","config.json leggibile solo dal proprietario, login che rifiuta richieste da altri siti, tempo reale di Safari che si ricollega."]]},{"v":"0.11","quando":"2 novembre 2026","titolo":"Accendere e spegnere dal pannello","righe":[["n","Interruttori","Riscaldamento, Acqua calda e Smarther: bloccati finché non premi «Sblocca comandi», con conferma allo spegnimento."],["n","Costi e dati","Costo in euro (prezzo in Impostazioni), esportazione CSV per Excel, backup notturno, pagina Changelog."],["m","Ritardo misurato","Il pannello misura e mostra il ritardo dei dati, e non dice più «Standby» mentre la pompa parte."],["s","Smarther","Capisce se è spento dal pannello o dall’app, e verifica ogni comando su Netatmo."]]},{"v":"0.10","titolo":"Impostazioni installatore","righe":[["n","Scheda Installatore","In Dispositivi: le impostazioni FSV in sola lettura, con l’intervallo del manuale, l’avviso se escono e «Copia elenco»."]]},{"v":"0.9","titolo":"Pagina Dispositivi","righe":[["n","Pompa e Smarther","Modello, versioni, identificativi con «Copia», IP e MAC, stato, storico delle firmware e loghi tuoi."],["m","Si aggiorna da sola","Dopo un aggiornamento le pagine rimaste aperte si ricaricano da sole."],["s","Stato corretto","«A riposo» non compare più a pompa in marcia, nemmeno per il ritardo dei dati."]]},{"v":"0.8","titolo":"Colori e dettagli","antico":true,"righe":[["m","Badge di stato","A colori pieni, sempre sotto il titolo delle schede."],["s","Acqua calda","Non va più in «Standby» durante un ciclo."]]},{"v":"≤ 0.7","titolo":"Come è nato","antico":true,"righe":[["n","Il nucleo","Lettura della pompa (SmartThings) e dello Smarther (Netatmo), database e decodifica del ciclo."],["n","Il sito","Server web con login, Dashboard con curva climatica, tempo reale, modalità demo."],["n","Analisi ed Efficienza","Grafici sincronizzati, COP stimato, energia al giorno, cicli."],["n","Telegram","Avvisi sulle anomalie e riepilogo del mattino."],["n","Impostazioni e accesso","Config dal pannello, password, tunnel Cloudflare, README, compattazione dello storico."]]}]};   // riempito da costruisci.py con sorgenti/changelog.json
const CL_IC = {server: '☁', euro: '€', refresh: '↻', ora: '◷', tipici: '≈', avviso: '!', sbr: '❄',
  login: '🔑', plugin: '🧩', reg: '✎', boost: '⚡', indietro: '⇤', fin: '▣', webhook: '⇄'};

const clRiga = r => rigaImp({n: 'ok', m: 'acs', s: 'en'}[r[0]], esc(r[1]), esc(r[2]), CL_TIPI[r[0]]);   // una riga del Changelog (Pannello e Plugin)
// una versione: la testata (numero, etichette, titolo, data) e le sue righe
function clVersione(c, {attuale = '', quando, prima = ''}) {
  const data = quando ? `<span class="cl-d">${esc(quando)}</span>` : '';
  const bollino = attuale ? `<span class="pill en">${attuale}</span>` : '';
  return `<section class="cl-v${attuale ? ' att' : ''}"><div class="cl-h">${prima}<span class="cl-n">${esc(c.v)}</span>${bollino}<span class="cl-ti">${esc(c.titolo)}</span>${data}</div>`
    + `<div class="righe">${c.righe.map(clRiga).join('')}</div></section>`;
}
function disegnaChangelogPannello() {
  const versioni = lista => lista.map((c, k) => clVersione(c, {quando: c.quando, attuale: lista === recenti && k === 0 ? 'Attuale' : ''})).join('');
  const recenti = CL.versioni.slice(0, 3), prima = CL.versioni.slice(3).filter(c => !c.antico), antiche = CL.versioni.filter(c => c.antico);
  const punto_ = b => `<div class="cl-bi">${CL_IC[b[0]] ? `<span class="cl-ic">${CL_IC[b[0]]}</span>` : iconaMeteo(b[0], 22)}<span><b>${esc(b[1])}</b> ${esc(b[2])}</span></div>`;
  return `<div class="cl-breve"><div class="eti">In breve</div>${CL.breve.map(punto_).join('')}</div><div class="cl-tl">${versioni(recenti)}`
    + `<details class="cl-vecchie"><summary>Versioni precedenti</summary>${versioni(prima)}<div class="eti">Le prime versioni</div>${versioni(antiche)}</details></div>`;
}

// Changelog: due tab, Pannello (qui sopra) e Plugin (la cronologia che ogni plugin dichiara nel suo file, dall'API)
let clDati = null;
const dataIt = d => { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(d || ''); return m ? `${+m[3]} ${MESI_IT[+m[2] - 1]} ${m[1]}` : ''; };
const vuotoCl = testo => `<div class="card vuoto">${testo}</div>`;
function filtriPlugin(plug, filtro) {
  const voci = [['', 'Tutti'], ...plug.map(p => [p.nome, p.titolo])];
  return `<div class="filtri cl-filtro">${voci.map(([k, t]) => `<button data-clp="${esc(k)}" class="${k === filtro ? 'on' : ''}">${esc(t)}</button>`).join('')}</div>`;
}
function disegnaChangelogPlugin() {
  if (!clDati) return vuotoCl('Carico…');
  const plug = clDati.plugin || [];
  if (!plug.length) return vuotoCl('Nessun plugin con una cronologia. Un plugin la dichiara con la lista <code>CHANGELOG</code> nel suo file.');
  const filtro = plug.some(p => p.nome === S.clPlugin) ? S.clPlugin : '';
  const voci = plug.filter(p => !filtro || p.nome === filtro).flatMap(p => p.changelog.map(c => ({p, c})));
  voci.sort((a, b) => (b.c.data || '').localeCompare(a.c.data || ''));   // stabile: a pari data resta l'ordine del plugin
  const corpo = voci.map(({p, c}) => clVersione(c, {
    attuale: c.v === p.versione ? 'Installato' : '', quando: c.data && dataIt(c.data), prima: filtro ? '' : `<span class="pill up">${esc(p.titolo)}</span>`,
  })).join('');
  return `${scorrevole(filtriPlugin(plug, filtro))}<div class="cl-tl">${corpo}</div>`;
}
function vistaChangelog() {
  const plugin = S.sub === 'plugin';
  const tabs = subTabs('changelog', [['', 'Pannello'], ['plugin', 'Plugin']], plugin ? 'plugin' : '', 'cl-tabs');
  const prima = $('#pagina .scorri'), x = prima ? prima.scrollLeft : 0;
  $('#pagina').innerHTML = `<div class="changelog">${tabs}${plugin ? disegnaChangelogPlugin() : disegnaChangelogPannello()}</div>`;
  const fila = $('#pagina .scorri'); if (fila) { fila.scrollLeft = x; segnaScorri(fila); }
  window.scrollTo(0, 0);
  if (plugin && !clDati) caricaChangelogPlugin();
}
async function caricaChangelogPlugin() {
  try {
    const r = await leggiJson('/api/plugin/changelog'); if (!r) return;
    clDati = r.ok ? await r.json() : {plugin: []};
  } catch { clDati = {plugin: []}; }
  if (S.pagina === 'changelog' && S.sub === 'plugin') { const y = window.scrollY; vistaChangelog(); window.scrollTo(0, y); }
}
document.addEventListener('click', e => {
  const b = e.target.closest && e.target.closest('button[data-clp]');
  if (!b || S.pagina !== 'changelog') return;
  S.clPlugin = b.dataset.clp; vistaChangelog();
});

// Cursore dei grafici di Efficienza: come in Analisi (linea, puntini sulle linee, etichetta in alto, valori nella legenda)
const EF = {};
const curEf = (T, ph, cols = []) => {
  const punti = cols.map(c => `<circle class="cur-d" r="4.5" fill="${c}" stroke="var(--card)" stroke-width="2" visibility="hidden"/>`).join('');
  return `${punti}<line class="cur" x1="0" x2="0" y1="${T}" y2="${T + ph}" visibility="hidden"/><g class="cur-t" visibility="hidden"><rect class="cur-bg" rx="7" height="21"/>`
    + `<text class="cur-tx"></text></g>`;
};
const vEf = (v, u, n = 1) => ` <b>${v == null ? '—' : num(v, n) + (u ? ` ${u}` : '')}</b>`;
// segnaposto (solo con Confronta, dove la legenda e' lunga): a riposo occupa lo stesso spazio di quella coi valori, cosi' non va a capo solo al cursore
const vuotoEf = (u, n = 1) => (!tipici(EF.d) ? '' : ` <b style="visibility:hidden">${n > 1 ? '0,00' : '00,0'}${u ? ` ${u}` : ''}</b>`);
const colore = c => `style="background:${c}"`;
// voce della legenda: a riposo il segnaposto, col cursore il valore
const voceLeg = (attivo, stile, nome, valore = '', fermo = '') => `<span><i ${stile}></i>${nome}${attivo ? valore : fermo}</span>`;
const vCop = (attivo, stile, nome, v) => voceLeg(attivo, stile, nome, vEf(v, '', 2), vuotoEf('', 2));
const vociModo = (attivo, casa, acs) => vCop(attivo, colore('var(--casa)'), nomeModo('casa'), casa) + vCop(attivo, colore('var(--acs)'), nomeModo('acs'), acs);
const tipicoDi = i => (i != null && tipici(EF.d) ? tipici(EF.d)[EF.d.giorni[i].giorno] : null);
const LEGENDE = {
  // i valori dei 4 segmenti li dice l'etichetta sul grafico: cosi' la legenda sta su una riga anche su iPhone
  en(i) {
    const on = i != null, t = tipicoDi(i);
    const parti = [['var(--casa)', nomeModo('casa')], ['var(--acs)', nomeModo('acs')], ['var(--sbr)', nomeModo('sbr')], [COL.riposo, nomeModo('riposo')]];
    const tipico = tipici(EF.d) ? `${voceLeg(on, 'class="tp"', 'Tipico', vEf(t && t.el, 'kWh'), vuotoEf('kWh'))}<span><i class="an"></i>Sopra il normale</span>` : '';
    return parti.map(([c, nome]) => voceLeg(on, colore(c), nome)).join('') + tipico;
  },
  bin(i) {
    const b = i != null ? EF.bin.bins[i] : null;
    const di = m => (b == null ? null : (EF.d.bins[m].find(x => x.da === b) || {}).cop);
    return vociModo(i != null, di('casa'), di('acs'));
  },
};
const legEf = (k, i) => LEGENDE[k](i);
function cursoreEf(svg, e) {
  const k = svg.dataset.ef, c = EF[k]; if (!c || !c.xs.length) return;
  const r = svg.getBoundingClientRect(), x0 = (e.clientX - r.left) * (+svg.getAttribute('width') / r.width);
  let i = 0; c.xs.forEach((x, j) => { if (Math.abs(x - x0) < Math.abs(c.xs[i] - x0)) i = j; });
  const x = c.xs[i], ln = svg.querySelector('.cur'), tx = svg.querySelector('.cur-t');
  const ys = c.dots ? c.dots(i) : [];
  svg.querySelectorAll('.cur-d').forEach((p, j) => {
    if (ys[j] == null) p.setAttribute('visibility', 'hidden');
    else scritto(p, {cx: x.toFixed(1), cy: ys[j].toFixed(1), visibility: 'visible'});
  });
  const et = c.seg ? c.seg(i, (e.clientY - r.top) * (+svg.getAttribute('height') / r.height)) : c.lab[i];
  tx.setAttribute('visibility', et == null ? 'hidden' : 'visible');
  const y1 = et == null ? c.T : c.T + 24;
  scritto(ln, {x1: x, x2: x, y1, ...(c.cima && {y2: Math.max(y1, c.cima(i))}), visibility: 'visible'});
  if (et != null) { etichettaSvg(tx.querySelector('.cur-tx'), et); piazzaEtichetta(tx, x, c.L, c.pw, c.T); }
  // i numeri sopra le colonne che finirebbero sotto l'etichetta, e quello della colonna indicata, si nascondono
  const q = et != null && tx.querySelector('.cur-bg').getBBox();
  svg.querySelectorAll('.vt[data-i]').forEach(t => {
    const b = t.getBBox(), coperto = q && b.x < q.x + q.width && b.x + b.width > q.x && b.y < q.y + q.height && b.y + b.height > q.y;
    t.setAttribute('visibility', +t.dataset.i === i || coperto ? 'hidden' : 'visible');
  });
  const lg = document.getElementById(`lg-${k}`); if (lg) lg.innerHTML = legEf(k, i);
}
function togliCursoreEf() {
  document.querySelectorAll('#eff .cur, #eff .cur-t, #eff .cur-d').forEach(e => e.setAttribute('visibility', 'hidden'));
  document.querySelectorAll('#eff .vt[data-i]').forEach(t => t.setAttribute('visibility', 'visible'));
  if (EF.d) Object.keys(LEGENDE).forEach(k => { const lg = document.getElementById(`lg-${k}`); if (lg) lg.innerHTML = legEf(k, null); });
}
const orario = g => g.giorno.includes(' ');   // con un giorno solo le righe sono le ore: «aaaa-mm-gg hh»
const giornoBreve = g => { if (orario(g)) return String(+g.giorno.slice(11)); const [, m, d] = g.giorno.split('-'); return `${d}/${m}`; };
const oraPiena = h => `${String(h).padStart(2, '0')}:00`;
const quando = g => (orario(g) ? `${oraPiena(+giornoBreve(g))}–${oraPiena(+giornoBreve(g) + 1)}` : giornoBreve(g));

// confronto con il periodo di pari durata subito prima: differenza in % (null se il dato prima e' troppo piccolo)
function diffPerc(ora_, prima, minimo = 0.5) {
  if (ora_ == null || prima == null || Math.abs(prima) < minimo) return null;
  return (ora_ - prima) / prima * 100;
}
function rigaConf(d, ora_, prima, fmt, meglio, minimo) {
  // meglio: 'su' (piu' alto e' meglio, es. COP), 'giu' (piu' basso e' meglio, es. consumo), '' (neutro)
  if (!S.confronto || !d.prec || !d.prec.completo) return '';
  const p = diffPerc(ora_, prima, minimo);
  const segno = p == null ? '' : (p > 0.5 ? '▲' : p < -0.5 ? '▼' : '=');
  const buono = p == null || Math.abs(p) <= 0.5 || !meglio ? '' : ((p > 0) === (meglio === 'su') ? 'buono' : 'cattivo');
  return `<div class="conf-r"><span>Prima <b>${fmt(prima)}</b></span><span class="conf-d ${buono}">${p == null ? '—' : `${segno} ${num(Math.abs(p), 0)}%`}</span></div>`;
}
const totEl = x => x.el_casa + x.el_acs + x.el_sbr + x.el_riposo;
// le quattro voci di costo; «sbr» a null non si mostra
const vociCosto = (casa, acs, sbr, riposo) => [['Riscaldamento', casa], ['Acqua calda', acs], ['Sbrinamento', sbr], ['Standby', riposo]]
  .filter(([, v]) => v !== null).map(([n, v]) => `<span class="nw">${n} <b>${euro(v)}</b></span>`).join('');
const notaTip = d => tipici(d) ? '' : ' Il consumo «tipico» nei grafici comparirà quando ci saranno almeno 3 giorni con lo stesso freddo.';
// avviso di Confronta: sta in cima alla pagina, sotto «Aggiornato», cosi' si vede appena premi il tasto
function avvisoConf(d) {
  if (!S.confronto || !d.prec || d.prec.completo) return '';
  return boxAvviso('Confronto non ancora disponibile', `Il pannello non ha ancora dati per tutto il periodo di confronto (${esc(dataLunga(d.prec.da))} – ${esc(dataLunga(d.prec.a))}): `
    + `il confronto comparirà quando ci saranno.${notaTip(d)}`);
}
function notaConf(d) {
  if (!S.confronto || !d.prec || !d.prec.completo) return '';
  const da = dataLunga(d.prec.da), a = dataLunga(d.prec.a), tip = notaTip(d);
  const buco = d.prec.nodati_min;
  return `<p class="nota f conf-nota">Confronto con il periodo di pari durata subito prima: dal ${esc(da)} al ${esc(a)}.${buco > 120 ? ` In quel periodo mancano circa ${durata(buco)} di dati: `
    + `il confronto è meno preciso.` : ''}${tip}</p>`;
}
// riquadri a gruppi (Cicli e bollitore): nome del gruppo a fianco, riquadri dello stesso colore
const gruppoTile = (cl, tit, righe) => `<div class="cg ${cl}"><h3 class="eti"><i></i>${tit}</h3><div class="tiles">${righe}</div></div>`;
function cardBollitore(d) {
  const b = d.bollitore, confronta = S.confronto && d.prec && d.prec.completo, pb = confronta ? d.prec.bollitore : null;
  // riga «Prima …» sotto il riquadro, solo con Confronta
  const prima = (v, scrivi) => (!confronta || pb === undefined ? '' : `<small class="conf-t">${v == null ? 'Prima: dati insufficienti' : `Prima ${scrivi(v)}`}</small>`);
  const vecchio = (gruppo, campo) => (pb && pb[gruppo] ? pb[gruppo][campo] : null);
  const gradiOra = v => `${num(v, 2)} °C/h`;
  const {perdita: notte, salita: sa, giorno} = b || {};
  const perdita = (tit, x, chiave, dettaglio, manca) => (x
    ? tileHtml(tit, gradiOra(x.gradi_ora), `${num(x.watt, 0)} W · ${dettaglio(x)}`, prima(vecchio(chiave, 'gradi_ora'), gradiOra))
    : tileHtml(tit, '—', manca));
  const perdite = gruppoTile('c-acs', 'Perdita', perdita('Di notte', notte, 'perdita', x => `${x.notti} notti`, 'servono 2 notti')
    + perdita('Di giorno', giorno, 'giorno', x => `${inOre(x.ore)} h`, 'servono 2 ore calme'));
  const ricarica = gruppoTile('c-acs', 'Ricarica', sa
    ? tileHtml('Salita di 10 °C', durata(sa.min_per_10), `${num(sa.gradi_ora, 1)} °C/h · ${sa.cicli} cicli`, prima(vecchio('salita', 'min_per_10'), durata))
      + tileHtml('Ciclo tipico', `+${num(sa.gradi, 1)} °C`, `in ${durata(sa.minuti)}`, prima(vecchio('salita', 'gradi'), v => `+${num(v, 1)} °C`))
    : tileHtml('Salita di 10 °C', '—', 'servono 2 cicli') + tileHtml('Ciclo tipico', '—', 'servono 2 cicli'));
  return `<article class="card"><h2>Salute del bollitore</h2><div id="boll">${perdite}${ricarica}</div>
    <ul class="nota-cv"><li><i class="in"></i><span>Stime dalla sonda dell'acqua calda, non diagnosi. `
      + `<button type="button" class="come-b" data-come="boll" aria-expanded="false">Come leggerli</button></span></li></ul>
    <p class="come-t" id="come-boll" hidden>${COME_BOLLITORE}</p></article>`;
}
const COME_BOLLITORE = 'I conti partono dalla capienza del bollitore scritta in Impostazioni. La <b>perdita</b> dice quanto si raffredda l\'acqua del bollitore quando la pompa non la scalda: di notte si guarda il tratto più lungo tra le 23 e le 6, '
  + 'di giorno (6–23) solo i tratti tranquilli di almeno un’ora, senza docce o rubinetti aperti, quindi ce ne sono meno e il valore è meno preciso. '
  + 'Il confronto tra i due mostra quanto pesano i consumi e il ricircolo. Se col tempo aumenta, può esserci un problema di isolamento o di ricircolo. '
  + 'Il <b>tempo per salire di 10 °C</b> dice quanto ci mette la pompa a scaldare l\'acqua di 10 gradi: se si allunga, la pompa rende meno oppure c\'è più acqua da scaldare.';
// Costo del mese in corso (non dipende dal periodo scelto): stima a fine mese e confronto col mese scorso
function meseCosto(m) {
  if (!m) return '';
  const voce = (nome, v) => (v != null ? voceEf(nome, euro(v)) : '');
  const det = m.dettaglio;
  const apri = det ? '<span class="come-b" data-come="eurm" role="button" tabindex="0" aria-expanded="false">Dettaglio</span>' : '';
  const testo = det ? `<p class="come-t" id="come-eurm" hidden>${vociCosto(det.casa, det.acs, det.sbr, det.riposo)}</p>` : '';
  return schedaEf('en', `Costo di ${MESI_IT[m.mese - 1]}`, euro(m.euro), '', voce('Stima a fine mese', m.stima_euro) + voce(MESI_IT[m.mese_scorso - 1], m.scorso_euro),
    `<div class="nota">${apri}</div>${testo}`);
}
const ICONA_SCARICA = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11M7 11l5 5 5-5M5 20h14"/></svg>';
const copApprossimato = (d, ...dt) => dt.some(x => x != null && x < d.cop_dt_min);   // stessa soglia del server
// una scheda in cima alla pagina: titolo, numero grande, dettaglio sotto, confronto
const schedaEf = (acc, titolo, numero, unita, sotto, resto, colonne = '') => `<article class="card acc" style="--acc:var(--${acc})"><div class="ch"><span class="et">${titolo}</span></div>
      <div class="val"><div class="n"><span>${numero}</span>${unita ? `<i>${unita}</i>` : ''}</div></div>
      <div class="sub${colonne}">${sotto}</div>${resto}</article>`;
const voceEf = (nome, v) => `<span>${nome} <b>${v}</b></span>`;
const vociCasaAcs = (casa, acs) => voceEf(nomeIntero('casa'), casa) + voceEf(nomeIntero('acs'), acs);
function schedaCop(d, pt) {
  const t = d.tot, cop = v => (v == null ? '—' : num(v, 2));
  const circa = (v, ...dt) => (cop(v) === '—' || !copApprossimato(d, ...dt) ? cop(v) : `~${cop(v)}`);   // «~» se il salto termico e' piccolo: COP approssimato
  return schedaEf('est', 'COP medio', circa(t.cop, t.dt_casa, t.dt_acs), '', vociCasaAcs(circa(t.cop_casa, t.dt_casa), circa(t.cop_acs, t.dt_acs)), rigaConf(d, t.cop, pt.cop, cop, 'su', 0.1));
}
function schedaEnergia(d, pt) {
  const t = d.tot, prezzo = d.prezzo_kwh;
  // nomi brevi: in mezza scheda quelli interi vanno a capo a meta' voce
  const parti = voceEf(NOMI_BREVI.casa, num(t.el_casa)) + voceEf(NOMI_BREVI.acs, num(t.el_acs)) + (t.el_sbr > 0 ? voceEf(NOMI_BREVI.sbr, num(t.el_sbr)) : '') + voceEf('Standby', num(t.el_riposo));
  let costo = '', dettaglio = '';
  if (prezzo > 0) {
    costo = `<span><span class="come-b" data-come="eur" role="button" tabindex="0" aria-expanded="false">Costo stimato</span> <b>${euro(totEl(t) * prezzo)}</b></span>`;
    dettaglio = `<p class="come-t" id="come-eur" hidden>${vociCosto(t.el_casa * prezzo, t.el_acs * prezzo, t.el_sbr > 0 ? t.el_sbr * prezzo : null, t.el_riposo * prezzo)}</p>`;
  }
  return schedaEf('en', 'Energia elettrica', num(totEl(t)), 'kWh', parti + costo, dettaglio + rigaConf(d, totEl(t), totEl(pt), v => `${num(v)} kWh`, 'giu', 1), ' due');
}
function schedaCalore(d, pt) {
  const t = d.tot, tot = t.calore_casa + t.calore_acs, nota = {stimato: ' (stima)', 'in parte': ' (in parte stimato)'}[d.calore] || '';
  return schedaEf('casa', `Calore<span class="lungo"> prodotto</span>${nota}`, num(tot), 'kWh', vociCasaAcs(num(t.calore_casa), num(t.calore_acs)), rigaConf(d, tot, pt.calore_casa + pt.calore_acs, v => `${num(v)} kWh`, '', 1));
}
function schedaOre(d, pt) {
  const t = d.tot, tot = t.ore_casa + t.ore_acs;
  return schedaEf('acs', 'Ore di funzionamento', inOre(tot), 'h', vociCasaAcs(inOre(t.ore_casa), inOre(t.ore_acs)), rigaConf(d, tot, pt.ore_casa + pt.ore_acs, v => `${inOre(v)} h`, '', 0.5));
}
function avvisoDati(d) {
  const cov = d.copertura, bassa = [cov.casa, cov.acs].some(v => v != null && v < 80);
  const nodati = d.giorni.reduce((a, g) => a + g.nodati_min, 0), buchi = nodati > 120;
  if (!bassa && !buchi) return '';
  const parziale = bassa ? `Per il calcolo del COP ho potenza e portata solo per il ${Math.min(cov.casa ?? 100, cov.acs ?? 100)}% del tempo di funzionamento` : '';
  const mancano = !buchi ? '' : bassa ? ` (mancano circa ${durata(nodati)} di dati nel periodo)` : ` Mancano circa ${durata(nodati)} di dati nel periodo`;
  return boxAvviso('Dati incompleti', `${parziale}${mancano}. I valori sono più bassi o meno precisi del reale.`);
}
const CALORE_FRASE = {misurato: 'Il calore è quello misurato dalla pompa.', 'in parte': 'Il calore è misurato dalla pompa; dove il dato manca è stimato.'};
function comeSiCalcola(d) {
  const contatore = d.energia_contatore != null ? ` Contatore della PdC nel periodo: ${num(d.energia_contatore, 1)} kWh.` : '';
  return `<ul class="nota-cv alto"><li><i class="in"></i><span>${CALORE_FRASE[d.calore] || 'Il calore è una stima, non una misura.'} `
    + `<button type="button" class="come-b" data-come="calc" aria-expanded="false">Come si calcola</button></span></li></ul>
  <p class="come-t alto" id="come-calc" hidden>${d.calore === 'stimato' ? 'Il calore si stima così:' : 'Dove non è misurato, il calore si stima così:'} `
    + `portata dell'acqua × differenza di temperatura tra mandata e ritorno × ${num(d.kw_per_lmin_k, 4)} (il risultato è in kW, con la portata in L/min e la temperatura in °C). `
    + `Il COP è il calore prodotto diviso l'energia elettrica assorbita, e si calcola solo quando la pompa lavora (riscaldamento e acqua calda): lo standby non conta. `
    + `Il totale dell'energia elettrica, invece, comprende anche lo standby.${contatore}</p>`;
}
const cardGrafico = (k, titolo, dopo = '') => `<article class="card"><div class="ch"><h2>${titolo}</h2><div class="legg" id="lg-${k}">${legEf(k, null)}</div></div>`
  + `<div id="g-${k}"></div>${dopo}</article>`;
const nota = (icona, testo) => `<li><i class="${icona}"></i>${testo}</li>`;
// il tasto accanto ai periodi col menu dei due file (un popover del browser: si chiude toccando fuori)
function menuEsporta(giorni) {
  const link = (query, nome, sotto) => `<a href="/api/esporta.csv?${query}" download>${ICONA_SCARICA}<span><b>${nome}</b><small>${sotto}</small></span></a>`;
  return `<button type="button" popovertarget="esporta" title="Esporta per Excel" aria-label="Esporta per Excel">${ICONA_SCARICA}</button><div id="esporta" class="exp" popover>`
    + link(`tipo=giorni&giorni=${giorni}`, 'Riepilogo per giorno', giorni === 1 ? 'oggi, una riga' : `${giorni} giorni, una riga al giorno`)
    + `${link('tipo=misure&giorni=7', 'Dati grezzi', 'ultimi 7 giorni, ogni misura')}</div>`;
}
function paginaEfficienza(d) {
  const pt = d.prec ? d.prec.tot : {};
  const ore = d.giorni.length > 0 && orario(d.giorni[0]), bollitore = cardBollitore(d);
  const barre = cardGrafico('en', `Energia e COP ${ore ? 'ora per ora' : 'al giorno'}`,
    `<ul class="nota-cv">${nota('in', ore ? "Sopra la barra il COP, nelle ore con almeno mezz'ora di lavoro." : 'Sopra la barra il COP del giorno.')}</ul>`);
  const curva = cardGrafico('bin', 'COP in base alla temperatura esterna', `
      <ul class="nota-cv">${nota('in', "Un punto = fascia di 2 °C, se la PdC ha lavorato almeno mezz'ora.")}</ul>`);
  const cicli = `<article class="card"><h2>Cicli di funzionamento</h2><div id="cicli">${cicliHtml(d)}</div>
        <ul class="nota-cv">${nota('in', 'Ciclo = lavoro senza pause. Tanti brevi: la PdC parte e si ferma troppo.')}</ul></article>`;
  return `
  ${avvisoConf(d)}${avvisoDati(d)}
  <div class="cards c5">
    ${schedaCop(d, pt)}
    ${schedaCalore(d, pt)}
    ${schedaEnergia(d, pt)}
    ${meseCosto(d.mese)}
    ${schedaOre(d, pt)}
  </div>
  ${notaConf(d)}
  ${comeSiCalcola(d)}
  <div class="grid2 uguali">${barre}${curva}${cicli}${bollitore}</div>`;
}
const GRAFICI_EF = {'g-en': (d, w, tel) => barreGiorni(d.giorni, w, tipici(d), tel), 'g-bin': (d, w, tel) => curvaCop(d.bins, w, tel)};
function disegnaEfficienza(d) {
  EF.d = d;
  const box = $('#eff'), firma = JSON.stringify([d.ora, d.n_giorni, box.clientWidth]);
  if (box.dataset.f === firma) return;
  box.dataset.f = firma; const y0 = window.scrollY; box.innerHTML = paginaEfficienza(d);
  S.comeAperti.forEach(id => apriCome(box, id, true));
  const w0 = box.querySelector('#g-en').clientWidth || 320, tel = w0 < 480, w = tel ? w0 + 15 : w0;   // telefono: i grafici escono dal padding, come in Analisi
  for (const [id, disegno] of Object.entries(GRAFICI_EF)) {
    const el = $(`#${id}`);
    if (!el) continue;
    if (tel) el.style.margin = '0 -6px 0 -9px';
    el.innerHTML = disegno(d, w, tel);
  }
  if (window.scrollY !== y0) window.scrollTo(0, y0);
}
// «Come leggerli» / «Come si calcola»: testo a scomparsa che si ricorda se era aperto
function apriCome(radice, id, apri) {
  const t = radice.querySelector(`#come-${id}`), b = radice.querySelector(`[data-come="${id}"]`);
  if (!t || !b) return;
  t.hidden = !apri; b.classList.toggle('on', apri); b.setAttribute('aria-expanded', apri ? 'true' : 'false');
  apri ? S.comeAperti.add(id) : S.comeAperti.delete(id);
}
document.addEventListener('click', ev => {
  const b = ev.target.closest && ev.target.closest('[data-come]'); if (!b) return;
  apriCome(document, b.dataset.come, b.getAttribute('aria-expanded') !== 'true');
});

function cicliHtml(d) {
  const c = d.cicli, t = tileHtml;
  const media = x => (x == null ? 'nessun ciclo' : `media ${durata(Math.round(x))}`);
  return gruppoTile('c-casa', 'Riscaldamento', t('Cicli', c.casa.n, media(c.casa.media_min)) + t('Brevi', c.casa.brevi, 'sotto 10 min') + sbrinamentiTile(d.sbr))
    + gruppoTile('c-acs', 'Acqua calda', t('Cicli', c.acs.n, media(c.acs.media_min))
      + (d.prezzo_kwh > 0 && c.acs.n > 0 ? t('Costo a ciclo', euro(d.tot.el_acs * d.prezzo_kwh / c.acs.n), 'in media') : '')) + sbrinamentiElenco(d.sbr);
}
// Riquadro «Sbrinamenti» (numero, sotto i kWh): se ce ne sono, al tocco apre l'elenco a scomparsa (stesso meccanismo di «Come si calcola»)
function sbrinamentiTile(s) {
  if (!s || !s.n) return tile('Sbrinamenti', s ? 0 : '—');
  return `<div class="tile" data-come="sbr" role="button" tabindex="0" aria-expanded="false"><small>Sbrinamenti</small>`
    + `<b>${s.n}</b>${s.kwh != null ? `<small>${num(s.kwh, 1)} kWh</small>` : ''}</div>`;
}
function sbrinamentiElenco(s) {
  if (!s || !s.n) return '';
  const gradiC = v => `${num(Math.round(v) + 0, 0)} °C`, quando = t => `${data(t, {day: 'numeric', month: 'short'})} · ${hhmm(t)}`;
  const rigaSbr = x => `<div class="sr"><span>${quando(x.ts)}</span><span>${x.incorso ? 'in corso' : `${x.min} min`}</span><span>${x.kwh != null ? `~${num(x.kwh, 2)}` : '—'}</span>`
    + `<span>${x.esterna != null ? gradiC(x.esterna) : '—'}</span></div>`;
  const v = [s.media_min != null ? `${num(s.media_min, 0)} min` : '', s.kwh != null && s.n ? `~${num(s.kwh / s.n, 2)} kWh` : '',
    s.esterna != null ? gradiC(s.esterna) : ''].filter(Boolean).map(t => `<span class="pill">${t}</span>`);
  const testa = `<div class="tiles"><div class="tile"><span class="mut">Media</span> ${v.join(' ')}</div></div>`;
  return `<div class="come-t sbr" id="come-sbr" hidden>${testa}<div>${s.elenco.map(rigaSbr).join('')}</div></div>`;
}

// Giorni "tipici" (solo con Confronta): per ogni giorno, il consumo normale per il suo freddo. Vuoto se non ce ne sono abbastanza.
const tipici = d => S.confronto && d.tipici && Object.keys(d.tipici).length ? d.tipici : null;
// Cornice comune dei grafici di Efficienza: scala da zero, colonna dei numeri, apertura dell'svg
function cornice(tipo, mx, passi, W, tel, B = 24) {
  const H = 210, R = tel ? 7 : 6, T = 14, ph = H - T - B, sc = scalaNice(0, mx, passi); sc.lo = 0;
  // l'ultima tacca sta sopra il valore più alto, non sotto
  if (sc.tick.at(-1) < sc.hi) sc.tick.push(+(sc.tick.at(-1) + sc.passo).toFixed(6));
  sc.hi = sc.tick.at(-1);
  const L = larghezzaNumeriY(sc, tel) + (tel && tipo === 'en' ? 10 : 0), Y = v => T + ph - v / sc.hi * ph;
  return {H, T, ph, L, pw: W - L - R, sc, Y, apri: `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" data-ef="${tipo}">${grigliaY(sc.tick.filter(v => v >= 0), Y, L, W, R, decimali(sc))}`};
}
// sotto l'asse: il giorno, tutti se sono pochi, altrimenti uno ogni tanto
const conData = (i, n) => n <= 10 || i % Math.ceil(n / 7) === 0;
// linea spezzata sui punti [x, y]; dove un punto manca (null) si stacca
function tracciato(punti) {
  let p = '', prec = false;
  for (const xy of punti) {
    if (xy) p += `${(prec ? 'L' : 'M') + xy[0].toFixed(1)} ${xy[1].toFixed(1)} `;
    prec = !!xy;
  }
  return p;
}
const cerchio = (x, y, r, col) => `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r}" fill="${col}"/>`;
const testoSvg = (x, y, testo, altro = 'text-anchor="middle"') => `<text x="${x.toFixed(1)}" y="${y}" ${altro}>${testo}</text>`;
// il «tipico» di un giorno sul grafico a barre: trattino e, se il consumo e' oltre il normale, un pallino rosso
function segnoTipico(t, x, bw, y, yt, raggio) {
  const linea = `<line x1="${(x - bw / 2 - 3).toFixed(1)}" x2="${(x + bw / 2 + 3).toFixed(1)}" y1="${yt.toFixed(1)}" y2="${yt.toFixed(1)}" class="tip-l"/>`;
  return linea + (t.sopra ? `<circle cx="${x.toFixed(1)}" cy="${(y - raggio).toFixed(1)}" r="3.2" class="tip-a"/>` : '');
}
function barreGiorni(giorni, W, tip, tel) {
  const n = giorni.length;
  const mx = Math.max(0, ...giorni.map(totEl), ...(tip ? Object.values(tip).map(t => t.el) : []));
  const {H, T, ph, L, pw, sc, Y, apri} = cornice('en', mx, 4, W, tel);
  const bw = Math.min(46, pw / n * 0.7), cx = i => L + pw / n * (i + 0.5);
  const parti = [['el_riposo', COL.riposo], ['el_sbr', COLS.sbr], ['el_acs', COLS.acs], ['el_casa', COLS.casa]];
  const alta = v => v / sc.hi * ph;
  // le fette di un giorno, dal basso: y = dove comincia in alto ciascuna
  const fette = g => { let y = Y(0); return parti.map(([k, c]) => { const h = alta(g[k]); if (h > 0) y -= h; return {k, c, h, y}; }); };
  // etichetta: la linea del tipico o il segmento sotto il dito; sopra la barra il totale e il COP
  const seg = (i, yy) => {
    const g = giorni[i], f = fette(g).find(x => yy >= x.y), t = tip && tip[g.giorno];
    if (t && Math.abs(yy - Y(t.el)) < 7) return [quando(g), [`tipico: ${t.n} giorni a ${num(t.esterna, 0)} °C`]];
    if (f) return [quando(g), [`${num(g[f.k], 1)} kWh`, f.c]];
    const cop = g.cop == null ? [] : [[`COP ${copApprossimato(EF.d, g.dt_casa, g.dt_acs) ? '~' : ''}${num(g.cop, 2)}`]];
    return [quando(g), [`${num(totEl(g), 1)} kWh`], ...cop];
  };
  // la riga del cursore si ferma in cima alla colonna, senza tagliarla
  const cima = i => Y(totEl(giorni[i]));
  EF.en = {xs: giorni.map((_, i) => cx(i)), L, pw, T, seg, cima};
  // l'unità sta in piedi a sinistra dei numeri: sul PC nel margine della scheda
  const ux = tel ? 8 : -5, uy = T + ph / 2;
  const unita = testoSvg(ux, uy, 'kWh', `class="ass" text-anchor="middle" transform="rotate(-90 ${ux} ${uy})"`);
  const barra = (g, i) => {
    let y = Y(0), s = '';
    for (const {c, h, y: su} of fette(g)) {
      if (h <= 0) continue; y = su;
      s += `<rect x="${(cx(i) - bw / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(0.5, h).toFixed(1)}" fill="${c}"/>`;
    }
    s = `<g class="pila">${s}</g>`;   // le fette sono dritte: si arrotonda solo la cima della colonna
    const t = tip && tip[g.giorno];
    if (t && Y(t.el) < y && y - Y(t.el) < 15) y = Y(t.el);
    if (t) s += segnoTipico(t, cx(i), bw, y, Y(t.el), n <= 10 ? 17 : 8);
    if (g.cop != null) s += testoSvg(cx(i), (y - 4).toFixed(1), num(g.cop, 1), `text-anchor="middle" class="vt${n > 14 ? ' fitte' : ''}" data-i="${i}"`);
    return s + (conData(i, n) ? testoSvg(cx(i), H - 7, giornoBreve(g)) : '');
  };
  return `${apri}${unita}${giorni.map(barra).join('')}${curEf(T, ph)}</svg>`;
}

// il COP di un modo per fascia di temperatura esterna; il numero sta sopra il punto più alto della fascia e sotto il più basso
function serieFasce(bins, modo, X, Y) {
  const b = bins[modo], altra = bins[modo === 'casa' ? 'acs' : 'casa'];
  if (!b.length) return '';
  const col = COLS[modo], punti = b.map(x => [X((x.da + x.a) / 2), Y(x.cop)]);
  const segni = b.map((x, i) => {
    const [px, py] = punti[i], o = altra.find(y => y.da === x.da);
    const sopra = !o || x.cop > o.cop || (x.cop === o.cop && modo === 'casa');
    const valore = b.length <= 12 ? testoSvg(px, (py + (sopra ? -8 : 15)).toFixed(1), num(x.cop, 1), 'text-anchor="middle" class="vt"') : '';
    return cerchio(px, py, 4, col) + valore;
  }).join('');
  return `<path d="${tracciato(punti)}" fill="none" stroke="${col}" stroke-width="2.2" stroke-linejoin="round"/>${segni}`;
}
// fascia di temperatura e ore di lavoro di ogni modo che ne ha
function etichettaFascia(bins, da) {
  const ore = ['casa', 'acs'].flatMap(m => bins[m].filter(x => x.da === da).map(x => [`${inOre(x.ore)} h`, COLS[m]]));
  return [da < 0 ? `Fuori da ${da} a ${da + 2} °C` : `Fuori ${da}–${da + 2} °C`, ...ore];
}
function curvaCop(bins, W, tel) {
  const tutti = [...bins.casa, ...bins.acs];
  if (!tutti.length) return '<div class="vuoto">Servono più ore di funzionamento per questo grafico.</div>';
  const x0 = Math.min(...tutti.map(b => b.da)), x1 = Math.max(...tutti.map(b => b.a)), mx = Math.max(...tutti.map(b => b.cop));
  const {H, T, ph, L, pw, Y, apri} = cornice('bin', mx, 5, W, tel, 34);
  const X = t => L + (t - x0) / Math.max(1, x1 - x0) * pw;
  const das = [...new Set(tutti.map(b => b.da))].sort((a, b) => a - b);
  EF.bin = {bins: das, xs: das.map(t => X(t + 1)), lab: das.map(t => etichettaFascia(bins, t)), L, pw, T,
    dots: i => ['casa', 'acs'].map(m => { const b = bins[m].find(x => x.da === das[i]); return b ? Y(b.cop) : null; })};
  let assi = '';
  for (let t = Math.ceil(x0 / 2) * 2; t <= x1; t += (x1 - x0 > 20 ? 5 : 2)) assi += testoSvg(X(t), H - 16, `${t}°`, `text-anchor="${X(t) > W - 14 ? 'end' : 'middle'}"`);
  assi += testoSvg(L + pw / 2, H - 2, 'Temperatura esterna', 'text-anchor="middle" class="ass"');
  return `${apri}${assi}${['casa', 'acs'].map(m => serieFasce(bins, m, X, Y)).join('')}${curEf(T, ph, [COLS.casa, COLS.acs])}</svg>`;
}
// ---------- Impostazioni ----------
// secondi -> [quantità, unità]: 0 minuti, 1 ore, 2 giorni
const scalaTempo = s => s < 5400 ? [Math.round(s / 60), 0] : s < 172800 ? [Math.round(s / 3600), 1] : [Math.round(s / 86400), 2];
function fa(t) {
  if (!t) return 'mai'; const s = ora() - t; if (s < 90) return 'adesso';
  const [v, u] = scalaTempo(s); return `${v} ${['min', 'ore', 'giorni'][u]} fa`;
}
// "da quanto" (senza "fa"): acceso da 2 minuti, da 3 ore, da 4 giorni
function daQuanto(t) {
  if (!t) return '—'; const s = Math.max(0, ora() - t);
  if (s < 90) return 'meno di un minuto';
  const [v, u] = scalaTempo(s);
  return `${v} ${[['minuto', 'minuti'], ['ora', 'ore'], ['giorno', 'giorni']][u][v === 1 ? 0 : 1]}`;
}
const SEP = ' <span class="sep">·</span> ';

// colore della barretta a partire dalla classe della pillola
const BARRA = {si: 'ok', bad: 'bad', warn: 'en', en: 'en'};
// righe di «Stato»: barretta colorata come la pillola di destra
const rigaStato = (titolo, cls, testo, sotto) => rigaImp(BARRA[cls] || 'no', titolo, sotto || undefined, '', testo == null ? undefined : pallino(cls, testo));
const guasto = (titolo, msg) => rigaImp('bad', titolo, punto(esc(msg)), '', pallino('bad', 'Problema'));
const esito = (titolo, ok, quando) => rigaStato(titolo, ok ? 'si' : 'bad', ok ? 'OK' : 'Problema', fa(quando));
function statoFonte(s) {
  if (!s) return [];
  const nome = esc(s.nome), lettura = `${nome} · ${esc(s.lettura || 'ultima lettura')}`, x = s.accesso;
  const accesso = x ? [rigaStato(`${nome} · accesso`, x.cls, x.stato || null, esc(x.testo) + (x.ora ? `${SEP}${esc(x.nota)} ${hhmm(x.ora)}` : ''))] : [];
  return [...accesso,
    s.messaggio ? guasto(`${lettura} non riuscita`, s.messaggio) : esito(lettura, s.ultimo_ok, s.ultimo_ok),
    ...s.righe.map(r => rigaStato(`${nome} · ${esc(r.et)}`, r.cls, esc(r.testo), r.nota && esc(r.nota)))];
}
function statoSmarther(n) {
  if (!n.configurato) return rigaStato('Netatmo · Smarther', 'no', 'non configurato');
  return n.messaggio ? guasto('Netatmo · Smarther', n.messaggio) : esito('Netatmo · Smarther', n.ultimo_ok, n.ultimo_ok);
}
function statoRigaTelegram(t) {
  if (!t.abilitato) return rigaStato('Telegram', 'no', 'spento');
  if (t.problema || t.messaggio) return guasto(t.problema ? 'Telegram da configurare' : 'Telegram: ultimo invio fallito', t.problema || t.messaggio);
  return rigaStato('Telegram', 'si', 'attivo', t.ultimo_ok && `ultimo messaggio ${fa(t.ultimo_ok)}`);
}
function statoImpostazioni(st) {
  const db = st.database;
  const misure = `${num(db.righe, 0)} misure${db.mb != null ? ` · ${num(db.mb, 1)} MB` : ''}${db.dal ? ` dal ${giornoMese(db.dal)}` : ''}`;
  return [
    ...statoFonte(st.fonte),
    statoSmarther(st.netatmo),
    st.fonte_dal ? rigaStato('Dati della pompa', 'no', null, `${esc(st.fonte_dal.nome)}${SEP}dal ${dm(st.fonte_dal.ts)}`) : '',
    statoRigaTelegram(st.telegram),
    rigaStato('Database', 'si', null, misure),
    rigaStato('Anomalie aperte', st.eventi_aperti ? 'bad' : 'si', st.eventi_aperti || 'nessuna'),
    rigaImp('no', `Versione ${esc(st.versione)}`, `Python ${esc(st.python)} · acceso da ${daQuanto(st.avviato)}`, '', '<a class="lnk" href="#/changelog">Changelog</a>'),
  ].join('');
}
const logoImg = (d, nome, alt, cls = '') => {
  const u = d.loghi && d.loghi[nome];
  return u ? `<img class="dev-logo lg-${esc(nome)} ${cls} ${d.loghi_bianchi ? 'bianco' : ''}" src="${esc(u)}" alt="${esc(alt)}">` : '';
};
function logoTitolo(d) {
  const el = document.getElementById('c-et'); if (!el) return;
  const u = d.loghi && d.loghi.smarther, k = `${u || ''}|${d.loghi_bianchi}`;
  if (el.dataset.k === k) return;
  el.dataset.k = k;
  el.innerHTML = u ? `Casa · <img class="logo-et ${d.loghi_bianchi ? 'bianco' : ''}" src="${esc(u)}" alt="Smarther">` : 'Casa · Smarther';
}
// dove nel testo c'e' la parola "Netatmo", se l'utente ha il suo logo lo mostro al posto della scritta
function conLogo(d, testo) {
  const u = d.loghi && d.loghi.netatmo, t = esc(testo);
  return u ? t.replace(/Netatmo/g, `<img class="nel-testo ${d.loghi_bianchi ? 'bianco' : ''}" src="${esc(u)}" alt="Netatmo">`) : t;
}
// riga di dato: barretta di stato, nome a sinistra, valore (ed eventuale tasto) a destra
const dato = (colore, titolo, valore, tasto = '') => voce({cl: `imp dato c-${colore}`, titolo, az: `<span class="dato-v">${valore}</span>${tasto}`});
function rigaDisp(r, d) {
  let v;
  if (r.v == null) v = '<span class="mut">—</span>';
  else if (r.k === 'd') v = esc(dataLunga(r.v));
  else if (r.k === 'b') v = `<span class="pill ${esc(r.cls)}">${esc(r.v)}</span>`;
  else if (r.k === 'l') v = `<span class="marca-riga">${logoImg(d, r.logo, r.v, 'in-riga') || esc(r.v)}${r.nota ? `<span class="mut con">${conLogo(d, r.nota)}</span>` : ''}</span>`;
  else if (r.k === 'c') v = `<span class="cv"><span class="val-c">${esc(r.v)}</span>`
    + `<button type="button" class="copia" data-copia="${esc(r.v)}" title="Copia" aria-label="Copia ${esc(r.et)}">Copia</button></span>`;
  else v = esc(r.v);
  return dato((r.k === 'b' && BARRA[r.cls]) || 'no', esc(r.et).replace(/Wi-Fi/g, 'Wi\u2011Fi'), `${v}${r.nota && r.k !== 'l' ? `<small class="mut nota-r">${esc(r.nota)}</small>` : ''}`);
}
function schedaDisp(s, d) {
  const marca = logoImg(d, s.loghi[0], s.marca) || `<span class="dev-marca">${esc(s.marca)}</span>`;
  return pieghevole(`disp-${esc(s.titolo)}`, `<div class="dev-head">
      <div class="dev-id">${marca}<div><h2>${esc(s.titolo)}</h2><small class="mut">${conLogo(d, s.sotto)}</small></div></div>
      <div class="dev-st"><span class="pill ${esc(s.stato.cls)}">${esc(s.stato.testo.toUpperCase())}</span><small class="mut">ultimo dato ${s.ultimo_dato ? fa(s.ultimo_dato) : 'mai'}</small></div>
    </div>`,
    s.gruppi.map(g => `<section class="dev-gr"><h3 class="eti">${esc(g.titolo)}</h3>${g.righe.map(r => rigaDisp(r, d)).join('')}</section>`).join(''), 'dev');
}
const TAB_DISP = [['', 'Dispositivi'], ['installatore', 'Regolazioni']];
const tabsDisp = () => subTabs('dispositivi', TAB_DISP, S.sub === 'installatore' ? 'installatore' : '');
document.addEventListener('toggle', e => {
  const g = e.target && e.target.dataset && e.target.dataset.fsv; if (!g) return;
  if (e.target.open) S.fsvAperti.add(g); else S.fsvAperti.delete(g);
}, true);
// ---- impostazioni installatore: lettura, cronologia e modifica (lucchetto di 30 s, poi matita, poi conferma) ----
// la matita ✎ sulla riga: attiva solo con le modifiche sbloccate e da casa
const bottoneMatita = (attr, sbl, occ, aria, titolo) => `<button type="button" class="matita" ${attr} ${sbl && !occ && !S.fuori ? '' : 'disabled'} `
  + `aria-label="${aria}" title="${S.fuori ? 'Solo dal tunnel SSH' : sbl ? titolo : 'Prima sblocca le modifiche'}">✎</button>`;
// stato degli editor per ciascuno (fsv, reg, boost): Mod = cosa è aperto, Val = valore scritto, Err = messaggio, Occ = invio in corso
const EDITOR = ['fsv', 'reg', 'boost'];
// chiude gli editor aperti nella scheda Regolazioni (FSV, regolazione, boost): se ne tiene aperto uno alla volta
const chiudiUno = k => { S[`${k}Mod`] = null; S[`${k}Err`] = ''; };
function chiudiEditor() { EDITOR.forEach(chiudiUno); }
const lockFsv = lucchetto(() => { chiudiEditor(); ridisegnaInstallatore(); });
function ridisegnaInstallatore() { if (S.dati && S.pagina === 'dispositivi' && S.sub === 'installatore') disegnaDispositivi(S.dati); }
function trovaFsv(id) { const i = S.dati && S.dati.installatore; if (!i) return null; for (const g of i.gruppi) { const r = g.righe.find(x => x.id === id); if (r) return r; } return null; }
const bottoniEditor = (k, conferma) => `<div class="fe-b"><button type="button" class="sec piccolo" data-${k}-annulla ${S[`${k}Occ`] ? 'disabled' : ''}>Annulla</button>`
  + `<button type="button" class="piccolo cambia" data-${k}-conf ${S[`${k}Occ`] ? 'disabled' : ''}>${S[`${k}Occ`] ? 'Invio…' : conferma}</button></div>`;
const righeEditor = ([et, val]) => `<div class="fe-r"><span class="mut">${et}</span>${val}</div>`;
const editor = (k, titolo, righe, note, conferma) => `<div class="fsv-edit"><div class="fe-t">${titolo}</div>
  ${righe.map(righeEditor).join('')}
  ${note}
  ${S[`${k}Err`] ? boxAvviso('Da controllare', esc(S[`${k}Err`]), 'errore') : ''}
  ${bottoniEditor(k, conferma)}</div>`;
const noteEditor = note => note.filter(Boolean).map(n => `<small class="mut">${n}</small>`).join('');
const erroreEditor = (k, m) => { S[`${k}Err`] = m; lockFsv.arma(); ridisegnaInstallatore(); };
const confermato = testo => { lockFsv.arma(); return window.confirm(testo); };
const numero = s => Number(String(s).replace(',', '.'));     // «21,5» o «21.5» -> 21.5 (NaN se non e' un numero)
// campo del valore nuovo: elenco di scelte [[valore, testo]] oppure numero intero
const campoScelta = (k, nome, voci) => `<select data-${k}-val aria-label="${nome}">${
  voci.map(([v, t]) => `<option value="${esc(v)}" ${String(v) === String(S[`${k}Val`]) ? 'selected' : ''}>${t}</option>`).join('')}</select>`;
const campoNumero = (k, nome, unita, lo, hi) => `<input type="number" inputmode="numeric" step="1"${lo == null ? '' : ` min="${lo}" max="${hi}"`} `
  + `data-${k}-val value="${esc(S[`${k}Val`])}" aria-label="${nome}"> <span class="mut">${esc(unita)}</span>`;
function editorFsv(r) {
  const nome = `Nuovo valore di ${esc(r.id)}`;
  const campo = r.opzioni ? campoScelta('fsv', nome, r.opzioni.map(([k, t]) => [k, `${esc(t)} · ${k}`])) : campoNumero('fsv', nome, r.unita, r.lo, r.hi);
  const note = [r.nota && esc(r.nota), r.limiti && `Limiti del manuale: ${esc(r.limiti)}`,
    `Il valore parte dal pannello alla pompa tramite ${esc(S.dati.fonte.nome)}. Poi va riletto: finché la pompa non lo conferma, la riga dice «in attesa».`];
  return editor('fsv', `Modifica ${esc(r.id)} · ${esc(r.nome)}`, [['Ora', `<b>${esc(r.v)}</b>`], ['Nuovo valore', `<span>${campo}</span>`]], noteEditor(note), 'Cambia nella pompa');
}
function rigaFsv(r) {
  const sbl = lockFsv.aperto();
  const fuori = r.fuori ? ' <span class="pill bad" title="Fuori dai limiti indicati dal manuale">fuori limiti</span>' : '';
  const note = [];
  if (r.limiti) note.push(esc(r.limiti));
  const cambio = r.cambio ? `<small class="mut nota-r">visto cambiato il ${esc(dataLunga(r.cambio.ts))} (prima: ${esc(r.cambio.prima)})</small>` : '';
  const attesa = r.attesa ? `<small class="nota-r in-attesa">in attesa: `
    + `richiesto ${esc(r.attesa.dopo)} alle ${esc(hhmm(r.attesa.ts))}${r.attesa.vecchia ? ', la pompa non l’ha ancora confermato (controlla sul suo pannello).' : ''}</small>` : '';
  const matita = r.modificabile && !S.fuori ? bottoneMatita(`data-fsv-mod="${esc(r.id)}"`, sbl, S.fsvOcc, `Modifica ${esc(r.id)}`, 'Modifica questa impostazione') : '';
  const testa = dato(r.fuori ? 'bad' : r.attesa ? 'en' : r.cambio ? 'acs' : 'no', `<i class="fsv-id">${esc(r.id)}</i>${esc(r.nome)}`,
    `<span class="val-c">${esc(r.v)}${fuori}</span>${note.length ? `<small class="mut nota-r nw">${note.join(' · ')}</small>` : ''}${cambio}${attesa}`, matita);
  return testa + (sbl && S.fsvMod === r.id ? editorFsv(r) : '');
}
const PER_PAG_FSV = 6;
function cronologiaFsv(lista) {
  const scheda = corpo => riquadro('cron-fsv', 'Cronologia modifiche', corpo, 'dev');
  if (!lista || !lista.length) return scheda('<p class="nota-sez">Nessun cambio visto da quando il pannello osserva.</p>');
  const righe = elencoAPagine(lista, 'pagFsv', PER_PAG_FSV, v => {
    const fonte = v.fonte === 'pannello'
      ? (v.stato === 'in attesa' ? `chiesto dal pannello, in attesa della pompa` : v.stato === 'non confermata' ? `chiesto dal pannello, `
      + `la pompa non l’ha confermato` : v.stato ? 'chiesto dal pannello (già a quel valore)' : `cambiato dal pannello${v.ip ? ` (${esc(v.ip)})` : ''}`)
      : 'letto dalla pompa';
    const colore = v.stato === 'in attesa' ? 'en' : v.stato === 'non confermata' ? 'bad' : v.fonte === 'pannello' ? 'ok' : 'acs';
    return voce({cl: `c-${colore}`, prima: `<time>${hhmm(v.ts)}</time>`, titolo: `${esc(v.id)} · ${esc(v.nome)}`, sotto: `${esc(v.prima)} → ${esc(v.dopo)}`, stato: fonte});
  });
  return scheda(`<p class="nota-sez">I cambi che il pannello ha visto nelle impostazioni, con il valore di prima. `
      + `La data è quella in cui il pannello ha visto il valore nuovo: ${esc(S.dati.fonte.nome)} può essere in ritardo rispetto alla pompa.</p>${righe}`);
}
function disegnaInstallatore(d) {
  S.fuori = d.da_casa === false;     // da fuori casa: FSV, temperatura/modo dell'acqua e boost restano bloccati
  const i = d.installatore, testa = cardRegolazioni(d);
  if (!i || !i.totale) return `${testa}<article class="card dev">`
    + `<div class="vuoto">La pompa non ha ancora comunicato impostazioni installatore. Appena ${esc(S.dati.fonte.nome)} le manda, compaiono qui (il pannello le legge ogni ora circa).</div></article>`;
  const testo = i.gruppi.map(g => `${g.titolo}\n${g.righe.map(r => `${r.id}  ${r.nome}: ${r.v}`).join('\n')}`).join('\n\n');
  const sommario = [`<b>${i.totale}</b> impostazioni`, i.cambiati ? `<b>${i.cambiati}</b> cambiate da quando il pannello osserva` : '',
    i.fuori ? `<b class="rosso">${i.fuori}</b> fuori limiti` : '', i.letto ? `lette ${esc(fa(i.letto))}` : ''].filter(Boolean).join(' · ');
  return `${testa}<article class="card dev">
    <div class="ch"><h2>Impostazioni installatore (FSV)</h2><span class="ch-b">`
      + `<button type="button" class="copia" data-copia="${esc(testo)}" title="Copia tutto l'elenco">Copia elenco</button></span></div>
    <p class="nota-sez">${sommario}</p>
    <p class="nota-sez">Sono i valori che la pompa comunica tramite ${esc(S.dati.fonte.nome)} (i codici FSV del manuale). `
      + `L'intervallo sotto ogni valore è quello del manuale Samsung EHS Mono e può variare da modello a modello. ${S.fuori ? '' : 'Per cambiarne uno: «Sblocca modifiche» in alto, la matita ✎ della riga, il nuovo valore e la conferma.'}</p>
  </article>${i.gruppi.map(g => `<details class="card dev fsv-gr" data-fsv="${esc(g.id)}" ${S.fsvAperti.has(g.id) || (S.fsvMod && g.righe.some(r => r.id === S.fsvMod)) ? 'open' : ''}><summary>`
    + `<span class="t">${esc(g.titolo)}</span><span class="d">${g.righe.length} impostazioni</span></summary>${g.righe.map(rigaFsv).join('')}</details>`).join('')}${cronologiaFsv(i.cronologia)}`;
}
// pagine «‹ 1 di N ›» (cronologia FSV e registro comandi): chiave = campo di S che tiene la pagina corrente
const pagNav = (k, tot) => tot > 1 ? `<div class="pager"><button type="button" data-pag="${k}:-1" ${S[k] === 0 ? 'disabled' : ''} aria-label="Più recenti">‹</button>`
  + `<span>${S[k] + 1} di ${tot}</span><button type="button" data-pag="${k}:1" ${S[k] >= tot - 1 ? 'disabled' : ''} aria-label="Meno recenti">›</button></div>` : '';
// elenco lungo a pagine, diviso per giorno: righe della pagina corrente e barra
function elencoAPagine(lista, k, per, rigaDi) {
  const [pagina, nav] = paginaDi(lista, k, per);
  return perGiorno(pagina, rigaDi) + nav;
}
// una pagina di un elenco lungo: [righe della pagina corrente, barra «‹ 1 di N ›»]
function paginaDi(lista, k, per) {
  const pagine = Math.ceil(lista.length / per);
  S[k] = Math.min(Math.max(S[k] || 0, 0), pagine - 1);
  return [lista.slice(S[k] * per, (S[k] + 1) * per), pagNav(k, pagine)];
}
document.addEventListener('click', e => {
  const b = e.target.closest && e.target.closest('[data-pag]'); if (!b || b.disabled) return;
  const [k, d] = b.dataset.pag.split(':'); S[k] = (S[k] || 0) + Number(d);
  disegna();
});
document.addEventListener('click', e => {
  const t = e.target;
  if (!t.closest) return;
  if (t.closest('#b-lock-fsv')) {
    if (!lockFsv.alterna()) chiudiEditor();
    ridisegnaInstallatore(); return;
  }
  const m = t.closest('[data-fsv-mod]');
  if (m && !m.disabled) {
    const r = trovaFsv(m.dataset.fsvMod); if (!r) return;
    chiudiEditor(); S.fsvMod = r.id; S.fsvVal = r.n == null ? '' : String(r.n);
    lockFsv.arma(); ridisegnaInstallatore(); return;
  }
  if (t.closest('[data-fsv-conf]')) confermaFsv();
});
async function confermaFsv() {
  const r = trovaFsv(S.fsvMod); if (!r || S.fsvOcc) return;
  const nuovo = numero(S.fsvVal);
  const err = m => erroreEditor('fsv', m);
  if (S.fsvVal === '' || !Number.isFinite(nuovo)) return err('Scrivi o scegli un valore.');
  if (nuovo !== Math.round(nuovo)) return err('Queste impostazioni vanno a numeri interi.');
  if (nuovo === r.n) return err('È già a questo valore.');
  if (!r.opzioni && (nuovo < r.lo || nuovo > r.hi)) return err(`Fuori dai limiti del manuale (${r.limiti}).`);
  const opz = r.opzioni && r.opzioni.find(o => Number(o[0]) === nuovo);
  const descr = opz ? `${opz[1]} · ${nuovo}` : `${nuovo} ${r.unita}`.trim();
  if (!confermato(`Stai per cambiare un'impostazione installatore della pompa di calore.\n\n${r.id} · ${r.nome}\nOra: ${r.v}\nNuovo: ${descr}\n\nUn valore sbagliato può far lavorare male la pompa. Confermi?`)) return;
  inviaOp('fsv', '/api/fsv', {codice: r.id, valore: nuovo}, `${r.id}: modifica inviata, `
    + `aspetto che la pompa la confermi`, () => { S.fsvMod = null; }, 'Modifica non riuscita', 'la modifica è partita, controlla la cronologia');
}
// invio di un cambio alla pompa (FSV, regolazione, boost): k = prefisso dello stato in S (fsv/reg/boost: Occ = in corso, Err = messaggio)
async function inviaOp(k, url, corpo, okMsg, fine, erroreDef, partito) {
  S[`${k}Occ`] = true; S[`${k}Err`] = ''; ridisegnaInstallatore();
  try {
    const x = await inviaPost(url, corpo);
    if (x.ok) { toast(okMsg); fine(); carica(); }
    else { S[`${k}Err`] = x.errore || erroreDef; toast(erroreDef, true); }
  } catch { S[`${k}Err`] = `Il pannello non risponde: non so se ${partito}.`; toast('Il pannello non risponde', true); }
  S[`${k}Occ`] = false; lockFsv.arma(); ridisegnaInstallatore();
}
// ---- regolazioni: temperatura e modo dell'acqua calda, modo della pompa (stesso lucchetto degli FSV) ----
function trovaReg(cosa) { return S.dati && S.dati.regolazioni ? S.dati.regolazioni[cosa] : null; }
function editorReg(r) {
  const opz = r.opzioni && r.opzioni.find(o => String(o[0]) === String(S.regVal));
  const nome = `Nuovo valore: ${esc(r.nome)}`;
  const campo = r.opzioni ? campoScelta('reg', nome, r.opzioni.map(o => [o[0], esc(o[1])])) : campoNumero('reg', nome, r.unita, r.lo, r.hi);
  const note = noteEditor([r.lo != null && `Limiti della pompa: da ${r.lo} a ${r.hi} ${esc(r.unita)}`]) + (opz && opz[2] ? boxAvviso('Attenzione', esc(opz[2])) : '') +
    noteEditor([`Il comando parte dal pannello alla pompa tramite ${esc(S.dati.fonte.nome)}. Poi va riletto: finché la pompa non lo conferma, la riga dice «in attesa».`]);
  return editor('reg', `Modifica · ${esc(r.nome)}`, [['Ora', `<b>${esc(r.testo)}</b>`], ['Nuovo valore', `<span>${campo}</span>`]], note, 'Cambia nella pompa');
}
function rigaReg(r) {
  if (!r) return '';
  const sbl = lockFsv.aperto();
  const attesa = r.attesa ? `<small class="nota-r in-attesa">in attesa: richiesto ${esc(r.attesa.dopo)} alle ${esc(hhmm(r.attesa.ts))}, la pompa non l’ha ancora confermato.</small>` : '';
  const matita = r.modificabile && !S.fuori ? bottoneMatita(`data-reg-mod="${esc(r.cosa)}"`, sbl, S.regOcc, `Modifica: ${esc(r.nome)}`, 'Modifica') : '';
  return dato(r.attesa ? 'en' : 'no', esc(r.nome), `<span class="val-c">${esc(r.testo)}</span>${attesa}`, matita) + (sbl && S.regMod === r.cosa ? editorReg(r) : '');
}
function cardRegolazioni(d) {
  const g = d.regolazioni; if (!g) return '';
  const sbl = lockFsv.aperto();
  const lock = S.fuori ? '' : `<span class="ch-b"><button type="button" class="sec piccolo ${sbl ? 'sbloccato' : ''}" `
    + `id="b-lock-fsv" ${S.dati.fonte.comanda ? '' : 'disabled'}>${sbl ? 'Modifiche sbloccate · Blocca' : 'Sblocca modifiche'}</button></span>`;
  const testo = !S.dati.fonte.comanda ? `Qui sotto i valori della pompa. Con ${esc(S.dati.fonte.nome)} per ora non si possono cambiare.`
    : S.fuori ? 'Qui sotto i valori attuali della pompa.'
    : `Per cambiare un valore (qui sotto o negli FSV): «Sblocca modifiche» (restano sbloccate 30 secondi dall’ultima azione), la matita ✎, il nuovo valore e la conferma. `
      + `La pompa deve poi comunicare il valore nuovo: ${esc(S.dati.fonte.nome)} può metterci un po’, e finché non lo fa la riga dice «in attesa».`;
  const soloLettura = S.fuori ? boxAvviso('Sola lettura', 'Sei collegato da internet: le modifiche (FSV, acqua calda, Boost, modo della pompa) si fanno solo aprendo il pannello dal tunnel SSH.') : '';
  return `<article class="card dev"><div class="ch"><h2>Regolazioni</h2>${lock}</div>
    <p class="nota-sez">${testo}</p></article>${soloLettura}
    <article class="card dev"><div class="ch"><h2>Acqua calda</h2></div>${rigaReg(g.acs_setpoint)}${rigaReg(g.acs_modo)}${rigaBoost(d.boost)}</article>
    <article class="card dev"><div class="ch"><h2>Pompa</h2></div>${rigaReg(g.pompa_modo)}<p class="nota-sez">Il modo «Riscaldamento» è quello giusto d’inverno; `
      + `«Raffrescamento» serve d’estate.</p></article>`;
}
async function confermaReg() {
  const r = trovaReg(S.regMod); if (!r || S.regOcc) return;
  const err = m => erroreEditor('reg', m);
  let valore = S.regVal, descr, nota = '';
  if (r.opzioni) {
    const o = r.opzioni.find(x => String(x[0]) === String(valore)); if (!o) return err('Scegli un valore.');
    descr = o[1]; nota = o[2] || '';
    if (String(o[0]) === String(r.valore)) return err('È già a questo valore.');
  } else {
    const n = numero(valore);
    if (valore === '' || !Number.isFinite(n)) return err('Scrivi un valore.');
    if (n !== Math.round(n)) return err('La temperatura va a gradi interi.');
    if (n < r.lo || n > r.hi) return err(`Fuori dai limiti della pompa (da ${r.lo} a ${r.hi} ${r.unita}).`);
    if (n === Number(r.valore)) return err('È già a questo valore.');
    valore = n; descr = `${n} ${r.unita}`;
  }
  if (!confermato(`Stai per cambiare una regolazione della pompa di calore.\n\n${r.nome}\nOra: ${r.testo}\nNuovo: ${descr}\n${nota ? `\n${nota}\n` : ''}\nConfermi?`)) return;
  inviaOp('reg', '/api/regolazioni', {cosa: r.cosa, valore}, `${r.nome}: comando inviato, `
    + `aspetto che la pompa lo confermi`, () => { S.regMod = null; }, 'Comando non riuscito', 'il comando è partito, controlla più tardi');
}
document.addEventListener('click', e => {
  const t = e.target; if (!t.closest) return;
  const m = t.closest('[data-reg-mod]');
  if (m && !m.disabled) {
    const r = trovaReg(m.dataset.regMod); if (!r) return;
    chiudiEditor(); S.regMod = r.cosa;
    S.regVal = String(r.valore ?? '');
    lockFsv.arma(); ridisegnaInstallatore(); return;
  }
  if (t.closest('[data-reg-conf]')) confermaReg();
});
document.addEventListener('click', e => {
  const k = e.target.closest && EDITOR.find(x => e.target.closest(`[data-${x}-annulla]`)); if (!k) return;
  chiudiUno(k); lockFsv.arma(); ridisegnaInstallatore();
});
// il campo del valore nuovo (FSV, regolazione, boost): si tiene nello stato S mentre lo scrivi
for (const ev of ['input', 'change']) document.addEventListener(ev, e => {
  const t = e.target, k = t.matches && EDITOR.find(x => t.matches(`[data-${x}-val]`)); if (!k) return;
  S[`${k}Val`] = t.value; S[`${k}Err`] = ''; lockFsv.arma();
  if (k === 'reg' && ev === 'change' && t.tagName === 'SELECT') ridisegnaInstallatore();
});
// ---- Boost acqua calda (setpoint più alto + modo «forzato»; a fine boost si rimette tutto com'era) ----
function tastoBoost(attr, segno, aria, titolo) {
  if (S.fuori) return '';
  const si = lockFsv.aperto() && !S.boostOcc;
  return `<button type="button" class="matita" ${attr} ${si ? '' : 'disabled'} title="${lockFsv.aperto() ? titolo : 'Prima sblocca le modifiche'}" aria-label="${aria}">${segno}</button>`;
}
const gradiVirgola = v => (Math.round(v * 10) / 10).toString().replace('.', ',');
function boostAttivo(b) {
  const ora_ = b.temperatura != null ? ` · ora ${gradiVirgola(b.temperatura)} °C` : '';
  const fine = `finisce quando l’acqua arriva all’obiettivo, al più tardi alle ${esc(hhmm(b.scade))}; poi torna a ${esc(String(b.sp_prima))} °C e al modo di prima.`;
  return dato('en', 'Boost', `<span class="val-c">attivo · obiettivo ${b.obiettivo} °C${ora_}</span>`
    + `<small class="nota-r">${fine}</small>`, tastoBoost('data-boost-ferma', '■', 'Ferma il boost', 'Ferma il boost'))
    + (b.errore ? boxAvviso('Problema', esc(b.errore), 'errore') : '') + (S.boostErr ? boxAvviso('Da controllare', esc(S.boostErr), 'errore') : '');
}
function rigaBoost(b) {
  if (!b) return '';
  if (b.attivo) return boostAttivo(b);
  const riga_ = dato('no', 'Boost', '<span class="val-c">spento</span>', tastoBoost('data-boost-apri', '⚡', 'Avvia un boost', 'Avvia un boost'));
  if (!(lockFsv.aperto() && S.boostMod)) return riga_;
  const nota = `Il pannello alza il setpoint a questo valore e mette il modo «Forzato». Finito il boost (acqua arrivata all’obiettivo, o dopo ${b.massimo_min} minuti al massimo) `
    + 'rimette il modo e il setpoint di adesso. Il ripristino riparte anche se il pannello si riavvia.';
  const campo = `<span>${campoNumero('boost', 'Temperatura obiettivo del boost', '°C')}</span>`;
  return riga_ + editor('boost', 'Boost acqua calda', [['Temperatura obiettivo', campo]], noteEditor([nota]), 'Avvia il boost');
}
const inviaBoost = (corpo, okMsg) => inviaOp('boost', '/api/boost', corpo, okMsg, () => { S.boostMod = null; }, 'Comando non riuscito', 'il comando è partito, controlla più tardi');
document.addEventListener('click', e => {
  const t = e.target; if (!t.closest) return;
  const b = S.dati && S.dati.boost;
  if (t.closest('[data-boost-apri]')) {
    chiudiEditor(); S.boostMod = true;
    S.boostVal = String(b && b.predefinito != null ? b.predefinito : 50); lockFsv.arma(); ridisegnaInstallatore(); return;
  }
  if (t.closest('[data-boost-conf]')) {
    const n = numero(S.boostVal);
    if (S.boostVal === '' || !Number.isFinite(n) || n !== Math.round(n)) return erroreEditor('boost', 'Scrivi una temperatura a gradi interi.');
    if (!confermato(`Stai per avviare un BOOST dell’acqua calda.\n\nObiettivo: ${n} °C\nModo: Forzato (poi torna a quello di prima)\n\nConfermi?`)) return;
    inviaBoost({azione: 'avvia', obiettivo: n}, 'Boost avviato: la pompa lo conferma tra poco');
    return;
  }
  if (t.closest('[data-boost-ferma]')) {
    if (!confermato('Fermo il boost e rimetto modo e setpoint di prima?')) return;
    inviaBoost({azione: 'ferma'}, 'Boost fermato: rimetto le impostazioni di prima');
  }
});
function disegnaDispositivi(d) {
  const box = $('#dsp'); if (!box) return;
  if (S.sub === 'installatore') {
    // si sta scrivendo un valore
    if ((S.fsvMod || S.regMod || S.boostMod) && box.contains(document.activeElement)
      && document.activeElement.matches && document.activeElement.matches('[data-fsv-val],[data-reg-val],[data-boost-val]')) return;
    const h2 = tabsDisp() + disegnaInstallatore(d);
    if (box.dataset.h !== h2) { box.dataset.h = h2; box.innerHTML = h2; }
    return;
  }
  const sto = d.storico, ini = sto.iniziale.length ? Math.min(...sto.iniziale.map(e => e.ts)) : null;
  const righe = perGiorno(sto.cambi, e => voce({cl: 'c-acs', prima: `<time>${hhmm(e.ts)}</time>`, titolo: `${esc(e.dispositivo)} · ${esc(e.cosa)}`, sotto: `${esc(e.prima)} → ${esc(e.dopo)}`}))
    || `<div class="vuoto">Nessun cambio di versione da quando il pannello osserva${ini ? ` (dal ${esc(dataLunga(ini))})` : ''}.</div>`;
  const inizio = sto.iniziale.length ? `<details class="iniz">`
    + `<summary>Versioni viste alla prima lettura (${esc(dataLunga(ini))})</summary>${sto.iniziale.map(e => dato('no', `${esc(e.dispositivo)} · ${esc(e.cosa)}`, esc(e.valore))).join('')}</details>` : '';
  const h = `${tabsDisp()}<div class="dev-griglia">${d.schede.map(s => schedaDisp(s, d)).join('')}</div>
    ${cardComandi(d.comandi)}
    ${riquadro('versioni', 'Storico delle versioni', `<p class="nota-sez">Il pannello segna ogni volta che cambia una versione (per esempio quando la pompa si aggiorna). `
      + `Le date partono da quando il pannello ha iniziato a guardare.</p>${righe}${inizio}`, 'dev')}`;
  if (box.dataset.h !== h) { box.dataset.h = h; box.innerHTML = h; }
}
const PER_PAG = 5;
function cardComandi(lista) {
  if (!lista || !lista.length) return '';
  const righe = elencoAPagine(lista, 'pagCmd', PER_PAG, c => voce({cl: `c-${String(c.esito).startsWith('non') ? 'bad' : 'ok'}`, prima: `<time>${hhmm(c.ts)}</time>`,
    titolo: `${esc(c.cosa)} · ${c.testo ? esc(c.testo) : c.acceso ? 'acceso' : 'spento'}`, sotto: `da ${esc(c.ip)} · ${esc(c.esito)}`}));
  return riquadro('comandi', 'Comandi dati dal pannello', righe, 'dev');
}

const erroreCampo = c => `<small class="err" data-e="${c.chiave}"></small>`;
function controllo(c) {
  const id = idCampo(c);
  let ctl;
  if (c.tipo === 'bool') ctl = `<label class="sw"><input type="checkbox" id="${id}" data-k="${c.chiave}" ${c.valore ? 'checked' : ''}><span></span></label>`;
  else if (c.tipo === 'scelta') ctl = `<select id="${id}" data-k="${c.chiave}">${
    c.opzioni.map(([v, t]) => `<option value="${esc(v)}" ${v === c.valore ? 'selected' : ''}>${esc(t)}</option>`).join('')}</select>`;
  else if (c.tipo === 'segreto') ctl = `<input type="password" id="${id}" data-k="${c.chiave}" autocomplete="new-password" placeholder="${c.impostato ? '•••••• impostato' : 'non impostato'}">`;
  else if (c.tipo === 'lungo') ctl = `<textarea id="${id}" data-k="${c.chiave}" rows="${Math.min(7, Math.max(2, String(c.valore).split('\n').length + 1))}" `
    + `spellcheck="false">${esc(c.valore)}</textarea>`;
  else if (c.tipo === 'int' || c.tipo === 'float') ctl = `<input type="text" inputmode="decimal" id="${id}" data-k="${c.chiave}" value="${esc(String(c.valore).replace('.', ','))}">`;
  else ctl = `<input type="${c.tipo === 'ora' ? 'time' : 'text'}" id="${id}" data-k="${c.chiave}" value="${esc(c.valore)}" `
    + `class="${/_id$/.test(c.chiave) ? 'mono' : ''}" autocapitalize="none" autocorrect="off" spellcheck="false">`;
  return ctl;
}
function campoHtml(c) {
  const h = c.aiuto ? `<small class="aiuto">${esc(c.aiuto)}</small>` : '';
  const corto = ['bool', 'scelta', 'int', 'float', 'ora'].includes(c.tipo);
  return `<div class="campo ${corto ? 'in' : 'lg'}"><label for="${idCampo(c)}">${esc(c.et)}</label>${controllo(c)}${h}${erroreCampo(c)}</div>`;
}
// Righe delle impostazioni degli Avvisi, come quelle del Registro: barretta colorata, titolo, spiegazione, controlli a destra
const campoSolo = c => `<span class="campo in cs">${controllo(c)}${erroreCampo(c)}</span>`;
const rigaImp = (colore, titolo, sotto, stato, az, attr) => voce({cl: `imp c-${colore}`, titolo, sotto, stato, az, attr});
const campiPer = (d, ...chiavi) => chiavi.map(k => d.sezioni.flatMap(s => s.campi).find(c => c.chiave === k));
// [colore, parola] dello stato di un collegamento
function statoTelegram(t) { return !t.abilitato ? ['no', 'Spento'] : t.problema || t.messaggio ? ['bad', 'Da controllare'] : ['ok', 'Attivo']; }
const statoNetatmo = n => !n.configurato ? ['no', 'Non configurato'] : n.messaggio ? ['bad', 'Problema'] : ['ok', 'OK'];
function canaliHtml(d) {
  const t = d.stato.telegram, [abilita] = campiPer(d, 'telegram.abilitato');
  const [colore, stato] = statoTelegram(t), guasto = colore === 'bad';
  const sotto = guasto ? esc(t.problema || t.messaggio) : t.ultimo_ok ? `Ultimo avviso ${fa(t.ultimo_ok)}.` : 'Nessun avviso ancora.';
  return `<article class="card"><div class="ch"><h2>Canali</h2></div>
    ${rigaImp(colore, 'Telegram', punto(sotto), stato, `<button type="button" class="sec piccolo" id="b-prova" title="Usa i valori già salvati: salva prima.">Prova</button>${campoSolo(abilita)}`)}
    ${rigaImp('no', 'Questo dispositivo', 'Si attiva dispositivo per dispositivo.', 'Spento',
      '<button type="button" class="sec piccolo" id="b-push">Attiva</button><button type="button" class="sec piccolo" id="b-push-prova" hidden>Prova</button>',
      'id="riga-push"')}</article>`;
}
function consegnaHtml(d) {
  const campo = k => campiPer(d, `avvisi.${k}`)[0], notte = k => campo(`silenzio_notturno.${k}`);
  return riquadro('consegna', 'Consegna', `<p class="nota-sez">Valgono per Telegram e per le notifiche.</p>
    ${rigaImp('acs', 'Silenzio notturno', 'Di notte gli avvisi arrivano senza suoneria.', '', `${campoSolo(notte('attivo'))}dalle ${campoSolo(notte('da'))} alle ${campoSolo(notte('a'))}`)}
    ${rigaImp('acs', 'Promemoria', 'Se un’anomalia resta aperta, si ripete ogni tot ore. 0 = mai.', '', `${campoSolo(campo('promemoria_ore'))}ore`)}
    ${rigaImp('acs', 'Limite all’ora', 'Oltre questo numero alcuni avvisi saltano e te lo dico.', '', campoSolo(campo('max_messaggi_ora')))}
    ${rigaImp('acs', 'Riepilogo del mattino', 'Ogni giorno, come è andato ieri.', '', `${campoSolo(campo('riepilogo_mattina.attivo'))}alle ${campoSolo(campo('riepilogo_mattina.ora'))}`)}
    <div class="lista-allarmi altre"><details class="allarme"><summary><span class="t">Altre opzioni</span><span class="d">Errori gravi e riepilogo della notte.</span></summary>
      <div class="campi">${[notte('anche_errori'), notte('oscillazione_gradi')].map(campoHtml).join('')}</div></details></div>`);
}

// Riquadri collassabili: lo stato aperto/chiuso si ricorda per ogni riquadro (per il primo di ogni tab, aperto di partenza)
const IMP_APERTI = {stato: true};   // aperti di partenza: lì si vede se qualcosa non va
const impAperti = () => ({...IMP_APERTI, ...ls.get('imp_aperti', {})});
const impRicorda = (id, aperto) => ls.set('imp_aperti', {...impAperti(), [id]: aperto});
// riquadro che si chiude: parte chiuso e ricorda cosa apri. La testata puo' essere piu' di un titolo
function pieghevole(id, testata, corpo, classe) {
  const m = impAperti(), ap = id in m ? m[id] : false;
  return `<details class="card ${classe} riq" data-id="${id}" ${ap ? 'open' : ''}><summary>${testata}</summary><div class="riq-c">${corpo}</div></details>`;
}
const riquadro = (id, titolo, corpo, classe = 'imp') => pieghevole(id, `<h2>${esc(titolo)}</h2>`, corpo, classe);
document.addEventListener('toggle', e => { const t = e.target;
  if (t.classList && t.classList.contains('riq') && t.dataset.id) {
  const m = impAperti();
  if (t.open !== (t.dataset.id in m ? m[t.dataset.id] : false)) impRicorda(t.dataset.id, t.open);
  } }, true);
// mostra un campo (per esempio con un errore): apre i riquadri che lo contengono e passa al tab giusto
function mostraCampo(el) {
  let n = el; while ((n = n.closest && n.closest('details'))) { n.open = true; n = n.parentElement; }
  const g = el.closest('.imp-tab'); if (g && g.hidden) location.hash = `#/impostazioni${g.dataset.t === 'stato' ? '' : `/${g.dataset.t}`}`;
}
// riga che si apre: la testata è una riga come quelle degli Avvisi; aperto/chiuso si ricorda
const rigaApri = (id, titolo, corpo, colore = 'acs', stato) =>
  `<details class="riq riga-a" data-id="${id}" ${impAperti()[id] ? 'open' : ''}><summary>${rigaImp(colore, esc(titolo), undefined, stato)}</summary><div class="riq-c">${corpo}</div></details>`;
const scheda = (titolo, righe, tasto = '') => `<article class="card"><div class="ch"><h2>${titolo}</h2>${tasto}</div>${righe}</article>`;
// ---------- Impostazioni > Integrazioni (plugin) ----------
const PLG_STATO = {attivo: ['ok', 'Attivo'], spento: ['no', 'Spento'], errore: ['bad', 'Errore']};
const statoPlugin = p => PLG_STATO[p.stato] || ['no', esc(p.stato)];
function pluginRighe(p) {
  const base = p.base || location.origin;      // l'indirizzo pubblico, se è scritto in config.json
  const rotte = p.rotte.map(r => `<span class="cv"><span class="val-c">${esc(base + r)}</span>`
    + `<button type="button" class="copia" data-copia="${esc(base + r)}" aria-label="Copia l'indirizzo">Copia</button></span>`).join('<br>');
  return [
    p.messaggio ? riga('Stato', esc(p.messaggio)) : '',
    p.errore ? boxAvviso('Problema', esc(p.errore), 'errore') : '',
    riga('File', `<span>${esc(p.file)}${SEP}<small class="mut">${p.versione ? `versione ${esc(p.versione)}${SEP}` : ''}${esc(p.sha)}</small></span>`),
    p.rotte.length ? riga('Indirizzi pubblici', rotte) : '',
    p.rotte.length ? riga('Richieste', `<span>${num(p.richieste, 0)}${SEP}<small class="mut">ultima ${fa(p.ultima)}</small></span>`) : '',
  ].join('');
}
function pluginRiquadro(s) {
  const p = s.plugin;
  return rigaApri(`s-${s.id}`, s.titolo, `${s.nota ? `<p class="nota-sez">${esc(s.nota)}</p>` : ''}<div class="righe plg">${pluginRighe(p)}</div>
      ${s.campi.length ? `<div class="campi">${s.campi.map(campoHtml).join('')}</div>` : ''}`, ...statoPlugin(p));
}
// Stato e contatore dei plugin si aggiornano da soli (ogni 5 s, solo se guardi la scheda Integrazioni): si rifanno le righe e il badge,
// mai i campi, cosi' quello che stai scrivendo e le righe aperti restano com'erano.
let plgOccupato = false;
async function plgAggiorna() {
  if (plgOccupato || document.hidden || S.pagina !== 'impostazioni' || S.sub !== 'integrazioni') return;
  plgOccupato = true;
  try {
    const r = await leggiJson('/api/plugin/stato');      // solo i plugin, non tutte le impostazioni
    if (!r || !r.ok || S.sub !== 'integrazioni') return;
    const d = await r.json();
    d.sezioni.filter(x => x.tab === 'integrazioni' && x.plugin).forEach(x => {
      const det = document.querySelector(`#imp details.riq[data-id="s-${x.id}"]`); if (!det) return;
      const righe = det.querySelector('.righe.plg'), testa = det.querySelector('summary .voce'), sel = window.getSelection && window.getSelection();
      if (righe && !(sel && !sel.isCollapsed && righe.contains(sel.anchorNode))) {      // non toccare un testo che stai selezionando
        const nuovo = pluginRighe(x.plugin);
        if (righe.innerHTML !== nuovo) righe.innerHTML = nuovo;
      }
      const [colore, stato] = statoPlugin(x.plugin);
      testa.className = `voce imp c-${colore}`; testa.querySelector('em').innerHTML = stato;
    });
  } catch { /* al prossimo giro */ } finally { plgOccupato = false; }
}
setInterval(plgAggiorna, 5000);
function pluginTab(d) {
  const lista = d.sezioni.filter(s => s.tab === 'integrazioni');
  return scheda('Integrazioni', `<p class="nota-sez">Le integrazioni sono file nella cartella <code>plugin</code>, accanto a <code>pdc_pannello.py</code>: `
    + `si aggiungono e si aggiornano senza toccare il pannello.
      Un plugin nuovo parte spento; un errore dentro un plugin non ferma mai il pannello. `
      + `Dopo aver cambiato un file premi «Ricarica i plugin».${lista.length ? '' : '<br><b>Nessun plugin trovato.</b>'}</p>${lista.map(pluginRiquadro).join('')}`,
  '<button type="button" class="sec piccolo" id="plg-ricarica">Ricarica i plugin</button>');
}
// Notifiche push di questo dispositivo (a mostrarle pensa sw.js). Il permesso va chiesto subito nel tocco: chiave e iscrizione si preparano prima.
const PUSH = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;   // su iPhone solo dalla Home
const daBase64 = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
let swPush = null, iscrizione = null, chiavePush = '';
function mostraPush() {
  const b = $('#b-push'); if (!b) return;
  b.textContent = iscrizione ? 'Disattiva' : 'Attiva';
  $('#b-push-prova').hidden = !iscrizione;
  const r = $('#riga-push'); r.classList.toggle('c-ok', !!iscrizione); r.classList.toggle('c-no', !iscrizione); r.querySelector('em').textContent = iscrizione ? 'Attivo' : 'Spento';
}
async function preparaPush() {
  mostraPush();
  if (!PUSH || chiavePush) return;
  try {
    await navigator.serviceWorker.register('/sw.js');
    swPush = await navigator.serviceWorker.ready;
    iscrizione = Notification.permission === 'granted' ? await swPush.pushManager.getSubscription() : null;
    const r = await leggiJson('/api/push/chiave'); if (!r) return;
    chiavePush = (await r.json()).chiave || '';
  } catch { /* senza service worker il tasto spiega cosa fare al tocco */ }
  mostraPush();
}
async function cambiaPush() {
  if (!PUSH) return toast('Su iPhone le notifiche funzionano solo dal pannello aggiunto alla Home: Condividi → Aggiungi alla schermata Home', true);
  if (!swPush || !chiavePush) return toast('Le notifiche non sono disponibili: ricarica la pagina', true);
  let r;
  if (iscrizione) {
    r = await inviaPost('/api/push/togli', {endpoint: iscrizione.endpoint});
    await iscrizione.unsubscribe(); iscrizione = null;
  } else {
    if (await Notification.requestPermission() !== 'granted') return toast('Notifiche non permesse: si cambiano nelle impostazioni del dispositivo', true);
    const nuova = await swPush.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: daBase64(chiavePush)});
    r = await inviaPost('/api/push/iscrivi', nuova.toJSON());
    if (r.ok) iscrizione = nuova; else await nuova.unsubscribe();
  }
  toast(r.messaggio, !r.ok);
  mostraPush();
}
const campoTesto = (id, et, tipo, extra = '') => `<div class="campo lg"><label for="${id}">${et}</label><input id="${id}" type="${tipo}" ${extra}></div>`;
function formPassword(utente, minimo) {
  return `<div class="campi">
      ${campoTesto('p-ut', 'Utente', 'text', `autocomplete="username" value="${esc(utente || '')}" autocapitalize="none"`)}
      ${campoTesto('p-at', 'Password attuale', 'password', 'autocomplete="current-password"')}
      ${campoTesto('p-nu', `Nuova password (almeno ${minimo} caratteri)`, 'password', 'autocomplete="new-password"')}</div>
      <div class="azioni"><button type="button" class="sec" id="b-pw">Cambia password</button><small class="msg" id="pw-msg"></small></div>`;
}
const NOTA_RESET = 'Cancella <b>tutti i dati raccolti</b> (storico, grafici, anomalie) e riparte da zero. Restano le impostazioni, la password e i collegamenti.<br>'
  + 'Prima di cancellare il pannello fa una <b>copia di sicurezza</b> nella cartella dei backup (<code>prima-del-reset-…db</code>); se la copia non riesce, non cancella niente. '
  + 'Si rimette con <code>python pdc_pannello.py ripristina</code>.';
function formReset() {
  return `<p class="nota-sez">${NOTA_RESET}</p>
        <div class="azioni"><button type="button" class="sec pericolo" id="rst-apri">Azzera il database…</button></div>
        <div id="rst-form" hidden><div class="campi">
          ${campoTesto('rst-parola', 'Per confermare scrivi RESETTA', 'text', 'autocomplete="off" autocapitalize="characters"')}
          ${campoTesto('rst-pw', 'La tua password', 'password', 'autocomplete="current-password"')}</div>
          <div class="azioni"><button type="button" class="pericolo" id="rst-vai">Sì, cancella tutto</button><button type="button" class="sec" id="rst-annulla">Annulla</button>`
      + `<small class="msg" id="rst-msg"></small></div></div>`;
}
// i riquadri delle sezioni di una scheda; fai = come si disegna il riquadro
function sezioniTab(d, tab, fai = rigaApri) {
  const stati = {telegram: statoTelegram(d.stato.telegram), netatmo: statoNetatmo(d.stato.netatmo)};
  const corpo = s => `${s.nota ? `<p class="nota-sez">${esc(s.nota)}</p>` : ''}
      <div class="campi">${s.campi.map(campoHtml).join('')}</div>
      ${s.id === 'stazione' ? `<p class="nota-sez" id="stz-st">${esc(d.stato.stazione || '')}</p>` : ''}`;
  return d.sezioni.filter(s => s.tab === tab && !s.propria).map(s => fai(`s-${s.id}`, s.titolo, corpo(s), ...(stati[s.id] || []))).join('');
}
function allarmiHtml(d) {
  const righe = d.allarmi.map(a => `
    <details class="allarme"><summary><span class="t">${esc(a.titolo)}</span><span class="d">${esc(a.descrizione)}</span></summary>
      <div class="campi">${[...a.campi, ...campiPer(d, ...a.soglie)].map(campoHtml).join('')}</div></details>`).join('');
  return `<p class="nota-sez">Tocca un avviso per cambiarne le soglie o spegnerlo. Valgono per Telegram e per le notifiche.</p><div class="lista-allarmi">${righe}</div>`;
}
const tastoTesta = (id, testo) => `<button type="button" class="sec piccolo" id="${id}">${testo}</button>`;
function paginaImpostazioni(d) {
  const tab = (nome, corpo, nascosta = true) => `<div class="imp-tab" data-t="${nome}"${nascosta ? ' hidden' : ''}>${corpo}</div>`;
  return [
    tab('stato', `<article class="card" id="agg"><div class="ch"><h2>Aggiornamento</h2>${tastoTesta('agg-ricontrolla', 'Controlla')}</div>`
      + `<div id="agg-corpo" class="agg-corpo">Controllo…</div></article>
      ${riquadro('stato', 'Stato', `<div class="righe" id="imp-stato">${statoImpostazioni(d.stato)}</div><div class="azioni-t">${tastoTesta('b-agg', 'Aggiorna')}</div>`)}`, false),
    tab('collegamenti', scheda('Collegamenti', sezioniTab(d, 'collegamenti'))),
    tab('avvisi', `${canaliHtml(d)}${riquadro('allarmi', 'Quando avvisarti', allarmiHtml(d))}${consegnaHtml(d)}${sezioniTab(d, 'avvisi', (id, titolo, corpo) => riquadro(id, titolo, corpo))}`),
    tab('integrazioni', pluginTab(d)),
    tab('accesso', scheda('Accesso', rigaApri('password', 'Utente e password', formPassword(d.utente, d.password_min)) + sezioniTab(d, 'accesso'))),
    tab('dati', scheda('Dati', sezioniTab(d, 'dati') + rigaApri('reset', 'Azzera il database', formReset(), 'bad'))),
    '<div class="barra-salva" id="barra" hidden><span id="barra-t">Modifiche non salvate</span>'
      + '<button type="button" class="sec" id="b-annulla">Annulla</button><button type="button" id="b-salva">Salva</button></div>',
  ].join('');
}
function disegnaImpostazioni(d) {
  const box = $('#imp'); if (!box) return;
  const stato_ = $('#imp-stato'); if (stato_) stato_.innerHTML = statoImpostazioni(d.stato);
  const stazione = $('#stz-st'); if (stazione) stazione.textContent = d.stato.stazione || '';   // riga di stato della stazione meteo vicina
  if (box.dataset.pronto && (S.sporco || !S.ricarica)) return;            // non cancellare quello che stai scrivendo
  S.ricarica = false; box.dataset.pronto = '1';
  box.innerHTML = paginaImpostazioni(d);
  S.mod = {}; S.sporco = false;
  preparaPush();
  vistaImp();
  aggCarica();
}

function segnaModifica(e) {
  const k = e.target.dataset && e.target.dataset.k; if (!k) return;
  S.mod[k] = e.target.type === 'checkbox' ? e.target.checked : e.target.value;
  S.sporco = true; $('#barra').hidden = false;
  const er = document.querySelector(`[data-e="${k}"]`); if (er) er.textContent = '';
}
// ---------- Aggiornamento a caldo ----------
function aggiornamentoHtml(a) {
  const cosa = (a.parti || []).map(p => esc(p.titolo)).join(', ');
  if (a.stato === 'applicabile') {
    return `<p class="agg-ok"><b>È pronta la versione ${esc(a.versione_disco)}</b> (cambiato: ${cosa}).<br>Si applica subito, <b>senza fermare la raccolta dei dati</b>.</p><div class="azioni">`
      + `<button type="button" id="agg-applica">Applica aggiornamento</button></div>`;
  }
  if (a.stato === 'riavvio') {
    const perche = `${cosa ? `Cambiato: ${cosa}.<br>` : ''}La raccolta dei dati continua finché non riavvii il pannello (da RunWisp: Stop, poi Start).${a.messaggio ? `<br>${esc(a.messaggio)}` : ''}`;
    return boxAvviso(`Per la versione ${esc(a.versione_disco)} serve il riavvio completo`, perche);
  }
  if (a.stato === 'errore') return boxAvviso('Controllo non riuscito', esc(a.messaggio || 'Non riesco a controllare.'));
  return `<p class="agg-ok">Il pannello è aggiornato (versione ${esc(a.versione)}). Quando sostituisci il file, qui compare cosa è cambiato e se si può applicare a caldo.</p>`;
}
async function aggCarica() {
  const box = $('#agg-corpo'); if (!box || box.dataset.occupato) return;
  try {
    const r = await leggiJson('/api/aggiornamento'); if (!r) return;
    box.innerHTML = aggiornamentoHtml(await r.json());
  } catch { box.textContent = 'Non riesco a controllare gli aggiornamenti.'; }
}
setInterval(() => { if (S.pagina === 'impostazioni' && !S.sub && !document.hidden) aggCarica(); }, 20000);
// bottone disattivato mentre lavora; se il pannello non risponde lo dice
async function conBottone(b, lavoro, nonRisponde = 'Server non raggiungibile') {
  b.disabled = true;
  try { await lavoro(); } catch { toast(nonRisponde, true); }
  b.disabled = false;
}
const NON_RISPONDE = 'Il pannello non risponde: riprova fra qualche secondo';
async function aggApplica(b) {
  const box = $('#agg-corpo'); box.dataset.occupato = '1'; b.disabled = true;
  try {
    const r = await inviaPost('/api/aggiornamento/applica', {});
    if (r.ok) { toast(r.messaggio || 'Aggiornato'); setTimeout(() => location.reload(), 900); return; }
    toast(r.messaggio || 'Non è stato possibile aggiornare', true);
  } catch { toast(NON_RISPONDE, true); }
  delete box.dataset.occupato; aggCarica();
}
function resetForm(aperto) {
  const f = $('#rst-form'); if (!f) return;
  f.hidden = !aperto;
  if (!aperto) { $('#rst-parola').value = ''; $('#rst-pw').value = ''; $('#rst-msg').textContent = ''; }
}
async function resetVai(b) {
  const msg = $('#rst-msg'); b.disabled = true; msg.textContent = '';
  try {
    const r = await inviaPost('/api/database/reset', {conferma: $('#rst-parola').value, password: $('#rst-pw').value});
    if (r.ok) { toast(r.messaggio || 'Fatto'); setTimeout(() => location.reload(), 1500); return; }
    msg.textContent = r.messaggio || 'Non è stato possibile.'; toast(msg.textContent, true);
  } catch { toast(NON_RISPONDE, true); }
  b.disabled = false;
}
function mostraErrori(errori) {
  Object.entries(errori).forEach(([k, m]) => { const el = document.querySelector(`[data-e="${k}"]`); if (el) { el.textContent = punto(m); mostraCampo(el); } });
  toast('Controlla i campi in rosso', true);
}
async function salvaImpostazioni() {
  const r = await inviaPost('/api/impostazioni/salva', {modifiche: S.mod});
  document.querySelectorAll('.err').forEach(x => x.textContent = '');
  if (r.errori) return mostraErrori(r.errori);
  if (!r.ok) return toast(r.errore || 'Non salvato', true);
  toast(r.riavvio ? 'Salvato. Gli intervalli nuovi valgono dal prossimo riavvio.' : 'Salvato!');
  S.sporco = false; S.ricarica = true; await carica();
}
async function ricaricaPlugin() {
  const r = await inviaPost('/api/plugin/ricarica', {});
  toast(r.ok ? `Plugin riletti: ${r.plugin}` : 'Non riuscito', !r.ok);
  S.sporco = false; S.ricarica = true; await carica();
}
async function cambiaPassword() {
  const r = await inviaPost('/api/impostazioni/password', {utente: $('#p-ut').value, attuale: $('#p-at').value, nuova: $('#p-nu').value});
  const msg = $('#pw-msg'); msg.textContent = r.messaggio ? punto(r.messaggio) : ''; msg.className = `msg ${r.ok ? 'ok' : 'bad'}`;
  if (r.ok) { $('#p-at').value = ''; $('#p-nu').value = ''; }
}
document.addEventListener('keydown', ev => {
  if ((ev.key !== 'Enter' && ev.key !== ' ') || !ev.target.matches('[role="button"]:not(button)')) return;
  ev.preventDefault();
  ev.target.dispatchEvent(new MouseEvent('click', {bubbles: true}));
});
async function prova(url, corpo) {
  const r = await inviaPost(url, corpo); toast(r.messaggio || 'Fatto', !r.ok);
}
// i tasti della pagina Impostazioni: id -> cosa fa (riceve il tasto)
const TASTI_IMP = {
  'agg-ricontrolla': aggCarica,
  'agg-applica': aggApplica,
  'rst-apri': () => resetForm(true),
  'rst-annulla': () => resetForm(false),
  'rst-vai': resetVai,
  'b-agg': () => { S.ricarica = false; carica(); toast('Stato aggiornato'); },
  'b-annulla': () => { S.sporco = false; S.ricarica = true; disegnaImpostazioni(S.dati); },
  'b-salva': b => conBottone(b, salvaImpostazioni),
  'b-prova': b => conBottone(b, () => prova('/api/impostazioni/telegram-prova', {})),
  'b-push': b => conBottone(b, cambiaPush),
  'b-push-prova': b => conBottone(b, () => prova('/api/push/prova', {endpoint: iscrizione.endpoint})),
  'plg-ricarica': b => conBottone(b, ricaricaPlugin),
  'b-pw': b => conBottone(b, cambiaPassword),
};
async function azioniImpostazioni(e) {
  const fai = Object.hasOwn(TASTI_IMP, e.target.id) && TASTI_IMP[e.target.id];
  if (fai) await fai(e.target);
}

// ---------- dati e tempo reale ----------
function finestra() {
  if (S.pagina === 'impostazioni') return {da: 0, a: 0, live: false};
  if (S.pagina === 'dispositivi' || S.pagina === 'efficienza') return {da: 0, a: 0, live: true};
  if (S.range === 'custom' && S.custom) return {da: S.custom.da, a: S.custom.a, live: false};
  const a = S.fine || ora();   // S.fine: fine della finestra quando ci si e' spostati indietro nel tempo (vuoto = in diretta)
  return {da: a - (S.range === '6h' ? 6 : 24) * 3600, a, live: !S.fine};
}
function urlDati() {
  const w = finestra();
  if (S.pagina === 'impostazioni') return '/api/impostazioni';
  if (S.pagina === 'dispositivi') return '/api/dispositivi';
  if (S.pagina === 'efficienza') return `/api/efficienza?giorni=${RANGE_EFF[S.rangeEff] || 7}${S.confronto ? '&confronta=1' : ''}`;
  if (S.pagina === 'analisi') return `/api/analisi?da=${w.da}&a=${w.a}&n=${Math.max(120, Math.min(400, Math.round(($('#pagina').clientWidth || 800) / 3)))}`;
  return `/api/dashboard?da=${w.da}&a=${w.a}`;
}
// La finestra della Dashboard (6h/24h) si scrive anche in un cookie: cosi' il server puo' mettere i dati giusti dentro la pagina.
function ricordaFinestra() {
  try { document.cookie = `pdc_r=${S.range};path=/;max-age=31536000;samesite=lax${location.protocol === 'https:' ? ';secure' : ''}`; } catch { /* niente */ }
}
// La Dashboard arriva gia' dentro la pagina (blocco #dati0): si disegna subito, senza aspettare il giro dei dati. Solo in diretta e sulla finestra salvata.
function datiIniziali() {
  const el = $('#dati0'); if (!el) return false;
  let d = null; try { d = JSON.parse(el.textContent); } catch { /* niente */ }
  el.remove();
  if (!d || !d.dati || S.pagina !== 'dashboard' || S.fine || d.r !== S.range) return false;
  S.dati = d.dati; S.dpag = 'dashboard'; S.off = S.dati.ora - Math.floor(Date.now() / 1000); S.fetchedAt = Date.now();
  disegna();
  return true;
}
let caricando = false;
async function carica() {
  if (S.pagina === 'changelog') return;  // pagina fissa: niente da caricare
  if (caricando) { S.ripeti = true; return; }
  caricando = true;
  const pag = S.pagina;
  try {
    const r = await leggiJson(urlDati()); if (!r) return;
    // se lo script del pannello e' stato aggiornato mentre la pagina era aperta, si ricarica da sola (una volta sola, per evitare giri a vuoto)
    const nuova = r.headers.get('X-Pdc-Build');
    if (nuova && window.BUILD && nuova !== window.BUILD) {
      let gia = null; try { gia = sessionStorage.getItem('pdc_build'); } catch { /* niente */ }
      if (gia !== nuova) { try { sessionStorage.setItem('pdc_build', nuova); } catch { /* niente */ } location.reload(); return; }
    }
    if (!r.ok) throw new Error(`risposta ${r.status}`);      // errore del server: restano a schermo gli ultimi dati buoni
    const dati = await r.json();
    if (pag !== S.pagina) return;
    S.dati = dati; S.dpag = pag; S.off = S.dati.ora - Math.floor(Date.now() / 1000); S.fetchedAt = Date.now();
    disegna();
  } catch {
    $('#dot').className = 'dot bad'; $('#agg').textContent = 'Server non raggiungibile';
  } finally {
    caricando = false;
    if (S.ripeti) { S.ripeti = false; carica(); }
  }
}
let attesa = null;
const presto = () => { clearTimeout(attesa); attesa = setTimeout(() => { if (!document.hidden && finestra().live) carica(); }, S.pagina === 'dashboard' ? 400 : 3000); };

let flusso = null, ultimoMsg = 0;
// Safari chiude il canale in tempo reale (EventSource) quando la scheda dorme o la rete cambia, e spesso non lo riapre da solo:
// lo si riapre a mano (dopo un errore, al ritorno sulla scheda, quando torna la rete, o se per 45 s non arriva piu' nulla).
function collega() {
  if (!window.EventSource) return;
  if (flusso) { try { flusso.close(); } catch { /* niente */ } flusso = null; }
  const es = new EventSource('/api/flusso');
  flusso = es; ultimoMsg = Date.now();
  const vivo = () => { ultimoMsg = Date.now(); };
  es.addEventListener('ciao', () => { vivo(); S.sse = true; statoDati(); });
  es.addEventListener('ping', vivo);
  es.addEventListener('dati', () => { vivo(); presto(); });
  es.addEventListener('anomalia', () => { vivo(); carica(); });
  es.onerror = () => {
    S.sse = false; statoDati();
    if (es.readyState === 2) setTimeout(() => { if (flusso === es) collega(); }, 3000);  // chiuso del tutto: il browser non riprova
  };
}
function controllaFlusso() {
  if (!window.EventSource) return;
  if (!flusso || flusso.readyState === 2 || Date.now() - ultimoMsg > 45000) collega();
}

// cambio di indirizzo (#/pagina/scheda): pagina nuova, oppure solo un'altra scheda
function cambiaIndirizzo() {
  const [p, sub = ''] = leggiHash();
  if (p in TITOLI && p !== S.pagina) { S.pagina = p; S.sub = sub; mostraPagina(); carica(); return; }
  if (p !== S.pagina || sub === S.sub) return;
  S.sub = sub;
  if (p === 'impostazioni') vistaImp();
  else if (p === 'changelog') vistaChangelog();
  else if (S.dati) { const b = $('#dsp'); if (b) b.dataset.h = ''; disegna(); }
}
// barra dei modi o curva climatica sotto il puntatore: mostra il loro tooltip e torna true
function tooltipSotto(e) {
  const cv = e.target.closest && e.target.closest('#curva svg'); if (!cv) togliTipCurva();
  if (e.target.closest && e.target.closest('#tlw')) tooltipTimeline(e);
  else if (cv) tooltipCurva(e);
  else return false;
  return true;
}
function muoviPunt(e) {
  if (spostaMuovi(e) || zoomaMuovi(e) || dita.size > 1 || tooltipSotto(e)) return;
  const t = $('#tip'); if (t) t.hidden = true;
  if (!muoviCursore(e)) togliCursore();
}
// mouse, dita e trackpad sui grafici
function ascoltaPuntatore() {
  // i movimenti si elaborano una volta per fotogramma (l'ultimo di ogni dito), non a ogni evento: il browser ne manda anche piu' di uno per fotogramma
  const inCoda = new Map();
  document.addEventListener('pointermove', e => {
    if (!inCoda.size) requestAnimationFrame(() => { const l = [...inCoda.values()]; inCoda.clear(); l.forEach(muoviPunt); });
    inCoda.set(e.pointerId, e);
  });
  document.addEventListener('pointerdown', e => { spostaGiu(e); zoomaGiu(e); if (dita.size <= 1 && !tooltipSotto(e)) muoviCursore(e); });
  for (const ev of ['pointerup', 'pointercancel']) document.addEventListener(ev, e => { spostaSu(); zoomaSu(e); });
  document.addEventListener('pointerleave', togliCursore);
  document.addEventListener('wheel', zoomaRuota, {passive: false});
  for (const ev of ['gesturestart', 'gesturechange', 'gestureend']) document.addEventListener(ev, zoomaGesto, {passive: false});
  document.addEventListener('dblclick', e => { if (S.zoom && sulGrafico(e)) { S.zoom = null; disegna(); togliCursore(); } });
}
function ascoltaModuli() {
  document.addEventListener('input', segnaModifica); document.addEventListener('change', segnaModifica);
  document.addEventListener('click', e => {
    if (!(e.target.closest && e.target.closest('#imp') && e.target.tagName === 'BUTTON')) return;
    azioniImpostazioni(e).catch(() => { toast('Server non raggiungibile', true); e.target.disabled = false; });
  });
}
function ridimensiona() {
  if (!S.dati || S.pagina === 'dashboard') return;
  const b = $('#grafici') || $('#eff'); if (b) b.dataset.f = '';
  disegna();
}
// quando ricaricare i dati e tenere vivo il canale in tempo reale
function ascoltaTempo() {
  setInterval(() => { if (!document.hidden && finestra().live) carica(); }, 60000);   // scheda nascosta: niente carico, al ritorno si ricarica da sola (visibilitychange)
  setInterval(statoDati, 15000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { controllaFlusso(); if (finestra().live) carica(); } });
  window.addEventListener('pageshow', controllaFlusso); window.addEventListener('online', controllaFlusso);
  setInterval(controllaFlusso, 10000);
}
function avvia() {
  costruisci();
  mostraPagina();
  window.addEventListener('hashchange', cambiaIndirizzo);
  ascoltaPuntatore();
  ascoltaModuli();
  let rid = null;
  window.addEventListener('resize', () => { clearTimeout(rid); rid = setTimeout(ridimensiona, 250); });
  if (S.range === 'custom' && conPeriodo()) { $('#custom').hidden = false; if (S.custom) { $('#c-da').value = loc(S.custom.da); $('#c-a').value = loc(S.custom.a); } }
  ricordaFinestra();
  if (!datiIniziali()) carica();
  collega();
  ascoltaTempo();
}
avvia();
})();
''',
    'index.html': r'''<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#12100e">
<meta name="color-scheme" content="dark">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="PDC">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/icona.png?v={{icona}}">
<link rel="icon" type="image/png" href="/favicon.png?v={{icona}}">
{{avvio}}
<title>Pompa di calore</title>
<link rel="stylesheet" href="/app.css?v={{build}}">
</head>
<body>
<div id="app"></div>
<noscript>Per usare il pannello serve JavaScript.</noscript>
<script type="application/json" id="dati0">{{dati0}}</script>
<script src="/app.js?v={{build}}"></script>
</body>
</html>
''',
    'login.html': r'''<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#12100e">
<meta name="color-scheme" content="dark">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="PDC">
<link rel="apple-touch-icon" href="/icona.png?v={{icona}}">
<link rel="icon" type="image/png" href="/favicon.png?v={{icona}}">
<title>Accesso · Pompa di calore</title>
<link rel="stylesheet" href="/app.css?v={{build}}">
</head>
<body class="solo">
<form class="accesso" method="post" action="/login" autocomplete="on">
  <img src="/icona.png" alt="" width="72" height="72">
  <h1>Pompa di calore</h1>
  <p class="mut">Accedi per vedere i dati</p>
  <label>Utente<input name="utente" type="text" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" required autofocus></label>
  <label>Password<input name="password" type="password" autocomplete="current-password" required></label>
  <p class="errore">{{errore}}</p>
  <button type="submit">Entra</button>
</form>
</body>
</html>
''',
    'setup.html': r'''<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#12100e">
<link rel="apple-touch-icon" href="/icona.png?v={{icona}}">
<link rel="icon" type="image/png" href="/favicon.png?v={{icona}}">
<title>Prima configurazione · Pompa di calore</title>
<link rel="stylesheet" href="/app.css?v={{build}}">
</head>
<body class="solo">
<div class="accesso">
  <h1>Manca la password</h1>
  <p>Per sicurezza il pannello non mostra nulla finché non scegli utente e password.</p>
  <p>Apri un terminale nella cartella del pannello e lancia:</p>
  <p><code>python pdc_pannello.py imposta-password</code></p>
  <p class="mut">Oppure scrivi <b>utente</b> e <b>password</b> nella sezione <b>accesso</b> di config.json e riavvia il pannello.</p>
</div>
</body>
</html>
''',
    'sw.js': r'''// Service worker: serve solo alle notifiche push (nessuna cache, le pagine vengono sempre dal pannello).
self.addEventListener('push', ev => {
  const d = ev.data ? ev.data.json() : {};
  // il browser vuole una notifica visibile per ogni messaggio ricevuto
  ev.waitUntil(self.registration.showNotification(d.titolo || 'Pannello PdC', {body: d.testo || '', icon: '/icona.png', silent: !!d.muto}));
});

self.addEventListener('notificationclick', ev => {
  ev.notification.close();
  const url = new URL('/#/impostazioni/registro', self.location.origin).href;
  ev.waitUntil((async () => {
    const [aperta] = await self.clients.matchAll({type: 'window'});
    if (aperta) return (await aperta.focus()).navigate(url);
    return self.clients.openWindow(url);
  })());
});
''',
}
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


MANIFEST = {'name': 'Pompa di calore',
 'short_name': 'PDC',
 'start_url': '/',
 'display': 'standalone',
 'background_color': '#12100e',
 'theme_color': '#12100e',
 'lang': 'it',
 'icons': [{'src': '/icona.png', 'sizes': '180x180', 'type': 'image/png'}]}

_GZ_CACHE = {}
TIPI_COMPRIMIBILI = {"text/html", "text/css", "text/javascript", "text/csv", "text/plain", "application/json",
                     "application/manifest+json", "image/svg+xml"}
CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


# --------------------------------------------------------------------------
# Server HTTP
# --------------------------------------------------------------------------


LOGHI_NOMI = ['smarther', 'samsung', 'netatmo', 'bticino']
LOGHI_TIPI = {'svg': 'image/svg+xml', 'png': 'image/png', 'webp': 'image/webp', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg'}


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

# ==========================================================================
# WEB, password, sessioni, blocco anti-tentativi, chi sta chiedendo
# ==========================================================================

# --------------------------------------------------------------------------
# Password, sessioni, blocco anti-tentativi
# --------------------------------------------------------------------------

import ipaddress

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
        with self.db.scrivi() as c:
            c.execute("DELETE FROM sessioni WHERE scade < ?", (int(time.time()),))
            c.execute("INSERT INTO sessioni VALUES(?,?)", (self._h(token), int(time.time() + giorni * 86400)))
        return token

    def valida(self, token):
        if not token:
            return False
        r = self.db.uno("SELECT scade FROM sessioni WHERE h=?", self._h(token))
        return bool(r and r[0] > time.time())

    def elimina_altre(self, token):
        with self.db.scrivi() as c:
            c.execute("DELETE FROM sessioni WHERE h<>?", (self._h(token or ""),))

    def elimina(self, token):
        if not token:
            return
        with self.db.scrivi() as c:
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


def lungh_corpo(h, massimo):
    """-> (byte, 0) oppure (0, 400 se Content-Length non ha senso, 413 se supera il massimo)."""
    try:
        n = int(h.headers.get("Content-Length", "0"))
    except ValueError:
        n = -1
    if n < 0 or n > massimo:
        return 0, 400 if n < 0 else 413
    return n, 0


def ip_client(h):
    ip = h.client_address[0]
    if ip in ("127.0.0.1", "::1"):  # dietro il reverse proxy (con Cloudflare davanti): l'indirizzo vero sta nell'intestazione
        return h.headers.get("CF-Connecting-IP") or ip
    return ip


def da_casa(h):
    """True solo se la richiesta arriva «da casa» (qui: dal tunnel SSH): niente intestazioni di un proxy (le mettono
    sempre Caddy e Cloudflare) e indirizzo privato o locale. Serve per le modifiche delicate, che da fuori non si fanno."""
    # conta la PRESENZA dell'intestazione, anche vuota: un proxy puo' mandarne una senza valore
    if any(h.headers.get(x) is not None for x in ("CF-Connecting-IP", "CF-Ray", "X-Forwarded-For", "X-Forwarded-Host",
                                                   "X-Forwarded-Proto", "Cf-Visitor",
                                                   "Forwarded", "X-Real-IP", "True-Client-IP", INTESTAZIONE_PROXY)):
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

# ==========================================================================
# WEB, calcoli sui dati: interrogazioni, modi, energia, curva
# ==========================================================================

# --------------------------------------------------------------------------
# Interrogazioni sui dati
# --------------------------------------------------------------------------

import bisect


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


NOMI_MODO_ACS = {'std': 'Standard', 'eco': 'Eco', 'power': 'Potenza', 'force': 'Forzato'}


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
# ==========================================================================
# WEB, la casa: ripartenza del riscaldamento, finestre aperte
# ==========================================================================

import collections
import math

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

# ==========================================================================
# WEB, modo demo: dati finti per provare l'interfaccia
# ==========================================================================

# --------------------------------------------------------------------------
# Modo DEMO: dati finti ma realistici, per provare l'interfaccia senza la pdc
# --------------------------------------------------------------------------



FSV_DEMO = {'1031': 70,
 '1032': 25,
 '1051': 55,
 '1052': 40,
 '2011': -5,
 '2012': 19,
 '2021': 37,
 '2022': 26,
 '2031': 50,
 '2032': 35,
 '2091': 1,
 '2092': 1,
 '2093': 4,
 '3011': 1,
 '3071': 0,
 '4011': 0,
 '4012': 0,
 '4021': 0,
 '4042': 10,
 '4061': 0}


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
                          "info.pdc.versioni": '[["Software","DB91-02102A 2026-03-20","Version"],["Firmware","DB91-02100A 2020-07-10","Version"],["Firmware","DB91-02103B '
            '2022-06-14",""],["Firmware","DB91-02450A 2022-07-06","EHS MONO LOWTEMP"]]',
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
    with db.scrivi() as c:
        c.executemany(SQL_MISURA, righe)
        c.executemany(SQL_STATO, stati)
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

# Analisi (grafici storici) ed Efficienza (COP, energia, costi, cicli, bollitore)
from statistics import median
from datetime import timedelta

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
                      "avvisi": {**{'nt_webhook': 'Webhook Netatmo non attivi',
 'boost_ripristino': 'Boost non ripristinato',
 'pannello_script': 'Errore nei controlli automatici'}, **{c: t for f in FONTI.values() for c, t in f.get("avvisi_brevi", {}).items()}},
                      "modi_smarther": {'schedule': 'programma',
 'home': 'programma',
 'manual': 'manuale',
 'away': 'assente',
 'hg': 'antigelo',
 'off': 'spento',
 'max': 'massimo'}},
            "ultimo_ok": max([s["ultimo_ok"] or 0 for s in servizi] + [r.ts if r else 0]),
            "eventi": [{"ts": e[0], "codice": e[1], "livello": e[2], "testo": e[3]}
                       for e in app.db.eventi_aperti()]}


# gruppi di grafici della pagina Analisi: (id, titolo, unita, [(serie, etichetta, colore, tratteggio[, unita, asse destro, area])])
# «circuito»: un solo grafico a gradini, compressore (area) e pompa a sinistra, portata a destra
GRUPPI_ANALISI = [['temp',
  'Temperature',
  '°C',
  [['ciclo.esterna', 'Esterna', 'est', 0],
   ['risc.acqua', 'Mandata', 'casa', 0],
   ['ciclo.ritorno', 'Ritorno', 'ritorno', 0],
   ['acs.temperatura', 'Acqua calda', 'acs', 0],
   ['risc.setpoint', 'Target mandata', 'casa', 1]]],
 ['casa',
  'Temperatura ambiente · Smarther',
  '°C',
  [['casa.temperatura', 'Temperatura', 'amb', 0], ['casa.setpoint', 'Target', 'amb', 1]]],
 ['umid', 'Umidità · Smarther', '%', [['casa.umidita', 'Umidità', 'umid', 0]]],
 ['circuito',
  'Compressore, portata e pompa',
  '',
  [['ciclo.freq_compressore', 'Compressore', 'amb', 0, 'Hz', 0, 1],
   ['ciclo.freq_target', 'Target', 'amb', 'ciclo.freq_compressore', 'Hz', 0, 0],
   ['ciclo.vel_pompa', 'Pompa', 'en', 0, '%', 0, 0],
   ['ciclo.portata', 'Portata', 'est', 0, 'L/min', 1, 0]]],
 ['pot', 'Potenza elettrica', 'W', [['pot.watt', 'Potenza', 'en', 0]]],
 ['gas',
  'Gas refrigerante',
  '°C',
  [['ciclo.scarico', 'Scarico', 'casa', 0],
   ['ciclo.evaporazione', 'Evaporazione', 'acs', 0],
   ['ciclo.aspirazione', 'Aspirazione', 'est', 0]]]]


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
# ==========================================================================
# WEB, icona e schermate di avvio disegnate a mano
# ==========================================================================

# --------------------------------------------------------------------------
# Icona dell'app (PNG disegnato a mano: serve a iPhone per la schermata Home)
# --------------------------------------------------------------------------

import functools
import struct
import zlib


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


# stessi colori della palette in web/css/00_base.css: fondo, riscaldamento, energia, esterna
_FONDO, _CASA, _EN = (18, 16, 14), (228, 100, 63), (201, 147, 33)
_PUNTO = (47, 158, 116)      # punto al centro
_FONDO_ICONA = (72, 36, 24)  # mattone: con il fondo della pagina l'icona spariva nel menu


def _simbolo(x, y, n, r_anello, spessore, r_punto, bordo):
    """Il simbolo (anello sfumato con un punto verde al centro) nel pixel (x, y) di un quadrato di lato n.
    -> (colore RGB dell'anello, opacita' dell'anello, opacita' del punto)."""
    dx, dy = x + .5 - n / 2, y + .5 - n / 2
    d = math.hypot(dx, dy)
    k = dx / n + .5
    return ([a + (b - a) * k for a, b in zip(_CASA, _EN)],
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
            col = [f + d * t for f, d in zip(_FONDO_ICONA, (20, 15, 9))]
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
AVVIO_FORMATI = [[440, 956, 3],
 [430, 932, 3],
 [428, 926, 3],
 [420, 912, 3],
 [414, 896, 3],
 [414, 896, 2],
 [414, 736, 3],
 [402, 874, 3],
 [393, 852, 3],
 [390, 844, 3],
 [375, 812, 3],
 [375, 667, 2]]
AVVIO_PIXEL = {f"{w * d}x{h * d}": (w * d, h * d) for w, h, d in AVVIO_FORMATI}
AVVIO_LINK = "\n".join(
    f'<link rel="apple-touch-startup-image" media="(device-width: {w}px) and (device-height: {h}px) and (-webkit-device-pixel-ratio: {d}) and (orientation: portrait)" '
    f'href="/avvio/{w * d}x{h * d}.png">' for w, h, d in AVVIO_FORMATI)


def png_avvio(w, h):
    fondo = bytes(_FONDO)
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


@functools.cache
def avvio(chiave):
    return png_avvio(*AVVIO_PIXEL[chiave])


@functools.cache
def icona():
    return png_icona()


@functools.cache
def impronta_icona():
    """Numero di serie dell'icona nell'indirizzo: se cambia il disegno, il browser la riscarica."""
    return hashlib.sha256(icona()).hexdigest()[:8]


@functools.cache
def favicon():
    return png_favicon()
# ==========================================================================
# WEB, meteo (Open-Meteo) e stazione meteo vicina
# ==========================================================================

# --------------------------------------------------------------------------
# Meteo del giorno (Open-Meteo, due modelli): una riga nella card «Esterna»
# --------------------------------------------------------------------------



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

#@@PARTE avvisi@@
# ==========================================================================
# AVVISI, testi e regole di fabbrica (l'invio e la sentinella sono nei file accanto)
# ==========================================================================



TITOLI = {**{'nt_conn_rete': 'Collegamento a Netatmo (internet)',
 'nt_conn_auth': 'Accesso a Netatmo (token)',
 'nt_conn_pagamento': 'Servizio Netatmo',
 'nt_conn_limite': 'Limite di richieste Netatmo',
 'nt_conn_server': 'Server Netatmo',
 'nt_conn_richiesta': 'Richiesta a Netatmo',
 'nt_webhook': 'Webhook Netatmo',
 'nt_config': 'Configurazione Netatmo',
 'nt_script': 'Script (lettura Netatmo)',
 'pannello_script': 'Controlli automatici del pannello',
 'boost_ripristino': 'Boost non ripristinato',
 'nessun_dato': 'Dati dalla PdC',
 'pdc_ferma_con_richiesta': 'Pompa ferma con richiesta di calore',
 'casa_fredda': 'Temperatura in casa',
 'umidita_alta': 'Umidità alta',
 'umidita_molto_alta': 'Umidità molto alta',
 'cicli_brevi': 'Cicli troppo brevi',
 'portata_bassa': "Portata dell'acqua",
 'mandata_lontana': 'Mandata lontana dalla curva',
 'acs_bassa': 'Acqua calda sanitaria',
 'cop_basso': 'Efficienza (COP)',
 'sbrinamenti_frequenti': 'Sbrinamenti frequenti',
 'sbrinamento_inizio': 'Sbrinamento iniziato',
 'sbrinamento_fine': 'Sbrinamento finito',
 'finestre_chiudi': 'Puoi chiudere le finestre',
 'prova': 'Prova riuscita',
 'troppi': 'Troppi messaggi'},
          **{c: n for f in FONTI.values() for c, n in f.get("avvisi", {}).items()}}     # gli avvisi delle fonti

MESSAGGI_DEFAULT = {'_nota': 'Testi dei messaggi Telegram (HTML semplice: <b>grassetto</b>, <i>corsivo</i>). Segnaposto: {impianto} '
          '{testo} {titolo} {codice} {ora} {data} {durata}. Per cambiare il testo di UN solo allarme usa per_codice, '
          'es.: "per_codice": {"casa_fredda": {"apertura": "Brrr! {testo}"}}',
 'apertura_errore': '🚨 <b>{impianto}</b>\n{testo}\n<i>dalle {ora}</i>',
 'apertura_avviso': '⚠️ <b>{impianto}</b>\n{testo}\n<i>dalle {ora}</i>',
 'ripristino': '✅ <b>{impianto}</b>\n{titolo}: tutto di nuovo regolare.\n<i>il problema è durato {durata}</i>',
 'promemoria': '⏰ <b>{impianto}</b>\n{testo}\n<i>va avanti da {durata}</i>',
 'riepilogo': '☀️ <b>{impianto} · ieri, {data}</b>\n'
              '⚡ Energia: <b>{energia} kWh</b> · COP <b>{cop}</b>\n'
              '🔥 Riscaldamento {ore_casa} h · 🚿 Acqua calda {ore_acs} h ({cicli} cicli)\n'
              '🏠 In casa {casa_min}–{casa_max} °C · fuori {esterna} °C\n'
              '{anomalie}',
 'prova': '👋 <b>{impianto}</b>\nProva riuscita! Da qui arriveranno gli avvisi del pannello.',
 'sbrinamento_inizio': '🧊 <b>{impianto}</b>\nSbrinamento iniziato: esterna {esterna}\n<i>dalle {ora}</i>',
 'sbrinamento_fine': '✅ <b>{impianto}</b>\nSbrinamento finito\n<i>dopo {durata}, {consumo}</i>',
 'finestre_chiudi': '🪟 <b>{impianto}</b>\nPuoi chiudere le finestre\n<i>umidità scesa di {calo} punti, ora {um}</i>',
 'troppi': '🤐 <b>{impianto}</b>\n'
           "Stanno arrivando troppi messaggi: per un po' ne salto alcuni (li trovi sempre nel pannello).",
 'per_codice': {}}

# descrizione, soglie mostrate con l'avviso e regola di fabbrica di ogni allarme (dati/avvisi.json)
# «informativo»: non e' un'anomalia, solo interruttore. Sbrinamenti sempre senza suoneria; finestre con (serve proprio quando non guardi il telefono)
# mandata_lontana: sopra la curva la PdC ci sta spesso (compressore a bassa frequenza: mediana +8 °C sui dati reali), sotto e' raro e vero
ALLARMI = {'nessun_dato': {'descrizione': 'Non arrivano dati dalla pompa di calore.', 'regola': {'attivo': True, 'minuti': 20}},
 'pdc_ferma_con_richiesta': {'descrizione': 'Lo Smarther chiede calore ma la pompa è ferma.',
                             'regola': {'attivo': True, 'minuti': 60}},
 'portata_bassa': {'descrizione': 'Poca acqua nel circuito (filtro, aria, valvole).',
                   'regola': {'attivo': True, 'sotto_lmin': 6.0, 'minuti': 15}},
 'mandata_lontana': {'descrizione': 'La mandata è lontana da quella prevista dalla curva climatica, con una soglia per '
                                    'sopra e una per sotto.',
                     'regola': {'attivo': True, 'scarto_sopra_gradi': 12.0, 'scarto_gradi': 8.0, 'minuti': 40}},
 'cicli_brevi': {'descrizione': 'La pompa parte e si ferma troppo spesso.',
                 'regola': {'attivo': True, 'durata_minima_min': 10, 'quanti': 4, 'ore': 3}},
 'cop_basso': {'descrizione': "L'efficienza (COP) è bassa.", 'regola': {'attivo': True, 'sotto': 2.0, 'ore_minime': 3}},
 'sbrinamenti_frequenti': {'descrizione': 'Troppi sbrinamenti ravvicinati.',
                           'regola': {'attivo': True, 'quanti': 6, 'ore': 3}},
 'acs_bassa': {'descrizione': "L'acqua calda sanitaria è troppo fredda.",
               'regola': {'attivo': True, 'sotto_gradi': 35.0, 'minuti': 30}},
 'casa_fredda': {'descrizione': 'La temperatura in casa è troppo bassa.',
                 'regola': {'attivo': True, 'sotto_gradi': 17.0, 'minuti': 30}},
 'umidita_alta': {'descrizione': "L'umidità in casa supera la soglia di guardia (giallo nella Dashboard).",
                  'soglie': ['umidita.giallo', 'umidita.minuti', 'umidita.rientro_punti'],
                  'regola': {'attivo': True}},
 'umidita_molto_alta': {'descrizione': "L'umidità in casa è molto alta (rosso nella Dashboard).",
                        'soglie': ['umidita.rosso'],
                        'regola': {'attivo': True}},
 'finestre_chiudi': {'descrizione': 'Un avviso, con suoneria, quando dopo una finestra aperta compare «Puoi chiudere» '
                                    'nella Dashboard.',
                     'informativo': True,
                     'regola': {'attivo': True}},
 'sbrinamento_inizio': {'descrizione': 'Un avviso, senza suoneria, quando la pompa entra in sbrinamento.',
                        'informativo': True,
                        'regola': {'attivo': True}},
 'sbrinamento_fine': {'descrizione': 'Un avviso, senza suoneria, quando lo sbrinamento finisce (durata e consumo).',
                      'informativo': True,
                      'regola': {'attivo': True}}}
ALLARMI_DEFAULT = {"_nota": ('Ogni allarme si spegne con "attivo": false. I minuti sono \'da quanto tempo la condizione deve durare\'. Per '
 'spegnere anche gli allarmi di collegamento aggiungi una voce col codice (o con * : "nt_conn_*"): {"attivo": false}. '
 'Gli allarmi compaiono sempre anche nel pannello; qui decidi solo cosa va su Telegram.'), **{c: a["regola"] for c, a in ALLARMI.items()}}

TELEGRAM_DEFAULT = {'_nota': 'Scrivi qui bot_token e chat_id. Prova: python pdc_pannello.py telegram-prova',
 'abilitato': True,
 'bot_token': '',
 'chat_id': ''}

# Regole degli avvisi, uguali per tutte le destinazioni (Telegram e notifiche dei dispositivi)
AVVISI_DEFAULT = {**{'nome_impianto': 'Pompa di calore',
 'promemoria_ore': 6,
 'max_messaggi_ora': 20,
 'silenzio_notturno': {'attivo': False, 'da': '23:00', 'a': '07:00', 'anche_errori': False, 'oscillazione_gradi': 2.0},
 'riepilogo_mattina': {'attivo': False, 'ora': '08:00'}}, "messaggi": MESSAGGI_DEFAULT}


# ---- notifiche push (Web Push, RFC 8291 e 8292): serve il pacchetto «cryptography» ----
PUSH_MAX = 10            # dispositivi iscritti
PUSH_TTL = 86400         # per quanto il servizio push tiene un messaggio non ancora consegnato
PUSH_FIRMA = 43200       # durata della firma di ogni invio (al massimo 24 ore)
INVIO_TIMEOUT = 20       # secondi di attesa per Telegram e per i servizi push
PUSH_MANCA = "Sul server manca il pacchetto «cryptography»."
DEMO_NIENTE_INVIO = "In modalità demo non si invia nulla."


class _Sicuro(dict):
    def __missing__(self, k):
        return ""


def esc_html(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def durata_it(s):
    s = int(s)
    if s < 90:
        return f"{s} secondi"
    if s < 5400:
        return f"{round(s / 60)} minuti"
    if s < 172800:
        return f"{s / 3600:.1f} ore".replace(".0 ", " ").replace(".", ",")
    return f"{round(s / 86400)} giorni"


def _minuti(hhmm):
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


def fascia_silenzio(s):
    """(da, a) in minuti del silenzio notturno; None se spento o scritto male."""
    if not s.get("attivo"):
        return None
    try:
        return _minuti(s["da"]), _minuti(s["a"])
    except (ValueError, KeyError):
        return None


TG_BASE = "https://api.telegram.org/bot"


def num_it(v, d=1):
    return "—" if v is None else f"{float(v):.{d}f}".replace(".", ",")
# Come partono gli avvisi: notifiche push e Telegram
import fnmatch
import html
import unicodedata


def telegram_pronto(app):
    """-> (telegram, errore): quello del pannello (o uno nuovo, per provare) e il motivo per cui non si puo' usare, se c'e'."""
    tg = getattr(app, "telegram", None) or Telegram(app)
    return tg, tg.credenziali()[2]


def _chiavi_file(dati, prefisso=""):
    out = []
    if isinstance(dati, dict):
        for k, v in dati.items():
            out.append(prefisso + str(k))
            if isinstance(v, dict):
                out += _chiavi_file(v, prefisso + str(k) + ".")
    return out


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _da_b64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _punto_pubblico(privata):
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return privata.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def push_cifra(testo, p256dh, auth, privata=None, sale=None):
    """Il corpo «aes128gcm» per un dispositivo; chiave e sale si passano solo nelle prove."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    def hkdf(chiave, sale_, info, n):
        return HKDF(hashes.SHA256(), n, sale_, info).derive(chiave)

    privata = privata or ec.generate_private_key(ec.SECP256R1())
    sale = sale or secrets.token_bytes(16)
    mia = _punto_pubblico(privata)
    comune = privata.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh))
    ikm = hkdf(comune, auth, b"WebPush: info\0" + p256dh + mia, 32)
    cifrato = AESGCM(hkdf(ikm, sale, b"Content-Encoding: aes128gcm\0", 16)).encrypt(
        hkdf(ikm, sale, b"Content-Encoding: nonce\0", 12), testo + b"\x02", None)
    return sale + (4096).to_bytes(4, "big") + bytes([len(mia)]) + mia + cifrato


def push_testo(testo, nome, titolo):
    """Da un messaggio Telegram a (titolo, corpo) della notifica: senza HTML né faccine; il nome dell'impianto lo mette già il telefono."""
    testo = html.unescape(re.sub(r"<[^>]+>", "", testo))
    testo = "".join(c for c in testo if c not in "\ufe0f\u200d" and (ord(c) < 0x2000 or unicodedata.category(c) != "So"))
    righe = [r.strip() for r in testo.split("\n") if r.strip()] or [""]
    prima = righe[0].removeprefix(html.unescape(nome)).strip(" ·")
    titolo = (prima[:1].upper() + prima[1:]) or titolo or righe[0]
    corpo = "\n".join(righe[1:]).removeprefix(titolo).lstrip(" :!\n")    # il titolo non si ripete nel testo
    return titolo, "\n".join(r[:1].upper() + r[1:] + ("" if r.endswith((".", "!", "?", "…", ":")) else ".")
                             for r in corpo.split("\n") if r)


class Push:
    """Dispositivi iscritti e invio delle notifiche. Chiavi e iscrizioni in dati/push.json."""

    def __init__(self, base):
        self.file = Config(Path(base) / "dati" / "push.json")   # per la scrittura sicura e riservata

    def _leggi(self):
        try:
            return json.loads(self.file.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"chiave": "", "dispositivi": []}

    def _privata(self, dati):
        from cryptography.hazmat.primitives.asymmetric import ec
        return ec.derive_private_key(int.from_bytes(_da_b64(dati["chiave"]), "big"), ec.SECP256R1())

    def chiave_pubblica(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        with self.file.lock:
            dati = self._leggi()
            if not dati["chiave"]:
                numero = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
                dati["chiave"] = _b64(numero.to_bytes(32, "big"))
                self.file.path.parent.mkdir(parents=True, exist_ok=True)
                self.file._scrivi(dati)
        return _b64(_punto_pubblico(self._privata(dati)))

    def indirizzi(self):
        return [d["endpoint"] for d in self._leggi()["dispositivi"]]

    def iscrivi(self, iscrizione, sito):
        """-> errore o None. «sito» è l'indirizzo del pannello: i servizi push vogliono sapere chi scrive."""
        try:
            d = {"endpoint": str(iscrizione["endpoint"]), "p256dh": str(iscrizione["keys"]["p256dh"]),
                 "auth": str(iscrizione["keys"]["auth"]), "sito": sito}
            valida = (d["endpoint"].startswith("https://") and len(d["endpoint"]) <= 1024
                      and len(_da_b64(d["p256dh"])) == 65 and len(_da_b64(d["auth"])) == 16)
        except (KeyError, TypeError, ValueError):
            valida = False
        if not valida or not str(sito).startswith("https://"):
            return "Iscrizione non valida: serve il pannello aperto in https."
        self.chiave_pubblica()
        with self.file.lock:
            dati = self._leggi()
            altri = [x for x in dati["dispositivi"] if x["endpoint"] != d["endpoint"]]
            if len(altri) >= PUSH_MAX:
                return "Troppi dispositivi iscritti."
            dati["dispositivi"] = altri + [d]
            self.file._scrivi(dati)
        return None

    def togli(self, endpoint):
        with self.file.lock:
            dati = self._leggi()
            dati["dispositivi"] = [x for x in dati["dispositivi"] if x["endpoint"] != endpoint]
            self.file._scrivi(dati)

    def invia(self, endpoint, titolo, testo, muto=False):
        """-> (ok, messaggio). Un dispositivo che non esiste più si toglie e conta come fatto."""
        dati = self._leggi()
        d = next((x for x in dati["dispositivi"] if x["endpoint"] == endpoint), None)
        if not d:
            return True, "dispositivo non più iscritto"
        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric.utils import (
                decode_dss_signature,
            )
            privata = self._privata(dati)
            u = urlparse(endpoint)
            firmato = ".".join(_b64(json.dumps(x).encode()) for x in (
                {"typ": "JWT", "alg": "ES256"},
                {"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + PUSH_FIRMA, "sub": d["sito"]}))
            r, s = decode_dss_signature(privata.sign(firmato.encode(), ec.ECDSA(hashes.SHA256())))
            corpo = push_cifra(json.dumps({"titolo": titolo, "testo": testo, "muto": muto}).encode(),
                               _da_b64(d["p256dh"]), _da_b64(d["auth"]))
            richiesta = Request(endpoint, data=corpo, method="POST", headers={
                "Authorization": f"vapid t={firmato}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}, "
                                 f"k={_b64(_punto_pubblico(privata))}",
                "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                "TTL": str(PUSH_TTL), "Urgency": "high"})
            with urlopen(richiesta, timeout=INVIO_TIMEOUT):
                return True, "inviata"
        except HTTPError as e:
            if e.code in (404, 410):
                self.togli(endpoint)
                return True, "iscrizione scaduta"
            return False, f"Notifica rifiutata (errore {e.code})"
        except ImportError:
            return False, PUSH_MANCA
        except (URLError, OSError, ValueError) as e:
            return False, f"Notifica non inviata: {type(e).__name__}"


class Telegram:
    """Coda dei messaggi, per Telegram e per le notifiche push: invia un thread a parte, così il pannello non si blocca."""

    def __init__(self, app):
        self.app = app
        self.push = Push(app.base)
        self.lock = threading.Lock()
        self.coda = []                       # elementi: dict(due, tipo, codice, livello, testo, tentativi)
        self.ult_invio = []                  # timestamp degli ultimi invii (limite orario)
        self.troppi_ts = 0
        self.stato = {"ultimo_ok": None, "ultimo_errore": None, "messaggio": None}
        self.promemoria = {}                 # codice -> ts dell'ultimo messaggio (apertura o promemoria)
        self.notificati = set(app.db.meta_json("tg_notificati", []))
        self.fermo = threading.Event()
        self.thread = threading.Thread(target=self._lavora, daemon=True, name="telegram")

    # ----- configurazione -----
    def cfg(self):
        return self.app.cfg.leggi()["telegram"]

    def avv(self):
        return self.app.cfg.leggi()["avvisi"]

    def credenziali(self):
        """-> (token, chat, errore)."""
        c = self.cfg()
        tok, chat = (c.get("bot_token") or "").strip(), str(c.get("chat_id") or "").strip()
        if not tok or not chat:
            return None, None, "Telegram non è configurato (bot_token/chat_id vuoti)."
        return tok, chat, None

    def attivo(self):
        c = self.cfg()
        if not c.get("abilitato", True):
            return False
        return self.credenziali()[0] is not None

    def allarme_attivo(self, codice):
        al = self.app.cfg.leggi()["allarmi"]
        if codice in al and isinstance(al[codice], dict):
            return bool(al[codice].get("attivo", True))
        for k, v in al.items():
            if "*" in k and isinstance(v, dict) and fnmatch.fnmatch(codice, k):
                return bool(v.get("attivo", True))
        return True

    # ----- testi -----
    def _titoli(self):
        t = self.avv()["messaggi"].get("titoli")
        return {**TITOLI, **(t if isinstance(t, dict) else {})}

    def formatta(self, tipo, codice, livello, testo, durata_s=0, extra=None):
        c = self.avv()
        m = c["messaggi"]
        chiave = {"apertura": "apertura_errore" if livello == "errore" else "apertura_avviso"}.get(tipo, tipo)
        sp = (m.get("per_codice") or {}).get(codice, {})
        modello = sp.get(tipo) or sp.get(chiave) or m.get(chiave) or MESSAGGI_DEFAULT.get(chiave, "{testo}")
        titoli = self._titoli()
        ora = time.time()
        valori = {"impianto": esc_html(c["nome_impianto"]), "testo": esc_html(testo), "codice": codice,
                  "titolo": esc_html(titoli.get(codice, codice)), "ora": hhmm(ora),
                  "data": time.strftime("%d/%m/%Y", time.localtime(ora)), "durata": durata_it(durata_s)}
        if extra:
            valori.update(extra)
        try:
            return modello.format_map(_Sicuro(valori))
        except (ValueError, IndexError, AttributeError, KeyError, TypeError):     # modello scritto male in config.json: il messaggio parte lo stesso
            return f"{valori['impianto']}: {valori['testo']}"

    # ----- coda -----
    def accoda(self, tipo, codice, livello, testo, ritardo=0, durata_s=0, extra=None, forza=False, muto=False):   # noqa: PLR0913 - sono i campi del messaggio in coda
        with self.lock:
            self.coda.append({"due": time.time() + ritardo, "tipo": tipo, "codice": codice, "livello": livello,
                              "testo": testo, "durata_s": durata_s, "extra": extra, "tentativi": 0, "forza": forza,
                              "muto": muto, "resta": None, "inviato": False})   # resta: a chi manca ancora

    def ascolta(self, tipo, codice, livello, testo):
        """Registrato in Eventi.ascoltatori: arriva da tutte le anomalie (script, collegamenti, sentinella)."""
        if not self.allarme_attivo(codice):
            return
        if tipo == "apertura":
            r = self.app.cfg.leggi()["allarmi"].get(codice, {})
            ritardo = int(r.get("ritardo_minuti", 0) or 0) * 60 if isinstance(r, dict) else 0
            self.accoda("apertura", codice, livello, testo, ritardo)
        elif tipo == "ripristino":
            with self.lock:
                aperture = [e for e in self.coda if e["codice"] == codice and e["tipo"] == "apertura"]
                for e in aperture:
                    self.coda.remove(e)
                in_attesa = any(not e["inviato"] for e in aperture)    # risolto prima ancora di avvisare: niente messaggi
            if codice in self.notificati and not in_attesa:
                self.accoda("ripristino", codice, "info", testo, 0, self._durata_evento(codice))

    def _durata_evento(self, codice):
        r = self.app.db.uno("SELECT ts, chiuso_ts FROM eventi WHERE codice=? ORDER BY id DESC LIMIT 1", codice)
        return max(0, (r[1] or int(time.time())) - r[0]) if r else 0

    def _segna(self, codice, si):
        if si:
            self.notificati.add(codice)
        else:
            self.notificati.discard(codice)
        self.app.db.meta_set("tg_notificati", json.dumps(sorted(self.notificati)))

    def silenzioso(self, livello):
        s = self.avv()["silenzio_notturno"]
        fascia = fascia_silenzio(s)
        if not fascia or (livello == "errore" and not s.get("anche_errori")):
            return False
        da, a = fascia
        lt = time.localtime()
        m = lt.tm_hour * 60 + lt.tm_min
        return (da <= m < a) if da < a else (m >= da or m < a)

    # ----- invio -----
    def _http(self, token, chat, testo, silenzioso, html=True):
        dati = {"chat_id": chat, "text": testo, "disable_web_page_preview": "true"}
        if html:
            dati["parse_mode"] = "HTML"
        if silenzioso:
            dati["disable_notification"] = "true"
        return http_json("POST", f"{TG_BASE}{token}/sendMessage",
                         {"Content-Type": "application/x-www-form-urlencoded"}, dati, timeout=INVIO_TIMEOUT)

    def invia_ora(self, testo, silenzioso=False):
        """Invio immediato. -> (ok, messaggio). Mai il token nei messaggi di errore."""
        tok, chat, err = self.credenziali()
        if err:
            return False, err
        try:
            code, js = self._http(tok, chat, testo, silenzioso)
            if code == 400 and "parse" in str(js.get("description", "")).lower():
                code, js = self._http(tok, chat, re.sub(r"<[^>]+>", "", testo), silenzioso, html=False)
        except ErroreAPI as e:
            return False, e.messaggio
        if code == 200 and js.get("ok"):
            self.stato.update(ultimo_ok=int(time.time()), messaggio=None)
            return True, "inviato"
        d = js.get("description") or js.get("raw") or f"errore {code}"
        if code in (401, 404):
            d += " (token del bot sbagliato?)"
        elif code == 400 and "chat" in d.lower():
            d += " (chat_id sbagliato, oppure non hai ancora scritto al bot?)"
        elif code == 403:
            d += " (il bot e' stato bloccato o non ha il permesso di scriverti)"
        elif code == 429:
            d += f" (riprovo tra {js.get('parameters', {}).get('retry_after', '?')} s)"
        return False, f"Telegram: {d}"

    def destinazioni(self):
        return (["telegram"] if self.attivo() else []) + self.push.indirizzi()

    def manda(self, dove, codice, testo, muto=False):
        if dove == "telegram":
            return self.invia_ora(testo, muto)
        titolo, corpo = push_testo(testo, self.avv()["nome_impianto"], self._titoli().get(codice))
        return self.push.invia(dove, titolo, corpo, muto)

    def _limite_ok(self):
        adesso = time.time()
        self.ult_invio = [t for t in self.ult_invio if adesso - t < 3600]
        return len(self.ult_invio) < int(self.avv()["max_messaggi_ora"])

    def _avvisa_troppi(self):
        """Dice che si e' passato il limite orario, al massimo una volta l'ora."""
        if time.time() - self.troppi_ts <= 3600:
            return
        self.troppi_ts = time.time()
        testo = self.formatta("troppi", "troppi", "avviso", "")
        for dove in self.destinazioni():
            self.manda(dove, "troppi", testo)

    def _lavora(self):
        while not self.fermo.wait(2):
            try:
                self._giro()
            except Exception:
                log.exception("errore nel thread Telegram")

    def _giro(self):
        adesso = time.time()
        with self.lock:
            pronti = [e for e in self.coda if e["due"] <= adesso]
        for e in pronti:
            if e["tipo"] == "apertura" and not self.app.db.evento_aperto(e["codice"]):
                self._togli(e)          # si e' risolto da solo durante il ritardo: nessun messaggio
                continue
            dove = self.destinazioni() if e["resta"] is None else e["resta"]
            if not dove:
                if e["tentativi"] > 0 or adesso - e["due"] > 3600:     # senza destinatari la coda non si accumula per sempre
                    self._togli(e)
            elif not (e["inviato"] or e["forza"] or self._limite_ok()):
                self._avvisa_troppi()
                self._togli(e)
            else:
                self._consegna(e, dove)

    def _consegna(self, e, dove):
        """Un tentativo verso chi manca ancora; chi fallisce si ritenta piu' tardi."""
        testo = self.formatta(e["tipo"], e["codice"], e["livello"], e["testo"], e["durata_s"], e["extra"])
        muto = e["muto"] or self.silenzioso(e["livello"])
        falliti = []
        for d in dove:
            ok, msg = self.manda(d, e["codice"], testo, muto)
            if not ok:
                falliti.append(d)
                if d == "telegram":
                    self.stato.update(ultimo_errore=int(time.time()), messaggio=msg)
                log.warning("%s (tentativo %d)", msg, e["tentativi"] + 1)
        if len(falliti) < len(dove) and not e["inviato"]:
            self._consegnato(e)
        e["resta"], e["tentativi"] = falliti, e["tentativi"] + 1
        if not falliti or e["tentativi"] >= 6:
            self._togli(e)
        else:
            e["due"] = time.time() + min(900, 30 * 2 ** e["tentativi"])

    def _consegnato(self, e):
        """Il messaggio e' arrivato ad almeno un destinatario: conta per il limite e per promemoria e ripristino."""
        e["inviato"] = True
        self.ult_invio.append(time.time())
        if e["tipo"] == "apertura":
            self._segna(e["codice"], True)
            self.promemoria[e["codice"]] = time.time()
        elif e["tipo"] == "ripristino":
            self._segna(e["codice"], False)
            self.promemoria.pop(e["codice"], None)

    def _togli(self, e):
        with self.lock:
            if e in self.coda:
                self.coda.remove(e)

    def promemoria_aperti(self):
        """Se un'anomalia resta aperta, ogni N ore un promemoria (0 = mai)."""
        ore = float(self.avv().get("promemoria_ore") or 0)
        if ore <= 0:
            return
        adesso = time.time()
        for ts, codice, livello, testo, _ in self.app.db.eventi_aperti():
            if codice not in self.notificati or not self.allarme_attivo(codice):
                continue
            ultimo = self.promemoria.get(codice, ts)
            if adesso - ultimo >= ore * 3600 and not any(e["codice"] == codice for e in self.coda):
                self.promemoria[codice] = adesso
                self.accoda("promemoria", codice, livello, testo, 0, int(adesso - ts))

    def collega(self):
        self.app.eventi.ascoltatori.append(self.ascolta)
        self.thread.start()

    def ferma(self):
        self.fermo.set()
from types import SimpleNamespace

# --------------------------------------------------------------------------
# Sentinella: controlla i dati ogni minuto e apre/chiude le anomalie
# --------------------------------------------------------------------------

class Sentinella(Giro):
    def __init__(self, app):
        super().__init__("sentinella", app)
        self.da = {}          # nome regola -> da quando la condizione e' vera (ts) o None
        self.falso_da = {}    # codice -> da quando la condizione e' falsa
        self.ult_cop = 0
        self.avvio, self.ferme = time.time(), []     # salute della fonte (vedi salute)
        self.cop_cond = False
        self.sbr_primo = True   # primo controllo dopo l'avvio: uno sbrinamento gia' in corso non si riannuncia
        self.vent_primo = True   # idem per un «puoi chiudere» gia' comparso prima dell'avvio
        self.lock = threading.Lock()   # gli avvisi immediati partono dal giro e dai dati nuovi, mai insieme

    partenza_s = 45     # lascia partire i raccoglitori

    def lavoro(self):
        errore = self.valuta()
        self.salute()
        self.avvisa_subito()
        if errore:
            self.app.eventi.apri("pannello_script", "Errore nei controlli automatici: " + errore)
        else:
            self.app.eventi.chiudi("pannello_script")
        if getattr(self.app, "telegram", None):
            self.app.telegram.promemoria_aperti()
            self.riepilogo()
        return 60

    def guasto(self):
        tb = traceback.format_exc()
        log.error("errore nella sentinella:\n%s", tb)
        try:
            self.app.eventi.apri("pannello_script", "Errore nei controlli automatici: " + tb.strip().splitlines()[-1])
        except Exception:
            log.exception("non riesco nemmeno a segnalare l'errore (database non scrivibile?)")
        return self.riprova_s

    def salute(self):
        """Nel registro, quando cambia: quali dati che la fonte deve mandare sono fermi (o non sono mai arrivati)."""
        ora, fonte = time.time(), self.app.fonte
        if ora - self.avvio < 900:      # all'avvio i dati sono quelli di prima: si aspetta
            return
        ult = self.app.db.ultimi_dict()
        limite = max(3600, fonte["tempi"]["buco"])
        ferme = [s for s in fonte.get("attese", []) if s not in ult or ora - ult[s].ts > limite]
        if ferme != self.ferme:
            quando = {s: f"{(ora - ult[s].ts) / 3600:.0f} h fa" if s in ult else "mai arrivato" for s in ferme}
            log.info("%s, dati fermi: %s", fonte["nome"], ", ".join(f"{s} ({quando[s]})" for s in ferme) or "nessuno, tutto di nuovo in arrivo")
            self.ferme = ferme

    # ----- utilita' -----
    def durata(self, nome, cond, ora):
        """Minuti da cui 'cond' e' continuamente vera (0 se falsa)."""
        if not cond:
            self.da[nome] = None
            return 0
        if self.da.get(nome) is None:
            self.da[nome] = ora
        return (ora - self.da[nome]) / 60.0

    def imposta(self, codice, cond, testo, livello="avviso"):
        ev = self.app.eventi
        if cond:
            self.falso_da.pop(codice, None)
            ev.apri(codice, testo, livello)
        elif self.app.db.evento_aperto(codice):
            t0 = self.falso_da.setdefault(codice, time.time())
            if time.time() - t0 >= 600:      # 10 minuti di calma prima di dichiarare risolto
                self.falso_da.pop(codice, None)
                ev.chiudi(codice)

    # ----- le regole -----
    def valuta(self):
        app, ora = self.app, int(time.time())
        al = app.cfg.leggi()["allarmi"]
        db = app.db
        ult = db.ultimi_dict()

        def num(s, max_eta=900):
            r = ult.get(s)
            return r.num if r and r.num is not None and ora - r.ts <= max_eta else None

        def txt(s):
            r = ult.get(s)
            return r.testo if r else None

        tol = tolleranza(app)
        s = SimpleNamespace(app=app, db=db, ult=ult, ora=ora, num=num, tol=tol, modo=modo_corrente(db, ora, tol),
                            pdc_on=txt("pdc.acceso") == "on", risc_on=txt("risc.acceso") == "on")
        errore = None
        for codice, regola in self.REGOLE.items():
            r = al.get(codice)
            try:
                if isinstance(r, dict) and r.get("attivo", True):
                    regola(self, codice, r, s)
                elif db.evento_aperto(codice):     # spento mentre era aperto
                    self.da.pop(codice, None)
                    app.eventi.chiudi(codice)
            except Exception as e:
                log.exception("errore nella regola %s", codice)
                errore = f"{codice}: {type(e).__name__}: {e}"
        return errore

    def _r_nessun_dato(self, codice, r, s):
        ts = s.ult.get("acs.temperatura", (None, 0))[1] or s.db.cambio_fonte()     # dopo un cambio il silenzio si conta da li'
        collegamento = f"{s.app.fonte.get('sigla')}_conn_"
        causa_nota = any(s.db.evento_aperto(c) for c in s.app.fonte.get("spiegano_silenzio", [])) or \
            any(e[1].startswith(collegamento) for e in s.db.eventi_aperti())
        vecchio = s.ora - ts > float(r["minuti"]) * 60
        if ts and vecchio and not causa_nota:
            m = round((s.ora - ts) / 60)
            self.imposta(codice, True, f"Non arrivano dati nuovi dalla pompa di calore da {m} minuti.", "errore")
        else:
            self.imposta(codice, False, "")

    def _r_pdc_ferma_con_richiesta(self, codice, r, s):
        richiesta = s.num("casa.richiesta_calore", 1200) == 1.0
        m = self.durata(codice, s.risc_on and s.pdc_on and richiesta and s.modo == "riposo", s.ora)
        self.imposta(codice, m >= float(r["minuti"]),
                     f"Lo Smarther chiede calore da {round(m)} minuti ma la pompa di calore è ferma.")

    def _r_casa_fredda(self, codice, r, s):
        t = s.num("casa.temperatura", 1800)
        m = self.durata(codice, t is not None and t < float(r["sotto_gradi"]), s.ora)
        self.imposta(codice, m >= float(r["minuti"]),
                     f"In casa ci sono {num_it(t)} °C (soglia {num_it(r['sotto_gradi'])} °C).")

    def _r_umidita(self, codice, r, s):
        """Umidità (Smarther): scatta sopra la soglia per N minuti, rientra 2 punti sotto (isteresi)."""
        umid = s.num("casa.umidita", 1800)
        cu = s.app.cfg.leggi().get("umidita") or {}
        alta = codice == "umidita_alta"
        soglia = soglie_umidita(s.app)[0 if alta else 1]
        aperto = s.db.evento_aperto(codice)
        cond = umid is not None and (umid > soglia or (aperto and umid > soglia - float(cu.get("rientro_punti", 2))))
        m = self.durata(codice, cond, s.ora)
        self.imposta(codice, m >= float(cu.get("minuti", 30)),
                     f"L'umidità in casa è {num_it(umid, 0)} % (soglia {num_it(soglia, 0)} %).", "avviso" if alta else "errore")

    def _r_cicli_brevi(self, codice, r, s):
        da = s.ora - int(float(r["ore"]) * 3600)
        brevi = [c for c in unisci_riprese(cicli_compressore(s.db, da, s.ora, s.ora))     # una ripresa dopo l'acqua calda non e' un ciclo nuovo
                 if c[2] == "casa" and c[3] < float(r["durata_minima_min"]) * 60]
        self.imposta(codice, len(brevi) >= int(r["quanti"]),
                     f"{len(brevi)} cicli di riscaldamento sotto i {r['durata_minima_min']} minuti nelle ultime "
                     f"{num_it(r['ore'], 0)} ore: la pompa parte e si ferma troppo spesso.")

    def _r_portata_bassa(self, codice, r, s):
        p, hz = s.num("ciclo.portata", 900), s.num("ciclo.freq_compressore", 900)
        m = self.durata(codice, p is not None and (hz or 0) > 0 and p < float(r["sotto_lmin"]), s.ora)
        self.imposta(codice, m >= float(r["minuti"]),
                     f"La portata dell'acqua è {num_it(p)} L/min (soglia {num_it(r['sotto_lmin'])}): "
                     "filtro sporco, aria nel circuito o valvole chiuse?")

    def _r_mandata_lontana(self, codice, r, s):
        curva = dati_curva(s.db, s.ult, s.ora - 3600, s.ora, s.num("ciclo.esterna", 1800))
        att = curva["ora"]["mandata"] if curva else None
        man = s.num("ciclo.mandata", 900)
        in_casa = self.durata("casa_run", s.modo == "casa", s.ora) >= 20
        sotto = float(r["scarto_gradi"])
        sopra = float(r.get("scarto_sopra_gradi", sotto))
        lim = sopra if (man is not None and att is not None and man > att) else sotto
        fuori = in_casa and att is not None and man is not None and abs(man - att) > lim
        m = self.durata(codice, fuori, s.ora)
        self.imposta(codice, m >= float(r["minuti"]),
                     f"La mandata è {num_it(man)} °C, {'la pompa punta a' if curva and curva['ora']['vera'] else 'la curva prevede'} {num_it(att)} °C (scarto oltre "
                     f"{num_it(lim)} °C).")

    def _r_acs_bassa(self, codice, r, s):
        t = s.num("acs.temperatura", 1800)
        m = self.durata(codice, s.pdc_on and t is not None and t < float(r["sotto_gradi"]), s.ora)
        self.imposta(codice, m >= float(r["minuti"]),
                     f"L'acqua calda è a {num_it(t)} °C (soglia {num_it(r['sotto_gradi'])} °C).")

    def _r_sbrinamenti_frequenti(self, codice, r, s):
        da = s.ora - int(float(r["ore"]) * 3600)
        n = sum(1 for _, v in q_cambi(s.db, "pdc.sbrinamento", da, s.ora)[1:] if v == "on")
        self.imposta(codice, n >= int(r["quanti"]),
                     f"{n} sbrinamenti nelle ultime {num_it(r['ore'], 0)} ore.")

    def _r_cop_basso(self, codice, r, s):
        if s.ora - self.ult_cop <= 1800:
            return
        self.ult_cop = s.ora
        da = s.ora - 86400
        da -= da % 300
        e = calcola_efficienza(s.db, da, s.ora, s.tol, s.ora)
        t, cop = e["tot"], e["tot"]["cop"]
        ore_lav = t["ore_casa"] + t["ore_acs"]
        cov = [v for v in e["copertura"].values() if v is not None]
        valido = cop is not None and ore_lav >= float(r["ore_minime"]) and (not cov or min(cov) >= 60)
        if valido:
            self.cop_cond = cop < float(r["sotto"]) + (0.3 if self.cop_cond else 0)
        self.imposta(codice, valido and self.cop_cond,
                     f"Negli ultimi giorni il COP{'' if e['calore'] == 'misurato' else ' stimato'} è {num_it(cop, 2)} (soglia {num_it(r['sotto'])}): "
                     "la pompa rende meno del solito.")

    REGOLE = {      # nell'ordine in cui si valutano
        "nessun_dato": _r_nessun_dato,
        "pdc_ferma_con_richiesta": _r_pdc_ferma_con_richiesta,
        "casa_fredda": _r_casa_fredda,
        "umidita_alta": _r_umidita,
        "umidita_molto_alta": _r_umidita,
        "cicli_brevi": _r_cicli_brevi,
        "portata_bassa": _r_portata_bassa,
        "mandata_lontana": _r_mandata_lontana,
        "acs_bassa": _r_acs_bassa,
        "sbrinamenti_frequenti": _r_sbrinamenti_frequenti,
        "cop_basso": _r_cop_basso,
    }

    def avvisa_subito(self, cambiati=None):
        """Gli avvisi che non aspettano: registrato in app.bus, parte appena cambia il dato. Senza «cambiati» (il giro del minuto)
        li controlla tutti, perche' alcuni maturano anche col solo passare del tempo."""
        with self.lock:
            if cambiati is None or "pdc.sbrinamento" in cambiati:
                self.avvisa_sbrinamento()
            if cambiati is None or {"casa.umidita", "casa.temperatura"}.intersection(cambiati):
                self.avvisa_finestre()

    # ----- sbrinamento: due avvisi informativi (inizio e fine), sempre senza suoneria -----
    def avvisa_sbrinamento(self):
        """Segue lo stato pdc.sbrinamento. L'inizio dello sbrinamento annunciato resta in 'tg_sbr_inizio': dopo un riavvio
        non si riannuncia l'inizio, ma la fine si'. Non sono anomalie: niente eventi, niente promemoria."""
        db, tg = self.app.db, self.app.telegram
        ora = int(time.time())
        r = db.ultimi_dict().get("pdc.sbrinamento")
        primo, self.sbr_primo = self.sbr_primo, False
        if not r or r.testo not in ("on", "off") or ora - r.ts > 900:
            return
        inizio = int(db.meta_num("tg_sbr_inizio"))
        if inizio and ora - inizio > 3 * 3600:      # dimenticato da ore (pannello spento): non si racconta
            inizio = 0
            db.meta_set("tg_sbr_inizio", "0")
        if r.testo == "on" and not inizio:
            on_ts = [t for t, v in q_cambi(db, "pdc.sbrinamento", ora - 6 * 3600, ora) if v == "on"]
            inizio = on_ts[-1] if on_ts else ora
            db.meta_set("tg_sbr_inizio", str(inizio))
            if not primo and tg.allarme_attivo("sbrinamento_inizio"):
                est = db.ultimi_dict().get("ciclo.esterna")
                est_t = f"{num_it(est[2], 0)} °C" if est and est[2] is not None and ora - est[1] <= 1800 else "n.d."
                tg.accoda("sbrinamento_inizio", "sbrinamento_inizio", "info", "", extra={"esterna": est_t,
                          "ora": hhmm(inizio)}, muto=True)
        elif r.testo == "off" and inizio:
            db.meta_set("tg_sbr_inizio", "0")
            if tg.allarme_attivo("sbrinamento_fine"):
                x = [e for e in elenco_sbrinamenti(db, inizio - 1, ora, ora)["elenco"] if not e["incorso"]]
                minuti = x[0]["min"] if x else max(1, round((ora - inizio) / 60))
                kwh = x[0]["kwh"] if x else None
                tg.accoda("sbrinamento_fine", "sbrinamento_fine", "info", "", extra={
                    "durata": f"{minuti} min",
                    "consumo": f"consumo circa {num_it(kwh, 2)} kWh" if kwh is not None else "consumo non disponibile"}, muto=True)

    # ----- finestre aperte: il messaggio «puoi chiudere» -----
    def avvisa_finestre(self):
        """Quando l'indicazione della Dashboard passa a «Puoi chiudere», un solo messaggio per ogni apertura: se risulta iniziata prima
        dell'ultimo messaggio e' la stessa (l'inizio puo' spostarsi indietro quando al calo di umidita' si aggiunge quello di temperatura). Dopo un
        riavvio un «puoi chiudere» gia' comparso non si riannuncia. Non e' un'anomalia: niente eventi."""
        db, tg = self.app.db, self.app.telegram
        ora = int(time.time())
        primo, self.vent_primo = self.vent_primo, False
        v = vent_adesso(db, ora, db.ultimi_dict(), stazione_info(self.app))
        if not v or v["s"] != "chiudi":
            return
        if v["da"] <= db.meta_num("tg_vent_ts"):
            return
        db.meta_set("tg_vent_ts", str(ora))
        if primo or not tg.allarme_attivo("finestre_chiudi"):
            return
        tg.accoda("finestre_chiudi", "finestre_chiudi", "info", "", extra={"calo": str(v["calo"]), "um": f"{num_it(v['um'], 0)}%"})

    # ----- riepilogo del mattino: cosa e' successo durante il silenzio notturno -----
    def _finestra_notte(self, ora):
        """(inizio, fine) dell'ultima notte silenziosa gia' finita, oppure None."""
        fascia = fascia_silenzio(self.app.telegram.avv()["silenzio_notturno"])
        if not fascia:
            return None
        da, a = fascia
        lt = time.localtime(ora)
        g0 = _ore_locali(lt)
        fine = g0 + a * 60
        inizio = (g0 if da < a else g0 - 86400) + da * 60
        if ora < fine:  # riepilogo prima della fine del silenzio: si racconta la notte fino a ora
            return (inizio, ora) if inizio < ora else None
        return inizio, fine

    def _notte_righe(self, ora):
        """Righe (testo HTML) sulle grandi oscillazioni avvenute nel silenzio notturno; vuoto se e' stata una notte tranquilla."""
        w = self._finestra_notte(ora)
        if not w:
            return ""
        ini, fin = w
        db, cfg = self.app.db, self.app.cfg.leggi()
        soglia = float(cfg["avvisi"]["silenzio_notturno"].get("oscillazione_gradi") or 2.0)
        righe = []
        t = q_serie(db, "casa.temperatura", ini, fin)
        if t:
            lo, hi = min(v for _, v in t), max(v for _, v in t)
            if hi - lo >= soglia:
                righe.append(f"🏠 In casa tra {num_it(lo)} e {num_it(hi)} °C")
        u = q_serie(db, "casa.umidita", ini, fin)
        if u:
            ts_max, v_max = max(u, key=lambda x: x[1])
            if v_max > soglie_umidita(self.app)[0]:
                righe.append(f"💧 Umidità fino a {num_it(v_max, 0)} % (alle {hhmm(ts_max)})")
        hm = lambda x: hhmm(x)
        for ts, cod, _liv, _testo, chiuso in reversed(db.eventi_recenti(100)):
            if ini <= ts < fin:
                fino = f"alle {hm(chiuso)}" if chiuso else "ancora aperto"
                righe.append(f"⚠️ {esc_html(TITOLI.get(cod, cod))}: dalle {hm(ts)} {fino}")
        return "\n".join(righe)

    def riepilogo(self):
        tg = self.app.telegram
        c = tg.avv()["riepilogo_mattina"]
        if not c.get("attivo") or not tg.destinazioni():
            return
        lt = time.localtime()
        try:
            if lt.tm_hour * 60 + lt.tm_min < _minuti(c["ora"]):
                return
        except (ValueError, KeyError):
            return
        oggi = time.strftime("%Y-%m-%d", lt)
        if self.app.db.meta_get("tg_riepilogo_giorno") == oggi:
            return
        oggi0 = _ore_locali(lt)
        ieri0 = oggi0 - 86400
        ora = int(time.time())
        tol = tolleranza(self.app)
        e = calcola_efficienza(self.app.db, ieri0, oggi0, tol, ora)
        g = e["giorni"][0] if e["giorni"] else None
        if not g:      # ieri senza dati: non ne arriveranno
            self.app.db.meta_set("tg_riepilogo_giorno", oggi)
            return
        casa = [v for _, v in q_serie(self.app.db, "casa.temperatura", ieri0, oggi0)]
        est = [v for _, v in q_serie(self.app.db, "ciclo.esterna", ieri0, oggi0)]
        aperti = self.app.db.eventi_aperti()
        anom = ("\n⚠️ Anomalie aperte: " + ", ".join(esc_html(TITOLI.get(x[1], x[1])) for x in aperti)) if aperti else "\n✅ Nessuna anomalia aperta."
        righe_notte = self._notte_righe(ora)
        if righe_notte:
            anom += "\n\n🌙 <b>Di notte</b>\n" + righe_notte
        extra = {"energia": num_it(el_totale(g)), "cop": ("~" if cop_approssimato(g["dt_casa"], g["dt_acs"]) else "") + num_it(g["cop"], 2) if g["cop"] else "—",
                 "ore_casa": num_it(g["min_casa"] / 60), "ore_acs": num_it(g["min_acs"] / 60), "cicli": e["cicli"]["casa"]["n"],
                 "casa_min": num_it(min(casa)) if casa else "—", "casa_max": num_it(max(casa)) if casa else "—",
                 "esterna": num_it(sum(est) / len(est)) if est else "—", "anomalie": anom,
                 "data": time.strftime("%d/%m", time.localtime(ieri0 + 3600))}
        tg.accoda("riepilogo", "riepilogo", "info", "", 0, 0, extra, forza=True)
        self.app.db.meta_set("tg_riepilogo_giorno", oggi)


def avvia_telegram_e_sentinella(app):
    app.telegram = Telegram(app)
    app.telegram.collega()
    app.sentinella = Sentinella(app)
    app.sentinella.start()
    app.bus.append(app.sentinella.avvisa_subito)
    ok, err = (app.telegram.attivo(), app.telegram.credenziali()[2])
    if app.cfg.leggi()["telegram"]["abilitato"] and not ok:
        log.info("Telegram: avvisi non attivi (%s)", err)
    elif ok:
        log.info("Telegram: avvisi attivi")
#@@PARTE impostazioni@@
# ==========================================================================
# PAGINA IMPOSTAZIONI (stato dei collegamenti + modifica di config.json dal pannello)
# ==========================================================================

import string

AVVIO = time.time()

# Tipi di campo: testo, segreto (si scrive ma non si rilegge), bool, int, float, ora (HH:MM), lungo (testo su piu' righe),
# scelta (menu a tendina: opzioni = [[valore, etichetta], ...])
def _c(chiave, tipo, et, aiuto="", **kw):
    return {"chiave": chiave, "tipo": tipo, "et": et, "aiuto": aiuto, **kw}


ETICHETTE_ALLARME = {'minuti': ['Per quanti minuti di fila', 'int', 1, 1440],
 'sotto_gradi': ['Avvisa sotto (°C)', 'float', -30, 90],
 'sotto_lmin': ['Avvisa sotto (L/min)', 'float', 0, 60],
 'scarto_sopra_gradi': ['Scarto sopra la curva (°C)', 'float', 1, 40],
 'scarto_gradi': ['Scarto sotto la curva (°C)', 'float', 1, 40],
 'durata_minima_min': ["Un ciclo è 'breve' se dura meno di (minuti)", 'int', 1, 120],
 'quanti': ["Quanti eventi fanno scattare l'avviso", 'int', 1, 100],
 'ore': ['Periodo controllato (ore)', 'float', 0.5, 48],
 'sotto': ['Avvisa sotto (COP)', 'float', 0.5, 10],
 'ore_minime': ['Ore minime di lavoro per valutarlo', 'float', 0.5, 24],
 'ritardo_minuti': ['Aspetta prima di avvisare (minuti)', 'int', 0, 1440]}     # etichetta, tipo, minimo, massimo


def schema_impostazioni():
    # «propria»: la pagina Avvisi quelle sezioni le disegna a modo suo (righe come nel Registro), non come riquadro di campi
    sezioni, dopo = [[dict(s, campi=[_c(**c) for c in s["campi"]]) for s in gruppo]
                     for gruppo in ([{'id': 'canali',
  'propria': True,
  'campi': [{'chiave': 'telegram.abilitato', 'tipo': 'bool', 'et': 'Invia gli avvisi su Telegram'}]},
 {'id': 'umidita',
  'propria': True,
  'campi': [{'chiave': 'umidita.giallo',
             'tipo': 'float',
             'et': 'Soglia gialla (%)',
             'aiuto': "Predefinita 60. Sopra, il valore diventa giallo in Dashboard e parte l'avviso.",
             'min': 20,
             'max': 100},
            {'chiave': 'umidita.rosso',
             'tipo': 'float',
             'et': 'Soglia rossa (%)',
             'aiuto': 'Predefinita 70. Deve essere maggiore della gialla.',
             'min': 20,
             'max': 100},
            {'chiave': 'umidita.minuti',
             'tipo': 'int',
             'et': 'Avvisa dopo (minuti di fila)',
             'aiuto': 'Evita gli avvisi per un picco breve (una doccia).',
             'min': 1,
             'max': 1440},
            {'chiave': 'umidita.rientro_punti',
             'tipo': 'float',
             'et': 'Rientro sotto la soglia di (punti)',
             'aiuto': "Evita messaggi continui se l'umidità oscilla attorno alla soglia.",
             'min': 0,
             'max': 20}]},
 {'id': 'consegna',
  'propria': True,
  'campi': [{'chiave': 'avvisi.silenzio_notturno.attivo', 'tipo': 'bool', 'et': 'Silenzio notturno attivo'},
            {'chiave': 'avvisi.silenzio_notturno.da', 'tipo': 'ora', 'et': 'Dalle'},
            {'chiave': 'avvisi.silenzio_notturno.a', 'tipo': 'ora', 'et': 'Alle'},
            {'chiave': 'avvisi.silenzio_notturno.anche_errori',
             'tipo': 'bool',
             'et': 'Silenzia anche gli errori gravi'},
            {'chiave': 'avvisi.silenzio_notturno.oscillazione_gradi',
             'tipo': 'float',
             'et': 'Oscillazione notturna da segnalare (°C)',
             'aiuto': 'Nel riepilogo del mattino (se attivo) aggiungo cosa è successo durante il silenzio: temperatura '
                      'in casa variata di almeno questi gradi, umidità sopra la soglia gialla, avvisi scattati.',
             'min': 0.5,
             'max': 20},
            {'chiave': 'avvisi.promemoria_ore',
             'tipo': 'float',
             'et': 'Promemoria ogni (ore)',
             'aiuto': "Se l'anomalia resta aperta. 0 = mai.",
             'min': 0,
             'max': 168},
            {'chiave': 'avvisi.max_messaggi_ora',
             'tipo': 'int',
             'et': "Massimo messaggi all'ora",
             'min': 1,
             'max': 200},
            {'chiave': 'avvisi.riepilogo_mattina.attivo', 'tipo': 'bool', 'et': 'Riepilogo di ieri ogni mattina'},
            {'chiave': 'avvisi.riepilogo_mattina.ora', 'tipo': 'ora', 'et': 'Ora del riepilogo'}]},
 {'id': 'testi',
  'titolo': 'Testi dei messaggi',
  'nota': 'Valgono per Telegram e per le notifiche (che mostrano il testo senza formattazione). HTML semplice '
          '(<b>grassetto</b>, <i>corsivo</i>). Segnaposto: {impianto} {testo} {titolo} {ora} {data} {durata}. Il '
          'riepilogo ha i suoi: {energia} {cop} {ore_casa} {ore_acs} {cicli} {casa_min} {casa_max} {esterna} '
          '{anomalie}.',
  'campi': [{'chiave': 'avvisi.nome_impianto', 'tipo': 'testo', 'et': 'Nome mostrato nei messaggi'},
            {'chiave': 'avvisi.messaggi.apertura_errore', 'tipo': 'lungo', 'et': 'Problema grave'},
            {'chiave': 'avvisi.messaggi.apertura_avviso', 'tipo': 'lungo', 'et': 'Avviso'},
            {'chiave': 'avvisi.messaggi.ripristino', 'tipo': 'lungo', 'et': 'Tutto risolto'},
            {'chiave': 'avvisi.messaggi.promemoria', 'tipo': 'lungo', 'et': 'Promemoria'},
            {'chiave': 'avvisi.messaggi.riepilogo', 'tipo': 'lungo', 'et': 'Riepilogo del mattino'},
            {'chiave': 'avvisi.messaggi.sbrinamento_inizio',
             'tipo': 'lungo',
             'et': 'Sbrinamento iniziato',
             'aiuto': 'Segnaposto: {impianto} {esterna} {ora}.'},
            {'chiave': 'avvisi.messaggi.sbrinamento_fine',
             'tipo': 'lungo',
             'et': 'Sbrinamento finito',
             'aiuto': 'Segnaposto: {impianto} {durata} {consumo}.'},
            {'chiave': 'avvisi.messaggi.finestre_chiudi',
             'tipo': 'lungo',
             'et': 'Puoi chiudere le finestre',
             'aiuto': 'Segnaposto: {impianto} {calo} {um}.'}]}], [{'id': 'netatmo',
  'titolo': 'Netatmo (Smarther)',
  'campi': [{'chiave': 'netatmo.home_id', 'tipo': 'testo', 'et': 'ID della casa'},
            {'chiave': 'netatmo.room_id', 'tipo': 'testo', 'et': 'ID della stanza (Smarther)'},
            {'chiave': 'generale.intervallo_netatmo_secondi',
             'tipo': 'int',
             'et': 'Leggi lo Smarther ogni (secondi)',
             'min': 30,
             'max': 3600},
            {'chiave': 'netatmo.webhook_attivo',
             'tipo': 'bool',
             'et': 'Usa i webhook di Netatmo (serve l’indirizzo pubblico in config.json)',
             'aiuto': 'Netatmo avvisa il pannello appena lo Smarther cambia qualcosa, e lo Smarther si legge davvero '
                      'solo ogni 15 minuti. Se manca l’indirizzo o qualcosa non torna, il pannello legge come '
                      'prima.'}]},
 {'id': 'stazione',
  'titolo': 'Stazione meteo vicina (umidità e sole)',
  'nota': "Facoltativo. Incolla l'indirizzo dei dati grezzi di una stazione WeatherLink vicina "
          '(https://www.weatherlink.com/embeddablePage/getData/<codice>, col codice che sta nell’indirizzo della '
          "pagina della stazione). Il pannello ogni 10 minuti legge l'umidità, che mostra nella card Esterna della "
          'Dashboard, e la radiazione solare, che salva per le analisi. Vuoto = funzione spenta.',
  'campi': [{'chiave': 'stazione.url',
             'tipo': 'testo',
             'et': 'Indirizzo dei dati',
             'aiuto': 'Deve iniziare con https:// e stare su weatherlink.com.'}]},
 {'id': 'telegram',
  'titolo': 'Telegram',
  'nota': 'Il token del bot si può inserire qui oppure in un tuo file .json (per esempio quello di un altro bot): se '
          'il file è indicato ha la precedenza. Gli avvisi si accendono e si provano in Impostazioni → Avvisi.',
  'campi': [{'chiave': 'telegram.bot_token',
             'tipo': 'segreto',
             'et': 'Token del bot',
             'aiuto': 'Quello che ti ha dato BotFather.'},
            {'chiave': 'telegram.chat_id',
             'tipo': 'testo',
             'et': 'Chat ID',
             'aiuto': 'Il tuo numero di chat con il bot.'}]},
 {'id': 'dispositivi',
  'titolo': 'Dispositivi',
  'nota': 'Per la pagina Dispositivi. Tutto facoltativo. I loghi non li fornisco io: metti i tuoi file nella cartella '
          '"dati/loghi" (smarther.svg, samsung.svg, netatmo.svg, bticino.svg; vanno bene anche .png).',
  'campi': [{'chiave': 'dispositivi.ip_pdc',
             'tipo': 'testo',
             'et': 'IP della pompa di calore',
             'aiuto': 'Per es. 192.168.1.50. La pompa non lo comunica: serve solo per mostrarlo nella pagina '
                      'Dispositivi.'},
            {'chiave': 'dispositivi.mac_pdc',
             'tipo': 'testo',
             'et': 'MAC della pompa di calore',
             'aiuto': 'Per es. 28:6B:B4:00:00:00. Lo trovi nel router.'},
            {'chiave': 'dispositivi.ip_smarther',
             'tipo': 'testo',
             'et': 'IP dello Smarther',
             'aiuto': 'Per es. 192.168.1.51.'},
            {'chiave': 'dispositivi.mac_smarther',
             'tipo': 'testo',
             'et': 'MAC dello Smarther',
             'aiuto': 'Se lo lasci vuoto si usa quello che comunica Netatmo.'},
            {'chiave': 'dispositivi.modello_smarther',
             'tipo': 'scelta',
             'et': 'Modello dello Smarther',
             'aiuto': 'Netatmo dice solo "BNS": qui scegli l\'articolo che hai (è scritto sulla scatola o sul retro).',
             'opzioni': [['', 'Non specificato'],
                         ['XW8002', 'XW8002 · da incasso'],
                         ['XM8002', 'XM8002 · da incasso'],
                         ['XG8002', 'XG8002 · da incasso'],
                         ['XW8002W', 'XW8002W · da parete (solo bianco)']]},
            {'chiave': 'dispositivi.loghi_bianchi',
             'tipo': 'bool',
             'et': 'Mostra i loghi in bianco',
             'aiuto': 'Utile se un logo è scuro e sul tema scuro non si legge.'}]},
 {'id': 'accessoweb',
  'titolo': 'Durata dell’accesso',
  'campi': [{'chiave': 'generale.sessione_giorni',
             'tipo': 'int',
             'et': 'Giorni prima di rifare il login',
             'min': 1,
             'max': 365}]},
 {'id': 'tariffa',
  'titolo': "Costo dell'energia",
  'nota': "Se metti il prezzo, il pannello mostra quanto costa l'energia della pompa (stima: kWh della pompa per il "
          'prezzo, senza quota fissa).',
  'campi': [{'chiave': 'tariffa.prezzo_kwh',
             'tipo': 'float',
             'et': "Prezzo dell'energia (€ per kWh)",
             'aiuto': 'Per esempio 0.28. Con 0 i costi non si vedono.',
             'min': 0,
             'max': 5}]},
 {'id': 'bollitore',
  'titolo': 'Bollitore',
  'nota': 'Serve alla «Salute del bollitore» (pagina Efficienza) per trasformare il calo di temperatura di notte in '
          'watt.',
  'campi': [{'chiave': 'bollitore.litri',
             'tipo': 'int',
             'et': 'Litri del bollitore',
             'aiuto': 'Per es. 300.',
             'min': 50,
             'max': 2000}]},
 {'id': 'storico',
  'titolo': 'Storico dei dati',
  'nota': 'Più indietro dei giorni indicati tengo una media ogni N minuti invece di un punto al minuto: i grafici '
          "vecchi restano ma il database non cresce all'infinito.",
  'campi': [{'chiave': 'conservazione.dati_completi_giorni',
             'tipo': 'int',
             'et': 'Giorni con dati dettagliati',
             'min': 30,
             'max': 3650},
            {'chiave': 'conservazione.media_minuti',
             'tipo': 'int',
             'et': 'Dopo, una media ogni (minuti)',
             'min': 5,
             'max': 240}]},
 {'id': 'backup',
  'titolo': 'Backup',
  'nota': 'Ogni notte il pannello fa un pacchetto .tar.xz con database, config.json, plugin e loghi nella cartella '
          '"dati/backup"; se in config.json è indicato un bucket lo carica lì e cancella la copia locale. Per '
          'rimettere una copia: python pdc_pannello.py ripristina (a pannello fermo).',
  'campi': [{'chiave': 'backup.attivo', 'tipo': 'bool', 'et': 'Backup automatico notturno'},
            {'chiave': 'backup.copie',
             'tipo': 'int',
             'et': 'Quante copie tenere sul disco',
             'aiuto': 'Le più vecchie vengono cancellate. Con il bucket è il tetto delle copie non ancora caricate (la '
                      'scadenza di quelle caricate la decide il bucket).',
             'min': 1,
             'max': 60}]}])]
    sezioni += [dict(s, fonte=i) for i, f in FONTI.items() for s in f.get("impostazioni", [])]     # sezioni delle fonti (conf.json)
    sezioni += dopo
    allarmi = []
    for codice, regola in ALLARMI_DEFAULT.items():
        if not isinstance(regola, dict):
            continue
        info = ALLARMI.get(codice, {})
        campi = [_c(f"allarmi.{codice}.attivo", "bool", "Attivo")]
        for k in regola:
            if k in ETICHETTE_ALLARME:
                et, tipo, mn, mx = ETICHETTE_ALLARME[k]
                campi.append(_c(f"allarmi.{codice}.{k}", tipo, et, min=mn, max=mx))
        if not info.get("informativo"):
            et, tipo, mn, mx = ETICHETTE_ALLARME["ritardo_minuti"]
            campi.append(_c(f"allarmi.{codice}.ritardo_minuti", tipo, et, "Se si risolve prima, non ti avviso.", min=mn, max=mx))
        allarmi.append({"id": codice, "titolo": TITOLI.get(codice, codice), "descrizione": info.get("descrizione", ""),
                        "campi": campi, "soglie": info.get("soglie", [])})
    tab = {'telegram': 'collegamenti',
 'canali': 'avvisi',
 'consegna': 'avvisi',
 'umidita': 'avvisi',
 'testi': 'avvisi',
 'collegamenti': 'collegamenti',
 'refresh': 'collegamenti',
 'netatmo': 'collegamenti',
 'stazione': 'collegamenti',
 'accessoweb': 'accesso',
 'dispositivi': 'collegamenti',
 'tariffa': 'dati',
 'bollitore': 'dati',
 'backup': 'dati',
 'storico': 'dati'}
    for s in sezioni:  # in quale tab della pagina sta ogni riquadro
        s["tab"] = tab.get(s["id"], "dati")
    sezioni += sezioni_plugin()
    return sezioni, allarmi


def _tutti_i_campi():
    sezioni, allarmi = schema_impostazioni()
    return {c["chiave"]: c for s in sezioni + allarmi for c in s["campi"]}


_cache_db = {"t": 0, "v": None}


def info_database(app):
    if time.time() - _cache_db["t"] < 300 and _cache_db["v"]:
        return _cache_db["v"]
    n, primo = app.db.uno("SELECT COUNT(*), MIN(ts) FROM misure")
    try:
        peso = os.path.getsize(app.db.path) / 1e6
    except OSError:
        peso = None
    v = {"righe": n, "dal": primo, "mb": round(peso, 1) if peso is not None else None}
    _cache_db.update(t=time.time(), v=v)
    return v


def stato_stazione(app):
    """Riga di stato della stazione meteo vicina per Impostazioni: testo breve (vuoto se la funzione è spenta)."""
    i = stazione_info(app)
    if i is None:
        return ""
    if i["umidita"] is None:
        if i["errore"]:
            return "Non riesco a leggere la stazione: " + i["errore"]
        return "La stazione non manda dati nuovi dalle " + hhmm(i["ts"]) if i["ts"] else "In attesa del primo dato…"
    quando = hhmm(i["ts"]) if i["ts"] else "?"
    return f"Umidità esterna {num_it(i['umidita'])} % · ultimo dato della stazione alle {quando}" + (" · ultima lettura non riuscita" if i["errore"] else "")


def stato_collegamenti(app):
    cfg = app.cfg.leggi()
    srv = {s.sigla: s for s in app.servizi}

    def sv(sigla):
        s = srv.get(sigla)
        return {"ultimo_ok": s.stato["ultimo_ok"], "messaggio": s.stato["messaggio"]} if s else {"ultimo_ok": None, "messaggio": None}
    tg, err = telegram_pronto(app)
    nt = cfg["netatmo"]
    return {
        "versione": VERSIONE, "python": sys.version.split()[0], "demo": app.demo,
        "avviato": int(AVVIO), "porta": cfg["generale"]["porta"], "cartella": str(app.base),
        "fonte": {"nome": app.fonte["nome"], **sv(app.fonte.get("sigla")), "accesso": info_accesso(app), "lettura": app.fonte.get("etichetta_lettura"),
                  "righe": FUNZIONI[app.fonte_id]["righe_stato"](app) if "righe_stato" in FUNZIONI[app.fonte_id] else []} if "lettore" in FUNZIONI[app.fonte_id] else None,
        "fonte_dal": {"nome": app.fonte["nome"], "ts": app.db.cambio_fonte()} if app.db.cambio_fonte() else None,
        "netatmo": {**sv("nt"), "token_scade": int(float(nt.get("expires_at") or 0)) or None,
                    "configurato": bool(nt.get("client_id") and nt.get("refresh_token"))},
        "telegram": {"abilitato": bool(cfg["telegram"]["abilitato"]), "attivo": tg.attivo(), "problema": err,
                     "ultimo_ok": tg.stato["ultimo_ok"], "messaggio": tg.stato["messaggio"]},
        "stazione": stato_stazione(app),
        "database": info_database(app),
        "eventi_aperti": len(app.db.eventi_aperti()),
    }


VUOTI = {"testo": "", "lungo": "", "ora": "", "scelta": "", "bool": False}     # campo senza valore; i numeri: 0


@api("/api/impostazioni")
def api_impostazioni(app, q):
    ora = int(time.time())
    cfg = app.cfg.leggi()
    sezioni, allarmi = schema_impostazioni()
    sezioni = [s for s in sezioni if s.get("fonte", app.fonte_id) == app.fonte_id]   # le sezioni di una fonte spenta non si vedono
    for s in sezioni + allarmi:
        for c in s["campi"]:
            v = _leggi_percorso(cfg, c["chiave"])
            if v is None and c.get("default") is not None:
                v = c["default"]
            if c["tipo"] == "segreto":
                c["valore"], c["impostato"] = "", bool(v)
            else:
                c["valore"] = VUOTI.get(c["tipo"], 0) if v is None else v
    plugin_con_base(sezioni, cfg)
    out = cornice(app, ora)
    out.update({"stato": stato_collegamenti(app), "sezioni": sezioni, "allarmi": allarmi,
                "utente": cfg["accesso"].get("utente") or "", "password_min": PASSWORD_MIN})
    return out


def _valida_numero(c, v):
    try:
        x = leggi_decimale(v)
    except ValueError:
        return None, "Scrivi un numero"
    if not math.isfinite(x) or x < c.get("min", -1e9) or x > c.get("max", 1e9):
        return None, f"Deve stare tra {c.get('min')} e {c.get('max')}"
    return (round(x) if c["tipo"] == "int" else x), None


def _valida_ora(v):
    try:
        m = _minuti(str(v))
    except ValueError:
        return None, "Scrivi l'ora come HH:MM"
    if not (0 <= m < 1440) or len(str(v)) != 5:
        return None, "Scrivi l'ora come HH:MM"
    return str(v), None


def _valida_modello(s):
    """Testi con segnaposto {nome}: solo il nome tra le graffe, niente {testo.qualcosa} o {testo[0]}."""
    try:
        s.format_map(_Sicuro({}))
        campi = [nome for _, nome, _, _ in string.Formatter().parse(s) if nome is not None]
    except (ValueError, IndexError, AttributeError, KeyError, TypeError):
        return None, "Le parentesi graffe non tornano: i segnaposto vanno scritti come {testo}"
    if not all(re.fullmatch(r"\w+", nome) for nome in campi):
        return None, "I segnaposto vanno scritti come {testo}: solo il nome tra le graffe"
    return s, None


def _valida_rete(chiave, s):
    """Indirizzo della stazione meteo, IP e MAC dei dispositivi; gli altri testi passano."""
    if not s:
        return s, None
    if chiave == "stazione.url" and not stazione_url_valido(s):
        return None, "Scrivi un indirizzo https:// di weatherlink.com"
    if chiave in ("dispositivi.ip_pdc", "dispositivi.ip_smarther"):
        try:
            ipaddress.IPv4Address(s)
        except ValueError:
            return None, "Scrivi un indirizzo IP, per es. 192.168.1.50"
    if chiave in ("dispositivi.mac_pdc", "dispositivi.mac_smarther"):
        mac = _mac_normale(s)
        if not mac or len(s) != 17:
            return None, "Scrivi un indirizzo MAC, per es. 28:6B:B4:00:00:00"
        return mac, None
    return s, None


def _valida(c, v):
    """-> (valore_pulito, errore)"""
    t = c["tipo"]
    if t == "bool":
        return (v, None) if isinstance(v, bool) else (None, "Valore non valido")
    if t in ("int", "float"):
        return _valida_numero(c, v)
    if t == "ora":
        return _valida_ora(v)
    if t == "scelta":
        return (v, None) if any(v == o[0] for o in c.get("opzioni", [])) else (None, "Scelta non valida")
    s = str(v if v is not None else "")
    if len(s) > 4000:
        return None, "Testo troppo lungo"
    return _valida_modello(s) if t == "lungo" else _valida_rete(c["chiave"], s.strip())


@api_post("/api/impostazioni/salva")
def salva_impostazioni(app, corpo, h):
    if app.demo:
        return {"ok": False, "errore": "In modalità demo non si salva nulla."}
    mod = corpo.get("modifiche")
    campi = _tutti_i_campi()
    if not isinstance(mod, dict) or not mod:
        return {"ok": True, "salvati": 0}
    puliti, errori = {}, {}
    for chiave, v in mod.items():
        c = campi.get(chiave)
        if not c:
            errori[chiave] = "Impostazione sconosciuta"
            continue
        if c["tipo"] == "segreto" and not str(v).strip():
            continue                      # vuoto = non cambiare
        val, err = _valida(c, v)
        if err:
            errori[chiave] = err
        else:
            puliti[chiave] = val
    if "umidita.giallo" in puliti or "umidita.rosso" in puliti:
        giallo, rosso = soglie_umidita(app)
        g, r = puliti.get("umidita.giallo", giallo), puliti.get("umidita.rosso", rosso)
        if float(r) <= float(g) and "umidita.rosso" not in errori and "umidita.giallo" not in errori:
            errori["umidita.rosso"] = "Deve essere maggiore della soglia gialla."
    if errori:
        return {"ok": False, "errori": errori}

    def scrivi(raw):
        for k, v in puliti.items():
            _scrivi_percorso(raw, k, v)
    app.cfg.aggiorna(scrivi)
    log.info("Impostazioni modificate dal pannello: %s", ", ".join(sorted(k for k in puliti if campi[k]["tipo"] != "segreto"))
             + (" (+ segreti)" if any(campi[k]["tipo"] == "segreto" for k in puliti) else ""))
    if any(k.startswith("plugin.") for k in puliti):
        plugin_sincronizza(app)
    riavvio = [k for k in puliti if k.startswith("generale.")]
    return {"ok": True, "salvati": len(puliti), "riavvio": bool(riavvio)}


@api_post("/api/impostazioni/telegram-prova")
def prova_telegram(app, corpo, h):
    if app.demo:
        return {"ok": False, "messaggio": DEMO_NIENTE_INVIO}
    tg, err = telegram_pronto(app)
    if err:
        return {"ok": False, "messaggio": err}
    ok, msg = tg.invia_ora(tg.formatta("prova", "prova", "info", ""))
    return {"ok": ok, "messaggio": "Messaggio inviato: guarda Telegram." if ok else msg}


@api("/api/push/chiave")
def push_chiave(app, q):
    try:
        return {"chiave": telegram_pronto(app)[0].push.chiave_pubblica()}
    except ImportError:
        return {"errore": PUSH_MANCA}


@api_post("/api/push/iscrivi")
def push_iscrivi(app, corpo, h):
    if app.demo:
        return {"ok": False, "messaggio": DEMO_NIENTE_INVIO}
    err = telegram_pronto(app)[0].push.iscrivi(corpo, h.headers.get("Origin") or "")
    return {"ok": not err, "messaggio": err or "Notifiche attive su questo dispositivo."}


@api_post("/api/push/togli")
def push_togli(app, corpo, h):
    telegram_pronto(app)[0].push.togli(corpo.get("endpoint"))
    return {"ok": True, "messaggio": "Notifiche spente su questo dispositivo."}


@api_post("/api/push/prova")
def push_prova(app, corpo, h):
    tg = telegram_pronto(app)[0]
    if corpo.get("endpoint") not in tg.push.indirizzi():
        return {"ok": False, "messaggio": "Questo dispositivo non risulta iscritto: spegni e riaccendi le notifiche."}
    ok, msg = tg.manda(corpo["endpoint"], "prova", tg.formatta("prova", "prova", "info", ""))
    return {"ok": ok, "messaggio": "Notifica inviata." if ok else msg}


def _password_giusta(app, h, pw, acc):
    """La password per le azioni delicate: un errore conta come tentativo fallito e fa aspettare."""
    if verifica_password(str(pw), acc.get("password_hash") or ""):
        return True
    app.limite.fallito(ip_client(h))
    time.sleep(1.0)
    return False


@api_post("/api/impostazioni/password")
def cambia_password(app, corpo, h):
    if app.demo:
        return {"ok": False, "messaggio": "In modalità demo non si cambia la password."}
    if app.limite.bloccato(ip_client(h), da_casa(h)):
        return {"ok": False, "messaggio": "Troppi tentativi. Riprova più tardi."}
    acc = app.cfg.leggi()["accesso"]
    if not _password_giusta(app, h, corpo.get("attuale", ""), acc):
        return {"ok": False, "messaggio": "La password attuale non è corretta."}
    nuova = str(corpo.get("nuova", ""))
    if len(nuova) < PASSWORD_MIN:
        return {"ok": False, "messaggio": f"La nuova password deve avere almeno {PASSWORD_MIN} caratteri."}
    nuovo_hash = hash_password(nuova)
    utente = str(corpo.get("utente", "")).strip() or acc.get("utente")
    app.cfg.aggiorna(lambda raw: raw.setdefault("accesso", {}).update(password_hash=nuovo_hash, utente=utente, password=""))
    app.sessioni.elimina_altre(h._cookie("pdc_sid"))
    app.limite.ok(ip_client(h))
    log.info("Password del pannello cambiata dal pannello (le altre sessioni sono state chiuse)")
    return {"ok": True, "messaggio": "Fatto. Gli altri dispositivi dovranno rifare il login."}


# --------------------------------------------------------------------------
# Registro del pannello (Impostazioni > Registro): ultime righe del log, senza segreti
# --------------------------------------------------------------------------

_SEGRETI = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=\-]{8,}"), r"\1***"),
    (re.compile(r"(?i)((?:access_token|refresh_token|client_secret|secret|password|passwd|pat|token|api_key|apikey)[\"']?\s*[:=]\s*[\"']?)[^\s,\"'}&]+"), r"\1***"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{30,}\b"), "***"),
    (re.compile(r"(/plugin/)[^\s\"'?]+"), r"\1***"),             # le rotte pubbliche dei plugin contengono un segreto
    (re.compile(r"(/nt/)[^\s\"'?]+"), r"\1***"),                 # idem il webhook Netatmo (segreto da 32 caratteri: sotto la soglia della regola generica)
    (re.compile(r"[A-Za-z0-9_\-]{40,}"), "***"),
]


def pulisci_riga(t):
    for rx, sost in _SEGRETI:
        t = rx.sub(sost, t)
    return t


def leggi_coda_log(percorso, n=120, max_byte=300_000):
    """Ultime n righe del log: [{livello, testo}]. Le righe senza data (traceback) ereditano il livello della precedente."""
    try:
        with open(percorso, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - max_byte))
            testo = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    righe = testo.splitlines()[-n:]
    rx, liv, out = re.compile(r"^\d\d/\d\d \d\d:\d\d:\d\d (\w+) "), "INFO", []
    for r in righe:
        m = rx.match(r)
        if m:
            liv = m.group(1)
        out.append({"livello": liv, "testo": pulisci_riga(r)})
    return out


STORICO_GIORNI = 30


@api("/api/storico")
def api_storico(app, q):
    """Anomalie (quelle aperte anche se piu' vecchie) e sbrinamenti, piu' recenti per primi."""
    ora = int(time.time())
    da = ora - STORICO_GIORNI * 86400
    anomalie = app.db.tutti("SELECT ts, codice, livello, testo, chiuso_ts FROM eventi WHERE chiuso_ts IS NULL OR ts>=?", da)
    voci = [{"ts": ts, "titolo": TITOLI.get(codice, codice), "testo": testo, "livello": livello,
             "fine": chiuso,
             "min": None if chiuso is None else round((chiuso - ts) / 60)} for ts, codice, livello, testo, chiuso in anomalie]
    voci += [{"ts": s["ts"], "titolo": "Sbrinamento", "min": None if s["incorso"] else s["min"]}
             for s in elenco_sbrinamenti(app.db, da, ora, ora)["elenco"]]
    voci.sort(key=lambda v: v["ts"], reverse=True)
    return {"giorni": STORICO_GIORNI, "voci": voci}


@api("/api/registro")
def api_registro(app, q):
    n = q_int(q, "righe", 150, 20, 400)
    base = app.base

    def peso(p):
        try:
            return os.path.getsize(p)
        except OSError:
            return 0
    dbp = str(app.db.path)
    cfg_b = app.cfg.leggi().get("backup") or {}
    cart = cartella_backup(app)
    copie = pacchetti(cart) if cart.is_dir() else []
    return {
        "righe": leggi_coda_log(base / "log" / "pdc_pannello.log", n),
        "db_byte": peso(dbp) + peso(dbp + "-wal"), "log_byte": peso(base / "log" / "pdc_pannello.log"),
        "backup_ts": app.db.meta_num("backup_ts") or None,
        "backup_copie": len(copie), "backup_bucket": bool(cfg_b.get("bucket")),
        "backup_errore": app.db.meta_num("backup_errore") or None, "backup_attivo": bool(cfg_b.get("attivo", True)),
        "versione": VERSIONE, "avviato": int(AVVIO), "ora": int(time.time()),
    }


@api_post("/api/database/reset")
def reset_database(app, corpo, h):
    """Azzera i dati raccolti (misure, stati, cicli, anomalie). Restano config.json, la password e i login.
    Prima di toccare qualcosa fa una copia del database; se la copia non riesce non cancella niente."""
    if app.demo:
        return {"ok": False, "messaggio": "In modalità demo non si azzera niente."}
    if app.limite.bloccato(ip_client(h), da_casa(h)):
        return {"ok": False, "messaggio": "Troppi tentativi. Riprova più tardi."}
    if str(corpo.get("conferma", "")).strip() != "RESETTA":
        return {"ok": False, "messaggio": "Per confermare scrivi esattamente RESETTA (tutto maiuscolo)."}
    acc = app.cfg.leggi()["accesso"]
    if not _password_giusta(app, h, corpo.get("password", ""), acc):
        return {"ok": False, "messaggio": "La password non è corretta: non ho cancellato niente."}
    cart = cartella_backup(app)
    copia = cart / f"prima-del-reset-{time.strftime('%d-%m-%Y-%H%M%S')}.db"
    try:
        cart.mkdir(parents=True, exist_ok=True)
        app.db.copia_in(copia)
        if not copia.exists() or copia.stat().st_size < 4096:
            raise OSError("la copia è vuota")
        copia = comprimi_db(copia)
    except Exception as e:
        copia.unlink(missing_ok=True)
        log.error("Reset database annullato: copia non riuscita (%s)", e)
        return {"ok": False, "messaggio": f"Non sono riuscito a fare la copia di sicurezza ({e}): non ho cancellato niente."}
    with app.db.scrivi() as c:
        for tab in ("misure", "stati", "ultimo", "ciclo", "eventi", "finestre"):
            c.execute(f"DELETE FROM {tab}")
        c.execute("DELETE FROM meta WHERE k IN ('tg_notificati', 'fin_soglie')")
    try:
        vacuum(app.db)
    except Exception:
        log.exception("reset: compattazione non riuscita (non è grave)")
    log.warning("DATABASE AZZERATO dal pannello (da %s). Copia di sicurezza: %s", ip_client(h), copia.name)
    for s in app.servizi:
        s.sveglia.set()     # rileggi subito: i primi dati ricompaiono in pochi secondi
    return {"ok": True, "messaggio": "Database azzerato. I dati ricominciano da adesso.", "copia": copia.name}
#@@PARTE manutenzione@@
# ==========================================================================
# MANUTENZIONE DELLO STORICO (il database non cresce all'infinito)
# ==========================================================================

import lzma
import shutil
import tarfile
import tempfile
from contextlib import suppress

CONSERVAZIONE_DEFAULT = {'_nota': "Gli ultimi 'dati_completi_giorni' giorni restano dettagliati (un punto al minuto circa). Più indietro il "
          "pannello tiene una media ogni 'media_minuti' minuti: i grafici vecchi restano, il file non cresce. Lo fa da "
          'solo, di notte. Su richiesta: python pdc_pannello.py compatta',
 'dati_completi_giorni': 365,
 'media_minuti': 15,
 'elimina_dati_grezzi_ciclo': True}
BACKUP_DEFAULT = {'_nota': 'Ogni notte il pannello fa un pacchetto .tar.xz (database, config.json, plugin e loghi) nella cartella '
          "indicata (di solito dati/backup). Senza 'bucket' resta li' (sullo stesso computer: copialo ogni tanto "
          "altrove) e si tengono le ultime 'copie'. Con 'bucket' (destinazione di rclone, per es. "
          "'backup:nome-bucket') il pacchetto va in giornalieri/ (il primo del mese anche in mensili/) e la copia "
          'locale si cancella; la scadenza la decide il bucket. Se il caricamento non riesce la copia resta (al '
          "massimo 'copie') e si riprova. 'rclone_config': file di configurazione di rclone, se non e' quello "
          'predefinito. Su richiesta: python pdc_pannello.py backup',
 'attivo': True,
 'cartella': 'dati/backup',
 'copie': 7,
 'bucket': '',
 'rclone_config': ''}
SERIE_CUMULATIVE = ("en.totale_wh", "en.calore_wh")     # contatori che crescono: si tiene l'ultimo valore, non la media


def _di_notte():
    """Tra le 3 e le 6: l'ora in cui si fanno i lavori pesanti."""
    return 3 <= time.localtime().tm_hour < 6


def compatta_storico(db, giorni, minuti, ora=None, elimina_blob=True, blocco_giorni=5, progresso=None):
    """Sostituisce i punti piu' vecchi di 'giorni' con una media ogni 'minuti' minuti. Si puo' rilanciare: non fa danni."""
    ora = int(ora or time.time())
    passo = max(60, int(minuti) * 60)
    limite = ora - int(giorni) * 86400
    limite -= limite % passo
    prima = tolti = 0
    with closing(db._c()) as c:
        series = [r[0] for r in c.execute("SELECT DISTINCT serie FROM ultimo")]
        primo = c.execute("SELECT MIN(ts) FROM misure").fetchone()[0]
    if primo is None or primo >= limite:
        return {"prima": 0, "tolti": 0, "blob": 0, "limite": limite}
    for serie in series:
        t0 = primo - primo % passo
        while t0 < limite:
            t1 = min(limite, t0 + max(1, blocco_giorni * 86400 // passo) * passo)   # fine blocco sempre su un confine di media: altrimenti una media verrebbe tagliata a meta'
            with db.scrivi() as c:
                gruppi = c.execute(
                    "SELECT ts/?1 AS b, COUNT(*), AVG(valore), MAX(ts) FROM misure WHERE serie=?2 AND ts>=?3 AND ts<?4 "
                    "GROUP BY b HAVING COUNT(*)>1", (passo, serie, t0, t1)).fetchall()
                for b, n, media, ultimo_ts in gruppi:
                    valore = media
                    if serie in SERIE_CUMULATIVE:
                        valore = c.execute("SELECT valore FROM misure WHERE serie=? AND ts=?", (serie, ultimo_ts)).fetchone()[0]
                    c.execute("DELETE FROM misure WHERE serie=? AND ts>=? AND ts<?", (serie, b * passo, (b + 1) * passo))
                    c.execute(SQL_MISURA, (serie, b * passo + passo // 2, round(valore, 3)))
                    prima += n
                    tolti += n - 1
            t0 = t1
        if progresso:
            progresso(serie)
    blob = 0
    if elimina_blob:
        with db.scrivi() as c:
            blob = c.execute("DELETE FROM ciclo WHERE ts<?", (limite,)).rowcount
    with db.scrivi() as c:
        c.execute("DELETE FROM sessioni WHERE scade<?", (ora,))
        c.execute("DELETE FROM eventi WHERE chiuso_ts IS NOT NULL AND chiuso_ts<?", (ora - 730 * 86400,))
    return {"prima": prima, "tolti": tolti, "blob": blob, "limite": limite}


def cartella_backup(app):
    """La cartella dei backup (config backup.cartella, di solito dati/backup), come percorso assoluto."""
    cart = Path(app.cfg.leggi()["backup"].get("cartella") or "dati/backup")
    return cart if cart.is_absolute() else app.base / cart


class ErroreBackup(Exception):
    pass


def _rclone(c, *argomenti):
    """Lancia rclone e restituisce quello che scrive; ErroreBackup se non riesce."""
    cmd = ["rclone"] + (["--config", c["rclone_config"]] if c.get("rclone_config") else []) + ["--retries", "2"] + [str(a) for a in argomenti]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ErroreBackup(f"rclone non eseguito ({e})") from e
    if r.returncode:
        righe = [x for x in r.stderr.splitlines() if x.strip()]
        errore = next((x for x in righe if "ERROR" in x or "Error" in x), righe[-1] if righe else f"codice {r.returncode}")
        raise ErroreBackup(errore[:300])
    return r.stdout


def _crea_pacchetto(app, cart):
    """pdc-GG-MM-AAAA-HHMMSS.tar.xz con pdc.db (copia coerente, controllata), config.json, plugin e loghi."""
    dest = cart / f"pdc-{time.strftime('%d-%m-%Y-%H%M%S')}.tar.xz"
    tmp = dest.with_name(dest.name + ".tmp")
    senza_cache = lambda i: None if "__pycache__" in i.name else i
    try:
        with tempfile.TemporaryDirectory(dir=cart) as lavoro:
            copia = Path(lavoro) / "pdc.db"
            app.db.copia_in(copia)
            with closing(sqlite3.connect(str(copia))) as dst:
                if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ErroreBackup("la copia del database non e' integra")
            tmp.touch()
            riservato(tmp)
            with tarfile.open(tmp, "w:xz") as tar:     # xz livello 6 (il predefinito)
                tar.add(copia, "pdc.db")
                tar.add(app.cfg.path, "config.json")
                push = app.base / "dati" / "push.json"      # chiave e telefoni iscritti alle notifiche
                if push.is_file():
                    tar.add(push, "push.json")
                for cartella, nome in ((app.base / "plugin", "plugin"), (app.base / "dati" / "loghi", "loghi")):
                    if cartella.is_dir():
                        tar.add(cartella, nome, filter=senza_cache)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def pacchetti(cart):
    """I pacchetti presenti nella cartella, dal piu' vecchio al piu' nuovo."""
    return sorted(cart.glob("pdc-*.tar.xz"), key=lambda f: (f.stat().st_mtime, f.name))


def _carica(c, cart):
    """Carica sul bucket tutti i pacchetti in attesa e cancella ognuno solo a caricamento riuscito. -> righe per il registro"""
    base = str(c["bucket"]).rstrip("/")
    fatti = []
    for f in pacchetti(cart):
        mese = f.name[7:14]                      # MM-AAAA
        peso = f.stat().st_size / 1e6
        _rclone(c, "copyto", f, f"{base}/giornalieri/{f.name}")     # rclone controlla l'impronta di quello che ha caricato
        dove = "giornalieri/"
        mensili = _rclone(c, "lsf", "--files-only", f"{base}/mensili/").split()
        if not any(n[7:14] == mese for n in mensili):
            _rclone(c, "copyto", f, f"{base}/mensili/{f.name}")
            dove += " e mensili/"
        f.unlink()
        fatti.append(f"{f.name} ({peso:.1f} MB) caricato nel bucket in {dove}, copia locale cancellata")
    return fatti


def fai_backup(app):
    """Fa il pacchetto e, se c'e' un bucket, lo carica. -> righe che raccontano cosa e' successo; ErroreBackup se non riesce."""
    c = app.cfg.leggi()["backup"]
    cart = cartella_backup(app)
    cart.mkdir(parents=True, exist_ok=True)
    nuovo = _crea_pacchetto(app, cart)
    peso = nuovo.stat().st_size / 1e6
    # tetto alle copie sul disco: senza bucket sono le copie da tenere, col bucket quelle rimaste in attesa
    for vecchio in pacchetti(cart)[:-max(1, int(c.get("copie") or 7))]:
        vecchio.unlink(missing_ok=True)
    if not c.get("bucket"):
        return [f"{nuovo.name} ({peso:.1f} MB) in {cart}"]
    return _carica(c, cart)


def esegui_backup(app):
    """fai_backup + memoria dell'esito (la pagina Registro lo mostra). -> (riuscito, righe)"""
    try:
        righe = fai_backup(app)
    except (ErroreBackup, OSError, sqlite3.Error, tarfile.TarError) as e:
        app.db.meta_set("backup_errore", int(time.time()))
        return False, [str(e)]
    app.db.meta_set("backup_ts", int(time.time()))
    app.db.meta_set("backup_errore", 0)
    return True, righe


def vacuum(db):
    with db.lock, closing(db._c()) as c:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.isolation_level = None
        c.execute("VACUUM")


class Manutenzione(Giro):
    """Ogni notte (tra le 3 e le 6) compatta lo storico; se il pannello era spento, recupera al primo avvio utile."""

    def __init__(self, app):
        super().__init__("manutenzione", app)

    partenza_s = 300

    def lavoro(self):
        try:
            self.controlla()
        except Exception:
            log.exception("errore nella manutenzione dello storico")
        try:
            self.controlla_backup()
        except Exception:
            log.exception("errore nel backup")
        return 3600

    def controlla_backup(self):
        db = self.app.db
        c = self.app.cfg.leggi().get("backup") or {}
        if not c.get("attivo", True):
            return
        ultimo = db.meta_num("backup_ts")
        notte = _di_notte()
        if time.time() - ultimo > 20 * 3600 and (notte or time.time() - ultimo > 3 * 86400):
            riuscito, righe = esegui_backup(self.app)
            if riuscito:
                for r in righe:
                    log.info("Backup: %s", r)
            else:
                log.error("Backup NON riuscito: %s. Le copie non caricate restano in %s; riprovo piu' tardi.", righe[0], cartella_backup(self.app))

    def controlla(self):
        db = self.app.db
        ultimo = db.meta_num("manutenzione_ts")
        scaduta = time.time() - ultimo > 36 * 3600
        notte = _di_notte()
        if not (scaduta and (notte or time.time() - ultimo > 5 * 86400)):
            return
        c = self.app.cfg.leggi()["conservazione"]
        esito = compatta_storico(db, max(30, int(c["dati_completi_giorni"])), max(5, int(c["media_minuti"])),
                                 elimina_blob=bool(c["elimina_dati_grezzi_ciclo"]))
        db.meta_set("manutenzione_ts", int(time.time()))
        if esito["tolti"] or esito["blob"]:
            log.info("Manutenzione storico: tolti %d punti vecchi (sostituiti da medie) e %d dati grezzi", esito["tolti"], esito["blob"])
        with closing(db._c()) as cx:
            cx.execute("PRAGMA wal_checkpoint(PASSIVE)")


def cmd_backup(app):
    riuscito, righe = esegui_backup(app)
    if not riuscito:
        print(f"Backup NON riuscito: {righe[0]}")
        print(f"Le copie non caricate restano in {cartella_backup(app)}.")
        return 1
    for r in righe:
        print("Backup:", r)
    if not (app.cfg.leggi().get("backup") or {}).get("bucket"):
        print("Copia questa cartella anche su un altro disco: se il computer si rompe, la copia qui con lui.")
    return 0


def comprimi_db(copia):
    """copia.db -> copia.db.xz (le copie di sicurezza fatte prima di un reset o di un ripristino)."""
    dest = copia.with_name(copia.name + ".xz")
    dest.touch()
    riservato(dest)
    with open(copia, "rb") as f, lzma.open(dest, "wb") as g:
        shutil.copyfileobj(f, g)
    copia.unlink()
    return dest


def _estrai_copia(percorso, lavoro):
    """Da un pacchetto .tar.xz o da una copia .db.xz -> (database, config.json o None) dentro la cartella 'lavoro'.
    Del pacchetto estrae anche plugin/ e loghi/, se ci sono."""
    db, cfg = Path(lavoro) / "pdc.db", None
    if percorso.name.endswith(".tar.xz"):
        with tarfile.open(percorso, "r:xz") as tar:
            for nome in ("pdc.db", "config.json", "push.json"):      # si leggono solo questi, per nome
                try:
                    sorgente = tar.extractfile(nome)
                except KeyError:
                    continue
                if sorgente is None:
                    continue
                dest = Path(lavoro) / nome
                with sorgente, open(dest, "wb") as g:
                    shutil.copyfileobj(sorgente, g)
                if nome == "config.json":
                    cfg = dest
            for m in tar.getmembers():          # solo file veri dentro le due cartelle: niente collegamenti ne' «..»
                parti = m.name.split("/")
                if m.isfile() and len(parti) > 1 and parti[0] in ("plugin", "loghi") and not {"", ".", ".."} & set(parti) and "\\" not in m.name:
                    dest = Path(lavoro, *parti)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(m) as sorgente, open(dest, "wb") as g:
                        shutil.copyfileobj(sorgente, g)
    else:
        with lzma.open(percorso, "rb") as f, open(db, "wb") as g:
            shutil.copyfileobj(f, g)
    return db, cfg


def _rimetti_mancanti(app, lavoro):
    """Plugin, loghi e iscrizioni alle notifiche della copia che qui non ci sono. Quelli presenti non si toccano: potrebbero essere piu' nuovi."""
    push, dest = Path(lavoro, "push.json"), app.base / "dati" / "push.json"
    if push.is_file() and not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(push, dest)
        riservato(dest)
        print("Rimesso push.json")
    for nome, cartella in (("plugin", app.base / "plugin"), ("loghi", app.base / "dati" / "loghi")):
        for f in sorted(Path(lavoro, nome).rglob("*")):
            dest = cartella / f.relative_to(Path(lavoro, nome))
            if f.is_file() and not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
                print(f"Rimesso {nome}/{dest.relative_to(cartella).as_posix()}")


def _info_copia(percorso):
    """(righe di misure, ultimo dato) di una copia del database, aprendola in sola lettura; None se non e' valida."""
    try:
        with closing(sqlite3.connect(Path(percorso).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as c:
            if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return None
            nomi = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"misure", "stati", "ultimo"} <= nomi:
                return None
            n, ultimo = c.execute("SELECT COUNT(*), MAX(ts) FROM misure").fetchone()
            return n, ultimo
    except sqlite3.Error:
        return None


def _elenca_copie(cart, copie):
    """Stampa le copie numerate; restituisce per ognuna se e' leggibile."""
    print(f"Copie trovate in {cart}:\n")
    valide = []
    for i, f in enumerate(copie, 1):
        try:
            with tempfile.TemporaryDirectory() as lavoro:
                info = _info_copia(_estrai_copia(f, lavoro)[0])
        except (OSError, EOFError, lzma.LZMAError, tarfile.TarError):
            info = None
        if info:
            _, ultimo = info
            fino = time.strftime("%d/%m/%Y %H:%M", time.localtime(ultimo)) if ultimo else "nessun dato"
            print(f"  {i}. {f.name}   {f.stat().st_size / 1e6:.1f} MB   dati fino al {fino}")
        else:
            print(f"  {i}. {f.name}   NON VALIDA (danneggiata o incompleta)")
        valide.append(info is not None)
    return valide


def _metti_da_parte(app, cart, stamp):
    """Copia di sicurezza del database attuale (None se non c'e')."""
    cart.mkdir(parents=True, exist_ok=True)
    dbp = Path(app.db.path)
    if not dbp.exists():
        return None
    dest = cart / f"prima-del-ripristino-{stamp}.db"
    try:
        app.db.copia_in(dest)
    except sqlite3.Error:  # database guasto: si tiene com'e', per eventuali recuperi a mano
        dest.unlink(missing_ok=True)
        shutil.copy2(dbp, dest)
    print(f"Database attuale messo da parte in {dest}.xz")
    return dest


def _sostituisci(app, cart, scelta_f, stamp, leggi):
    dbp = Path(app.db.path)
    with tempfile.TemporaryDirectory() as lavoro:
        db_c, cfg_c = _estrai_copia(scelta_f, lavoro)
        tmp = dbp.with_name(dbp.name + ".tmp")
        shutil.copy2(db_c, tmp)
        riservato(tmp)
        for estr in ("-wal", "-shm"):       # solo ora che il ricambio e' pronto: senza -wal il database attuale resta monco
            with suppress(OSError):
                Path(str(dbp) + estr).unlink()
        os.replace(tmp, dbp)
        print(f"Fatto: il database e' tornato a {scelta_f.name}.")
        _rimetti_mancanti(app, lavoro)
        if cfg_c:
            print("\nNella copia c'e' anche config.json. ATTENZIONE: i token rinnovabili (Netatmo e quelli della fonte dei dati) in una copia vecchia "
                  "possono essere scaduti o gia' usati, e il pannello poi non si collega piu'.")
            if leggi("Rimetto anche config.json? (s/N): ").strip().lower() in ("s", "si", "y", "yes"):
                shutil.copy2(app.cfg.path, cart / f"prima-del-ripristino-{stamp}-config.json")
                riservato(cart / f"prima-del-ripristino-{stamp}-config.json")
                shutil.copy2(cfg_c, app.cfg.path)
                riservato(app.cfg.path)
                print("config.json ripristinato (quello di prima e' nella cartella backup).")


def cmd_ripristina(app, leggi=input):
    """Rimette al suo posto una copia del database (e, se vuoi, di config.json). Solo a pannello fermo."""
    if not app.blocca_istanza():
        print("Il pannello e' acceso (o c'e' un'altra copia in esecuzione): fermalo, poi rilancia questo comando.")
        return 1
    try:
        cart = cartella_backup(app)
        copie = (sorted(list(cart.glob("pdc-*.tar.xz")) + list(cart.glob("prima-del-*.db.xz")),
                        key=lambda f: f.stat().st_mtime, reverse=True) if cart.is_dir() else [])
        if not copie:
            print(f"Non trovo nessuna copia in {cart}. Il backup si fa con:  python pdc_pannello.py backup")
            if (app.cfg.leggi().get("backup") or {}).get("bucket"):
                print("Le copie caricate stanno nel bucket: scaricane una (.tar.xz), mettila in quella cartella e rilancia.")
            return 1
        valide = _elenca_copie(cart, copie)
        scelta = leggi("\nQuale copia vuoi rimettere? (numero, invio per annullare): ").strip()
        if not scelta:
            print("Annullato, non ho toccato niente.")
            return 0
        if not scelta.isdigit() or not (1 <= int(scelta) <= len(copie)):
            print("Numero non valido: non ho toccato niente.")
            return 1
        k = int(scelta) - 1
        if not valide[k]:
            print("Quella copia non e' valida: scegline un'altra. Non ho toccato niente.")
            return 1
        scelta_f = copie[k]
        print(f"\nSto per sostituire il database ATTUALE con {scelta_f.name}.")
        print("I dati arrivati dopo quella copia andranno persi (una copia di sicurezza di quello attuale la faccio prima).")
        if leggi("Scrivi SI per confermare: ").strip().upper() != "SI":
            print("Annullato, non ho toccato niente.")
            return 0
        stamp = time.strftime("%d-%m-%Y-%H%M%S")
        da_parte = _metti_da_parte(app, cart, stamp)
        _sostituisci(app, cart, scelta_f, stamp, leggi)
        if da_parte:
            comprimi_db(da_parte)
        print("\nOra puoi riavviare il pannello.")
        return 0
    finally:
        app.sblocca_istanza()


def cmd_compatta(app):
    c = app.cfg.leggi()["conservazione"]
    giorni, minuti = max(30, int(c["dati_completi_giorni"])), max(5, int(c["media_minuti"]))
    try:
        peso0 = os.path.getsize(app.db.path) / 1e6
    except OSError:
        peso0 = 0
    print(f"Compatto lo storico oltre {giorni} giorni in medie da {minuti} minuti. Può volerci qualche minuto...")
    n = [0]

    def prog(serie):
        n[0] += 1
        print(f"  {n[0]:2d}. {serie}", end="\r")
    e = compatta_storico(app.db, giorni, minuti, elimina_blob=bool(c["elimina_dati_grezzi_ciclo"]), progresso=prog)
    print(f"\nPunti sostituiti: {e['prima']} -> {e['prima'] - e['tolti']}. Dati grezzi del ciclo tolti: {e['blob']}.")
    if e["tolti"] or e["blob"] or peso0 > 50:
        print("Recupero lo spazio sul disco (VACUUM)...")
        vacuum(app.db)
    app.db.meta_set("manutenzione_ts", int(time.time()))
    print(f"Fatto. Il file del database pesa {os.path.getsize(app.db.path) / 1e6:.1f} MB (prima {peso0:.1f} MB).")


def avvia_manutenzione(app):
    app.manutenzione = Manutenzione(app)
    app.manutenzione.start()


TEMPLATE["conservazione"] = copy.deepcopy(CONSERVAZIONE_DEFAULT)
TEMPLATE["backup"] = copy.deepcopy(BACKUP_DEFAULT)


aggiungi_default_pezzi()     # Telegram e allarmi: ora che le loro parti sono definite
#@@PARTE dispositivi@@
# ==========================================================================
# PAGINA DISPOSITIVI (pompa di calore e Smarther: identita', versioni, rete, storico delle versioni)
# ==========================================================================



def elenco_loghi(app):
    """I loghi che l'utente ha messo nella cartella dati/loghi: {nome: url}. Non ne fornisco io."""
    out = {}
    for nome in LOGHI_NOMI:
        for est in LOGHI_TIPI:
            f = app.base / "dati" / "loghi" / f"{nome}.{est}"
            try:
                if f.is_file():
                    out[nome] = f"/loghi/{nome}.{est}?v={int(f.stat().st_mtime)}"
                    break
            except OSError:
                pass
    return out


# --------------------------------------------------------------------------
# MAC scritto a mano: riconosciuto e messo in forma standard
# --------------------------------------------------------------------------

_RE_MAC = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{2}([:-])(?:[0-9a-fA-F]{2}\2){4}[0-9a-fA-F]{2})(?![0-9a-fA-F])")
def _mac_normale(testo):
    m = _RE_MAC.search(testo or "")
    if not m:
        return None
    mac = m.group(1).replace("-", ":").upper()
    return None if mac in ("FF:FF:FF:FF:FF:FF", "00:00:00:00:00:00") else mac


# --------------------------------------------------------------------------
# Costruzione delle schede
# --------------------------------------------------------------------------

def _riga(et, v=None, k="t", cls="", nota=""):
    """Una riga: k = t testo, c testo con pulsante Copia, d data (v = epoch), b etichetta colorata (cls)."""
    return {"et": et, "v": v if v not in ("", None) else None, "k": k, "cls": cls, "nota": nota}


WIFI_QUALITA = [[56, 'ottima', 'si'], [71, 'buona', 'si'], [86, 'sufficiente', 'warn'], [999, 'debole', 'off']]     # soglie di Netatmo (= -dBm)
MODI_SMARTHER = {'schedule': 'Programma',
 'home': 'Programma (in casa)',
 'manual': 'Manuale',
 'away': 'Assente',
 'hg': 'Antigelo',
 'off': 'Spento',
 'max': 'Massimo'}

# dal catalogo BTicino "Smarther2 with Netatmo": dati comuni a tutti gli articoli
CATALOGO_SMARTHER = [['Alimentazione', '110-240 V~ 50/60 Hz, 2 W max'],
 ['Uscita', '1 contatto in scambio libero da potenziale, 5(2) A'],
 ['Regolazione', '5-40 °C, passi di 0,5 °C'],
 ['Wi-Fi', '802.11 b/g/n, 2,4 GHz, WPA/WPA2'],
 ['Funzioni sul termostato', 'Temperatura manuale e Boost (30, 60 o 90 minuti)'],
 ['Senza internet', 'Continua a seguire il programma impostato (la app non funziona da remoto)']]
CATALOGO_ARTICOLI = {'XW8002': ['Da incasso (scatole 503E o tonde art. 500; cartongesso PB503/PB502)',
            "Bianco, nero o sabbia (secondo l'articolo)"],
 'XM8002': ['Da incasso (scatole 503E o tonde art. 500; cartongesso PB503/PB502)',
            "Bianco, nero o sabbia (secondo l'articolo)"],
 'XG8002': ['Da incasso (scatole 503E o tonde art. 500; cartongesso PB503/PB502)',
            "Bianco, nero o sabbia (secondo l'articolo)"],
 'XW8002W': ['Da parete (viti e tasselli)', 'Solo bianco']}


def _stato_connessione(ult, ora, serie_stato, valore_ok, serie_dato, tol):
    """-> (testo, classe) per l'etichetta Online/Offline."""
    r = ult.get(serie_stato)
    d = ult.get(serie_dato)
    if r and r.testo is not None and r.testo != valore_ok:
        return "Offline", "off"
    if d and ora - d.ts > tol:
        return "Dati non recenti", "warn"
    return ("Online", "si") if d or (r and r.testo == valore_ok) else ("—", "no")


def qualita_wifi(attenuazione):
    """(parola, classe) del segnale Wi-Fi; piu' il numero e' basso, meglio e'. Stessa scala per tutti gli apparecchi."""
    _, parola, colore = next(x for x in WIFI_QUALITA if attenuazione <= x[0])
    return parola.capitalize(), colore


def _riga_rete(ip, mac, etichetta_mac="MAC"):
    """IP e MAC come scritti in Impostazioni → Dispositivi: il server non e' nella rete di casa, non li puo' cercare."""
    manca = "Non impostato: scrivilo in Impostazioni → Dispositivi."
    return [_riga("IP", ip or None, "c", nota="" if ip else manca),
            _riga(etichetta_mac, mac or None, "c", nota="" if mac else manca)]


def _versioni_pdc(testo):
    try:
        voci = json.loads(testo)
    except (TypeError, ValueError):
        return []
    out, n_fw = [], 0
    for voce in voci:
        if not isinstance(voce, list) or len(voce) < 2:
            continue
        tipo, ver, descr = voce[0], voce[1], (voce[2] if len(voce) > 2 else "")
        if tipo == "Firmware":
            n_fw += 1
            et = f"Firmware scheda {n_fw}"
        else:
            et = "Software" if tipo == "Software" else str(tipo or "Versione")
        out.append(_riga(et + (f" ({descr})" if descr and descr != "Version" else ""), ver))
    return out


def _gruppi_pdc(t, e, cfg):
    """I riquadri della scheda della pompa. e = etichette e righe che esistono solo per la fonte in uso."""
    anno = t("info.pdc.anno")
    with contextlib.suppress(ValueError):
        anno = str(2000 + int(anno)) if anno else None
    agg = t("info.pdc.aggiornamento")
    id_dev = cfg
    for k in e.get("id_config", []):
        id_dev = id_dev.get(k) or {}
    return [
        {"titolo": "Identità", "righe": [
            _riga("Nome", t("info.pdc.nome")),
            _riga("Produttore", "Samsung Electronics"),
            _riga("Modello", t("info.pdc.binary"), "c"),
            _riga("Tipo", t("info.pdc.descrizione")),
            _riga("Anno di rilascio", anno),
            _riga("Numero di serie", t("info.pdc.seriale"), "c",
                  nota="" if t("info.pdc.seriale") else e.get("seriale_mancante", "")),
            _riga("Codice modello completo", t("info.pdc.modello"), "c"),
        ]},
        {"titolo": "Versioni", "righe": [
            _riga("Firmware modulo Wi-Fi", t("info.pdc.firmware")),
            *_versioni_pdc(t("info.pdc.versioni")),
            _riga("Piattaforma", t("info.pdc.piattaforma")),
            *([_riga(e["info.pdc.driver"], t("info.pdc.driver"))] if "info.pdc.driver" in e else []),
            _riga("Aggiornamento disponibile",
                  "Sì" if agg == "true" else "No" if agg == "false" else None, "b",
                  "warn" if agg == "true" else "no"),
        ]},
        {"titolo": "Identificativi", "righe": [
            *([_riga(e["id"], id_dev or None, "c")] if "id" in e else []),
            _riga("ID OCF", t("info.pdc.id_ocf"), "c"),
            _riga("ID profilo", t("info.pdc.vid"), "c"),
            *([_riga(e["registrata"], int(t("info.pdc.registrata")) if (t("info.pdc.registrata") or "").isdigit() else None, "d")] if "registrata" in e else []),
        ]},
        {"titolo": "Rete", "righe": _riga_rete(cfg["dispositivi"].get("ip_pdc", ""), _mac_normale(cfg["dispositivi"].get("mac_pdc", "")))},
    ]


def _riga_fissi_vecchi(app, ult):
    """Se i dati fissi sono rimasti da prima del cambio di fonte, una riga dice da dove vengono."""
    cambio = app.db.cambio_fonte()
    vecchi = [r for s, r in ult.items() if s.startswith("info.pdc.") and r.ts < cambio]
    if not vecchi:
        return []
    quando = max(r.ts for r in vecchi)
    nome = FONTI[fonte_in(app.db.storia_fonte(), quando)]["nome"]
    return [_riga("Dati fissi letti da", f"{nome}, il {datetime.fromtimestamp(quando).strftime('%d/%m/%Y')}")]


def _scheda_pdc(app, ult, cfg, ora, tol):
    t = colonna(ult, "testo")
    testo, cls = _stato_connessione(ult, ora, "pdc.salute", "online", "acs.temperatura", tol)
    e = app.fonte.get("dispositivi", {})
    gruppi = _gruppi_pdc(t, e, cfg)
    gruppi[0]["righe"] += [_riga(et, t(serie)) for serie, et in e.get("altre", {}).items()]     # righe solo di questa fonte
    if e.get("solo_con_dato"):      # spariscono le righe senza dato (quelle con una nota spiegano perche' mancano)
        gruppi = [dict(g, righe=righe) for g in gruppi if (righe := [x for x in g["righe"] if x["v"] is not None or x["nota"]])]
    gruppi[0]["righe"] += _riga_fissi_vecchi(app, ult)
    r = ult.get("acs.temperatura")
    return {"id": "pdc", "titolo": "Pompa di calore", "sotto": e.get("sotto", f"Samsung EHS · via {app.fonte['nome']}"),
            "loghi": ["samsung"], "marca": "Samsung",
            "stato": {"testo": testo, "cls": cls}, "ultimo_dato": r.ts if r else None, "gruppi": gruppi}


def _stato_smarther(app, t, num):
    """Le righe del riquadro «Stato» del termostato."""
    w = num("casa.wifi")
    if w is None:
        wifi = _riga("Qualità del Wi-Fi", None)
    else:
        parola, colore = qualita_wifi(w)
        wifi = _riga("Qualità del Wi-Fi", f"{parola} ({int(w)})", "b", colore,
                     "Il numero è quello di Netatmo: più è basso, meglio è.")
    richiesta = num("casa.richiesta_calore")
    modo = t("casa.modo") or t("info.nt.modo_termico")
    programma, programma_nota = _testo_programma(t("info.nt.programma"))
    return [
        _riga("Richiesta di calore", "Sì" if richiesta == 1.0 else "No" if richiesta == 0.0 else None, "b",
              "warn" if richiesta == 1.0 else "no"),
        _riga("Modalità", MODI_SMARTHER.get(modo, modo)),
        _riga("Programma orario", programma, nota=programma_nota),
        wifi,
        _riga_webhook(app),
    ]


def _identificativi_smarther(t, netatmo, id_mod, mac_nt):
    inst = t("info.nt.installato")
    return [
        _riga("ID modulo Netatmo" + (" (è il MAC)" if mac_nt else ""), id_mod, "c"),
        _riga("ID casa Netatmo", netatmo.get("home_id") or t("info.nt.casa_id"), "c"),
        _riga("ID stanza Netatmo", netatmo.get("room_id") or None, "c"),
        _riga("Installato su Netatmo", int(inst) if (inst or "").isdigit() else None, "d"),
    ]


def _scheda_smarther(app, ult, cfg, ora, tol):
    t, num = colonna(ult, "testo"), colonna(ult, "num")
    dc = cfg["dispositivi"]
    testo, cls = _stato_connessione(ult, ora, "casa.raggiungibile", "si", "casa.temperatura", tol * 2)
    mod = dc.get("modello_smarther", "")
    arti = CATALOGO_ARTICOLI.get(mod)
    id_mod = t("info.nt.id")
    mac_nt = _mac_normale(id_mod) if id_mod else None
    gruppi = [
        {"titolo": "Identità", "righe": [
            _riga("Nome", t("info.nt.nome")),
            dict(_riga("Produttore", "BTicino", "l"), logo="bticino", nota="con Netatmo"),
            _riga("Prodotto", "Smarther2 with Netatmo"),
            _riga("Articolo", mod or None, "c", nota="" if mod else "Sceglilo in Impostazioni → Dispositivi."),
            _riga("Tipo per Netatmo", t("info.nt.tipo")),
            _riga("Stanza", t("info.nt.stanza")),
            _riga("Casa", t("info.nt.casa")),
        ]},
        {"titolo": "Versioni", "righe": [
            _riga("Firmware", t("info.nt.firmware")),
        ]},
        {"titolo": "Stato", "righe": _stato_smarther(app, t, num)},
        {"titolo": "Identificativi", "righe": _identificativi_smarther(t, cfg["netatmo"], id_mod, mac_nt)},
        {"titolo": "Rete", "righe": _riga_rete(dc.get("ip_smarther", ""), _mac_normale(dc.get("mac_smarther", "")) or mac_nt)},
        {"titolo": "Dal catalogo BTicino", "righe": (
            ([_riga("Installazione", arti[0]), _riga("Colorazione", arti[1])] if arti else []) +
            [_riga(a, b) for a, b in CATALOGO_SMARTHER])},
    ]
    r = ult.get("casa.temperatura")
    return {"id": "smarther", "titolo": "Termostato", "sotto": "via Netatmo",
            "loghi": ["smarther"], "marca": "Smarther",
            "stato": {"testo": testo, "cls": cls}, "ultimo_dato": r.ts if r else None, "gruppi": gruppi}


def _riga_webhook(app):
    """Riga di stato dei webhook Netatmo (lo Smarther avvisa il pannello appena cambia qualcosa)."""
    nt = app.servizio("nt")
    if nt is None:
        return _riga("Webhook Netatmo", None)
    s = nt.wh.stato()
    ev = ("Ultimo evento: " + datetime.fromtimestamp(s["ultimo_evento"]).strftime("%H:%M:%S") + ".") if s["ultimo_evento"] else "Nessun evento ricevuto da quando il pannello è partito."
    if s["attivo"]:
        return _riga("Webhook Netatmo", "Attivi", "b", "si", ev + " Lo Smarther si legge davvero ogni 15 minuti.")
    return _riga("Webhook Netatmo", "Non attivi", "b", "no", (s["motivo"] or "in avvio").capitalize() + ". Intanto il pannello legge lo Smarther a intervalli, come prima.")


GIORNI_BREVI = ['Lun', 'Mar', 'Mer', 'Gio', 'Ven', 'Sab', 'Dom']


def _testo_programma(raw):
    """Programma dello Smarther in una frase: 'sempre 20°' oppure i giorni raggruppati con le fasce."""
    if not raw:
        return None, ""
    try:
        p = json.loads(raw)
    except ValueError:
        return None, ""
    if p.get("errore"):
        return "Formato non riconosciuto", ""
    fasce = p.get("fasce") or []
    if not fasce:
        return "Non disponibile", "Lo Smarther non ha restituito nessun programma orario."
    g = lambda v: _num_it(round(v, 1)) + "°"
    nome = f"«{p['nome']}»" if p.get("nome") else "A fasce"
    temps = {x[1] for x in fasce}
    if len(temps) == 1:
        return f"Fisso a {g(fasce[0][1])}", "Stessa temperatura 24 ore su 24, 7 giorni su 7: nessuna fascia."
    giorni = []
    for d in range(7):
        prima = [x for x in fasce if x[0] < d * 1440]
        riga = [(x[0] % 1440, x[1]) for x in fasce if d * 1440 <= x[0] < (d + 1) * 1440]
        if not riga or riga[0][0] > 0:
            riga.insert(0, (0, (prima or fasce)[-1][1]))
        giorni.append(" ".join(f"{m // 60:02d}:{m % 60:02d} {g(t)}" for m, t in riga))
    gruppi = []
    for d, txt in enumerate(giorni):
        if gruppi and gruppi[-1][1] == txt and gruppi[-1][0][-1] == d - 1:
            gruppi[-1][0].append(d)
        else:
            gruppi.append(([d], txt))
    parti = []
    for dd, txt in gruppi:
        nome_g = GIORNI_BREVI[dd[0]] if len(dd) == 1 else f"{GIORNI_BREVI[dd[0]]}–{GIORNI_BREVI[dd[-1]]}"
        parti.append(f"{nome_g}: {txt}")
    return nome, " · ".join(parti)


STORICO_SERIE = {
    "info.pdc.firmware": ("Pompa di calore", "Firmware modulo Wi-Fi"),
    "info.pdc.versioni": ("Pompa di calore", "Software e firmware schede"),
    "info.pdc.driver": ("Pompa di calore", next((f["dispositivi"]["info.pdc.driver"] for f in FONTI.values()
                                                  if "info.pdc.driver" in f.get("dispositivi", {})), "Driver")),
    "info.pdc.piattaforma": ("Pompa di calore", "Piattaforma"),
    "info.nt.firmware": ("Smarther", "Firmware"),
    **{s: ("Pompa di calore", et) for f in FONTI.values() for s, et in f.get("dispositivi", {}).get("altre", {}).items()},     # righe proprie di una fonte
}


def _leggibile(serie, v):
    if serie == "info.pdc.versioni":
        try:
            return "; ".join(f"{x[1]}" for x in json.loads(v) if isinstance(x, list) and len(x) > 1)
        except (TypeError, ValueError):
            return v
    return v


def storico_versioni(app, massimo=40):
    """{cambi: [{ts, dispositivo, cosa, prima, dopo}] dal piu' recente, iniziale: [{ts, dispositivo, cosa, valore}]}.
    Il primo valore visto di ogni serie non e' un cambio: finisce in 'iniziale' (cosa c'era quando il pannello ha iniziato)."""
    righe = app.db.tutti(f"SELECT ts, serie, valore FROM stati WHERE serie IN ({','.join('?' * len(STORICO_SERIE))}) "
                         "ORDER BY ts", *STORICO_SERIE)
    prec, cambi, iniziale = {}, [], []
    for ts, serie, v in righe:
        dev, cosa = STORICO_SERIE[serie]
        if serie in prec:
            cambi.append({"ts": ts, "dispositivo": dev, "cosa": cosa, "prima": _leggibile(serie, prec[serie]),
                          "dopo": _leggibile(serie, v)})
        else:
            iniziale.append({"ts": ts, "dispositivo": dev, "cosa": cosa, "valore": _leggibile(serie, v)})
        prec[serie] = v
    return {"cambi": cambi[::-1][:massimo], "iniziale": iniziale}


@api("/api/dispositivi")
def api_dispositivi(app, q):
    ora = int(time.time())
    cfg = app.cfg.leggi()
    cfg.setdefault("dispositivi", {})
    ult = app.db.ultimi_dict()
    tol = max(app.fonte["tempi"]["buco"], int(app.intervallo_pdc() * 3))
    out = cornice(app, ora)
    try:
        boost_riprendi(app)
    except Exception:
        log.exception("boost: ripresa del controllo")
    regolazioni, cron_regolazioni = regolazioni_dati(app, ult, ora)        # una lettura sola: serve sia qui sia alla cronologia
    out.update({
        "schede": [_scheda_pdc(app, ult, cfg, ora, tol), _scheda_smarther(app, ult, cfg, ora, tol)],
        "storico": storico_versioni(app),
        "installatore": impostazioni_installatore(app, ult, cron_regolazioni),
        "regolazioni": regolazioni,
        "boost": boost_dati(app, ult),
        "da_casa": (q.get("_casa") or ["1"])[0] == "1",
        "comandi": elenco_comandi(app),
        "loghi": elenco_loghi(app),
        "loghi_bianchi": bool(cfg["dispositivi"].get("loghi_bianchi")),
    })
    return out
# Impostazioni installatore (FSV) e regolazioni: lettura, valori ammessi, cronologia


# --------------------------------------------------------------------------
# Impostazioni installatore (FSV): quello che la pompa comunica, in sola lettura
# --------------------------------------------------------------------------
# Codice: (nome, unita', valore di riferimento, minimo, massimo). Le etichette sono mie, in italiano; il significato
# dei codici viene dal manuale Samsung EHS Mono (riassunto nella guida FSV di Dwellsee). Il valore di riferimento e'
# quello "di fabbrica" di quel manuale: puo' variare da modello a modello, quindi e' solo un'indicazione.
FSV_MENU = {'10': 'Limiti impostabili dal telecomando',
 '20': 'Curva climatica (Water Law)',
 '30': 'Acqua calda sanitaria',
 '40': 'Riscaldamento',
 '50': 'Altro'}
FSV_CATALOGO = {'1011': ["Raffrescamento: massima temperatura dell'acqua impostabile", '°C', 25, 18, 25],
 '1012': ["Raffrescamento: minima temperatura dell'acqua impostabile", '°C', 16, 5, 18],
 '1021': ['Raffrescamento: massima temperatura ambiente impostabile', '°C', 30, 28, 30],
 '1022': ['Raffrescamento: minima temperatura ambiente impostabile', '°C', 18, 18, 28],
 '1031': ["Riscaldamento: massima temperatura dell'acqua impostabile", '°C', 70, 37, 70],
 '1032': ["Riscaldamento: minima temperatura dell'acqua impostabile", '°C', 25, 15, 37],
 '1041': ['Riscaldamento: massima temperatura ambiente impostabile', '°C', 30, 18, 30],
 '1042': ['Riscaldamento: minima temperatura ambiente impostabile', '°C', 16, 16, 18],
 '1051': ['Acqua calda: massima temperatura impostabile', '°C', 55, 50, 70],
 '1052': ['Acqua calda: minima temperatura impostabile', '°C', 40, 30, 40],
 '2011': ['Curva riscaldamento: temperatura esterna, punto freddo', '°C', -10, -20, 5],
 '2012': ['Curva riscaldamento: temperatura esterna, punto caldo', '°C', 15, 10, 20],
 '2021': ['Curva riscaldamento zona 1: temperatura di mandata al punto freddo', '°C', 40, 17, 65],
 '2022': ['Curva riscaldamento zona 1: temperatura di mandata al punto caldo', '°C', 25, 17, 65],
 '2031': ['Curva riscaldamento zona 2: temperatura di mandata al punto freddo', '°C', 50, 17, 65],
 '2032': ['Curva riscaldamento zona 2: temperatura di mandata al punto caldo', '°C', 35, 17, 65],
 '2041': ['Curva climatica del riscaldamento: tipo di impianto', '', 1, 1, 2],
 '2051': ['Curva raffrescamento: temperatura esterna, punto freddo', '°C', 30, 25, 35],
 '2052': ['Curva raffrescamento: temperatura esterna, punto caldo', '°C', 40, 35, 45],
 '2061': ['Curva raffrescamento zona 1: temperatura di mandata più alta', '°C', 25, 5, 25],
 '2062': ['Curva raffrescamento zona 1: temperatura di mandata più bassa', '°C', 18, 5, 25],
 '2071': ['Curva raffrescamento zona 2: temperatura di mandata più alta', '°C', 18, 5, 25],
 '2072': ['Curva raffrescamento zona 2: temperatura di mandata più bassa', '°C', 5, 5, 25],
 '2081': ['Curva climatica del raffrescamento: tipo di impianto', '', 1, 1, 2],
 '2091': ['Termostato esterno 1 (zona 1, pavimento)', '', 0, 0, 4],
 '2092': ['Termostato esterno 2 (zona 2, ventilconvettori)', '', 0, 0, 4],
 '2093': ['Sensore ambiente del telecomando', '', 4, 1, 4],
 '3011': ['Acqua calda: bollitore e criterio di avvio', '', 1, 0, 2],
 '3021': ['Acqua calda: temperatura massima raggiunta dalla sola pompa di calore', '°C', 55, 45, 55],
 '3022': ['Acqua calda: spegnimento della pompa sotto il massimo', '°C', 0, 0, 10],
 '3023': ['Acqua calda: scarto tra spegnimento e riaccensione della pompa', '°C', 5, 5, 30],
 '3024': ['Riscaldamento: tempo minimo di funzionamento tra due cicli acqua calda', 'min', 5, 1, 20],
 '3025': ['Acqua calda: durata massima di un ciclo prima di tornare al riscaldamento', 'min', 30, 5, 95],
 '3026': ['Riscaldamento: durata massima dopo un ciclo acqua calda', 'ore', 3, 0.5, 10],
 '3031': ['Acqua calda: resistenza nel bollitore (BSH)', '', 1, 0, 1],
 '3032': ['Acqua calda: ritardo prima che parta la resistenza del bollitore', 'min', 20, 20, 95],
 '3033': ["Acqua calda: spegnimento della resistenza del bollitore sopra l'obiettivo", '°C', 0, 0, 4],
 '3041': ['Disinfezione anti-legionella', '', 1, 0, 1],
 '3042': ['Disinfezione: giorno della settimana', '', 5, 0, 7],
 '3043': ['Disinfezione: ora di avvio', 'ore', 23, 0, 23],
 '3044': ['Disinfezione: temperatura da raggiungere', '°C', 70, 40, 70],
 '3045': ['Disinfezione: tempo di mantenimento', 'min', 10, 5, 60],
 '3046': ['Disinfezione: durata massima del ciclo', 'ore', 8, 1, 24],
 '3051': ['Acqua calda: modo Forzato a tempo', '', 0, 0, 1],
 '3052': ['Acqua calda: durata del modo Forzato', '×10 min', 6, 3, 30],
 '3061': ['Acqua calda: pannello solare', '', 0, 0, 2],
 '3071': ['Valvola a 3 vie: posizione a riposo', '', 0, 0, 1],
 '3081': ['Potenza della resistenza di integrazione (BUH), primo stadio', 'kW', 2, 1, 6],
 '3082': ['Potenza della resistenza di integrazione (BUH), secondo stadio', 'kW', 2, 0, 6],
 '3083': ['Potenza della resistenza del bollitore (BSH)', 'kW', 3, 1, 6],
 '4011': ['Priorità tra riscaldamento e acqua calda', '', 0, 0, 1],
 '4012': ['Priorità al riscaldamento: temperatura esterna sotto la quale vale', '°C', 0, -15, 20],
 '4013': ['Riscaldamento: temperatura esterna oltre la quale si ferma', '°C', 35, 14, 45],
 '4021': ['Resistenza di integrazione (BUH) per il riscaldamento', '', 0, 0, 2],
 '4022': ['Se ci sono due resistenze: quale parte per prima', '', 2, 0, 2],
 '4023': ['Resistenza di integrazione: usata solo con temperatura esterna bassa', '', 1, 0, 1],
 '4024': ['Resistenza di integrazione: temperatura esterna sotto la quale può partire', '°C', 0, -25, 35],
 '4025': ["Sbrinamento: temperatura dell'acqua sotto la quale parte la resistenza", '°C', 15, 10, 55],
 '4031': ['Caldaia di supporto', '', 0, 0, 1],
 '4032': ['Caldaia di supporto: priorità', '', 0, 0, 1],
 '4033': ['Caldaia di supporto: temperatura esterna sotto la quale entra', '°C', -15, -20, 5],
 '4041': ['Valvola miscelatrice', '', 0, 0, 2],
 '4042': ['Miscelatrice: salto di temperatura (ΔT) obiettivo in riscaldamento', '°C', 10, 5, 15],
 '4043': ['Miscelatrice: salto di temperatura (ΔT) obiettivo in raffrescamento', '°C', 10, 5, 15],
 '4044': ['Miscelatrice: fattore di controllo (più alto = più reattiva)', '', 2, 1, 5],
 '4045': ['Miscelatrice: intervallo di controllo (più basso = più reattiva)', 'min', 2, 1, 30],
 '4046': ['Miscelatrice: tempo di corsa', '×10 s', 9, 6, 24],
 '4051': ['Pompa di circolazione a velocità variabile', '', 1, 0, 2],
 '4052': ['Pompa a velocità variabile: salto di temperatura (ΔT) obiettivo tra mandata e ritorno', '°C', 5, 2, 8],
 '4053': ['Pompa a velocità variabile: fattore di controllo', '', 2, 1, 3],
 '4061': ['Controllo a due zone (telecomando cablato Samsung)', '', 0, 0, 1],
 '5011': ["Fuori casa: temperatura dell'acqua in raffrescamento", '°C', 25, 5, 25],
 '5012': ['Fuori casa: temperatura ambiente in raffrescamento', '°C', 30, 18, 30],
 '5013': ["Fuori casa: temperatura dell'acqua in riscaldamento", '°C', 15, 15, 55],
 '5014': ['Fuori casa: temperatura ambiente in riscaldamento', '°C', 16, 16, 30],
 '5015': ["Fuori casa: temperatura dell'acqua, raffrescamento con curva climatica zona 1", '°C', 25, 5, 25],
 '5016': ["Fuori casa: temperatura dell'acqua, raffrescamento con curva climatica zona 2", '°C', 25, 5, 25],
 '5017': ["Fuori casa: temperatura dell'acqua, riscaldamento con curva climatica zona 1", '°C', 15, 15, 55],
 '5018': ["Fuori casa: temperatura dell'acqua, riscaldamento con curva climatica zona 2", '°C', 15, 15, 55],
 '5019': ['Fuori casa: temperatura del bollitore', '°C', 30, 30, 70],
 '5021': ['Acqua calda in modo Eco: di quanto si abbassa la temperatura', '°C', 5, 0, 40],
 '5022': ['Acqua calda in modo Eco: funzione risparmio', '', 0, 0, 1],
 '5023': ['Acqua calda in modo Eco: temperatura di riaccensione', '°C', 25, 0, 40],
 '5041': ['Limitazione nei picchi di consumo', '', 0, 0, 1],
 '5042': ['Componenti spenti durante un picco', '', 0, 0, 3],
 '5043': ['Segnale di picco: livello che lo attiva', '', 1, 0, 1],
 '5051': ['Controllo del rapporto di frequenza (0–10 V o Modbus)', '', 0, 0, 1],
 '5061': ['Ripartizione della capacità tra riscaldamento e acqua calda', '', None, None, None],
 '5081': ['Controllo con fotovoltaico', '', 0, 0, 1],
 '5082': ['Fotovoltaico: scarto di temperatura in raffrescamento', '°C', 1, 0, 5],
 '5083': ['Fotovoltaico: scarto di temperatura in riscaldamento', '°C', 1, 0, 5],
 '5091': ['Rete intelligente (smart grid)', '', 0, 0, 1],
 '5092': ['Rete intelligente: aumento della temperatura di riscaldamento', '°C', 2, 2, 5],
 '5093': ["Rete intelligente: aumento della temperatura dell'acqua calda", '°C', 5, 2, 5],
 '5094': ["Rete intelligente: temperatura massima dell'acqua calda", '', 0, 0, 1]}
# Spiegazioni brevi sotto il nome (dal manuale Samsung EHS Mono / Gen 6 e dalla guida FSV di Dwellsee)
FSV_NOTE = {'2041': 'Quale curva climatica vale per il riscaldamento: la 1 (pavimento) o la 2 (ventilconvettori).',
 '2091': 'Con 0 comanda il telecomando della pompa (metti a 0 sia 2091 sia 2092). Con 1 il compressore segue solo il '
         'termostato; da 2 a 4 segue il termostato o la curva climatica, il primo che scatta, e il numero decide la '
         'pompa di circolo a richiesta finita: ferma (2), accesa (3), 7 minuti ferma e 3 accesa (4).',
 '2092': 'Come 2091, per la seconda zona.',
 '2093': 'Con 1 il compressore segue solo il sensore ambiente del telecomando; da 2 a 4 segue il sensore o la curva '
         'climatica, e la pompa di circolo a richiesta finita fa come in 2091.',
 '3011': "0 = nessun bollitore. 1 = l'acqua calda riparte quando scende alla temperatura di accensione, 2 = a quella "
         'di spegnimento.',
 '3021': "Oltre questa temperatura il bollitore si scalda solo con la resistenza, se c'è.",
 '3022': 'La pompa si ferma a: massimo (o obiettivo) meno questo valore.',
 '3023': "Isteresi: la pompa riparte quando l'acqua scende di questo valore sotto la temperatura di spegnimento.",
 '3024': 'Vale solo quando riscaldamento e acqua calda sono richiesti insieme.',
 '3025': 'Vale solo quando riscaldamento e acqua calda sono richiesti insieme: poi si torna al riscaldamento.',
 '3026': 'Vale solo quando riscaldamento e acqua calda sono richiesti insieme.',
 '3031': 'Serve la resistenza elettrica dentro il bollitore.',
 '3032': 'Non conta nei modi Potenza e Forzato. In modo Eco la resistenza non si usa. Tienilo sotto il valore di 3025.',
 '3033': 'La resistenza si spegne a: obiettivo più questo valore.',
 '3041': 'Richiede la resistenza nel bollitore: riscalda il bollitore ad alta temperatura contro la legionella.',
 '3051': "Con 1 il modo Forzato dell'acqua calda finisce da solo dopo la durata di 3052.",
 '3071': 'Dove sta la valvola a 3 vie quando nessuno la comanda: 0 = riscaldamento, 1 = bollitore.',
 '4011': 'Con 1 il riscaldamento ha la precedenza solo se fuori fa meno di 4012.',
 '4012': 'Conta solo se 4011 = 1.',
 '4023': 'Con 1 la resistenza di integrazione parte solo sotto la temperatura esterna di 4024.',
 '4041': "Solo se c'è una valvola miscelatrice nell'impianto.",
 '4051': 'Con 2 la pompa di circolazione non supera il 70% della velocità.',
 '4061': 'Serve il telecomando cablato Samsung. Non serve con un termostato di terzi e vuole 2091 e 2092 a 0.',
 '5021': "Si toglie dalla temperatura impostata per l'acqua calda quando il modo è Eco.",
 '5041': 'Non può essere attivo insieme al controllo con fotovoltaico (5081).'}
_FSV_SINO = set(['3031', '3041', '3051', '4023', '4031', '4061', '5022', '5041', '5051', '5081', '5091'])
_FSV_VALORI = {c: {int(k): t for k, t in v.items()} for c, v in {'2091': {'0': 'Non usato',
          '1': 'Solo il termostato',
          '2': 'Termostato o curva, pompa ferma',
          '3': 'Termostato o curva, pompa accesa',
          '4': 'Termostato o curva, pompa 7 min ferma e 3 accesa'},
 '2093': {'1': 'Solo il sensore ambiente',
          '2': 'Sensore o curva, pompa ferma',
          '3': 'Sensore o curva, pompa accesa',
          '4': 'Sensore o curva, pompa 7 min ferma e 3 accesa'},
 '3011': {'0': 'Bollitore non usato',
          '1': 'Parte quando scende alla temperatura di accensione',
          '2': 'Parte quando scende alla temperatura di spegnimento'},
 '4011': {'0': "Priorità all'acqua calda", '1': 'Priorità al riscaldamento sotto la temperatura esterna di 4012'},
 '4021': {'0': 'Nessuna resistenza di integrazione', '1': 'Resistenza a due stadi', '2': 'Resistenza a uno stadio'},
 '4022': {'0': 'Partono insieme', '1': 'Prima la resistenza di integrazione', '2': 'Prima la resistenza del bollitore'},
 '4041': {'0': 'Non installata',
          '1': 'Controllo con salto di temperatura fisso (4042 e 4043)',
          '2': 'Controllo con il salto di temperatura della curva climatica'},
 '4051': {'0': 'Non usata', '1': 'Fino al 100% della velocità', '2': 'Fino al 70% della velocità'},
 '2041': {'1': 'Zona 1: pavimento radiante', '2': 'Zona 2: ventilconvettori o radiatori'},
 '2081': {'1': 'Zona 1: pavimento radiante', '2': 'Zona 2: ventilconvettori'},
 '3042': {'0': 'Domenica',
          '1': 'Lunedì',
          '2': 'Martedì',
          '3': 'Mercoledì',
          '4': 'Giovedì',
          '5': 'Venerdì',
          '6': 'Sabato',
          '7': 'Ogni giorno'},
 '3071': {'0': 'Verso il riscaldamento', '1': 'Verso il bollitore'},
 '5043': {'0': 'Segnale basso', '1': 'Segnale alto'},
 '5094': {'0': 'Solo pompa di calore (55 °C)', '1': 'Pompa e resistenza del bollitore (70 °C)'}}.items()}
_FSV_VALORI["2092"] = _FSV_VALORI["2091"]      # il termostato della zona 2 ha le stesse voci della zona 1
_FSV_MOLT = {'×10 min': [10, 'min'], '×10 s': [10, 's']}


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
REGOLAZIONI = {'acs_setpoint': {'nome': 'Temperatura obiettivo acqua calda',
                  'gruppo': 'Acqua calda',
                  'serie': 'acs.setpoint',
                  'tipo': 'num',
                  'unita': '°C'},
 'acs_modo': {'nome': 'Modo acqua calda', 'gruppo': 'Acqua calda', 'serie': 'pdc.modo', 'tipo': 'txt', 'unita': ''},
 'pompa_modo': {'nome': 'Modo della pompa', 'gruppo': 'Pompa', 'serie': 'risc.modo', 'tipo': 'txt', 'unita': ''}}     # come le scrive la fonte sta nel suo conf.json
REG_MODI = {'acs_modo': [['eco', 'Eco', "Scalda con la sola pompa di calore e tiene l'acqua un po' più fredda (vedi FSV 5021)."],
              ['std', 'Standard', ''],
              ['power', 'Potenza', "Scalda più in fretta: la resistenza del bollitore, se c'è, parte subito."],
              ['force',
               'Forzato',
               "Scalda subito al massimo dello sforzo (lo usa anche il Boost). Se l'FSV 3051 è attivo si ferma da solo "
               'dopo la durata di 3052.']],
 'pompa_modo': [['heat', 'Riscaldamento', ''],
                ['cool', 'Raffrescamento', "Manda acqua FREDDA nel circuito: d'inverno la casa si raffredda."],
                ['auto', 'Automatico', 'La pompa sceglie da sola tra caldo e freddo.']]}     # valore, nome, avviso da mostrare nella conferma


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
#@@PARTE controlli@@
# ==========================================================================
# COMANDI (accendi / spegni riscaldamento, acqua calda, Smarther)
# ==========================================================================
# Servono i permessi di SCRITTURA: quelli della fonte per la pompa, write_smarther di Netatmo per lo Smarther.
# Senza, il comando viene rifiutato e il pannello lo dice in italiano; la lettura continua a funzionare.



NOME_COMANDO = {'riscaldamento': 'Riscaldamento casa', 'acqua': 'Acqua calda sanitaria', 'smarther': 'Smarther'}
_lock_comandi = threading.Lock()
_ultime_azioni = {}


TROPPO_PRESTO = "Un attimo: la modifica precedente e' appena partita."

def _troppo_presto(chiave, secondi):
    """Antirimbalzo: True se la stessa azione e' partita meno di `secondi` fa; altrimenti la segna come partita adesso."""
    with _lock_comandi:
        if time.time() - _ultime_azioni.get(chiave, 0) < secondi:
            return True
        _ultime_azioni[chiave] = time.time()
        return False


def _sveglia_tra(sv, *ritardi):
    """Fa rileggere il servizio dopo ciascun ritardo (secondi): il servizio a volte e' lento ad aggiornare."""
    for ritardo in ritardi:
        t = threading.Timer(ritardo, sv.sveglia.set)
        t.daemon = True
        t.start()


def _rileggi_dopo(app, sigla):
    """Dopo un comando si rilegge lo stato dopo qualche secondo (e ancora un po' piu' tardi), cosi' la pagina si allinea."""
    sv = app.servizio(sigla)
    if not sv:
        return
    sv.ult_info = 0  # Netatmo: rilegge anche la modalita' della casa (homesdata)
    _sveglia_tra(sv, 4, 20)


def _nt_chiama(app, percorso, dati, come_json=False):
    """Una chiamata di scrittura a Netatmo. Se non va, ErroreAPI con la risposta vera di Netatmo (non una mia ipotesi)."""
    code, js = app.token_nt.chiama("POST", percorso, dati, come_json)
    if code >= 400 or (isinstance(js, dict) and "error" in js):
        testo = json.dumps(js, ensure_ascii=False)[:200] if js else ""
        raise ErroreAPI("richiesta", code, f"{percorso} -> HTTP {code} {testo}")


def _prova_in_ordine(tentativi, verifica=None):
    """Esegue i tentativi finche' uno riesce DAVVERO: una risposta "ok" di Netatmo non basta, se dopo qualche
    secondo lo stato non e' cambiato si passa al tentativo dopo. -> testo con il tentativo riuscito e gli scartati."""
    risposte = []
    for nome, f in tentativi:
        try:
            f()
        except ErroreAPI as e:
            risposte.append(f"{nome}: {e.messaggio}")
            continue
        if verifica:
            time.sleep(3)
            try:
                ok = verifica()
            except Exception:
                ok = None  # non riesco a controllare: mi fido della risposta
            if ok is False:
                risposte.append(f"{nome}: accettato da Netatmo ma lo stato non e' cambiato")
                continue
        return nome + (" (scartati: " + " | ".join(risposte) + ")" if risposte else "")
    raise ErroreAPI("richiesta", 0, "Netatmo non ha eseguito il comando. " + " | ".join(risposte)
                    + " (se compaiono 403/permessi: rigenera i token con write_smarther, vedi docs/comandi-e-regolazioni.md)")


def _nt_casa_stanza(app):
    cfg = app.cfg.leggi()["netatmo"]
    home, room = cfg.get("home_id"), cfg.get("room_id")
    if not home or not room:  # li scrive la lettura quando trova la casa
        ult = app.db.ultimi_dict()
        home = home or (ult.get("info.nt.casa_id") or (0, 0, 0, ""))[3]
        room = room or (ult.get("info.nt.stanza_id") or (0, 0, 0, ""))[3]
    if not home or not room:
        raise ErroreAPI("richiesta", 0, "Netatmo: non conosco ancora la casa e la stanza. Aspetta una lettura e riprova, "
                                        "oppure scrivi home_id e room_id in config.json.")
    return home, room


def _nt_stato_reale(app, home, room):
    """-> (modo della casa, modo del setpoint della stanza) letti adesso da Netatmo."""
    sv = app.servizio("nt")
    homes = (sv._get("/api/homesdata").get("body") or {}).get("homes") or []
    casa = next((h.get("therm_mode") for h in homes if h.get("id") == home), None)
    stanze = ((sv._get("/api/homestatus", {"home_id": home}).get("body") or {}).get("home") or {}).get("rooms") or []
    st = next((r.get("therm_setpoint_mode") for r in stanze if r.get("id") == room), None)
    return casa, st


def _nt_tentativi(app, home, room, acceso):
    """I modi di accendere o spegnere, in ordine di preferenza."""
    def stanza_home():
        _nt_chiama(app, "/api/setstate", {"home": {"id": home, "rooms": [
            {"id": room, "therm_setpoint_mode": "home"}]}}, come_json=True)

    def accendi():
        _nt_chiama(app, "/api/setthermmode", {"home_id": home, "mode": "schedule"})
        try:
            stanza_home()
        except ErroreAPI:
            pass  # se la stanza e' gia' in programma non serve; la verifica dira' se e' rimasta in antigelo

    if acceso:
        tentativi = [
            ("casa+stanza", accendi),
            ("setroomthermpoint", lambda: _nt_chiama(app, "/api/setroomthermpoint",
                                                      {"home_id": home, "room_id": room, "mode": "home"})),
            ("setstate-stanza", stanza_home),
        ]
    else:
        tentativi = [
            ("setthermmode", lambda: _nt_chiama(app, "/api/setthermmode", {"home_id": home, "mode": "hg"})),
            ("setroomthermpoint", lambda: _nt_chiama(app, "/api/setroomthermpoint",
                                                      {"home_id": home, "room_id": room, "mode": "off"})),
            ("setstate-stanza", lambda: _nt_chiama(app, "/api/setstate", {"home": {"id": home, "rooms": [
                {"id": room, "therm_setpoint_mode": "hg"}]}}, come_json=True)),
        ]
    return tentativi


def _comando_nt(app, acceso):
    home, room = _nt_casa_stanza(app)
    # Lo Smarther puo' risultare spento in due modi: dal pannello la CASA va in antigelo (hg) e la stanza resta in
    # "home"; dalla sua app invece e' la STANZA ad andare in hg con la casa in "schedule". Per accendere vanno
    # quindi sistemate tutte e due: casa in programma E stanza in "home".
    def verifica():
        casa, st = _nt_stato_reale(app, home, room)
        if casa is None and st is None:
            return None
        if acceso:
            return casa == "schedule" and st not in ("hg", "off")
        return casa == "hg" or st in ("hg", "off")

    metodo = _prova_in_ordine(_nt_tentativi(app, home, room, acceso), verifica)
    _rileggi_dopo(app, "nt")
    return metodo


def _scrivi_stato(app, serie, valore):
    """Una riga nel registro dei cambi (tabella stati): e' li' che stanno comandi, modifiche FSV e regolazioni."""
    with app.db.scrivi() as c:
        c.execute(SQL_STATO, (serie, int(time.time()), valore))


def _esito_txt(x, n=600):
    return str(x).replace("|", "/")[:n]      # il separatore del registro e' «|»


def _registra_comando(app, cosa, acceso, ip, esito):
    _scrivi_stato(app, f"cmd.{cosa}", f"{'acceso' if acceso else 'spento'}|{ip}|{_esito_txt(esito, 900)}")
    log.info("comando dal pannello: %s -> %s da %s (%s)", NOME_COMANDO.get(cosa, cosa),
             "acceso" if acceso else "spento", ip, esito)


def _pompa(app):
    """La scrittura sulla pompa della fonte in uso (None in demo). ErroreAPI se la fonte non sa comandare."""
    if app.demo:
        return None
    apri = FUNZIONI[app.fonte_id].get("comandi")
    if not apri:
        raise ErroreAPI("richiesta", 0, "Con la fonte dei dati attuale la pompa non si può comandare.")
    return apri(app)


def esegui_comando(app, cosa, acceso, ip):
    """Un comando alla pompa o allo Smarther, con le stesse regole per tutti (pagina, plugin): -> {'ok': bool, 'errore'?}.
    'ip' dice da dove e' partito e finisce nel registro dei comandi."""
    if cosa not in NOME_COMANDO or not isinstance(acceso, bool):
        return {"ok": False, "errore": "Comando non valido."}
    if app.demo:
        return {"ok": True, "demo": True}
    if _troppo_presto("cmd." + cosa, 2):
        return {"ok": False, "errore": "Un attimo: il comando precedente e' appena partito."}
    metodo = ""
    try:
        if cosa == "smarther":
            metodo = _comando_nt(app, acceso)
        else:
            _pompa(app).accendi(cosa, acceso)
    except (ErroreAPI, ErroreConfig) as e:
        _registra_comando(app, cosa, acceso, ip, "non riuscito: " + str(e))
        return {"ok": False, "errore": str(e)}
    _registra_comando(app, cosa, acceso, ip, "inviato" + (f" ({metodo})" if metodo else ""))
    return {"ok": True}


@api_post("/api/controlli")
def api_controlli(app, corpo, gestore):
    return esegui_comando(app, corpo.get("cosa"), corpo.get("acceso"), ip_client(gestore))


def elenco_comandi(app, massimo=100):
    """Gli ultimi comandi dati dal pannello: [{ts, cosa, acceso, ip, esito}], dal piu' recente."""
    righe = app.db.tutti("SELECT serie, ts, valore FROM stati WHERE serie LIKE 'cmd.%' ORDER BY ts DESC LIMIT ?", massimo)
    out = []
    for serie, ts, v in righe:
        parti = campi_registro(v, 3)
        if serie.startswith(("cmd.fsv", "cmd.reg")):   # modifica non riuscita: il testo dice cosa e valori
            out.append({"ts": ts, "cosa": "Impostazione installatore" if serie.startswith("cmd.fsv") else "Regolazione",
                        "acceso": False, "testo": parti[0],
                        "ip": parti[1], "esito": parti[2]})
            continue
        out.append({"ts": ts, "cosa": NOME_COMANDO.get(serie[4:], serie[4:]), "acceso": parti[0] == "acceso",
                    "ip": parti[1], "esito": parti[2]})
    return out


# --------------------------------------------------------------------------
# Modifica delle impostazioni installatore (FSV) dalla scheda Installatore
# --------------------------------------------------------------------------
def _registra_fsv(app, codice, prima, dopo, ip, esito):
    _scrivi_stato(app, f"fsvmod.{codice}", f"{prima}|{dopo}|{ip}|{_esito_txt(esito)}")
    log.info("FSV dal pannello: %s %s -> %s da %s (%s)", codice, prima, dopo, ip, esito)


def _manda_modifica(app, chiave, pausa_s, manda, rifiutata, inviata, riletture):   # noqa: PLR0913 - i passi che cambiano
    """La parte comune di una modifica sulla pompa: non troppo spesso, manda, registra com'e' andata, rilegge."""
    if _troppo_presto(chiave, pausa_s):
        return {"ok": False, "errore": TROPPO_PRESTO}
    try:
        pompa = _pompa(app)
        comando = manda(pompa)
    except (ErroreAPI, ErroreConfig) as e:
        rifiutata(str(e))
        return {"ok": False, "errore": str(e)}
    inviata(comando)
    pompa.rileggi(*riletture)
    return {"ok": True}


def modifica_fsv(app, codice, valore, ip):
    """Cambia UNA impostazione installatore: -> {'ok': bool, 'errore'?, 'prima'?, 'dopo'?}. Il valore va letto di nuovo
    dalla pompa: puo' volerci un po' prima di vederlo, e finche' non lo fa la scheda dice 'in attesa'."""
    codice = str(codice or "").strip()
    n, err = fsv_valore_valido(codice, valore)
    if err:
        return {"ok": False, "errore": err}
    ult = app.db.ultimi_dict()
    r = ult.get("fsv." + codice)
    if not r:
        return {"ok": False, "errore": "La pompa non ha comunicato questo codice: non lo modifico."}
    prima = r.testo if r.testo not in (None, "") else (_num_it(r.num) if r.num is not None else "")
    if _fsv_numero(prima) == n:
        return {"ok": False, "errore": "E' gia' a questo valore."}
    if app.demo:   # nella demo il valore cambia davvero nel database finto, cosi' si vede tutto il giro
        t = int(time.time())
        with app.db.scrivi() as c:
            c.execute(SQL_STATO, (f"fsv.{codice}", t, str(n)))
            app.db._upsert_ultimo(c, f"fsv.{codice}", t, None, str(n))
        _registra_fsv(app, codice, prima, str(n), ip, "inviato (demo)")
        return {"ok": True, "demo": True, "prima": prima, "dopo": str(n)}
    r = _manda_modifica(app, "fsv", 5, lambda pompa: pompa.fsv(codice, n),
                        lambda motivo: _registra_fsv_rifiutata(app, codice, prima, n, ip, motivo),
                        lambda comando: _registra_fsv(app, codice, prima, str(n), ip, f"inviato ({comando})"), (4, 20, 60, 180, 600))
    return {**r, "prima": prima, "dopo": str(n)} if r["ok"] else r


def _registra_fsv_rifiutata(app, codice, prima, n, ip, motivo):
    """Una modifica non riuscita non e' una modifica: va solo nel registro dei comandi, come gli altri tentativi."""
    _scrivi_stato(app, f"cmd.fsv{codice}", f"{codice}: {prima} -> {n}|{ip}|non riuscito: {_esito_txt(motivo)}")
    log.info("FSV dal pannello non riuscito: %s %s -> %s (%s)", codice, prima, n, motivo)


SOLO_CASA = "Questa modifica non si fa da internet: apri il pannello dal tunnel SSH."


def _fuori_casa(gestore, cosa):
    """True (e lo scrive nel log) se la richiesta non viene dalla rete di casa."""
    if gestore is not None and not da_casa(gestore):
        log.warning("modifica '%s' rifiutata: richiesta da fuori casa (%s)", cosa, ip_client(gestore))
        return True
    return False


@api_post("/api/fsv")
def api_fsv(app, corpo, gestore):
    if _fuori_casa(gestore, "fsv"):
        return {"ok": False, "errore": SOLO_CASA}
    return modifica_fsv(app, corpo.get("codice"), corpo.get("valore"), ip_client(gestore))


# --------------------------------------------------------------------------
# Modifica di temperatura/modo dell'acqua calda e del modo della pompa
# --------------------------------------------------------------------------


def valida_regolazione(cosa, valore, ult):
    """-> (valore pulito, errore)"""
    d = REGOLAZIONI.get(cosa)
    if not d:
        return None, "Regolazione sconosciuta."
    if cosa in REG_MODI:
        v = str(valore or "").strip()
        if v not in [k for k, _, _ in REG_MODI[cosa]]:
            return None, "Modo non previsto per questa pompa."
        return v, None
    try:
        n = leggi_decimale(valore)
    except (TypeError, ValueError):
        return None, "Il valore non e' un numero."
    lo, hi = reg_limiti_acs(ult)
    if not math.isfinite(n) or n != int(n):
        return None, "La temperatura va a gradi interi."
    n = int(n)
    if not (lo <= n <= hi):
        return None, f"Fuori dai limiti della pompa (da {lo} a {hi} °C)."
    return n, None


def _registra_reg(app, cosa, prima, dopo, ip, esito):
    _scrivi_stato(app, f"regmod.{cosa}", f"{prima}|{dopo}|{ip}|{_esito_txt(esito)}")
    log.info("regolazione dal pannello: %s %s -> %s da %s (%s)", cosa, prima, dopo, ip, esito)


def _registra_reg_rifiutata(app, cosa, prima, dopo, ip, motivo):
    nome = REGOLAZIONI[cosa]["nome"]
    _scrivi_stato(app, f"cmd.reg{cosa}", f"{nome}: {reg_testo(cosa, prima)} -> {reg_testo(cosa, dopo)}|{ip}|non riuscito: {_esito_txt(motivo)}")
    log.info("regolazione dal pannello non riuscita: %s %s -> %s (%s)", cosa, prima, dopo, motivo)


def modifica_regolazione(app, cosa, valore, ip):
    """Cambia UNA regolazione: -> {'ok': bool, 'errore'?}. Come per gli FSV, il valore va riletto dalla pompa."""
    ult = app.db.ultimi_dict()
    v, err = valida_regolazione(cosa, valore, ult)
    if err:
        return {"ok": False, "errore": err}
    prima = reg_attuale(ult, cosa)
    if prima is None:
        return {"ok": False, "errore": "La pompa non ha ancora comunicato il valore di adesso: non modifico."}
    if _reg_uguali(cosa, prima, v):
        return {"ok": False, "errore": "E' gia' a questo valore."}
    if app.demo:
        _reg_manda(app, None, cosa, v)
        _registra_reg(app, cosa, prima, v, ip, "inviato (demo)")
        return {"ok": True, "demo": True}
    return _manda_modifica(app, "reg", 3, lambda pompa: _reg_manda(app, pompa, cosa, v),
                           lambda motivo: _registra_reg_rifiutata(app, cosa, prima, v, ip, motivo),
                           lambda comando: _registra_reg(app, cosa, prima, v, ip, f"inviato ({comando})"), (4, 20, 60, 180))


@api_post("/api/regolazioni")
def api_regolazioni(app, corpo, gestore):
    if _fuori_casa(gestore, str(corpo.get("cosa"))):
        return {"ok": False, "errore": SOLO_CASA}
    return modifica_regolazione(app, corpo.get("cosa"), corpo.get("valore"), ip_client(gestore))


# --------------------------------------------------------------------------
# Boost acqua calda: come Dwellsee. Setpoint piu' alto, POI modo "force"; alla fine modo e setpoint di prima.
# Lo stato sta nel database (meta 'boost'), cosi' il ripristino riparte anche dopo un riavvio.
# --------------------------------------------------------------------------
BOOST_MAX_S = 7200          # dopo 2 ore si ripristina comunque
BOOST_PREDEFINITO = 50
BOOST_PAUSA_S = 20          # ogni quanto il pannello controlla se il boost e' finito
_boost_thread = [None]
_boost_lock = threading.Lock()


def _boost_leggi(app):
    return app.db.meta_json("boost", None)


def _boost_scrivi(app, d):
    app.db.meta_set("boost", json.dumps(d))


def _reg_manda(app, pompa, cosa, v):
    """Manda una regolazione (setpoint o modo): la usano la pagina e il boost. In demo scrive il valore nel database finto."""
    d = REGOLAZIONI[cosa]
    if app.demo:
        t = int(time.time())
        rec = Rec()
        if d["tipo"] == "num":
            rec.num.append((d["serie"], t, float(v), True))
        else:
            rec.stati[d["serie"]] = str(v)
        app.db.salva(rec, t)
        return
    return pompa.regola(cosa, v)


def _boost_rileggi(pompa):
    if pompa:
        pompa.rileggi(4, 20, 60)


def _boost_ripristina(app, motivo, ip="pannello"):
    """Rimette modo e setpoint di prima (nell'ordine di Dwellsee: modo, poi setpoint), tranne ciò che nel frattempo
    è stato cambiato a mano. -> (ok, errore)"""
    with _boost_lock:
        b = _boost_leggi(app)
        if not b:
            return True, None
        try:
            pompa = _pompa(app)
            ult = app.db.ultimi_dict()
            ora_sp = ult.get("acs.setpoint")

            def a_mano(cosa, *attesi):      # un valore che non è né quello di prima né quello del boost
                v = reg_attuale(ult, cosa)
                return v is not None and not any(_reg_uguali(cosa, v, x) for x in attesi)
            if b.get("modo_prima") and not a_mano("acs_modo", b["modo_prima"], "force"):
                _reg_manda(app, pompa, "acs_modo", b["modo_prima"])
                _registra_reg(app, "acs_modo", "force", b["modo_prima"], ip, f"inviato (fine boost: {motivo})")
            if b.get("sp_prima") is not None and not a_mano("acs_setpoint", b["sp_prima"], b["obiettivo"]):
                _reg_manda(app, pompa, "acs_setpoint", int(b["sp_prima"]))
                _registra_reg(app, "acs_setpoint", ora_sp.num if ora_sp else "", int(b["sp_prima"]), ip,
                              f"inviato (fine boost: {motivo})")
        except (ErroreAPI, ErroreConfig) as e:
            msg = str(e)
            b["errore"] = f"Ripristino non riuscito ({msg}). Riprovo da solo."
            b["da_rimettere"] = motivo      # il controllore riprova a ogni giro, anche se non è scaduto
            b["tentativi"] = int(b.get("tentativi", 0)) + 1
            _boost_scrivi(app, b)
            log.warning("boost: ripristino fallito: %s", msg)
            return False, msg
        _boost_scrivi(app, None)
        app.eventi.chiudi("boost_ripristino")
        log.info("boost finito (%s): modo %s, setpoint %s", motivo, b.get("modo_prima"), b.get("sp_prima"))
        _boost_rileggi(pompa)
        return True, None


def _boost_thread_finito(app):
    """True (e libera il posto) solo se non c'e' piu' nessun boost: cosi' un boost nuovo non resta senza controllo."""
    with _boost_lock:
        if _boost_leggi(app) is None:
            _boost_thread[0] = None
            return True
    return False


def _boost_vigila(app):
    while True:
        time.sleep(BOOST_PAUSA_S)
        b = _boost_leggi(app)
        if not b:
            if _boost_thread_finito(app):
                return
            continue
        ora = time.time()
        t = app.db.ultimi_dict().get("acs.temperatura")
        motivo = b.get("da_rimettere")
        if motivo:
            pass
        elif ora >= b["scade"]:
            motivo = "tempo massimo"
        elif t and t.num is not None and ora - b["inizio"] > 120 and ora - t.ts < 900 and t.num >= b["obiettivo"]:
            motivo = f"acqua a {t.num:g} °C"
        if motivo:
            ok, _ = _boost_ripristina(app, motivo)
            if not ok and (_boost_leggi(app) or {}).get("tentativi", 0) >= 30:
                _boost_scrivi(app, None)          # dopo troppi tentativi si rinuncia (resta il registro dei comandi)
                log.error("boost: ripristino abbandonato dopo 30 tentativi: modo e setpoint di prima NON rimessi")
                app.eventi.apri("boost_ripristino", f"Il boost è finito ma non sono riuscito a rimettere i valori di prima (modo «{b.get('modo_prima')}», "
                                f"setpoint {b.get('sp_prima')} °C) dopo 30 tentativi: la pompa potrebbe essere rimasta in «Forzato». "
                                "Controlla e rimettili da Dispositivi.", "errore")
            if _boost_thread_finito(app):
                return


def boost_riprendi(app):
    """Se c'e' un boost in corso e nessuno lo controlla (dopo un riavvio), riprende a controllarlo."""
    if not _boost_leggi(app):
        return
    with _boost_lock:
        if _boost_thread[0] and _boost_thread[0].is_alive():
            return
        th = threading.Thread(target=_boost_vigila, args=(app,), daemon=True, name="boost")
        _boost_thread[0] = th
        th.start()


def boost_dati(app, ult):
    b = _boost_leggi(app)
    if not b:
        return {"attivo": False, "massimo_min": BOOST_MAX_S // 60, "predefinito": BOOST_PREDEFINITO}
    t = ult.get("acs.temperatura")
    return {"attivo": True, "inizio": b["inizio"], "scade": b["scade"], "obiettivo": b["obiettivo"],
            "sp_prima": b.get("sp_prima"), "modo_prima": b.get("modo_prima"), "errore": b.get("errore"),
            "temperatura": t.num if t else None, "massimo_min": BOOST_MAX_S // 60, "predefinito": BOOST_PREDEFINITO}


def boost_avvia(app, obiettivo, ip):
    ult = app.db.ultimi_dict()
    if _boost_leggi(app):
        return {"ok": False, "errore": "C'e' gia' un boost in corso."}
    n, err = valida_regolazione("acs_setpoint", obiettivo, ult)
    if err:
        return {"ok": False, "errore": err}
    sp, modo, temp = ult.get("acs.setpoint"), ult.get("pdc.modo"), ult.get("acs.temperatura")
    if not sp or sp.num is None or not modo or not modo.testo:
        return {"ok": False, "errore": "La pompa non ha ancora comunicato setpoint e modo di adesso: non parto."}
    if temp and temp.num is not None and temp.num >= n:
        return {"ok": False, "errore": f"L'acqua e' gia' a {temp.num:g} °C: il boost non serve."}
    if _troppo_presto("reg", 3):
        return {"ok": False, "errore": TROPPO_PRESTO}
    prima_sp, prima_modo = int(sp.num), str(modo.testo)
    try:
        pompa = _pompa(app)
        if n != prima_sp:
            _reg_manda(app, pompa, "acs_setpoint", n)       # prima il setpoint...
            _registra_reg(app, "acs_setpoint", prima_sp, n, ip, "inviato (boost)")
        try:
            _reg_manda(app, pompa, "acs_modo", "force")     # ...poi il modo, come Dwellsee
        except (ErroreAPI, ErroreConfig):
            if n != prima_sp:                                    # il boost non e' partito: rimette il setpoint
                try:
                    _reg_manda(app, pompa, "acs_setpoint", prima_sp)
                except (ErroreAPI, ErroreConfig):
                    log.warning("boost: setpoint non rimesso dopo il rifiuto del modo")
            raise
    except (ErroreAPI, ErroreConfig) as e:
        _registra_reg_rifiutata(app, "acs_modo", prima_modo, "force", ip, str(e))
        return {"ok": False, "errore": str(e)}
    _registra_reg(app, "acs_modo", prima_modo, "force", ip, "inviato (boost)")
    t = int(time.time())
    _boost_scrivi(app, {"inizio": t, "scade": t + BOOST_MAX_S, "obiettivo": n, "sp_prima": prima_sp,
                        "modo_prima": prima_modo, "ip": ip})
    log.info("boost avviato da %s: obiettivo %s, prima modo %s setpoint %s", ip, n, prima_modo, prima_sp)
    _boost_rileggi(pompa)
    boost_riprendi(app)
    return {"ok": True}


@api_post("/api/boost")
def api_boost(app, corpo, gestore):
    if _fuori_casa(gestore, "boost"):
        return {"ok": False, "errore": SOLO_CASA}
    ip = ip_client(gestore)
    if corpo.get("azione") == "ferma":
        if not _boost_leggi(app):
            return {"ok": False, "errore": "Non c'e' nessun boost in corso."}
        ok, err = _boost_ripristina(app, "fermato a mano", ip)
        return {"ok": ok, "errore": None if ok else f"Ripristino non riuscito: {err}. Il pannello riprova da solo."}
    return boost_avvia(app, corpo.get("obiettivo"), ip)
#@@PARTE plugin@@

# ==========================================================================
# PLUGIN: integrazioni opzionali in file esterni (cartella «plugin», accanto a pdc_pannello.py)
# ==========================================================================
# Un plugin e' un file plugin/nome.py che il pannello carica all'avvio (e con «Ricarica i plugin» in Impostazioni > Integrazioni).
# Un errore dentro un plugin non ferma mai il pannello: lo segna e basta. Il plugin gira con gli stessi permessi del pannello,
# quindi nella cartella plugin ci va solo codice di cui ci si fida.
#
# Cosa deve contenere un plugin (INTERFACCIA 1):
#   INFO  = {"titolo": "Alexa", "versione": "1.0", "interfaccia": 1, "descrizione": "..."}
#   CAMPI = [{"chiave": "...", "tipo": "...", "et": "...", "aiuto": "...", "default": ...}, ...]   (facoltativo)
#       per il segreto dell'indirizzo basta {"chiave": "segreto", "tipo": "segreto"}: nome e spiegazione li mette il pannello
#   CHANGELOG = [{"v": "1.1", "data": "2026-11-04T18:00", "titolo": "...", "righe": [["n", "Titoletto", "Una frase."], ...]}, ...]   (facoltativo)
#       la cronologia del plugin, la piu' recente in alto: compare in Changelog > Plugin. Tipo riga: n = Novita', m = Migliorato, s = Sistemato.
#   def avvia(ctx): ...        (deve tornare subito; per lavori lunghi si usa un thread)
#   def ferma(ctx): ...        (facoltativa)
# Il campo «attivo» (interruttore) lo aggiunge il pannello: un plugin nuovo parte SPENTO.
# `ctx` (ContestoPlugin) e' tutto quello che il plugin puo' usare del pannello: config, dati, comandi, rotte pubbliche, registro.

import types

PLUGIN_INTERFACCIA = 1
PLUGIN_MAX_FILE = 500_000       # byte
PLUGIN_MAX_CORPO = 65_536       # byte di una richiesta pubblica
PLUGIN_RICHIESTE_MIN = 60       # richieste al minuto, per plugin e per indirizzo
PLUGIN_ATTESA_AVVIO = 10        # secondi concessi a avvia()
_RX_NOME_PLUGIN = re.compile(r"[a-z][a-z0-9_]{0,23}")
CAMPO_SEGRETO = {'et': 'Segreto dell’indirizzo',
 'aiuto': 'Generato da solo al primo avvio. Per cambiarlo scrivine uno nuovo (da 24 a 64 caratteri tra lettere, '
          'numeri, trattino e underscore), oppure svuota il campo: ne esce uno nuovo. Poi ricarica i plugin e aggiorna '
          'l’indirizzo dove lo usi.'}

PLUGIN = globals().get("PLUGIN") or {}               # nome -> Plug (sopravvive alla ricarica a caldo di questa parte)
PLUGIN_ROTTE = globals().get("PLUGIN_ROTTE") or {}   # "/plugin/nome/percorso" -> (nome, funzione, metodi)
_lock_plugin = globals().get("_lock_plugin") or threading.RLock()
_ritmo_plugin = globals().get("_ritmo_plugin") or {}  # (nome, ip) -> orari delle ultime richieste
_lock_ritmo = globals().get("_lock_ritmo") or threading.Lock()     # le richieste pubbliche arrivano da piu' thread insieme


class Plug:
    """Un plugin trovato nella cartella: stato = spento | attivo | errore."""
    def __init__(self, nome, file):
        self.nome, self.file = nome, file
        self.modulo = None
        self.info, self.campi = {}, []
        self.changelog = []
        self.sha = ""
        self.stato, self.errore = "errore", ""
        self.avviato = False
        self.ctx = None
        self.filo = None               # quello di avvia()
        self.messaggio = ""            # una riga che il plugin puo' mostrare in Impostazioni (ctx.stato)
        self.richieste, self.ultima = 0, None
        self.ultimo_errore = ""


class Richiesta:
    """Cio' che una rotta pubblica di un plugin riceve. da_casa: stessa regola delle regolazioni della pompa."""
    def __init__(self, metodo, percorso, query, corpo, intestazioni, ip, da_casa=False):
        self.da_casa = da_casa
        self.metodo, self.percorso, self.query, self.corpo, self.intestazioni, self.ip = metodo, percorso, query, corpo, intestazioni, ip

    def json(self):
        """Il corpo come JSON (dict), oppure ValueError."""
        v = json.loads(self.corpo.decode("utf-8") or "{}")
        if not isinstance(v, dict):
            raise ValueError("serve un oggetto JSON")
        return v


class ContestoPlugin:
    """L'unica porta fra un plugin e il pannello. Piccola e stabile (PLUGIN_INTERFACCIA)."""
    def __init__(self, app, plug):
        self._app, self._plug = app, plug
        self.nome = plug.nome
        self.log = logging.getLogger("pdc.plugin." + plug.nome)
        self.demo = app.demo

    def config(self):
        """I valori del plugin (campi + «attivo»), con i predefiniti dove l'utente non ha scritto nulla."""
        sal = (self._app.cfg.leggi().get("plugin") or {}).get(self.nome) or {}
        out = {c["chiave"]: c.get("default") for c in self._plug.campi}
        out.update({k: v for k, v in sal.items() if k in out or k == "attivo"})
        return out

    def salva(self, chiave, valore):
        """Scrive un valore nel config.json, nella sezione del plugin (per esempio un segreto generato al primo avvio)."""
        def f(raw):
            raw.setdefault("plugin", {}).setdefault(self.nome, {})[chiave] = valore
        self._app.cfg.aggiorna(f)

    def chiave(self, nome="segreto", genera=False):
        """Il segreto o il token scritto nelle impostazioni, se ha la forma giusta (da 24 a 64 caratteri), altrimenti ''.
        Con genera=True, se manca ne crea uno a caso e lo salva."""
        t = str(self.config().get(nome) or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_\-]{24,64}", t):
            return t
        if not genera:
            return ""
        t = secrets.token_urlsafe(24)
        self.salva(nome, t)
        return t

    @staticmethod
    def numero(v, dec=1):
        """Numero all'italiana: 20,5 - e senza ',0' se e' tondo."""
        return num_it(v, dec).removesuffix(",0")

    def ultimi(self):
        """{serie: (ts, numero, testo)}: gli ultimi valori letti dalla pompa e dallo Smarther."""
        return {s: (ts, num, txt) for s, ts, num, txt in self._app.db.ultimi()}

    def dashboard(self):
        """Lo stesso riepilogo che mostra la Dashboard (dict)."""
        return API["/api/dashboard"](self._app, {})

    def comando(self, cosa, acceso):
        """cosa = 'smarther' | 'riscaldamento' | 'acqua'. Stesse regole e stesso registro dei comandi del pannello."""
        return esegui_comando(self._app, cosa, acceso, "plugin " + self.nome)

    def rotta(self, percorso, funzione, metodi=("POST",)):
        """Una pagina PUBBLICA (senza login) su /plugin/<nome>/<percorso>. funzione(Richiesta) -> dict | (codice, dict) |
        (codice, testo_o_byte, tipo) | None (= «non trovato», uguale a un indirizzo sbagliato). Il pannello limita dimensione e frequenza delle richieste; l'autenticazione e' del plugin."""
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", percorso):
            raise ValueError("percorso non valido: solo lettere, numeri, - e _")
        PLUGIN_ROTTE[f"/plugin/{self.nome}/{percorso}"] = (self.nome, funzione, tuple(m.upper() for m in metodi))

    def stato(self, testo):
        """Una riga di stato mostrata in Impostazioni > Integrazioni."""
        self._plug.messaggio = str(testo)[:200]


def _riassunto(e):
    return f"{type(e).__name__}: {e}"[:300]


def _pulisci_changelog(grezzo):
    """La cronologia dichiarata da un plugin, ripulita (testi corti, limiti). Mai eccezioni: se e' sbagliata, resta vuota."""
    out = []
    try:
        for c in list(grezzo or [])[:60]:
            righe = [[str(x[0]) if str(x[0]) in ("n", "m", "s") else "m", str(x[1])[:80], str(x[2])[:600]]
                     for x in list(c.get("righe") or [])[:12] if isinstance(x, (list, tuple)) and len(x) >= 3]
            data = str(c.get("data", ""))[:16]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2})?", data):
                data = ""
            out.append({"v": str(c.get("v", ""))[:20], "data": data, "titolo": str(c.get("titolo", ""))[:80], "righe": righe})
    except Exception:
        return []
    return out


def _leggi_plugin(f):
    """Carica il file di un plugin SENZA avviarlo. Mai eccezioni: l'errore finisce nel Plug."""
    p = Plug(f.stem, f)
    try:
        if f.stat().st_size > PLUGIN_MAX_FILE:
            raise ValueError("file troppo grande")
        dati = f.read_bytes()
        p.sha = hashlib.sha256(dati).hexdigest()[:8]
        modulo = types.ModuleType("pdc_plugin_" + p.nome)
        modulo.__file__ = str(f)
        exec(compile(dati, str(f), "exec"), modulo.__dict__)
        info = getattr(modulo, "INFO", None)
        if not isinstance(info, dict):
            raise ValueError("manca INFO (un dizionario con titolo, versione, interfaccia)")
        p.info = {k: str(v)[:300] for k, v in info.items()}
        if info.get("interfaccia") != PLUGIN_INTERFACCIA:
            raise ValueError(f"pensato per l'interfaccia {info.get('interfaccia')!r}, questo pannello usa la {PLUGIN_INTERFACCIA}: "
                             "serve una versione del plugin adatta")
        if not callable(getattr(modulo, "avvia", None)):
            raise ValueError("manca la funzione avvia(ctx)")
        campi = []
        for c in getattr(modulo, "CAMPI", None) or []:
            if not isinstance(c, dict) or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", str(c.get("chiave", ""))) or c.get("chiave") == "attivo":
                raise ValueError(f"campo non valido: {str(c)[:80]}")
            if c["chiave"] == "segreto":
                c = {**CAMPO_SEGRETO, **c}
            campi.append({"chiave": c["chiave"], "tipo": c.get("tipo", "testo"), "et": str(c.get("et", c["chiave"])),
                          "aiuto": str(c.get("aiuto", "")), "default": c.get("default"),
                          **{k: c[k] for k in ("min", "max", "opzioni") if k in c}})
        p.campi, p.modulo = campi, modulo
        p.changelog = _pulisci_changelog(getattr(modulo, "CHANGELOG", None))
        p.stato = "spento"
    except (Exception, SystemExit) as e:  # un plugin non deve mai fermare il pannello
        p.stato, p.errore = "errore", _riassunto(e)
        log.error("Plugin %s: non lo carico (%s)", p.nome, p.errore)
    return p


def _togli_rotte(nome):
    for k in [k for k, v in PLUGIN_ROTTE.items() if v[0] == nome]:
        del PLUGIN_ROTTE[k]


def _avvia_plugin(app, p):
    """avvia(ctx) con un limite di tempo. Se fallisce il plugin va in «errore» e le sue rotte vengono tolte."""
    ctx = ContestoPlugin(app, p)
    esito = {}

    def lavoro():
        try:
            p.modulo.avvia(ctx)
        except (Exception, SystemExit) as e:
            esito["errore"] = _riassunto(e)
            log.exception("Plugin %s: errore in avvia()", p.nome)
    th = threading.Thread(target=lavoro, daemon=True, name="plugin-" + p.nome)
    p.filo = th
    th.start()
    th.join(PLUGIN_ATTESA_AVVIO)
    if th.is_alive():
        esito["errore"] = f"avvia() non è tornata entro {PLUGIN_ATTESA_AVVIO} secondi (per i lavori lunghi serve un thread)"
    if esito.get("errore"):
        _togli_rotte(p.nome)
        p.stato, p.errore, p.avviato = "errore", esito["errore"], False
        return
    p.ctx, p.avviato, p.stato, p.errore = ctx, True, "attivo", ""
    p.messaggio = p.messaggio or "in attesa della prima richiesta"


def _ferma_plugin(p):
    _togli_rotte(p.nome)
    f = getattr(p.modulo, "ferma", None)
    if p.avviato and callable(f):
        try:
            f(p.ctx)
        except (Exception, SystemExit) as e:
            log.warning("Plugin %s: errore in ferma() (%s)", p.nome, _riassunto(e))
    if p.avviato:
        log.info("Plugin %s fermato", p.nome)
    p.avviato, p.messaggio = False, ""
    if p.stato == "attivo":
        p.stato = "spento"


def plugin_sincronizza(app):
    """Accende i plugin con l'interruttore su «attivo», spegne gli altri."""
    with _lock_plugin:
        sal = app.cfg.leggi().get("plugin") or {}
        nuovi = []
        for p in PLUGIN.values():
            if p.modulo is None:
                continue
            voglio = bool((sal.get(p.nome) or {}).get("attivo"))
            if voglio and not p.avviato and not (p.filo and p.filo.is_alive()):    # un avvia() bloccato non si rilancia
                _avvia_plugin(app, p)
                if p.avviato:
                    nuovi.append(p.nome)
            elif not voglio and p.avviato:
                _ferma_plugin(p)
            elif not voglio and p.stato == "errore":
                p.stato, p.errore = "spento", ""
        if nuovi:
            log.info("Plugin avviati (%d): %s", len(nuovi), ", ".join(nuovi))


def plugin_ferma_tutti():
    with _lock_plugin:
        for p in PLUGIN.values():
            if p.avviato:
                _ferma_plugin(p)


def plugin_ricarica(app):
    """Rilegge la cartella plugin e riavvia quelli accesi. -> numero di plugin trovati."""
    with _lock_plugin:
        plugin_ferma_tutti()
        PLUGIN.clear()
        PLUGIN_ROTTE.clear()
        cart = app.base / "plugin"
        if cart.is_dir():
            for f in sorted(cart.glob("*.py"))[:20]:
                if f.name.startswith(("_", ".")) or f.is_symlink() or not _RX_NOME_PLUGIN.fullmatch(f.stem):
                    continue
                PLUGIN[f.stem] = _leggi_plugin(f)
        plugin_sincronizza(app)
        return len(PLUGIN)


@api("/api/plugin/stato")
def api_plugin_stato(app, q):
    """Solo i riquadri dei plugin (stato e contatori): la scheda Integrazioni li rilegge ogni 5 secondi, senza scaricare tutte le impostazioni."""
    return {"sezioni": plugin_con_base(sezioni_plugin(), app.cfg.leggi())}


def plugin_con_base(sezioni, cfg):
    """Aggiunge ai riquadri dei plugin l'indirizzo da internet: serve sia all'apertura sia all'aggiornamento ogni 5 secondi."""
    base = indirizzo_pubblico(cfg)
    for s in sezioni:
        if s.get("plugin"):
            s["plugin"]["base"] = base
    return sezioni


@api("/api/plugin/changelog")
def api_plugin_changelog(app, q):
    """Le cronologie dei plugin, per la tab Changelog > Plugin."""
    with _lock_plugin:
        return {"plugin": [{"nome": p.nome, "titolo": p.info.get("titolo") or p.nome, "versione": p.info.get("versione", ""),
                            "changelog": p.changelog} for p in PLUGIN.values() if p.changelog]}


def sezioni_plugin():
    """I riquadri di Impostazioni > Integrazioni: uno per plugin, con interruttore e campi (stessa forma delle altre sezioni)."""
    out = []
    with _lock_plugin:
        for p in PLUGIN.values():
            campi = [] if p.modulo is None else (
                [{"chiave": f"plugin.{p.nome}.attivo", "tipo": "bool", "et": "Attivo", "aiuto": "Accende o spegne il plugin.", "default": False}]
                + [{**c, "chiave": f"plugin.{p.nome}.{c['chiave']}"} for c in p.campi])
            out.append({"id": "plugin_" + p.nome, "tab": "integrazioni", "campi": campi,
                        "titolo": p.info.get("titolo") or p.nome, "nota": p.info.get("descrizione", ""),
                        "plugin": {"nome": p.nome, "file": p.file.name, "sha": p.sha, "versione": p.info.get("versione", ""),
                                   "stato": p.stato, "errore": p.errore or p.ultimo_errore, "messaggio": p.messaggio,
                                   "richieste": p.richieste, "ultima": p.ultima,
                                   "rotte": sorted(k for k, v in PLUGIN_ROTTE.items() if v[0] == p.nome)}})
    return out


def _troppo_veloce(nome, ip):
    ora = time.time()
    with _lock_ritmo:
        q = _ritmo_plugin.setdefault((nome, ip), [])
        while q and q[0] < ora - 60:
            q.pop(0)
        if len(q) >= PLUGIN_RICHIESTE_MIN:
            return True
        q.append(ora)
        if len(_ritmo_plugin) > 2000:       # non cresce senza limite
            for k in [k for k, v in _ritmo_plugin.items() if not v or v[-1] < ora - 60]:
                del _ritmo_plugin[k]
    return False


def _non_trovato(h):
    return h._invia(404, "Non trovato", "text/plain; charset=utf-8")


def plugin_pubblico(app, h, p, q):
    """Risponde alle rotte pubbliche dei plugin (chiamata dal server web PRIMA del controllo del login)."""
    voce = PLUGIN_ROTTE.get(p)
    plug = PLUGIN.get(voce[0]) if voce else None
    if not voce or not plug or not plug.avviato:
        if _troppo_veloce("-", ip_client(h)):      # anche gli indirizzi sbagliati hanno un limite: niente tentativi a raffica
            return h._json({"errore": "troppe richieste"}, 429)
        return _non_trovato(h)
    _, funzione, metodi = voce
    if h.command not in metodi:
        return h._invia(405, "Metodo non consentito", "text/plain; charset=utf-8")
    ip = ip_client(h)
    if _troppo_veloce(plug.nome, ip):
        return h._json({"errore": "troppe richieste"}, 429)
    n, errore = lungh_corpo(h, PLUGIN_MAX_CORPO)
    if errore:
        return h._json({"errore": "richiesta non valida" if errore == 400 else "richiesta troppo grande"}, errore)
    corpo = h.leggi_corpo(n)
    plug.richieste, plug.ultima = plug.richieste + 1, int(time.time())
    req = Richiesta(h.command, p, q, corpo, {k.lower(): v for k, v in h.headers.items()}, ip, da_casa(h))
    try:
        r = funzione(req)
    except Exception as e:
        plug.ultimo_errore = _riassunto(e)
        log.exception("Plugin %s: errore in una sua rotta pubblica (percorso omesso dal registro)", plug.nome)
        return h._json({"errore": "errore interno"}, 500)
    plug.ultimo_errore = ""
    if r is None:
        return _non_trovato(h)
    if isinstance(r, dict):
        return h._json(r)
    if isinstance(r, tuple) and len(r) == 2 and isinstance(r[1], dict):
        return h._json(r[1], int(r[0]))
    if isinstance(r, tuple) and len(r) == 3:
        return h._invia(int(r[0]), r[1], str(r[2]))
    plug.ultimo_errore = "la rotta ha risposto con un tipo non previsto"
    return h._json({"errore": "errore interno"}, 500)


@api_post("/api/plugin/ricarica")
def api_plugin_ricarica(app, corpo, h):
    n = plugin_ricarica(app)
    return {"ok": True, "plugin": n}
#@@PARTE aggiorna@@


# ==========================================================================
# AGGIORNAMENTO A CALDO: ricarica le parti di interfaccia senza fermare la raccolta dei dati
# ==========================================================================
# Il file e' costruito a "parti" (segnalibri #@@PARTE nome@@). Le parti di interfaccia (pagine, API, Impostazioni, Dispositivi,
# comandi) si possono rieseguire dentro il programma gia' acceso; le altre (nucleo della raccolta, Telegram, backup,
# avvio) no: se cambiano serve il riavvio completo. Il server web non si ferma: gli si cambia solo la classe che risponde.



RICARICABILI = ("web", "impostazioni", "dispositivi", "controlli", "plugin")
NOMI_PARTI = {'nucleo': 'nucleo della raccolta dati',
 'web': 'pagine e API',
 'avvisi': 'avvisi',
 'impostazioni': 'Impostazioni',
 'manutenzione': 'backup e manutenzione',
 'dispositivi': 'Dispositivi',
 'controlli': 'comandi a pompa e Smarther',
 'plugin': 'plugin e integrazioni',
 'aggiorna': 'aggiornamento a caldo',
 'comandi': 'avvio e comandi'}
_RX_PARTE = re.compile(r"^#@@PARTE (\w+)@@\n", re.MULTILINE)
_RX_VERSIONE = re.compile(r'^VERSIONE = "([^"]*)"$', re.MULTILINE)
_lock_aggiorna = threading.Lock()


def _leggi_parti(testo):
    """Il file diviso nelle sue parti: {nome: (sorgente, righe_prima)} nell'ordine in cui compaiono."""
    parti, nome, inizio = {}, "nucleo", 0
    for m in _RX_PARTE.finditer(testo):
        parti[nome] = (testo[inizio:m.start()], testo.count("\n", 0, inizio))
        nome, inizio = m.group(1), m.end()
    parti[nome] = (testo[inizio:], testo.count("\n", 0, inizio))
    return parti


def _impronta(nome, sorgente):
    if nome == "nucleo":    # il numero di versione sta nel nucleo, ma cambiarlo non richiede il riavvio
        sorgente = _RX_VERSIONE.sub('VERSIONE = ""', sorgente, count=1)
    return hashlib.sha256(sorgente.encode("utf-8")).hexdigest()[:16]


def _parti_su_disco():
    testo = Path(__file__).resolve().read_text(encoding="utf-8")
    return testo, _leggi_parti(testo)


def _impronte_correnti():
    try:
        return {n: _impronta(n, s) for n, (s, _) in _parti_su_disco()[1].items()}
    except Exception:
        return {}


PARTI_CARICATE = _impronte_correnti()    # com'era il file quando e' partito il pannello


def _parti_cambiate(parti):
    """Nomi delle parti del file su disco diverse da quelle caricate all'avvio."""
    return [n for n, (s, _) in parti.items() if _impronta(n, s) != PARTI_CARICATE.get(n)]


def stato_aggiornamento():
    """{'stato': aggiornato|applicabile|riavvio|errore, 'parti': [...], 'versione_disco', 'versione'}"""
    out = {"versione": VERSIONE, "versione_disco": VERSIONE, "parti": [], "stato": "aggiornato"}
    try:
        testo, parti = _parti_su_disco()
    except (OSError, UnicodeDecodeError) as e:
        return dict(out, stato="errore", messaggio=f"Non riesco a leggere il file del pannello ({e}).")
    m = _RX_VERSIONE.search(testo)
    out["versione_disco"] = m.group(1) if m else VERSIONE
    if not PARTI_CARICATE or "nucleo" not in parti:
        return dict(out, stato="riavvio", parti=[], messaggio="Non riesco a confrontare il file con quello in uso: riavvia il pannello.")
    cambiate = _parti_cambiate(parti)
    out["parti"] = [{"nome": n, "titolo": NOMI_PARTI.get(n) or n.replace("fonte_", "fonte "), "a_caldo": n in RICARICABILI} for n in cambiate]
    if any(n not in RICARICABILI for n in cambiate):
        out["stato"] = "riavvio"
    elif cambiate:
        out["stato"] = "applicabile"
    return out


def _compila(parti, cambiate):
    """1) il codice nuovo deve almeno compilare. -> (codici, errore)"""
    codici = {}
    for n in cambiate:                
        sorg, righe = parti[n]
        try:
            codici[n] = compile("\n" * righe + sorg, str(Path(__file__).resolve()), "exec")
        except SyntaxError as e:
            return codici, (f"Il file nuovo ha un errore (parte «{NOMI_PARTI.get(n, n)}», riga {e.lineno}): "
                    f"{e.msg}. Non ho cambiato nulla, il pannello continua con la versione di prima.")
    return codici, None


def _esegui_parti(testo, parti, codici):
    """2) esegue le parti cambiate; se una si ferma rimette tutto com'era. -> errore, o None"""
    g = globals()
    prima = dict(g)
    nuova = _RX_VERSIONE.search(testo)
    try:
        if nuova:
            g["VERSIONE"] = nuova.group(1)
        for n in [n for n in parti if n in codici]:
            exec(codici[n], g)
    except Exception as e:
        for k in set(g) - set(prima):     # mai svuotare: gli altri fili stanno usando questi nomi
            del g[k]
        g.update(prima)
        log.exception("aggiornamento a caldo fallito")
        return (f"Il codice nuovo si e' fermato per un errore ({type(e).__name__}: {e}). "
                "Ho rimesso quello di prima.")
    return None


def applica_aggiornamento(app):
    """Rilegge il file dal disco e ricarica a caldo le parti di interfaccia cambiate. Prima controlla tutto: se qualcosa non va,
    non cambia nulla e continua a girare il codice di prima. -> {'ok': bool, ...}"""
    if not _lock_aggiorna.acquire(blocking=False):
        return {"ok": False, "messaggio": "Un aggiornamento e' gia' in corso."}
    try:
        try:
            testo, parti = _parti_su_disco()
        except (OSError, UnicodeDecodeError) as e:
            return {"ok": False, "messaggio": f"Non riesco a leggere il file del pannello ({e})."}
        if not PARTI_CARICATE or "nucleo" not in parti:
            return {"ok": False, "messaggio": "Non riesco a confrontare il file con quello in uso: serve il riavvio completo."}
        cambiate = _parti_cambiate(parti)
        fissi = [n for n in cambiate if n not in RICARICABILI]
        if fissi:
            return {"ok": False, "riavvio": True, "messaggio": "Per questa versione serve il riavvio completo (cambiato: "
                    + ", ".join(NOMI_PARTI.get(n, n) for n in fissi) + "). La raccolta dei dati continua finche' non lo fai."}
        if not cambiate:
            return {"ok": True, "gia": True, "messaggio": "Il pannello e' gia' aggiornato.", "versione": VERSIONE}
        codici, errore = _compila(parti, cambiate)
        errore = errore or _esegui_parti(testo, parti, codici)
        if errore:
            return {"ok": False, "messaggio": errore}
        g = globals()
        # l'impronta delle pagine (la stessa formula della parte web) dipende anche dal numero di versione
        g["BUILD"] = g["_calcola_build"](g["VERSIONE"], g["WEB_ASSETS"])
        for n in cambiate:
            PARTI_CARICATE[n] = _impronta(n, parti[n][0])
        if "plugin" in cambiate and "plugin_ricarica" in g:      # il caricatore e' nuovo: rilegge la cartella plugin
            try:
                g["plugin_ricarica"](app)
            except Exception:
                log.exception("ricarica dei plugin fallita")
        srv = getattr(app, "server_web", None)
        if srv is not None:
            srv.RequestHandlerClass = g["Gestore"]   # le richieste nuove usano il codice nuovo; il server non si ferma
        titoli = ", ".join(NOMI_PARTI.get(n, n) for n in cambiate)
        log.info("Aggiornamento a caldo applicato: %s (versione %s)", titoli, VERSIONE)
        return {"ok": True, "versione": VERSIONE, "parti": titoli, "plugin": "plugin" in cambiate,
                "messaggio": f"Aggiornato alla versione {VERSIONE} senza fermare la raccolta dei dati."}
    finally:
        _lock_aggiorna.release()


def aggiorna_da_segnale(app):
    """Come «Applica aggiornamento» + «Ricarica i plugin», chiesto dal sistema con il segnale SIGHUP (Linux: lo manda
    chi pubblica i file nuovi, senza login). L'esito finisce nel registro con la riga «Segnale di aggiornamento: ...»."""
    try:
        r = applica_aggiornamento(app)
        if r.get("ok"):
            if not r.get("plugin"):
                plugin_ricarica(app)
            log.info("Segnale di aggiornamento: OK - %s", r.get("messaggio", ""))
        else:
            log.warning("Segnale di aggiornamento: %s - %s", "RIAVVIO" if r.get("riavvio") else "ERRORE", r.get("messaggio", ""))
    except Exception:
        log.exception("Segnale di aggiornamento: ERRORE - eccezione")


@api("/api/aggiornamento")
def api_aggiornamento(app, q):
    return stato_aggiornamento()


@api_post("/api/aggiornamento/applica")
def api_applica_aggiornamento(app, corpo, h):
    if app.demo:
        return {"ok": False, "messaggio": "In modalità demo non si aggiorna a caldo."}
    return applica_aggiornamento(app)
#@@PARTE comandi@@
# ==========================================================================
# COMANDI
# ==========================================================================

import argparse
import signal


def imposta_log(base):
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%d/%m %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(cartella_log(base) / "pdc_pannello.log", maxBytes=1_000_000,
                                              backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stderr is not None:  # con pythonw (senza terminale) non c'e'
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        log.addHandler(sh)


def fmt_val(num, txt):
    if num is not None:
        return f"{num:g}"
    return txt if txt is not None else "-"


def cmd_stato(app):
    righe = app.db.ultimi()
    if not righe:
        print("Nessun dato salvato ancora. Avvia prima la raccolta.")
        return
    adesso = time.time()
    print(f"{'serie':26} {'valore':>12}   ultimo aggiornamento")
    for serie, ts, num, txt in righe:
        if serie.startswith("fsv."):
            continue
        eta = int(adesso - ts)
        quando = f"{eta} s fa" if eta < 120 else (f"{eta // 60} min fa" if eta < 7200 else f"{eta // 3600} h fa")
        print(f"{serie:26} {fmt_val(num, txt):>12}   {datetime.fromtimestamp(ts):%d/%m %H:%M:%S} ({quando})")
    nf = sum(1 for r in righe if r[0].startswith("fsv."))
    print(f"\n(+ {nf} impostazioni FSV della PdC salvate)")
    ac = info_accesso(app)
    if ac:
        print(f"Accesso {app.fonte['nome']}:", ac.get("esteso", ac.get("testo")))
    aperti = app.db.eventi_aperti()
    for _, cod, _liv, testo, _ in aperti:
        print(f"ANOMALIA APERTA [{cod}]: {testo}")


def cmd_diagnostica(app):
    da = int(time.time()) - 72 * 3600
    out = {"versione": VERSIONE, "generato": datetime.now().isoformat(timespec="seconds"), "serie": {}, "stati": {}}
    for f in FUNZIONI.values():
        if "diagnostica" in f:
            out.update(f["diagnostica"](app, da))
    with closing(app.db._c()) as c:
        for serie, ts, v in c.execute("SELECT serie, ts, valore FROM misure WHERE ts>=? AND serie NOT LIKE 'ciclo.%' "
                                      "ORDER BY serie, ts", (da,)):
            out["serie"].setdefault(serie, []).append([ts, v])
        for serie, ts, v in c.execute("SELECT serie, ts, valore FROM stati WHERE ts>=? AND serie NOT LIKE 'fsv.%' "
                                      "ORDER BY serie, ts", (da,)):
            out["stati"].setdefault(serie, []).append([ts, v])
    out["eventi"] = [list(e) for e in app.db.eventi_recenti(30)]
    p = app.base / "diagnostica" / "diagnostica.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Creato diagnostica/{p.name}: {len(out.get('campioni_ciclo', []))} campioni ciclo, {len(out['serie'])} serie. "
          f"Non contiene password ne' token.")


def cmd_imposta_password(app):
    import getpass
    acc = app.cfg.leggi()["accesso"]
    predefinito = acc.get("utente") or "admin"
    utente = input(f"Nome utente [{predefinito}]: ").strip() or predefinito
    while True:
        p1 = getpass.getpass(f"Password (minimo {PASSWORD_MIN} caratteri, non si vede mentre scrivi): ")
        p2 = getpass.getpass("Ripeti la password: ")
        if p1 != p2:
            print("Le due password non coincidono, riprova.")
        elif len(p1) < PASSWORD_MIN:
            print(f"Troppo corta: servono almeno {PASSWORD_MIN} caratteri (il pannello potra' essere visibile da internet).")
        else:
            break
    h = hash_password(p1)
    app.cfg.aggiorna(lambda raw: raw.setdefault("accesso", {}).update(utente=utente, password_hash=h, password=""))
    print(f"Fatto: utente '{utente}' e password salvati (la password e' conservata solo come hash).")


def riga_pronto(host, porta, app=None):
    """L'ultima riga dell'avvio: l'indirizzo pubblico se impostato, altrimenti quello della rete locale (o di questo computer).
    L'IP 'di rete' si ricava dalla route verso internet (niente pacchetti inviati davvero), cosi' si evitano
    gli adattatori virtuali di WSL/Hyper-V/VPN."""
    try:
        base = indirizzo_pubblico(app.cfg.leggi()) if app else ""
    except Exception:
        base = ""
    if base:
        return f"Pannello pronto: {base} (porta interna {porta})"
    ip = None
    if host not in ("127.0.0.1", "localhost", "::1"):  # in ascolto solo su questo computer: la rete di casa non arriva
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        except OSError:
            pass
        finally:
            s.close()
        if ip and ip.startswith(("127.", "169.254.")):
            ip = None
    return f"Pannello pronto: http://{ip or 'localhost'}:{porta}"


def cmd_ridecodifica(app):
    righe = valori = 0
    for f in FUNZIONI.values():
        if "ridecodifica" in f:
            r, v = f["ridecodifica"](app)
            righe, valori = righe + r, valori + v
    print(f"Rifatta la decodifica di {righe} campioni ({valori} valori).")


def cmd_telegram_prova(app):
    tg, err = telegram_pronto(app)
    if err:
        print("PROBLEMA:", err)
        return 1
    ok, msg = tg.invia_ora(tg.formatta("prova", "prova", "info", ""))
    print("Messaggio di prova inviato: controlla Telegram." if ok else f"NON inviato -> {msg}")
    return 0 if ok else 1


# comando da terminale -> funzione(app); None vale 0 (tutto bene). «avvia» e' il resto di main().
COMANDI = {"stato": cmd_stato, "ridecodifica": cmd_ridecodifica, "esporta-diagnostica": cmd_diagnostica, "imposta-password": cmd_imposta_password,
           "telegram-prova": cmd_telegram_prova, "compatta": cmd_compatta, "backup": cmd_backup, "ripristina": cmd_ripristina}


def _argomenti(argv):
    ap = argparse.ArgumentParser(description="Pannello locale pompa di calore Samsung EHS")
    ap.add_argument("comando", nargs="?", default="avvia",
                    choices=["avvia", *COMANDI])
    ap.add_argument("--una-volta", action="store_true", help="una sola lettura e poi mostra i valori")
    ap.add_argument("--demo", action="store_true", help="dati finti per provare l'interfaccia (nessun login)")
    ap.add_argument("--porta", type=int, help="porta web (altrimenti quella di config.json, 7000)")
    ap.add_argument("--host", help="indirizzo di ascolto (altrimenti quello di config.json)")
    ap.add_argument("--versione", action="store_true")
    return ap.parse_args(argv)


def _una_volta(app):
    for s in app.servizi:
        s.esegui_una_volta()
        if s.stato["messaggio"]:
            print(f"{NOMI[s.sigla]}: PROBLEMA: {s.stato['messaggio']}")
    cmd_stato(app)
    return 0


def _avvia_raccolta(app, demo):
    if demo:
        print("MODO DEMO: dati finti (30 giorni generati adesso), nessuna password.")
        sim = riempi_demo(app.db)
        RaccoltaDemo(app, sim).start()
    else:
        avvia_telegram_e_sentinella(app)
        avvia_manutenzione(app)
        esterni_assicura(app)
        app.avvia()


def _riprendi(app):
    try:
        plugin_ricarica(app)
    except Exception:
        log.exception("caricamento dei plugin fallito (il pannello parte lo stesso)")
    try:
        boost_riprendi(app)
    except Exception:
        log.exception("boost: ripresa dopo il riavvio")


def _spegni(app):
    app.ferma()
    try:
        plugin_ferma_tutti()
    except Exception:
        log.exception("arresto dei plugin")
    if getattr(app, "telegram", None):
        app.telegram.ferma()
        app.sentinella.fermo.set()
    if getattr(app, "manutenzione", None):
        app.manutenzione.fermo.set()


def _servi(app, a):
    """Raccolta, server web e attesa fino a Ctrl+C o «stop» del sistema."""
    _avvia_raccolta(app, a.demo)
    try:
        srv, _ = avvia_web(app, a.host, a.porta)
    except OSError as e:
        msg = f"Non riesco ad aprire la porta web ({e}). Un altro programma la usa? Cambia generale.porta in config.json."
        print(msg)
        log.error(msg)
        app.ferma()
        return 1
    _riprendi(app)
    porta = srv.server_address[1]
    log.info("%s", riga_pronto(srv.server_address[0], porta, app))
    if not a.demo and not accesso_configurato(app):
        log.warning("Manca la password del pannello. Si imposta con:  python3 pdc_pannello.py imposta-password")
    if hasattr(signal, "SIGHUP"):          # solo Linux/macOS: su Windows non esiste, resta il pulsante nella pagina
        signal.signal(signal.SIGHUP, lambda *_: threading.Thread(target=aggiorna_da_segnale, args=(app,), daemon=True).start())
    signal.signal(signal.SIGTERM, signal.default_int_handler)     # «stop» del sistema (systemd): si chiude come con Ctrl+C
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("Fermato.")
    _spegni(app)
    return 0


def _prepara_config(base, demo):
    """config.json: lo crea se manca e aggiunge le impostazioni nuove. -> codice d'uscita, oppure None per andare avanti."""
    cfg = Config(base / "config.json")
    if not cfg.esiste():
        cfg.crea_modello()
        print(f"Ho creato config.json (vuoto) in:\n  {base}\n"
              f"Aprilo con un editor di testo, compila almeno la sezione {fonte_predefinita()} (e netatmo), poi rilancia.")
        if not demo:
            return 0
    imposta_log(base)
    if not demo:
        try:
            if cfg.completa():
                print("config.json aggiornato: ho aggiunto le impostazioni nuove (le tue non sono state toccate).")
        except ErroreConfig as e:
            print("ERRORE:", e)
            return 1
    return None


def _avvia(app, a):
    """Il pannello vero e proprio: una sola copia alla volta, poi servizi e pagina web."""
    if not a.demo and not app.blocca_istanza():
        print("Un'altra copia del pannello e' gia' attiva (o la porta_lock e' occupata). Chiudila prima.")
        return 1
    log.info("Pannello %s avviato, fonte dei dati: %s", VERSIONE, app.fonte["nome"])
    ac = None if a.demo else info_accesso(app)
    if ac:
        log.info("%s: accesso con %s", app.fonte["nome"], ac["registro"])
    try:
        if a.una_volta:
            _una_volta(app)
            return 0
        return _servi(app, a)
    finally:
        srv = getattr(app, "server_web", None)
        if srv is not None:
            srv.shutdown()
        app.sblocca_istanza()


def main(argv=None, base=AQUI):
    for st in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            st.reconfigure(encoding="utf-8", errors="replace")
    a = _argomenti(argv)
    if a.versione:
        print(VERSIONE)
        return 0

    base = Path(base)
    esito = _prepara_config(base, a.demo)
    if esito is not None:
        return esito
    try:
        if a.demo:
            for n in ("dati/demo.db", "dati/demo.db-wal", "dati/demo.db-shm", "demo.db"):
                (base / n).unlink(missing_ok=True)
        app = App(base, demo=a.demo, tollera_db=(a.comando == "ripristina"))
    except ErroreConfig as e:
        print("ERRORE:", e)
        return 1

    if a.comando in COMANDI:
        return COMANDI[a.comando](app) or 0
    return _avvia(app, a)


if __name__ == "__main__":
    sys.exit(main())
