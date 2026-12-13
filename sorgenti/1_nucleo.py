#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pannello locale per pompa di calore Samsung EHS + Smarther (Netatmo).

Cosa fa:
  - legge la pompa dalla fonte scelta (sorgenti/fonti) e lo Smarther da Netatmo e salva tutto in SQLite (dati/pdc.db)
  - decodifica i dati "ehsCycleData" (mandata, ritorno, esterna, portata, Hz, pompa)
  - serve il pannello web (Dashboard, Analisi, Efficienza, Dispositivi, Impostazioni, Changelog)
  - avvisi Telegram, plugin (Alexa, widget), backup e compattazione notturni
  - configurazione in config.json (stesso file di pdc_strumenti.py)

Solo libreria standard di Python (3.10 o piu' recente). Tutto vive nella cartella dello script.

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

VERSIONE = "0.30.0"
PASSWORD_MIN = 10        # lunghezza minima della password del pannello

import argparse
import atexit
import base64
import copy
import hashlib
import hmac
import ipaddress
import json
import logging
import logging.handlers
import lzma
import math
import os
import queue
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import signal
import threading
import shutil
import tarfile
import tempfile
import time
import traceback
import types
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

if sys.version_info < (3, 10):
    sys.exit(f"Serve Python 3.10 o piu' recente (hai la {sys.version.split()[0]}): scaricalo da python.org e rilancia il pannello.")

AQUI = Path(__file__).resolve().parent
NT_BASE = "https://api.netatmo.com"

log = logging.getLogger("pdc")

# Le fonti dei dati della pompa: ognuna si descrive da sola in sorgenti/fonti/<nome>/ (conf.json e, se serve, fonte.py);
# costruisci.py le mette qui dentro. Il pannello chiede, non sa chi sono. Chiavi usate (tutte facoltative tranne "nome"):
# nome, tempi (passo dei calcoli, durata di un campione, buco massimo, intervallo), attese (le serie che deve mandare:
# il registro dice se qualcuna e' ferma), predefinita, ritardata (dati in ritardo: servono le correzioni), sigla, config, avvisi, avvisi_brevi,
# spiegano_silenzio, impostazioni, dispositivi; e dal programma: prepara, lettore, comandi, accesso, refresh,
# ridecodifica, diagnostica, migra_config
FONTI = {}

# le serie che vengono dalla pompa: quelle piu' vecchie dell'ultimo cambio di fonte non sono «di adesso»
SERIE_POMPA = ("acs.", "risc.", "pot.", "en.", "ciclo.", "pdc.", "info.pdc.", "fsv.", "bus.")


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
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


# ==========================================================================
# CONFIGURAZIONE
# ==========================================================================

TEMPLATE = {
    "_nota": "File di configurazione: modificalo con un editor di testo e salva; la maggior parte delle "
             "modifiche vale subito, senza riavviare. Non condividerlo mai (contiene password e token).",
    "generale": {
        "porta": 7000,
        "indirizzo_pubblico": "",      # es. https://pdc.esempio.it: dove il pannello si raggiunge da internet (dietro un reverse proxy)
        "host": "0.0.0.0",
        "porta_lock": 7099,
        "fonte": "",                   # da dove arrivano i dati della pompa: il nome di una cartella di sorgenti/fonti
        "intervallo_netatmo_secondi": 120,
        "database": "dati/pdc.db",
        "sessione_giorni": 30,
    },
    "bollitore": {
        "_nota": "Litri del bollitore dell'acqua calda: servono a stimare in watt la perdita di calore (pagina Efficienza). Per il comando 'analisi', facoltativi: 'ricircolo_spento' = fasce orarie a ricircolo spento (es. '13:00-17:00,22:00-07:00') e 'ricircolo_dal' = da quando valgono ('GG-MM-AAAA HH:MM').",
        "litri": 300,
        "ricircolo_spento": "",
        "ricircolo_dal": "",
    },
    "umidita": {
        "_nota": "Umidita' in casa (dallo Smarther). Sopra 'giallo' compare il giallo in Dashboard e parte l'avviso Telegram 'Umidita' alta'; "
                 "sopra 'rosso' il rosso e l'avviso 'molto alta'. Telegram scrive solo se la soglia resta superata per 'minuti'. "
                 "L'avviso rientra quando scende di 'rientro_punti' sotto la soglia.",
        "giallo": 60.0, "rosso": 70.0, "minuti": 30, "rientro_punti": 2.0,
    },
    "meteo": {
        "_nota": "Posizione per il meteo del giorno nella Dashboard (card Esterna), da Open-Meteo. Scrivi le coordinate in gradi decimali; vuote ('') = meteo spento.",
        "latitudine": "",
        "longitudine": "",
    },
    "stazione": {
        "_nota": "Facoltativo. Indirizzo dei DATI di una stazione meteo WeatherLink vicina (non quello della pagina: lo stampa 'python pdc_strumenti.py meteo-prova'). "
                 "Il pannello ne legge ogni 10 minuti l'umidita' esterna (la mostra nella card Esterna) e la radiazione solare (la salva per le analisi). Vuoto = funzione spenta.",
        "url": "",
    },
    "tariffa": {
        "_nota": "Prezzo dell'energia elettrica in euro per kWh (con le tasse, per esempio 0.28). 0 = non mostrare i costi.",
        "prezzo_kwh": 0.0,
    },
    "accesso": {
        "_nota": "Scrivi utente e password in chiaro qui, al prossimo avvio vengono trasformati in un hash "
                 "e la password in chiaro viene cancellata. Oppure: python pdc_pannello.py imposta-password",
        "utente": "", "password": "", "password_hash": "",
        "chiave_proxy": "",      # facoltativa (almeno 32 caratteri): login gia' fatto dal reverse proxy, vedi accesso_dal_proxy()
    },
    "netatmo": {"client_id": "", "client_secret": "", "access_token": "", "refresh_token": "",
                "expires_at": 0, "home_id": "", "room_id": "",
                "webhook_attivo": True, "webhook_segreto": ""},
    "dispositivi": {
        "_nota": "Facoltativo. IP e MAC si scrivono a mano e servono solo per mostrarli nella pagina Dispositivi. "
                 "I loghi si mettono nella cartella 'dati/loghi' (smarther.svg, samsung.svg, ...).",
        "ip_pdc": "", "ip_smarther": "", "mac_pdc": "", "mac_smarther": "", "modello_smarther": "", "loghi_bianchi": False,
    },
    "telegram": {},        # riempito sotto da TELEGRAM_DEFAULT (parte Telegram)
    "allarmi": {},         # idem da ALLARMI_DEFAULT
    "plugin": {},          # una sottosezione per plugin (cartella plugin): {"nome": {"attivo": false, ...}}
}


def aggiungi_default_pezzi():
    """I valori predefiniti di Telegram e allarmi sono definiti nella loro parte del file; quelli delle fonti nel loro conf."""
    TEMPLATE["generale"]["fonte"] = fonte_predefinita()
    for f in FONTI.values():
        for k, v in f.get("config", {}).items():
            TEMPLATE.setdefault(k, {}).update(copy.deepcopy(v))
    TEMPLATE["telegram"] = copy.deepcopy(TELEGRAM_DEFAULT)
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


# Testi predefiniti che una versione ha cambiato: (percorso nel config.json, testo della versione precedente). Vedi Config.completa().
TESTI_PREDEFINITI_VECCHI = [
    (("telegram", "messaggi", "sbrinamento_inizio"), "🧊 <b>PdC in sbrinamento</b> — esterna {esterna}, dalle {ora}."),
    (("telegram", "messaggi", "sbrinamento_fine"), "✅ <b>Sbrinamento finito</b> dopo {durata}, {consumo}."),
]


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
        def rinnova(raw):
            """Un testo predefinito cambiato in una versione nuova: si aggiorna SOLO se nel file c'e' ancora identico quello vecchio
            (se l'hai personalizzato non si tocca)."""
            mod = False
            for percorso, vecchio in TESTI_PREDEFINITI_VECCHI:
                dove, nuovo = raw, TEMPLATE
                for k in percorso[:-1]:
                    dove, nuovo = dove.get(k) if isinstance(dove, dict) else None, nuovo.get(k) if isinstance(nuovo, dict) else None
                if isinstance(dove, dict) and isinstance(nuovo, dict) and dove.get(percorso[-1]) == vecchio and nuovo.get(percorso[-1]) not in (None, vecchio):
                    dove[percorso[-1]] = nuovo[percorso[-1]]
                    mod = True
            return mod
        with self.lock:
            raw = self._raw()
            mod = rec(raw, TEMPLATE)
            mod = rinnova(raw) or mod
            for f in FONTI.values():
                if "migra_config" in f:
                    mod = f["migra_config"](raw) or mod
            if mod:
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
                with c:      # dal 0.25.9 la radiazione solare si chiama esterna.radsolare (non viene dal meteo): si rinomina quella gia' salvata; idempotente
                    c.execute("UPDATE OR IGNORE misure SET serie='esterna.radsolare' WHERE serie='meteo.radiazione'")
                    c.execute("DELETE FROM misure WHERE serie='meteo.radiazione'")
                    c.execute("UPDATE OR IGNORE ultimo SET serie='esterna.radsolare' WHERE serie='meteo.radiazione'")
                    c.execute("DELETE FROM ultimo WHERE serie='meteo.radiazione'")
        except sqlite3.DatabaseError as e:
            raise ErroreDB(f"Il database ({self.path}) non si apre: {e}. Probabilmente e' danneggiato (blackout, disco pieno?). "
                           "Con il pannello fermo puoi rimettere l'ultima copia con:  python pdc_pannello.py ripristina") from e

    def _c(self):
        return sqlite3.connect(self.path, timeout=30)

    def tutti(self, sql, *args):
        """Una query di lettura: tutte le righe (la connessione si apre e si chiude da sola)."""
        with closing(self._c()) as c:
            return c.execute(sql, args).fetchall()

    def uno(self, sql, *args):
        """Una query di lettura: la prima riga, oppure None."""
        with closing(self._c()) as c:
            return c.execute(sql, args).fetchone()

    # Dal 5/11 17:25 la pompa rimanda a volte lo stesso istante con la portata corrotta (vedi docs/manutenzione-e-problemi.md):
    # i valori assurdi si scartano gia' in decodifica (max 60 L/min), qui si registrano solo le versioni diverse.
    DIAG_MAX_BYTE = 400_000  # il file di diagnostica smette di crescere oltre questa dimensione

    def _diag_versione(self, tipo, ts, hex_prima, hex_nuovo):
        """Diagnostica: lo stesso (tipo, istante) e' arrivato con byte diversi. Scrive una riga (una volta sola per
        versione) in diag_versioni_ciclo.txt accanto al database: non tocca nessun dato."""
        chiave = (tipo, ts, hex_nuovo)
        visti = self.__dict__.setdefault("_diag_visti", set())
        if chiave in visti:
            return
        if len(visti) > 5000:
            visti.clear()
        visti.add(chiave)
        try:
            f = Path(self.path).parent / "diag_versioni_ciclo.txt"
            if f.exists() and f.stat().st_size > self.DIAG_MAX_BYTE:
                return
            a, b = bytes.fromhex(hex_prima), bytes.fromhex(hex_nuovo)
            diversi = ",".join(f"{i}:{x:02X}>{y:02X}" for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y)
            ora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            camp = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
            with open(f, "a", encoding="utf-8") as fh:
                fh.write(f"arrivo {ora} | {tipo} campione {camp} | byte cambiati {diversi or 'lunghezza'} | "
                         f"prima {hex_prima} | poi {hex_nuovo}\n")
        except Exception:
            pass  # e' solo diagnostica: non deve mai dare fastidio

    @staticmethod
    def _upsert_ultimo(c, serie, ts, num, txt):
        c.execute("INSERT INTO ultimo(serie,ts,num,txt) VALUES(?,?,?,?) "
                  "ON CONFLICT(serie) DO UPDATE SET ts=excluded.ts, num=excluded.num, txt=excluded.txt "
                  "WHERE excluded.ts >= ultimo.ts", (serie, ts, num, txt))

    def salva(self, rec, ts_lettura):
        """Salva una lettura. Restituisce l'elenco delle serie che hanno cambiato valore."""
        cambiati = []
        with self.lock, closing(self._c()) as c, c:
            for tipo, ts, hx in rec.ciclo:
                r = c.execute("SELECT hex FROM ciclo WHERE tipo=? AND ts=?", (tipo, ts)).fetchone()
                if r is None:
                    c.execute("INSERT OR IGNORE INTO ciclo VALUES(?,?,?)", (tipo, ts, hx))
                elif r[0] != hx:
                    self._diag_versione(tipo, ts, r[0], hx)
            for serie, ts, val, lento in rec.num:
                if lento:
                    r = c.execute("SELECT ts, num FROM ultimo WHERE serie=?", (serie,)).fetchone()
                    if r and r[1] == val and ts - r[0] < self.HEARTBEAT:
                        continue
                c.execute("INSERT OR REPLACE INTO misure VALUES(?,?,?)", (serie, ts, val))
                self._upsert_ultimo(c, serie, ts, val, None)
                cambiati.append(serie)
            for serie, txt in rec.stati.items():
                r = c.execute("SELECT txt, ts FROM ultimo WHERE serie=?", (serie,)).fetchone()
                if r and r[1] > ts_lettura:      # lettura arretrata: conta lo stato che c'era allora, non quello di adesso
                    r = c.execute("SELECT valore FROM stati WHERE serie=? AND ts<=? ORDER BY ts DESC LIMIT 1", (serie, ts_lettura)).fetchone()
                if r is None or r[0] != txt:
                    c.execute("INSERT OR REPLACE INTO stati VALUES(?,?,?)", (serie, ts_lettura, txt))
                    cambiati.append(serie)
                c.execute("INSERT INTO ultimo(serie,ts,num,txt) VALUES(?,?,NULL,?) "
                          "ON CONFLICT(serie) DO UPDATE SET ts=excluded.ts, txt=excluded.txt WHERE excluded.ts >= ultimo.ts",
                          (serie, ts_lettura, txt))
        return cambiati

    def ultimi(self):
        dal = self.cambio_fonte()
        fissi = {s for f in FONTI.values() for s in f.get("dispositivi", {}).get("fissi", [])}    # dati della macchina: non invecchiano
        with closing(self._c()) as c:
            righe = c.execute("SELECT serie, ts, num, txt FROM ultimo ORDER BY serie").fetchall()
        return [r for r in righe if r[1] >= dal or r[0] in fissi or not r[0].startswith(SERIE_POMPA)]

    def storia_fonte(self):
        """[[istante, fonte]]. Cambia solo all'avvio (annota_fonte), quindi si legge una volta."""
        if self._storia is None:
            self._storia = json.loads(self.meta_get("fonte_storia") or "[]")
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
        """{serie: (serie, ts, num, txt)}: l'ultimo valore di ogni serie."""
        return {r[0]: r for r in self.ultimi()}

    # --- meta ---
    def meta_get(self, k, default=None):
        with closing(self._c()) as c:
            r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
            return r[0] if r else default

    def meta_set(self, k, v):
        with self.lock, closing(self._c()) as c, c:
            c.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v)))

    # --- eventi ---
    def evento_aperto(self, codice):
        with closing(self._c()) as c:
            return c.execute("SELECT id FROM eventi WHERE codice=? AND chiuso_ts IS NULL",
                             (codice,)).fetchone() is not None

    def evento_inserisci(self, codice, livello, testo):
        with self.lock, closing(self._c()) as c, c:
            c.execute("INSERT INTO eventi(ts,codice,livello,testo) VALUES(?,?,?,?)",
                      (int(time.time()), codice, livello, testo))

    def eventi_chiudi(self, prefisso, esatto):
        """chiude gli eventi aperti; restituisce [(codice, testo)] di quelli chiusi"""
        with self.lock, closing(self._c()) as c, c:
            if esatto:
                righe = c.execute("SELECT id, codice, testo FROM eventi WHERE codice=? AND chiuso_ts IS NULL",
                                  (prefisso,)).fetchall()
            else:
                righe = c.execute("SELECT id, codice, testo FROM eventi WHERE codice LIKE ? AND chiuso_ts IS NULL",
                                  (prefisso + "%",)).fetchall()
            for i, _, _ in righe:
                c.execute("UPDATE eventi SET chiuso_ts=? WHERE id=?", (int(time.time()), i))
            return [(cod, t) for _, cod, t in righe]

    def eventi_recenti(self, n=50):
        with closing(self._c()) as c:
            return c.execute("SELECT ts, codice, livello, testo, chiuso_ts FROM eventi "
                             "ORDER BY id DESC LIMIT ?", (n,)).fetchall()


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
        return js["access_token"]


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


# ==========================================================================
# ESTRAZIONE DEI VALORI
# ==========================================================================

def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def estrai_netatmo(js, room_id, ts):
    rec = Rec()
    home = (js.get("body") or {}).get("home") or {}
    stanze, moduli = home.get("rooms") or [], home.get("modules") or []
    stanza = next((r for r in stanze if str(r.get("id")) == str(room_id)), stanze[0] if stanze else None)
    modulo = next((m for m in moduli if m.get("type") == "BNS"), moduli[0] if moduli else None)

    def n(serie, val, lento=False):
        rec.agg_num(serie, ts, val, lento)

    if stanza:
        n("casa.temperatura", stanza.get("therm_measured_temperature"))
        n("casa.umidita", stanza.get("humidity"))
        n("casa.setpoint", stanza.get("therm_setpoint_temperature"), lento=True)
        if stanza.get("id"):
            rec.stati["info.nt.stanza_id"] = str(stanza["id"])
        if stanza.get("therm_setpoint_mode"):
            rec.stati["casa.modo"] = str(stanza["therm_setpoint_mode"])
        if "reachable" in stanza:
            rec.stati["casa.raggiungibile"] = "si" if stanza["reachable"] else "no"
    if modulo:
        if "boiler_status" in modulo:
            n("casa.richiesta_calore", 1.0 if modulo["boiler_status"] else 0.0)
        n("casa.wifi", modulo.get("wifi_strength"), lento=True)
        if modulo.get("firmware_revision") is not None:
            rec.stati["info.nt.firmware"] = str(modulo["firmware_revision"])
        if modulo.get("id"):
            rec.stati["info.nt.id"] = str(modulo["id"])
        if modulo.get("type"):
            rec.stati["info.nt.tipo"] = str(modulo["type"])
    if home.get("id"):
        rec.stati["info.nt.casa_id"] = str(home["id"])
    return rec


def _programma_smarther(home, mod):
    """Programma orario dello Smarther da /api/homesdata: {"nome", "fasce": [[minuti da lunedi' 00:00, temperatura], ...]}.
    Senza programma (o in un formato che non conosco) 'fasce' e' vuoto."""
    scheda = None
    for sc in home.get("schedules") or []:
        if sc.get("type", "therm") == "therm" and (sc.get("selected") or scheda is None):
            scheda = sc
            if sc.get("selected"):
                break
    if not scheda:
        return {"nome": None, "fasce": []}
    stanza = str(mod.get("room_id")) if mod else None
    zone = {}
    for z in scheda.get("zones") or []:
        temp = None
        rt = z.get("rooms_temp") or []
        r = next((x for x in rt if str(x.get("room_id")) == stanza), rt[0] if rt else None)
        if r is not None:
            temp = r.get("temp")
        if temp is None:
            rr = z.get("rooms") or []
            r2 = next((x for x in rr if str(x.get("id")) == stanza), rr[0] if rr else None)
            if r2 is not None:
                temp = r2.get("therm_setpoint_temperature")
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
    moduli = home.get("modules") or []
    mod = next((m for m in moduli if m.get("type") == "BNS"), moduli[0] if moduli else None)

    def s(serie, v):
        if v not in (None, ""):
            rec.stati[serie] = str(v)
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


# ==========================================================================
# RACCOLTA DATI (un thread per servizio: se uno si rompe l'altro continua)
# ==========================================================================

NOMI = {"nt": "Netatmo"}     # le fonti della pompa aggiungono il loro
SOGLIA_ERRORI = {"auth": 1, "pagamento": 1}  # gli altri errori: 3 di fila prima di segnalare


class Raccoglitore(threading.Thread):
    def __init__(self, app, sigla):
        super().__init__(daemon=True, name=f"raccolta-{sigla}")
        self.app, self.sigla = app, sigla
        self.fermo = threading.Event()
        self.sveglia = threading.Event()  # "rileggi subito" (dopo un comando)
        self.errori = 0
        self.stato = {"ultimo_ok": None, "ultimo_errore": None, "messaggio": None}
        self.conto = {"dal": time.time(), "ok": 0, "errori": 0, "cambiati": 0}     # per il riassunto orario nel registro

    def _riassunto(self):
        """Una riga all'ora nel registro: basta a vedere se una fonte legge poco, fallisce spesso o ha smesso di cambiare."""
        c = self.conto
        if time.time() - c["dal"] >= 3600:
            log.info("%s: nell'ultima ora %d letture riuscite, %d fallite, %d valori cambiati", NOMI[self.sigla], c["ok"], c["errori"], c["cambiati"])
            self.conto = {"dal": time.time(), "ok": 0, "errori": 0, "cambiati": 0}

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
            self.conto["ok"] += 1
            self.conto["cambiati"] += len(cambiati or ())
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

    def run(self):
        while not self.fermo.is_set():
            try:
                attesa = self.esegui_una_volta()
            except Exception:
                # per esempio disco pieno: perfino segnalare l'errore nel database fallisce. Il thread non deve morire.
                log.exception("errore grave in %s (il database e' scrivibile?); riprovo tra poco", NOMI[self.sigla])
                self.stato.update(ultimo_errore=int(time.time()), messaggio="Errore grave: controlla spazio su disco e registro")
                attesa = 120
            if self.stato["messaggio"]:
                self.conto["errori"] += 1
            self._riassunto()
            fine = time.time() + attesa
            while not self.fermo.is_set() and not self.sveglia.is_set() and time.time() < fine:
                self.fermo.wait(1)
            self.sveglia.clear()


WH_LETTURA_REALE = 15 * 60     # con i webhook attivi lo Smarther si legge "davvero" solo ogni 15 minuti
WH_LENTE = ("casa.setpoint", "casa.wifi")   # grandezze "lente" (si risalvano solo se cambiano, vedi DB.salva)
WH_ATTESA_CONFERMA = 15        # secondi: dopo due eventi di setpoint non ordinabili si rilegge una volta sola


class WebhookNT(threading.Thread):
    """Webhook Netatmo: registra il nostro indirizzo pubblico e controlla ogni due minuti che ci resti.
    Se qualcosa non va (indirizzo mancante, registrazione persa, dati che non tornano) il pannello fa come prima: legge lo Smarther
    a intervalli. Il silenzio di Netatmo NON e' un problema (gli eventi arrivano solo quando qualcosa cambia): a controllare i dati
    resta sempre la lettura vera ogni 15 minuti."""

    def __init__(self, app, servizio):
        super().__init__(daemon=True, name="webhook-nt")
        self.app, self.srv = app, servizio
        self.fermo = threading.Event()
        self.registrato = False     # trovato nell'elenco di Netatmo all'ultimo controllo
        self.ultimo_ok = 0          # ora dell'ultimo controllo riuscito
        self.sospeso_fino = 0
        self.motivo = "in avvio"
        self.guasto_dal = None      # da quando non va pur dovendo andare (solo per l'avviso)
        self.ricevuti = self.rifiutati = 0
        self.ult_evento = 0

    # ---- stato
    def attivo(self):
        t = time.time()
        return self.registrato and t >= self.sospeso_fino and t - self.ultimo_ok < 300

    def sospendi(self, secondi, motivo):
        self.sospeso_fino = time.time() + secondi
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
        h = {"Authorization": "Bearer " + self.app.token_nt.get(), "Accept": "application/json"}
        dati = None
        if corpo is not None:
            h["Content-Type"] = "application/json"
            dati = json.dumps(corpo).encode()
        code, js = http_json(metodo, NT_BASE + "/webhooks/v1/", h, dati)
        if code >= 400:
            raise classifica("Netatmo", code, js)
        return js

    def _fuori(self, motivo, guasto=False):
        self.registrato = False
        self.motivo = motivo
        if guasto:
            self.guasto_dal = self.guasto_dal or time.time()
        else:
            self.guasto_dal = None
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
            self.guasto_dal = self.guasto_dal or self.sospeso_fino - 3600
        self._avviso()

    def run(self):
        self.fermo.wait(20)      # lascia partire prima la lettura normale
        while not self.fermo.is_set():
            try:
                self.controlla()
            except ErroreConfig as e:
                self._fuori(str(e))
            except ErroreAPI as e:
                self._fuori("Netatmo non risponde (" + e.messaggio + ")", guasto=True)
            except Exception:
                log.exception("webhook Netatmo: errore nel controllo")
                self._fuori("errore interno", guasto=True)
            self.fermo.wait(120)     # attivo() vale 300 s dall'ultimo controllo: ogni 2 minuti basta e avanza (prima ogni minuto)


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
        url = NT_BASE + path + ("?" + urlencode(params) if params else "")
        for tentativo in (1, 2):
            token = self.app.token_nt.get()
            code, js = http_json("GET", url, {"Authorization": "Bearer " + token, "Accept": "application/json"})
            if code in (401, 403) and tentativo == 1:
                self.app.token_nt.invalida()
                continue
            if code >= 400 or (isinstance(js, dict) and "error" in js):
                raise classifica("Netatmo", code if code >= 400 else 400, js)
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
        self._sincronizza(rec, js, cfg.get("room_id"), ts, in_wh and not forzata)   # la lettura di conferma non conta come 'divergenza'
        return cambiati

    # ---- stato in memoria
    def _sincronizza(self, rec, js, room_id, ts, in_wh):
        """Dopo una lettura vera: confronta con la memoria (se i webhook erano attivi) e la rimette a zero."""
        nuovo = {"num": {s: v for s, _t, v, _l in rec.num}, "stati": dict(rec.stati)}
        with self.mem_lock:
            if in_wh and self.mem is not None and time.time() - self.wh.ult_evento > 30:
                diverso = []
                for s, v in nuovo["num"].items():
                    m = self.mem["num"].get(s)
                    if s in ("casa.wifi",):
                        continue
                    if m is None or abs(m - v) > (0.5 if s == "casa.umidita" else 0.05):
                        diverso.append(s)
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
                if not isinstance(r, dict) or (rid and str(r.get("id")) != str(rid)):
                    continue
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
            for m in home.get("modules") or []:
                if not isinstance(m, dict) or (m.get("id") != mid if mid else m.get("type") != "BNS"):
                    continue
                seq = m.get("sequence_id") if isinstance(m.get("sequence_id"), int) else None
                if seq is not None and self.seq["mod"] is not None and seq < self.seq["mod"]:
                    continue
                if "boiler_status" in m:
                    cambia("casa.richiesta_calore", 1.0 if m["boiler_status"] else 0.0)
                cambia("casa.wifi", m.get("wifi_strength"))
                if seq is not None:
                    self.seq["mod"] = seq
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


def cartella_log(base):
    p = Path(base) / "log"
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p


class App:
    def __init__(self, base=AQUI, demo=False, tollera_db=False):
        self.base = Path(base)
        self.demo = demo
        self.cfg = Config(self.base / "config.json")
        c = self.cfg.leggi()
        dbp = Path("dati/demo.db" if demo else c["generale"]["database"])
        dbp = dbp if dbp.is_absolute() else self.base / dbp
        try:
            dbp.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self._lock_sock = None
        try:
            self.db = DB(dbp)
        except ErroreDB:
            if not tollera_db:
                raise
            # solo per il comando 'ripristina': serve proprio quando il database non si apre
            self.db = type("DBGuasto", (), {"path": str(dbp)})()
            self.servizi = []
            return
        self.diffusione = Diffusione()  # tempo reale verso le pagine aperte (definita nella parte web)
        self.eventi = Eventi(self.db)
        self.bus = []  # funzioni f(serie_cambiate): il tempo reale del pezzo 2 si aggancia qui
        self.token_nt = TokenNT(self.cfg)
        self.fonte_id = c["generale"]["fonte"]
        if self.fonte_id not in FONTI:
            log.warning("fonte dei dati «%s» sconosciuta: uso %s", self.fonte_id, fonte_predefinita())
            self.fonte_id = fonte_predefinita()
        self.fonte = FONTI[self.fonte_id]
        if "prepara" in self.fonte:
            self.fonte["prepara"](self)
        lettore = self.fonte.get("lettore")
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

    def avvia(self):
        for s in self.servizi:
            s.start()

    def ferma(self):
        for s in self.servizi:
            s.fermo.set()


