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

VERSIONE = "0.30.8"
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
    return datetime.fromtimestamp(ts).strftime("%d-%m %H:%M:%S")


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
        atexit.register(self.proc.kill)
        self.avviato = time.time()
        try:
            self.proc.wait(timeout=ESP["attesa_avvio"])     # accesso rifiutato o server spento: esce subito
        except subprocess.TimeoutExpired:
            self.diario.nota("collegato al server MQTT", f"{c['host']}:{c['porta']}")
            threading.Thread(target=self._leggi, args=(self.proc,), daemon=True, name="mqtt").start()
        else:
            self._leggi(self.proc)
            self._caduto()

    def _leggi(self, proc):
        for riga in proc.stdout:
            self.coda.put(riga)
        self.errori_proc = proc.stderr.read().strip()[-200:]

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
                    tabella, colonna = ("stati", "valore") if testuale else ("misure", "valore")
                    v = c.execute(f"SELECT {colonna} FROM {tabella} WHERE serie=? AND ts<=? AND ts>=? ORDER BY ts DESC LIMIT 1",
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
        prima = None if not r else r[3] if serie == "pdc.errore" else r[2]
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
        collegato = (ult.get("pdc.salute") or (0, 0, 0, ""))[3] == "online"
        battito = (ult.get("diag.esp_bus") or (0, 0))[1]
        muto = collegato and time.time() - max(battito, self.avviato or 0) > ESP["muto_dopo"]
        if muto:
            self.app.eventi.apri("esp_muto", "L'ESP32 e' collegato ma la pompa non gli parla: controlla i fili F1/F2 (oppure e' fermo il server MQTT).", "errore")
        elif collegato:
            self.app.eventi.chiudi("esp_muto")


def _righe_stato_esp(app):
    """Le righe della scheda Stato proprie dell'ESP32: [{et, cls, testo, nota}]."""
    ult, ora = app.db.ultimi_dict(), time.time()

    def quando(ts):
        return datetime.fromtimestamp(ts).strftime("dal %d/%m %H:%M")

    righe = []
    salute = ult.get("pdc.salute")
    if salute:
        with closing(app.db._c()) as c:
            r = c.execute("SELECT MAX(ts) FROM stati WHERE serie='pdc.salute'").fetchone()
        acceso = salute[3] == "online"
        righe.append({"et": "collegamento", "cls": "si" if acceso else "bad", "testo": "Online" if acceso else "Offline", "nota": quando(r[0] or salute[1])})
    else:
        righe.append({"et": "collegamento", "cls": "no", "testo": "mai visto", "nota": ""})
    battito = ult.get("diag.esp_bus")
    fresco = battito and ora - battito[1] <= ESP["muto_dopo"]
    nota = f"ultimo alle {datetime.fromtimestamp(battito[1]).strftime('%H:%M')}" if battito else "mai"
    righe.append({"et": "dati dalla pompa", "cls": "si" if fresco else "bad", "testo": "In arrivo" if fresco else "Fermi", "nota": nota})
    wifi = ult.get("diag.esp_wifi")
    if wifi:
        parola, colore = qualita_wifi(-wifi[2])
        righe.append({"et": "segnale Wi-Fi", "cls": colore, "testo": parola, "nota": f"{wifi[2]:.0f} dBm"})
    return righe


NOMI[ESP["sigla"]] = ESP["nome"]
ESP.update(lettore=ServizioESP, righe_stato=_righe_stato_esp)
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
            if self.db.meta_get("st_pat_hash") != h:  # token nuovo: parte il conto delle 24 ore
                self.db.meta_set("st_pat_hash", h)
                self.db.meta_set("st_pat_ts", int(time.time()))
            return pat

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


def estrai_st(status, mappa, ts):
    """Stato SmartThings -> Rec, con le serie del pannello (quali e da dove: conf.json)."""
    rec = Rec()

    def v(percorso):
        return _v(status, *percorso)

    def s(serie, val):
        if val is not None and val != "":
            rec.stati[serie] = str(val).lower() if isinstance(val, bool) else str(val)

    for serie, percorso in ST["numeri"].items():
        rec.agg_num(serie, ts, v(percorso), serie in ST["lente"])

    cc = ST["consumi"]
    pc = v(cc["percorso"])
    if isinstance(pc, dict):
        fine = iso_a_epoch(pc.get(cc["fine"])) or ts
        inizio = iso_a_epoch(pc.get(cc["inizio"]))
        kw = _num(pc.get(cc["kw"]))
        if kw is not None:
            rec.agg_num("pot.watt", fine, kw * 1000)  # la potenza arriva in kW
        rec.agg_num("en.totale_wh", fine, pc.get(cc["totale_wh"]))
        rec.agg_num("en.delta_wh", fine, pc.get(cc["delta_wh"]))
        if inizio:
            rec.agg_num("en.finestra_s", fine, fine - inizio)

    # stati, identita' e versioni (pagina Dispositivi): cambiano di rado, la tabella "stati" ne tiene lo storico
    for serie, percorso in ST["stati"].items():
        s(serie, v(percorso))
    for serie, percorsi in ST["stati_uniti"].items():
        s(serie, " ".join(x for x in map(v, percorsi) if x))
    versioni = v(ST["versioni"])
    if isinstance(versioni, list) and versioni:
        s("info.pdc.versioni", json.dumps([[x.get("swType"), x.get("versionNumber"), x.get("description")]
                                           for x in versioni if isinstance(x, dict)], ensure_ascii=False))

    fsv = v(ST["fsv"])
    if isinstance(fsv, list):
        for f in fsv:
            if isinstance(f, dict) and f.get("id") is not None and f.get("value") is not None:
                s(f"fsv.{f['id']}", f["value"])

    for tipo in ST["ciclo"]["tipi"]:
        campioni = v(ST["ciclo"]["percorso"] + [tipo])
        for cmp_ in campioni if isinstance(campioni, list) else []:
            t = iso_a_epoch(cmp_.get("timestamp")) if isinstance(cmp_, dict) else None
            hx = cmp_.get("data") if isinstance(cmp_, dict) else None
            if not t or not hx:
                continue
            rec.ciclo.append((tipo, t, hx))
            _, valori, problema = decodifica_ciclo(tipo, hx, mappa)
            if problema:
                rec.problemi.append(problema)
            for nome, val in valori.items():
                rec.num.append((f"ciclo.{nome}", t, val, False))
    return rec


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
        for tentativo in (1, 2):
            token = self.app.token_st.get()
            code, js = http_json("GET", ST_API + path,
                                 {"Authorization": "Bearer " + token, "Accept": "application/json"})
            if code == 401 and tentativo == 1 and not self.app.token_st.usa_pat():
                self.app.token_st.invalida()
                continue
            if code >= 400:
                raise classifica("SmartThings", code, js)
            return js

    def _trova_device(self):
        items = self._get("/devices").get("items", [])
        ehs = [d for d in items if any(
            c.get("id", "").startswith("samsungce.ehs")
            for comp in d.get("components", []) for c in comp.get("capabilities", []))]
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
        self._misura_ritardo(rec, ts)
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
        with closing(self.app.db._c()) as c:
            def ultimo(serie, da):
                r = c.execute("SELECT valore FROM misure WHERE serie=? AND ts>=? ORDER BY ts DESC LIMIT 1", (serie, da)).fetchone()
                return r[0] if r else None
            hz = ultimo("ciclo.freq_compressore", ts - 900)
            if hz is not None and hz > 0:
                return True
            if ultimo("casa.richiesta_calore", ts - 300) == 1.0:
                return True
            acqua = [v for (v,) in c.execute("SELECT valore FROM misure WHERE serie='risc.acqua' AND ts>=?", (ts - 420,))]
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
        ogni = max(30, int(cfg.get("ogni_secondi") or 60))
        if info["ultimo"] and ts - info["ultimo"] < ogni - 5:
            return
        if not self._pdc_lavora(ts):
            info.update(stato="a riposo", messaggio=None)
            return
        corpo = json.dumps({"commands": [{"component": "main", "capability": "refresh", "command": "refresh"}]}).encode()
        try:
            token = self.app.token_st.get()
            code, js = http_json("POST", f"{ST_API}/devices/{dev}/commands",
                                 {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                                  "Accept": "application/json"}, corpo)
        except Exception as e:
            info.update(stato="errore", messaggio=str(e)[:120], bloccato_fino=ts + 300)
            return
        if code == 401 and not self.app.token_st.usa_pat():
            self.app.token_st.invalida()
            info.update(stato="errore", bloccato_fino=ts + 120, messaggio="token SmartThings da rinnovare, riprovo")
        elif code in (401, 403):
            info.update(stato="permesso", bloccato_fino=ts + 3600,
                        messaggio="il token SmartThings non ha il permesso di comando (x:devices:*)")
            log.warning("refresh: %s; riprovo tra un'ora", info["messaggio"])
        elif code == 429:
            info.update(stato="errore", bloccato_fino=ts + 300, messaggio="troppe richieste a SmartThings")
        elif code >= 400:
            info.update(stato="errore", bloccato_fino=ts + 300, messaggio=f"SmartThings ha risposto {code}")
        else:
            info.update(stato="attivo", ultimo=ts, messaggio=None, inviati=info["inviati"] + 1)
            t = threading.Timer(12, self.sveglia.set)   # i dati arrivano in ~10 secondi: rileggi subito dopo
            t.daemon = True
            t.start()

    def _misura_ritardo(self, rec, ts):
        """Diagnostica: quanto e' vecchio il campione del ciclo quando ARRIVA (serie diag.ritardo_ciclo, in secondi)."""
        try:
            if not rec.ciclo:
                return
            camp = max(t for _, t, _ in rec.ciclo)
            ultimo = float(self.app.db.meta_get("ciclo_ultimo_ts", 0) or 0)
            if camp > ultimo:
                r = Rec()
                r.num.append(("diag.ritardo_ciclo", ts, float(max(0, ts - camp)), False))
                self.app.db.salva(r, ts)
                self.app.db.meta_set("ciclo_ultimo_ts", int(camp))
        except Exception:
            log.exception("misura del ritardo non riuscita")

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
        self.sv = _servizio(app, "st")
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
    ts = float(app.db.meta_get("fsv_definizione_ts", 0) or 0)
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
    return (schema or {}).get("type") if isinstance(schema, dict) else None


def _numero_per(schema, n):
    return int(n) if _tipo(schema) == "integer" else n


def costruisci_comando_fsv(defn, codice, valore):
    """-> {'component','capability','command','arguments'}. Alza ErroreAPI (con la definizione) se non si capisce."""
    cmds = defn.get("commands") if isinstance(defn, dict) else None
    riassunto = json.dumps(cmds, ensure_ascii=False)[:700] if cmds else "nessun comando"

    def non_capisco(perche):
        return ErroreAPI("richiesta", 0, f"{perche} Non scrivo niente. Definizione trovata: {riassunto}")

    if not isinstance(cmds, dict) or not cmds:
        raise non_capisco("SmartThings non indica nessun comando per le impostazioni installatore.")
    scelto = next((n for n in ("setFsvSettings", "setFsvSetting", "setFsvValue", "setValue") if n in cmds), None)
    if not scelto:
        c = [n for n in cmds if "fsv" in n.lower()] or [n for n in cmds if n.lower().startswith("set")]
        if len(c) == 1:
            scelto = c[0]
    if not scelto:
        raise non_capisco("Non so quale comando serve (ce ne sono diversi).")
    args = cmds[scelto].get("arguments") or []
    if len(args) == 1:
        schema = args[0].get("schema") or {}
        t = _tipo(schema)
        elemento = schema.get("items") if t == "array" else schema if t == "object" else None
        props = (elemento or {}).get("properties") if isinstance(elemento, dict) else None
        if not isinstance(props, dict) or not props:
            raise non_capisco("Il formato dell'argomento non e' quello che mi aspetto.")
        oggetto = {}
        for nome, sch in props.items():
            low = nome.lower()
            if low == "id" or low.endswith("id"):
                oggetto[nome] = int(codice) if _tipo(sch) == "integer" else str(codice)
            elif "value" in low and "min" not in low and "max" not in low:
                oggetto[nome] = _numero_per(sch, valore)
            elif nome in (elemento.get("required") or []):
                raise non_capisco(f"Il comando richiede anche '{nome}', che non so cosa sia.")
        if len(oggetto) < 2:
            raise non_capisco("Non trovo dove mettere codice e valore.")
        argomenti = [[oggetto] if t == "array" else oggetto]
    elif len(args) == 2:
        argomenti = []
        for a in args:
            low = str(a.get("name", "")).lower()
            if low == "id" or low.endswith("id"):
                argomenti.append(int(codice) if _tipo(a.get("schema")) == "integer" else str(codice))
            elif "value" in low:
                argomenti.append(_numero_per(a.get("schema"), valore))
            else:
                raise non_capisco(f"Argomento '{a.get('name')}' sconosciuto.")
    else:
        raise non_capisco("Il numero di argomenti non e' quello che mi aspetto.")
    return {"component": "main", "capability": ST["fsv_capability"], "command": scelto, "arguments": argomenti}


def _posta_st(app, dev, comando):
    """Manda UN comando alla pompa tramite SmartThings (unico punto: accensioni, FSV, regolazioni, boost). ErroreAPI se non va."""
    corpo = json.dumps({"commands": [comando]}).encode()
    for tentativo in (1, 2):
        token = app.token_st.get()
        code, js = http_json("POST", f"{ST_API}/devices/{dev}/commands",
                             {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                              "Accept": "application/json"}, corpo)
        if code == 401 and tentativo == 1 and not app.token_st.usa_pat():
            app.token_st.invalida()
            continue
        break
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
        sv = _servizio(app, "st")
        i = getattr(sv, "refresh_info", None) or {}
        return {"attivo": bool(cfg.get("attivo")), "stato": i.get("stato", "spento"), "ogni": max(30, int(cfg.get("ogni_secondi") or 60)),
                "inviati": i.get("inviati", 0), "ultimo": i.get("ultimo"), "messaggio": i.get("messaggio")}
    except Exception:
        return {"attivo": False, "stato": "spento"}


def _ridecodifica_st(app):
    """Rifa' la decodifica dei dati grezzi salvati: (campioni, valori). Tocca solo i periodi letti da SmartThings."""
    db, mappa = app.db, app.cfg.leggi()["mappa_ciclo"]
    storia = db.storia_fonte()
    with db.lock, closing(db._c()) as c, c:
        c.create_function("da_st", 1, lambda t: fonte_in(storia, t) == "smartthings")
        c.execute("DELETE FROM misure WHERE serie LIKE 'ciclo.%' AND da_st(ts)")
        c.execute("DELETE FROM ultimo WHERE serie LIKE 'ciclo.%' AND da_st(ts)")
        righe = c.execute("SELECT tipo, ts, hex FROM ciclo ORDER BY ts").fetchall()
        n = 0
        for tipo, ts, hx in righe:
            _, valori, _ = decodifica_ciclo(tipo, hx, mappa)
            for nome, v in valori.items():
                c.execute("INSERT OR REPLACE INTO misure VALUES(?,?,?)", (f"ciclo.{nome}", ts, v))
                db._upsert_ultimo(c, f"ciclo.{nome}", ts, v, None)
                n += 1
        return len(righe), n


def _diagnostica_st(app, da):
    """I dati grezzi del ciclo da `da` in poi, con la decodifica: per esporta-diagnostica."""
    mappa, campioni = app.cfg.leggi()["mappa_ciclo"], []
    with closing(app.db._c()) as c:
        for tipo, ts, hx in c.execute("SELECT tipo, ts, hex FROM ciclo WHERE ts>=? ORDER BY ts", (da,)):
            _, valori, problema = decodifica_ciclo(tipo, hx, mappa)
            campioni.append({"ts": ts, "ora_utc": datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M:%S"),
                             "tipo": tipo, "hex": hx, "decodificato": valori, "problema": problema})
    return {"mappa_ciclo": mappa, "campioni_ciclo": campioni}


def _migra_config_st(raw):
    """La portata del formato a 31 byte si legge dai byte 6-7 (16 bit), non dal solo byte 7: si aggiorna SOLO se nel file
    c'e' ancora identica la vecchia definizione (se l'hai cambiata a mano non si tocca)."""
    vecchia = {"byte": 7, "tipo": "u8", "offset": 0, "scala": 0.1, "min": 0, "max": 60,
               "nulli": [255], "unita": "L/min", "attivo": True}
    mappa = raw.get("mappa_ciclo")
    ind = mappa.get("indoor_31") if isinstance(mappa, dict) else None
    if isinstance(ind, dict) and ind.get("portata") == vecchia:
        ind["portata"] = copy.deepcopy(ST["config"]["mappa_ciclo"]["indoor_31"]["portata"])
        return True
    return False


NOMI[ST["sigla"]] = ST["nome"]
_funzioni = dict(prepara=_prepara_st, lettore=ServizioST, comandi=ComandiST, accesso=_accesso_st, refresh=_refresh_st,
                 ridecodifica=_ridecodifica_st, diagnostica=_diagnostica_st, migra_config=_migra_config_st)
assert not ST.keys() & _funzioni.keys(), "conf.json: una voce ha il nome di una funzione della fonte"
ST.update(_funzioni)
#@@PARTE web@@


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

WEB_ASSETS = {
    'app.css': r'''/* --casa --acs --est --en --amb sono usati anche da app.js come var(--${nome}): non toglierli se nel CSS non si vedono */
:root{
  --bg:#0b0f17; --bg2:#0f1521; --card:#121a28; --card2:#172033; --linea:rgba(255,255,255,.07);
  --txt:#eef2f8; --mut:#a9b4c7; --mut2:#8491a8;
  --casa:#ff6b57; --acs:#4da3ff; --sbr:#f2c94c; --est:#34d3b0; --en:#ffb547; --amb:#a78bfa; --ok:#62eba6; --warn:#ffb547; --bad:#ff5d6c;
  --c-casa:255,107,87; --c-acs:77,163,255; --c-est:52,211,176; --c-en:255,181,71; --c-bad:255,93,108; --c-ok:98,235,166;
  --r:16px; --sab:env(safe-area-inset-bottom,0px); --sat:env(safe-area-inset-top,0px);
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{background:var(--bg);color-scheme:dark}
body{margin:0;background:radial-gradient(1200px 600px at 80% -10%,#16223a 0,transparent 60%),var(--bg);color:var(--txt);
  font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;min-height:100vh;
  -webkit-font-smoothing:antialiased}
b{font-weight:650} .mut{color:var(--mut)}
code{background:var(--card2);padding:2px 7px;border-radius:6px;font-size:13px}
button{font:inherit;color:inherit}

/* ---------- accesso ---------- */
body.solo{display:grid;place-items:center;padding:24px}
.accesso{width:min(380px,100%);background:var(--card);border:1px solid var(--linea);border-radius:22px;padding:28px 24px;
  display:grid;gap:14px;text-align:center;box-shadow:0 20px 60px rgba(0,0,0,.45)}
.accesso img{margin:0 auto;border-radius:18px}
.accesso h1{margin:0;font-size:22px}
.accesso p{margin:0}
.accesso label{display:grid;gap:6px;text-align:left;color:var(--mut);font-size:13px}
.accesso input{font-size:16px;padding:13px 14px;border-radius:12px;border:1px solid var(--linea);background:var(--bg2);color:var(--txt);outline:none}
.accesso input:focus{border-color:var(--acs);box-shadow:0 0 0 3px rgba(77,163,255,.2)}
.accesso button{padding:14px;border:0;border-radius:12px;background:linear-gradient(135deg,var(--casa),var(--en));color:#1a0d08;font-weight:700;font-size:16px;cursor:pointer}
.errore{color:var(--bad);min-height:20px;font-size:14px}

/* ---------- struttura ---------- */
.shell{display:grid;grid-template-columns:230px 1fr;min-height:100vh}
.nav{position:sticky;top:0;height:100vh;padding:22px 14px;display:flex;flex-direction:column;gap:6px;
  border-right:1px solid var(--linea);background:rgba(11,15,23,.6);backdrop-filter:blur(12px)}
.brand{display:flex;align-items:center;gap:10px;padding:4px 10px 18px;font-weight:700;font-size:16px}
.brand img{width:30px;height:30px;border-radius:9px}
.nav a,.nav button.esci{display:flex;align-items:center;gap:12px;padding:11px 12px;border-radius:12px;color:var(--mut);text-decoration:none;
  cursor:pointer;border:0;background:none;text-align:left;width:100%;font-size:15px}
.nav a svg,.nav button svg{width:20px;height:20px;flex:none}
.nav a:hover,.nav button.esci:hover{background:rgba(255,255,255,.04);color:var(--txt)}
.nav a.on{background:rgba(255,255,255,.07);color:var(--txt)}
.nav .sp{flex:1}
.nav form{margin:0}
main{min-width:0;padding:22px 26px 40px}
.top{display:flex;flex-wrap:wrap;align-items:center;gap:12px 18px;margin-bottom:18px}
.top h1{margin:0;font-size:24px;letter-spacing:-.3px;flex:1 1 auto}
.stato{display:flex;align-items:center;gap:8px;color:var(--mut);font-size:13px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--mut2);flex:none}
.dot.ok{background:var(--ok);animation:pulse 2.2s infinite}.dot.warn{background:var(--warn)}.dot.bad{background:var(--bad)}
.chips{display:flex;gap:6px;background:var(--card);padding:4px;border-radius:12px;border:1px solid var(--linea)}
.chips button{border:0;background:none;padding:8px 14px;border-radius:9px;color:var(--mut);cursor:pointer;font-size:14px;min-height:36px}
.chips button.on{background:var(--card2);color:var(--txt);box-shadow:0 1px 0 rgba(255,255,255,.06) inset}
[hidden]{display:none!important}
.custom{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;background:var(--card);border:1px solid var(--linea);border-radius:var(--r);padding:8px 16px;margin-bottom:16px}
.custom label{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--mut)}
.custom input{font:inherit;font-size:14px;height:32px;background:var(--bg2);border:1px solid var(--linea);color:var(--txt);border-radius:8px;padding:0 10px;color-scheme:dark}
.custom button{height:32px;border:0;border-radius:8px;padding:0 14px;font-size:13px;background:var(--acs);color:#06101d;font-weight:650;cursor:pointer}
#i-t{flex:1;font-size:13px;color:var(--mut)}#i-t b{color:var(--txt);font-weight:600;font-variant-numeric:tabular-nums}
@media (max-width:513px){.custom label{display:grid;grid-template-columns:2.2em 1fr;width:100%}.custom label input{min-width:0;font-size:16px;height:36px}.custom button{width:100%;height:36px}#i-t{flex-basis:100%}}
.avviso{--c:var(--c-bad);padding:11px 14px;border-radius:12px;margin:10px 0;font-size:14px;line-height:1.4;text-align:left;
  background:rgba(var(--c),.09);border:1px solid rgba(var(--c),.3)}
.avviso.warn{--c:var(--c-en)}
.card>.avviso:last-child,.card>:last-child>.avviso:last-child{margin-bottom:3px}      /* in fondo alla scheda basta il suo margine interno */
.card>.nota-sez:last-child:has(>.avviso){margin-bottom:0}
.fsv-edit>.avviso{margin:0}      /* lo spazio lo dà già il gap del riquadro di modifica */
.fsv-edit>.avviso+.azioni{margin-top:2px}
.avviso>b{display:block;color:rgb(var(--c))}
.avviso>span{display:block;margin-top:2px;color:var(--mut);overflow-wrap:anywhere}
.avviso>span::first-letter{text-transform:uppercase}
.av2{--c:var(--c-bad);display:flex;align-items:center;gap:12px;padding:12px 14px;margin-bottom:10px;border-radius:12px;background:rgba(var(--c),.16);border:1px solid rgba(var(--c),.4);border-left:5px solid rgb(var(--c))}
.av2.warn{--c:var(--c-en)}
.av2>i{flex:none;width:24px;height:24px;border-radius:50%;background:rgb(var(--c));color:#1a0f12;font:800 14px/24px system-ui;text-align:center}
.av2 .t{display:flex;flex-direction:column;min-width:0}.av2 b{font-size:16px;font-weight:700}.av2 .t small{color:var(--mut);font-size:13px}
.av2 .o{margin-left:auto;white-space:nowrap;color:var(--mut);font-size:13px}
@media (max-width:513px){.av2{flex-wrap:wrap}.av2 .o{margin-left:36px;width:100%}}

/* ---------- schede ---------- */
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:14px;margin-bottom:16px}
.cards.c5{grid-template-columns:repeat(auto-fit,minmax(180px,1fr))}
.card{background:linear-gradient(180deg,var(--card2),var(--card) 55%);border:1px solid var(--linea);border-radius:var(--r);padding:15px 16px 9px;
  position:relative;overflow:hidden;min-width:0}
.card.acc::before{content:"";position:absolute;left:0;right:0;top:0;height:3px;background:var(--acc)}
.ch{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px}
.et{font-size:11.5px;letter-spacing:.9px;text-transform:uppercase;color:var(--mut);font-weight:600}
.badge{font-size:11.5px;flex:none;padding:3px 9px;border-radius:99px;background:rgba(255,255,255,.06);color:var(--mut);white-space:nowrap}
.badge.on{background:color-mix(in srgb,var(--acc) 22%,transparent);color:var(--acc)}
/* stato: colori pieni, leggibili a colpo d'occhio */
.badge.acceso,.badge.riposo,.badge.spento,.badge.caldo,.badge.warn,.badge.tema{font-weight:700;font-size:12px;padding:4px 11px;color:#0b0f17}
.badge.acceso{background:#62eba6}          /* verde: sta lavorando */
.badge.caldo{background:#ff7a45}           /* arancio: richiesta di calore */
.badge.warn{background:#ffc83d}            /* giallo: sbrinamento / attenzione */
.badge.riposo{background:#5aa9ff}          /* blu: acceso ma fermo / in attesa */
.badge.spento{background:#ff4d5e;color:#fff} /* rosso: spento */
.badge.tema{background:var(--acc)} /* etichetta di categoria, nel colore della scheda */
.badge.acceso::before,.badge.riposo::before,.badge.spento::before,.badge.caldo::before,.badge.warn::before{content:'';display:inline-block;width:6px;height:6px;border-radius:50%;background:currentColor;opacity:.55;margin-right:6px;vertical-align:1px}
.val{display:flex;align-items:flex-end;justify-content:space-between;gap:10px;min-height:48px}
.val .n{font-size:34px;font-weight:700;letter-spacing:-1px;line-height:1;font-variant-numeric:tabular-nums;white-space:nowrap}
.val .n i{font-style:normal;font-size:16px;font-weight:500;color:var(--mut);margin-left:3px;letter-spacing:0}
.spark{flex:1;min-width:50px;max-width:130px;height:40px;color:var(--acc)}
.spark svg{width:100%;height:100%;display:block;overflow:visible}
.sub{display:flex;flex-wrap:wrap;gap:3px 14px;margin-top:10px;color:var(--mut);font-size:12.5px}
.sub b,.card .nota .um-n b,.legg b{color:var(--txt);font-variant-numeric:tabular-nums}
.flash{animation:flash .9s ease-out}
.card .nota{margin-top:8px;color:var(--mut2);font-size:12px}
.card .nota .um-n{display:block;color:var(--mut);font-size:12.5px;line-height:15px}
.card .nota:empty{display:none}
.card .nota:has(.ora-n,.um-n){margin-top:6px}
@media (min-width:761px){#c-n,#e-n{display:block;min-height:15px;margin-top:6px}} /* PC: riga sempre riservata, la card non cambia altezza */
.ora-n{display:flex;align-items:center;gap:7px;line-height:1.3}
.ora-n .ck{flex:none;width:11px;height:11px;border-radius:50%;border:1.5px solid #fff;position:relative}
.ora-n .ck:before,.ora-n .ck:after{content:"";position:absolute;background:#fff}
.ora-n .badge{margin:-3px 0;min-width:0;overflow:hidden;text-overflow:ellipsis}
.ora-n .badge.acceso{padding:3px 9px;font-size:11.5px}.ora-n .badge.acceso::before{display:none}   /* VENT: il verde «puoi chiudere» ha le misure della ripartenza e niente pallino */
.ora-n .ck:before{left:50%;top:1.5px;width:1.5px;height:3.5px;margin-left:-.75px}
.ora-n .ck:after{left:50%;top:50%;width:3px;height:1.5px;margin-top:-.75px}

/* meteo nella scheda Esterna; il dettaglio e' un pannello sospeso */
/* nell'angolo in alto a destra della scheda (spazio vuoto): non allunga mai la scheda; si adatta alla larghezza */
.card:has(> .mt-bl){container-type:inline-size}
.mt-bl{position:absolute;right:6px;top:9px;display:flex;flex-direction:column;align-items:flex-end;gap:1px;padding:2px 5px;background:none;border:0;border-radius:10px;color:inherit;cursor:pointer;text-align:right;line-height:1.2;white-space:nowrap}
.mt-bl:hover{background:rgba(255,255,255,.05)}
.mt-g{font-size:13px;color:var(--txt);font-variant-numeric:tabular-nums}
/* il blocco e' alto e stretto; sotto certe larghezze lascia cadere prima la frase di pioggia, poi la forchetta, per non toccare il badge */
@container (max-width:178px){ .mt-pi{display:none} }
@container (max-width:146px){ .mt-g{display:none} }
.mt-i{flex:none;display:block}
.mt-n{stroke:#b3bfd6;fill:var(--card)}.mt-s{stroke:var(--en)}.mt-l{stroke:#d6dcff}.mt-p{stroke:#4da3ff}.mt-f{stroke:var(--en)}.mt-v{stroke:#dff0ff;stroke-width:3.2}
.mt-pi{font-size:11px;font-weight:600}
.mt-pi.certa{color:#6cb4ff}.mt-pi.possibile{color:var(--warn)}.mt-pi.nessuna{color:var(--mut2);font-weight:500}
.mt-pan{position:fixed;z-index:60;padding:12px 14px;border-radius:14px;background:#0a0f19;border:1px solid rgba(255,255,255,.12);box-shadow:0 14px 40px rgba(0,0,0,.6);font-size:12.5px;font-variant-numeric:tabular-nums}
.mt-pan .eti{margin-bottom:4px}
.mt-pan .riga{padding:3px 0;border:0;font-size:inherit}
.mt-r{display:grid;grid-template-columns:20px 46px 34px 1fr;gap:10px;align-items:center;padding:3px 0;color:var(--mut)}
.mt-r b{color:var(--txt);text-align:right}
.mt-mm{white-space:nowrap;text-align:right}
.mt-r.certa .mt-mm{color:#6cb4ff}.mt-r.possibile .mt-mm{color:var(--warn)}.mt-r.nessuna .mt-mm{color:var(--mut2)}
.mt-fo{margin-top:8px;padding-top:8px;border-top:1px solid var(--linea);color:var(--mut2);font-size:11.5px;line-height:1.55;display:flex;flex-direction:column}
.mt-fo span{white-space:nowrap}
.mt-fo a{color:var(--mut);text-decoration:underline}

.grid2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr);gap:14px;margin-top:16px;align-items:start}
.colonna{display:grid;gap:14px;min-width:0}
.card h2{margin:0;font-size:15px;font-weight:650}
.righe{display:grid;margin-top:6px}
.riga{display:flex;justify-content:space-between;gap:12px;padding:9px 0;border-top:1px solid var(--linea);font-size:14px}
.riga:first-child{border-top:0}
.riga>span:first-child{color:var(--mut)}
.riga b{font-variant-numeric:tabular-nums;text-align:right}
.pill{display:inline-block;padding:2px 9px;border-radius:99px;font-size:12px;font-weight:650;background:rgba(255,255,255,.07)}
.pill.si{background:#62eba6;color:#08140e;font-weight:700}.pill.no{background:rgba(255,255,255,.06);color:var(--mut)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:10px;margin-top:10px}
.tile{background:var(--bg2);border:1px solid var(--linea);border-radius:12px;padding:10px 12px}
.tile small{display:block;color:var(--mut);font-size:11.5px}
.tile b{font-size:19px;font-variant-numeric:tabular-nums}.tile i{font-style:normal;color:var(--mut);font-size:12px;margin-left:2px}
.tile.vecchio b{color:var(--mut)}
.card:has(#cicli),.card:has(>#prest){container-type:inline-size}
.cg{margin-top:10px;display:grid;grid-template-columns:122px 1fr;align-items:center;gap:0 10px}@container (max-width:400px){.cg{display:block}}.cg h3{margin:0;line-height:1.3;display:flex;align-items:center;gap:7px}
.cg h3 i{width:8px;height:8px;border-radius:50%;background:rgb(var(--c))}
.cg .tiles{margin-top:0}@container (max-width:400px){.cg .tiles{margin-top:6px}}

/* ---------- timeline ---------- */
.tlw{position:relative;margin-top:6px;touch-action:pan-y}
.tlw svg{width:100%;height:46px;display:block;border-radius:10px;background:var(--bg2)}
.assi{display:flex;justify-content:space-between;color:var(--mut2);font-size:11.5px;margin-top:5px;font-variant-numeric:tabular-nums}
@media (max-width:513px){.tlw,.assi{margin-left:-6px;margin-right:-6px}}   /* telefono: barra e orari a 8 px dal bordo, uguali a destra e a sinistra */
.legenda{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:10px;font-size:12.5px;color:var(--mut)}
.legenda i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.riep{font-size:12.5px;color:var(--mut);display:flex;gap:4px 12px;flex-wrap:wrap}
.riep b{font-variant-numeric:tabular-nums}
@media (max-width:760px){.riep{font-size:12px;gap:4px 9px}}
.tip{position:absolute;top:-4px;transform:translate(-50%,-100%);background:#05080d;border:1px solid var(--linea);border-radius:9px;
  padding:6px 10px;font-size:12px;white-space:nowrap;pointer-events:none;z-index:4;box-shadow:0 6px 20px rgba(0,0,0,.5)}

/* ---------- grafici ---------- */
.gr{margin-top:14px}
.grw{overflow:hidden}.grw,#g-en,#g-cop,#g-bin{touch-action:pan-y}
.grw svg,#g-en svg,#g-cop svg,#g-bin svg{display:block;max-width:100%}
.gr text,#eff svg text{fill:var(--mut2);font-size:11px;font-family:inherit}
.gr .cur-t,#eff .cur-t{pointer-events:none}
.gr .cur-bg,#eff .cur-bg{fill:var(--bg2);stroke:rgba(255,255,255,.16);stroke-width:1}
.gr .cur-tx,#eff .cur-tx{fill:var(--txt);font-size:11.5px;font-variant-numeric:tabular-nums}
.gr .cur-tx .nd{fill:var(--mut)}
.bordo-vuoto{stroke:#8793a8;stroke-opacity:.4;stroke-width:1;stroke-dasharray:3 3}
.bordo-vuoto.fin{stroke:#23a876;stroke-opacity:1}[data-fin]{cursor:pointer}.fin-scegli #grafici svg[data-id=casa]{cursor:crosshair}
.gl{stroke:rgba(255,255,255,.06)}.gv{stroke:rgba(255,255,255,.035)}
.cur{stroke:rgba(255,255,255,.32);stroke-width:1}
.legg{display:flex;flex-wrap:wrap;gap:4px 14px;justify-content:flex-end;font-size:12.5px;color:var(--mut)}
.legg i{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:5px}
.legg i.tp{width:11px;height:2px;border-radius:1px;background:#fff;opacity:.85;vertical-align:3px}
.legg i.tp2{width:12px;height:0;border-radius:0;border-top:2px dashed var(--mut);background:none;vertical-align:3px}
.legg i.an{background:var(--warn)}
.tip-l{stroke:rgba(255,255,255,.9);stroke-width:2;stroke-linecap:round}
.tip-a{fill:var(--warn)}
#eff svg .vt{fill:var(--txt);font-size:10.5px}
#eff svg .ass{fill:var(--mut)}
.nota.f{color:var(--mut2);font-size:12px;line-height:1.5;margin:14px 2px 4px}
.nota.f span{display:block}
@media (max-width:760px){.nota.f span{text-wrap:pretty}.nota.f span+span{margin-top:4px}}
.grid2.uguali{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
#eff .grid2,#eff>.avviso,#eff>.card{margin-top:14px}
@media (max-width:900px){.grid2.uguali{grid-template-columns:1fr}}

/* ---------- impostazioni ---------- */
#imp .card{margin-bottom:14px}
.nota-sez,.fsv-edit small{text-wrap:pretty}
.nota-sez{color:var(--mut);font-size:13px;margin:6px 0 4px}
.campo input[type=text],.campo input[type=password],.campo input[type=time],.campo select,.campo textarea{width:100%;font:inherit;font-size:16px;background:var(--bg2);
  border:1px solid var(--linea);color:var(--txt);border-radius:10px;padding:10px 12px;color-scheme:dark}
.campo textarea{display:block;resize:vertical;font-family:ui-monospace,Consolas,monospace;font-size:13.5px;line-height:1.45}
.campo input:focus,.campo textarea:focus{outline:2px solid color-mix(in srgb,var(--acs) 60%,transparent);outline-offset:0}
.sw{position:relative;display:inline-block;width:46px;height:28px}
.sw input{opacity:0;width:0;height:0;position:absolute}
.sw span{position:absolute;inset:0;background:#2a3547;border-radius:99px;transition:.2s;cursor:pointer}
.sw span::after{content:"";position:absolute;left:3px;top:3px;width:22px;height:22px;border-radius:50%;background:#cfd8e6;transition:.2s}
.sw input:checked+span{background:var(--est)}
.sw input:checked+span::after{transform:translateX(18px);background:#fff}
.sw input:focus-visible+span{outline:2px solid var(--acs);outline-offset:2px}
button.sec,.azioni button,.barra-salva button{font-weight:650;border:0;border-radius:10px;padding:10px 16px;background:var(--acs);color:#06101d;cursor:pointer}
button.sec{background:rgba(255,255,255,.08);color:var(--txt)}
button.piccolo{padding:6px 12px;font-size:13px}
button:disabled{opacity:.5;cursor:default}
.azioni{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center;margin-top:14px}
.msg.ok{color:var(--ok)}.msg.bad{color:var(--bad)}
.allarme summary{list-style:none;cursor:pointer;display:grid;gap:2px}
.allarme summary::-webkit-details-marker{display:none}
.allarme summary .t{font-weight:650}
.allarme summary .d{color:var(--mut);font-size:13px}
.allarme[open] summary{padding-bottom:4px;border-bottom:1px solid var(--linea)}
.allarme summary::after{content:"›";position:absolute;right:16px;top:14px;color:var(--mut);transition:.2s;font-size:20px}
.allarme[open] summary::after{transform:rotate(90deg)}
.barra-salva{position:sticky;bottom:calc(14px + var(--sab));z-index:6;display:flex;align-items:center;gap:10px;justify-content:flex-end;
  background:rgba(18,26,40,.94);backdrop-filter:blur(10px);border:1px solid var(--linea);border-radius:14px;padding:10px 14px;margin-top:8px;
  box-shadow:0 8px 30px rgba(0,0,0,.5)}
.barra-salva span{flex:1;color:var(--warn);font-size:14px}
.pill.bad,.pill.off{background:#ff4d5e;color:#fff;font-weight:700}
.pill.warn{background:#ffc83d;color:#1a1200;font-weight:700}
.pill.en{background:var(--en);color:#0b0f17;font-weight:700}
.pill.tg{background:rgba(var(--c),.16);color:rgb(var(--c));font-size:11px;font-weight:700}
.pill.up{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;padding:3px 9px;background:rgba(138,147,166,.18);color:var(--mut)}
.cl-h .pill{align-self:center}.cl-v li .pill{display:block;text-align:center;padding:1px 0}
.sep{color:var(--mut2);margin:0 1px}
#toast{position:fixed;left:50%;bottom:calc(90px + var(--sab));transform:translate(-50%,20px);background:#05080d;border:1px solid var(--linea);border-radius:12px;
  padding:11px 16px;font-size:14px;opacity:0;pointer-events:none;transition:.25s;z-index:30;max-width:90vw;box-shadow:0 8px 30px rgba(0,0,0,.6)}
#toast.on{opacity:1;transform:translate(-50%,0)}#toast.bad{border-color:var(--bad)}

a{color:var(--acs)}

/* ---------- curva ---------- */
.curva svg{width:100%;height:auto;display:block;margin-top:6px}
#curva{position:relative}
.curva text{fill:var(--mut);font-size:11px;font-family:inherit}
.curva .ass{fill:var(--mut2);font-size:11px}
.box2,.exp{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px}
.bx{border-radius:12px;border:1px solid var(--linea);min-width:0}
.tn{background:rgba(var(--c),.09)}
.c-casa{--c:var(--c-casa)}.c-acs{--c:var(--c-acs)}.c-est{--c:var(--c-est)}.c-en{--c:var(--c-en)}.c-ok{--c:var(--c-ok)}
.eti{font-size:11px;letter-spacing:.8px;text-transform:uppercase;color:var(--mut2);font-weight:600}
.box2 small{display:block}
.box2>.bx{padding:8px 12px 9px}
.box2 p{margin:2px 0 0;display:flex;flex-wrap:wrap;align-items:baseline;gap:0 9px}
.box2 b{font-size:20px;font-weight:700;letter-spacing:-.5px;line-height:1.15;font-variant-numeric:tabular-nums}
.box2 span{font-size:12px;color:var(--mut)}
.box2>.bx:nth-child(3){grid-column:1/-1}
.box2 strong{font-weight:700;color:var(--txt)}
.nota-cv{list-style:none;margin:10px 0 0;padding:0;display:grid;gap:3px;color:var(--mut2);font-size:12px;line-height:1.45}
.nota-cv li{display:flex;gap:9px;align-items:center}
.nota-cv i{flex:none}
.nota-cv .lg{width:18px;height:3px;border-radius:2px;background:linear-gradient(90deg,#4da3ff,#34d3b0)}
.nota-cv .pt{width:8px;height:8px;margin:0 5px;border-radius:50%;background:rgba(255,107,87,.7)}
.nota-cv .av{width:8px;height:8px;margin:0 5px;border-radius:50%;background:var(--warn)}
.nota-cv .in{width:11px;height:11px;margin:0 3.5px;border-radius:50%;border:1.5px solid var(--mut2);position:relative}
.nota-cv .in:after{content:"";position:absolute;left:50%;top:2px;width:1.5px;height:4px;margin-left:-.75px;background:var(--mut2)}
.nota-cv.lun{margin:14px 2px 4px}.nota-cv.lun li{align-items:flex-start}.nota-cv.lun .in{margin-top:3px}.nota-cv.lun .tt{display:none}@media (hover:none){.nota-cv.lun .tt{display:flex}.nota-cv.lun .pc{display:none}}
.vuoto{color:var(--mut);padding:30px 6px;text-align:center}

@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(98,235,166,.55)}70%{box-shadow:0 0 0 7px rgba(98,235,166,0)}100%{box-shadow:0 0 0 0 rgba(98,235,166,0)}}
@keyframes flash{0%{color:#fff;text-shadow:0 0 14px var(--acc,#fff)}100%{text-shadow:none}}

/* ---------- telefono ---------- */
@media (max-width:900px){
  .grid2{grid-template-columns:1fr}
}
@media (max-width:760px){
  .shell{grid-template-columns:1fr}
  .nav{position:fixed;z-index:10;left:0;right:0;bottom:0;top:auto;height:auto;flex-direction:row;justify-content:space-around;gap:0;
    padding:6px 6px calc(6px + var(--sab));border-right:0;border-top:1px solid var(--linea);background:rgba(11,15,23,.92)}
  .brand,.nav .sp,.nav a.mini{display:none}
  .nav a,.nav button.esci{flex-direction:column;gap:3px;padding:7px 4px;font-size:11px;text-align:center;justify-content:center;flex:1;min-height:52px}
  .nav form{flex:1;display:flex}
  main{padding:calc(16px + var(--sat)) 14px calc(86px + var(--sab))}
  .top h1{font-size:22px}
  .stato{order:3;flex-basis:100%}
  .chips{width:100%}.chips button{flex:1;padding:9px 6px}.chips:has(.conf-btn){gap:2px}.chips:has(.conf-btn) button{font-size:13px;padding:9px 3px;white-space:nowrap}.chips:has(.conf-btn) .conf-btn{padding-left:9px;margin-left:2px}
  .cards{grid-template-columns:1fr 1fr;gap:10px}
  .cards .card:last-child:nth-child(odd){grid-column:1/-1}
  .card{padding:13px 13px 8px}.custom{padding:8px 13px}
  .fsv-gr:not([open]){padding-bottom:13px}
  .val{flex-direction:column;align-items:flex-start;gap:6px}
  .val .n{font-size:30px}
  .spark{max-width:none;width:100%;height:30px;flex:none}
  .box2{grid-template-columns:1fr}.box2>.bx:nth-child(3){grid-column:auto}
}
@media (prefers-reduced-motion:reduce){*{animation:none!important}}

/* l'etichetta di stato va a capo sotto il titolo se non c'e' spazio (vale a ogni larghezza, Safari compreso) */
.card .ch{flex-wrap:wrap;gap:6px 8px}
.card .ch>.et,.card .ch>h2{min-width:0}
.card .ch .badge{max-width:100%;overflow:hidden;text-overflow:ellipsis}

/* schede della dashboard: l'etichetta di stato sta sempre sotto il titolo; senza etichetta si tiene lo spazio per allineare i numeri */
.ch-st{flex-direction:column;align-items:flex-start;gap:6px}
.ch-st .badge{min-height:24px;line-height:16px}
.ch-st .badge:empty{visibility:hidden;padding:0;width:1px}

/* ---------- pagina Dispositivi e loghi ---------- */
.dev-griglia{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr));gap:14px;margin-bottom:14px;align-items:start}
.dev-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;margin-bottom:6px}
.dev-id{display:flex;align-items:center;gap:14px;min-width:0}
.dev-id h2{margin:0;font-size:17px}
.dev-logo{height:34px;max-width:150px;object-fit:contain;flex:none}
.dev-logo.piccolo{height:14px;max-width:80px}
.dev-logo.lg-smarther{height:20px}
.nel-testo{height:9px;vertical-align:baseline;margin:0 1px;object-fit:contain;opacity:.8}
.con{font-size:12px;white-space:nowrap}
.marca-riga{display:inline-flex;align-items:center;gap:7px;white-space:nowrap}
.dev-logo.in-riga{height:12px;max-width:90px;vertical-align:middle}
.bianco{filter:brightness(0) invert(1)}
.dev-marca{font-weight:700;font-size:15px;letter-spacing:.02em;padding:6px 10px;border-radius:10px;background:var(--card2);flex:none}
.dev-st{display:grid;gap:4px;justify-items:end}
.dev-gr{margin-top:12px}
.dev-gr h3{margin:0 0 2px}
.dev .riga b,.plg .riga b{max-width:68%;overflow-wrap:anywhere;display:flex;flex-direction:column;align-items:flex-end;gap:2px}
.dev .riga b .val-c,.plg .riga b .val-c{font-variant-numeric:tabular-nums;text-wrap:balance}
.dev .riga>span:first-child,.plg .riga>span:first-child{max-width:62%}
.dev .riga,.plg .riga{align-items:flex-start}
.dev .riga b{margin-left:auto}
.dev .riga:has(>.matita){align-items:center}
.nota-r{font-weight:400;font-size:12px;text-align:right;text-wrap:balance}
.cv{display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:4px 8px}
.copia{font-size:11.5px;font-weight:600;color:var(--mut);background:var(--card2);border:1px solid var(--linea);border-radius:8px;padding:2px 9px;cursor:pointer}
.copia:hover{color:var(--txt)}
.logo-et{height:13px;vertical-align:-2px;margin-left:3px;object-fit:contain;opacity:.8}
.iniz{margin-top:10px;border-top:1px solid var(--linea);padding-top:8px}.iniz summary{cursor:pointer;color:var(--mut);font-size:13px}

/* ---------- sotto-pagine di Dispositivi e impostazioni installatore ---------- */
.sub-tabs{display:inline-flex;gap:4px;padding:4px;margin-bottom:14px;border-radius:12px;background:var(--card);border:1px solid var(--linea)}
.sub-tabs a{padding:7px 16px;border-radius:9px;color:var(--mut);text-decoration:none;font-size:14px;font-weight:600}
.sub-tabs a.on{background:var(--card2);color:var(--txt)}
.fsv-gr{margin-bottom:14px}
.fsv-gr:not([open]){padding-bottom:15px}
.fsv-gr>summary{display:flex;justify-content:space-between;gap:12px;align-items:center;cursor:pointer;list-style:none;font-weight:700}
.fsv-gr>summary::-webkit-details-marker{display:none}
.fsv-gr>summary .d{font-weight:400;font-size:12.5px;color:var(--mut);white-space:nowrap}
.fsv-gr[open]>summary{margin-bottom:6px}
.fsv-id{display:inline-block;min-width:42px;margin-right:8px;font-style:normal;font-variant-numeric:tabular-nums;font-size:12px;font-weight:700;color:var(--mut2)}
details.riq>summary .pill{margin-left:auto}
.rosso{color:#ff6b6b}
details.riq>summary::after,.fsv-gr>summary .d::after,.cl-vecchie>summary::before,.come-b::after,.tile[data-come] small::after{content:"";display:inline-block;flex:none;width:var(--chv,7px);height:var(--chv,7px);border:solid currentColor;border-width:0 var(--chw,2px) var(--chw,2px) 0;transform:rotate(-45deg);transition:transform .15s}
details.riq[open]>summary::after,.fsv-gr[open]>summary .d::after,.cl-vecchie[open]>summary::before,.come-b.on::after,.tile[data-come].on small::after{transform:rotate(45deg)}
.fsv-gr>summary .d::after{margin:0 3px 3px 12px}
.fsv-gr:not([open])>summary .d::after{margin-bottom:0}

/* ---------- comandi accendi/spegni ---------- */
.cmd{display:inline-flex;align-items:center;gap:12px}
.sw.bloccato span{opacity:.45;cursor:not-allowed}
.sw.bloccato{filter:grayscale(.4)}
#cmd-lock .sbloccato{border-color:#ffc83d;color:#ffc83d}
.pager{display:flex;align-items:center;justify-content:center;gap:14px;margin-top:10px;color:var(--mut);font-size:13px}
.pager button{width:34px;height:30px;border-radius:9px;border:1px solid var(--linea);background:var(--card);color:inherit;font-size:18px;line-height:1;cursor:pointer}
.pager button:disabled{opacity:.35;cursor:default}
.vecchio-et{color:var(--warn)}
.nav a.mini{font-size:13px;padding:8px 12px;color:var(--mut);opacity:.8}
.nav a.mini svg{width:17px;height:17px}
.nav a.mini.on{opacity:1}
.lnk{color:var(--acs);text-decoration:none;font-weight:600}
.changelog{display:flex;flex-direction:column;gap:22px;max-width:760px}
.cl-breve{background:linear-gradient(180deg,var(--card2),var(--card));border:1px solid var(--linea);border-radius:var(--r);padding:14px 18px;display:grid;gap:10px}
.cl-bi{display:flex;align-items:flex-start;gap:12px;font-size:14px;color:var(--mut);line-height:1.4}
.cl-bi b{color:var(--txt)}
.cl-bi b::after,.cl-tx b::after{content:" —";font-weight:400;color:var(--mut2)}
.cl-bi .mt-i,.cl-ic{flex:none;width:22px;height:22px;margin-top:-1px}
.cl-ic{display:inline-grid;place-items:center;border-radius:7px;background:rgba(255,255,255,.07);color:var(--txt);font-weight:700;font-size:14px}
/* linea del tempo: un pallino per versione */
.cl-tl{position:relative;display:flex;flex-direction:column;gap:26px;padding-left:26px}
.cl-tl::before{content:"";position:absolute;left:6px;top:8px;bottom:8px;width:2px;background:linear-gradient(180deg,var(--en),rgba(255,255,255,.1) 160px);border-radius:2px}
.cl-v{position:relative}
.cl-v::before{content:"";position:absolute;left:-26px;top:7px;width:14px;height:14px;border-radius:50%;background:var(--bg2);border:2px solid #4b5a78}
.cl-v.att::before{border-color:var(--en);background:var(--en);box-shadow:0 0 0 4px rgba(255,181,71,.18)}
.cl-h{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;margin-bottom:8px}
.cl-n{font-size:22px;font-weight:700;letter-spacing:-.4px;font-variant-numeric:tabular-nums}
.cl-ti{font-size:15px;font-weight:600;color:var(--mut)}
.cl-d{margin-left:auto;font-size:12.5px;color:var(--mut2);white-space:nowrap}
.cl-v ul{list-style:none;margin:0;padding:0;display:grid;gap:7px}
.cl-v li{font-size:14px;line-height:1.5;color:var(--mut);display:grid;grid-template-columns:78px 1fr;gap:0 12px;align-items:baseline}
.cl-v li b{color:var(--txt);font-weight:650}
.cl-vecchie{display:flex;flex-direction:column;gap:26px}
.cl-vecchie>summary{cursor:pointer;color:var(--mut);font-size:14px;font-weight:600;list-style:none;padding:2px 0 0}
.cl-vecchie>summary::before{margin:0 10px 1px 2px}
.cl-vecchie[open]>summary{margin-bottom:22px}
.cl-vecchie>.cl-v{margin-bottom:26px}
.cl-vecchie>.cl-v:last-child{margin-bottom:0}
.cl-vecchie>.eti{margin:0 0 20px}
@media (max-width:700px){.cl-v li{display:block}.cl-v li .pill{display:inline-block;padding:1px 8px;margin-right:9px;vertical-align:1px}.cl-d{margin-left:0;flex-basis:100%}}
#dsp>article.card{margin-bottom:14px}#dsp>article.card:last-child{margin-bottom:0}
.chips .conf-btn{margin-left:4px;border-left:1px solid var(--linea);border-radius:0 9px 9px 0;padding-left:16px}
.conf-r{display:flex;justify-content:space-between;gap:10px;margin-top:8px;padding-top:8px;border-top:1px dashed var(--linea);font-size:13px;color:var(--mut)}
.conf-r b{color:var(--txt);font-weight:600}
.conf-d{font-weight:700;color:var(--mut)}
.conf-d.buono{color:var(--ok)}.conf-d.cattivo{color:var(--casa)}
.nota.conf-nota{margin-top:0}
.conf-t{display:block;margin-top:4px;color:var(--mut);font-size:12px}
.azioni-t{display:flex;gap:8px}
.azioni-t .sec{padding:6px 12px;font-size:13px}
.mt-pan .rg-az{margin-top:8px;align-items:center}
.mt-pan .azioni-t .sec{padding:4px 10px;font-size:12.5px;font-weight:600;line-height:1;border-radius:8px}
.reg-filtro{display:flex;align-items:center;gap:8px;margin:12px 0 8px;font-size:14px;color:var(--mut)}
.reg-log{max-height:420px;overflow:auto;background:var(--card2);border:1px solid var(--linea);border-radius:10px;padding:10px 12px;font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.rl{white-space:pre-wrap;overflow-wrap:anywhere;color:var(--mut)}
.rl.WARNING{color:#ffb547}.rl.ERROR,.rl.CRITICAL{color:#ff7a6b}

/* Impostazioni: tab e riquadri collassabili */
#imp-tabs{overflow-x:auto;-webkit-overflow-scrolling:touch;scrollbar-width:none}
#imp-tabs::-webkit-scrollbar{display:none}
#imp-tabs .sub-tabs{margin-bottom:14px;display:flex;width:max-content;min-width:100%}
#imp-tabs .sub-tabs a{white-space:nowrap;padding:7px 14px}
details.riq{padding-block:12px}
@media (max-width:760px){details.riq{padding-block:10.5px}}
details.riq>summary{list-style:none;cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:10px}
details.riq>summary::-webkit-details-marker{display:none}
details.riq>summary::after{margin:0 4px 0 0;color:var(--mut)}
details.riq[open]>summary::after{margin-bottom:4px}
details.riq[open]>summary{padding-bottom:8px;margin-bottom:0;border-bottom:1px solid var(--linea)}
details.riq .campi>.campo:first-child{padding-top:8px}
details.riq .campi>.campo:last-child{padding-bottom:0}
details.riq[open]{padding-bottom:7px}
details.riq .riq-c>.nota-sez:first-child,details.riq .riq-c>h2:first-child+.nota-sez{margin-top:14px}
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

.fermo-t{display:flex;align-items:center;gap:10px;margin-top:10px;flex-wrap:wrap}
.fermo-q{font-size:14px;color:var(--mut)}
.tile .t-txt{font-size:17px;font-weight:600}.tile .t-txt i{font-size:12px;font-style:normal;opacity:.7}
.fermo-w{grid-column:1/-1}.fermo-g{display:flex;gap:10px;margin-top:10px}
.fermo-w .tile .t-txt{font-size:15px;white-space:nowrap}
@media(max-width:560px){.fermo-w .tile{padding:10px 10px}.fermo-w .tile .t-txt{font-size:14px}.fermo-w .tile .t-txt i{font-size:11px}}
#prest-rit{display:flex;flex-wrap:wrap;gap:2px 16px}.nw{white-space:nowrap}
#prest-rit .rt-t{flex-basis:100%}
#prest-rit .rf{display:inline-flex;align-items:center;gap:7px}
#prest-rit .rf i{width:7px;height:7px;border-radius:50%;flex:none}#prest-rit b{color:var(--txt);font-weight:650}#prest-rit>.avviso{flex-basis:100%}#prest-rit>.avviso>b{color:rgb(var(--c))}
#prest-rit>span:first-child{flex-basis:100%}
.agg-corpo p{margin:10px 0 6px;line-height:1.5}.agg-ok b{color:var(--ok)}

button.pericolo{background:#7a1f2b!important;border:1px solid #a8323f!important;color:#fff!important}button.pericolo.sec{background:transparent!important;color:#ff8a96!important}

.campo input.mono{font-family:ui-monospace,Consolas,monospace;font-size:13.5px;letter-spacing:-.2px}
.campo input::placeholder{color:var(--mut2)}

/* ---------- campi delle impostazioni: elenco ordinato, valori corti in linea ---------- */
.campi{display:flex;flex-direction:column;margin-top:6px}
.campo{display:grid;grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"et ctl" "ai ai" "er er";column-gap:16px;align-items:center;padding:13px 0;border-bottom:1px solid var(--linea)}
.campo:last-child{border-bottom:0}
.campo>label{grid-area:et;font-size:15px;line-height:1.3;color:var(--txt)}
.campo>input,.campo>select,.campo>textarea,.campo>.sw{grid-area:ctl}
.campo .aiuto{grid-area:ai;margin-top:3px;color:var(--mut2);font-size:13px;line-height:1.45;max-width:62ch}
.campo .err{grid-area:er;margin-top:3px;color:var(--bad);font-size:13px;min-height:0}
.campo .err:empty{display:none}
/* campi lunghi: etichetta sopra, controllo a tutta larghezza */
.campo.lg{grid-template-columns:1fr;grid-template-areas:"et" "ctl" "ai" "er";align-items:start}
.campo.lg>label{font-size:14px;color:var(--mut)}
.campo.lg>input,.campo.lg>textarea{width:100%;margin-top:6px}.campo.lg .aiuto,.campo.lg .err{margin-top:6px}
/* campi corti: in linea, a destra */
.campo.in>input[type=text]{width:112px;text-align:right;padding:8px 12px;font-variant-numeric:tabular-nums}
.campo.in>input[type=time]{width:auto;padding:8px 10px;text-align:center}
.campo.in>select{width:auto;max-width:220px;padding:8px 10px}
.campo.in>.sw{justify-self:end}
@media (max-width:420px){.campo>label{font-size:14.5px}.campo.in>input[type=text]{width:92px}.campo.in>select{max-width:170px}}

/* riquadri delle impostazioni: due colonne indipendenti su schermi larghi (nessun buco tra un riquadro e l'altro) */
.imp-cols{display:flex;flex-direction:column;gap:12px;margin-bottom:12px}
.imp-col{display:contents}
#imp .imp-cols>details.riq,#imp .imp-col>details.riq{margin-bottom:0}
#imp .imp-tab>details.riq{margin-bottom:12px}
@media (min-width:1100px){
  .imp-cols{flex-direction:row;align-items:flex-start;gap:14px}
  .imp-col{display:flex;flex-direction:column;gap:12px;flex:1 1 0;min-width:0}
}
.imp-tab>details.riq.largo .campi{display:flex}
@media (min-width:1100px){
  .imp-tab>details.riq.largo:has(textarea) .campi{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 24px}
  .imp-tab>details.riq.largo[data-id=allarmi] .lista-allarmi{grid-template-columns:repeat(2,minmax(0,1fr))}
}
/* riquadri dell'ultimo ciclo: si dividono sempre tutta la larghezza, qualunque sia il loro numero */
.fermo-g>.tile{flex:1 1 0;min-width:0}
.fermo-g>.tile:first-child{flex-grow:1.5}
/* corsa con riscaldamento E acqua calda (testo lungo «Riscaldamento + acqua calda»): scheda abbastanza larga = UNA riga sola con il primo riquadro piu' largo
   (cosi' la scheda non diventa piu' alta di quella accanto); scheda stretta (telefono, < 470px) = «Per» da solo sulla prima riga, durata ed energia sotto.
   Si guarda la larghezza della SCHEDA (container query), non quella della finestra. */
.fermo-g.due>.tile:first-child{flex-grow:2.3}
.fermo-w .fermo-g.due>.tile:first-child .t-txt{font-size:14px}
@container (max-width:470px){.fermo-g.due{flex-wrap:wrap}.fermo-g.due>.tile:first-child{flex:1 1 100%}}

.cg .tile,.tc .tile{background:rgba(var(--c),.09);border-color:rgba(var(--c),.3)}
.come-b{font:inherit;font-size:12px;line-height:inherit;font-weight:400;color:var(--acs);background:none;border:0;padding:0;cursor:pointer;white-space:nowrap}
.come-b::after{--chv:5px;--chw:1.5px;margin-left:4px;vertical-align:0}
.come-b.on::after{vertical-align:2px}
.come-b:hover{text-decoration:underline}
.come-t{margin:6px 0 0 27px;color:var(--mut2);font-size:12px;line-height:1.45;text-wrap:pretty}
.come-b[data-come^=eur]{color:inherit;font-size:inherit;margin-right:4px;text-decoration:underline dashed;text-decoration-thickness:1.5px;text-underline-offset:2px}.come-b[data-come^=eur]::after{vertical-align:.5px}.card>.come-t{margin:8px 0 0}.card>.come-t .nw{display:block}.card>.come-t b{margin-left:5px;color:var(--txt);font-variant-numeric:tabular-nums}
.tile[data-come]{cursor:pointer}.tile[data-come] small::after{--chv:5px;--chw:1.5px;margin-left:5px;vertical-align:1px}.tile[data-come].on small::after{vertical-align:2px}.tile[data-come] i{vertical-align:3px}.tile i b{font-size:inherit;font-weight:600;color:var(--txt)}
.come-t.sbr{margin:0;font-size:14px;color:var(--txt)}.come-t.sbr>:last-child{margin-top:10px;border:1px solid var(--linea);border-radius:12px;overflow:hidden}.come-t.sbr .tile{text-align:center}.sr{display:grid;grid-template-columns:100px 56px 56px 56px;justify-content:space-evenly;gap:6px;text-align:center;white-space:nowrap;padding:8px 12px;font-variant-numeric:tabular-nums}.sr:nth-child(even){background:var(--bg2)}.sr>:only-child{grid-column:1/-1}
.nota-cv.alto{margin:0 2px 6px}.come-t.alto{margin:0 2px 14px 29px}
.exp a{display:flex;align-items:center;gap:12px;padding:12px 14px;border-radius:12px;border:1px solid var(--linea);background:var(--bg2);color:var(--txt);text-decoration:none}
.exp a:hover{background:rgba(255,255,255,.08)}
.exp svg{flex:none;color:var(--mut)}
.exp b{display:block;font-size:14px}.exp small{display:block;margin-top:1px;color:var(--mut);font-size:12px}
@media(max-width:560px){.exp{grid-template-columns:1fr}}

/* Changelog: tab Pannello / Plugin e filtro per plugin */
.cl-tabs{display:flex;width:max-content;min-width:100%;margin-bottom:0}
.cl-tabs a{white-space:nowrap}
.cl-filtro{width:max-content;max-width:100%;overflow-x:auto;scrollbar-width:none}
.cl-filtro::-webkit-scrollbar{display:none}
.cl-filtro button{white-space:nowrap;flex:none}

/* impostazioni installatore: matita, editor, cronologia */
.ch-b{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.dev .riga .matita{flex:none;width:34px;height:34px;border:0;border-radius:10px;background:rgba(255,255,255,.08);color:var(--txt);font-size:16px;cursor:pointer}
.dev .riga .matita:disabled{opacity:.3;cursor:not-allowed}
.dev .riga .matita:not(:disabled):hover{background:var(--acs);color:#06101d}
.dev .riga b .in-attesa{color:#ffc83d;font-weight:650;text-align:right}
.fsv-edit{margin:0 0 6px;padding:12px;border:1px solid var(--acs);border-radius:12px;background:rgba(255,255,255,.04);display:flex;flex-direction:column;gap:8px}
.fsv-edit .fe-t{font-weight:700}
.fsv-edit .fe-r{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;font-size:14px}
.fsv-edit input,.fsv-edit select{font:inherit;color:var(--txt);background:rgba(255,255,255,.08);border:1px solid var(--linea);border-radius:8px;padding:6px 10px;max-width:100%}
.fsv-edit input[type=number]{width:96px}
.fsv-edit .fe-b{display:flex;justify-content:flex-end;gap:8px}
.fsv-edit button.cambia{font-weight:650;border:0;border-radius:10px;background:#ffc83d;color:#1a1200;cursor:pointer}
.fsv-edit button:disabled{opacity:.5;cursor:wait}
#b-lock-fsv.sbloccato{border:1px solid #ffc83d;color:#ffc83d}
.fsv-edit .fe-r>span:last-child{flex:1 1 200px;min-width:0;display:flex;align-items:center;gap:6px;justify-content:flex-end}
.fsv-edit select{width:100%;min-width:0}
body.gesto #grafici .card,body.gesto #tlw{overflow:clip}   /* anteprima dello zoom: il grafico stirato non esce dalla scheda */
''',
    'app.js': r'''// impronta di questa versione dello script: la prende dall'indirizzo con cui e' stato caricato (app.js?v=...)
window.BUILD = (() => { try { return new URL(document.currentScript.src).searchParams.get('v') || ''; } catch { return ''; } })();
(() => {
'use strict';

// ---------- utilità ----------
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const ls = {
  get(k, d) { try { const v = localStorage.getItem('pdc.' + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem('pdc.' + k, JSON.stringify(v)); } catch { /* memoria del browser negata */ } },
};
const num = (v, d = 1) => (v == null || isNaN(v)) ? '—' : Number(v).toLocaleString('it-IT', {minimumFractionDigits: d, maximumFractionDigits: d});
const gr = v => v == null ? '—' : num(v) + '°';
const hhmm = t => new Date(t * 1000).toLocaleTimeString('it-IT', {hour: '2-digit', minute: '2-digit'});
// scritta sotto i valori di una card, nel box colorato dei badge (bad = rosso, warn = giallo)
// ogni frase mostrata finisce col punto, anche se arriva senza (dal server o da un servizio)
const punto = s => /[.!?…:](<\/[^>]+>|\s)*$/.test(s) ? s : s + '.';
// riquadro di ogni problema o avvertenza con un testo: titolo colorato e motivo sotto ('testo' è HTML già protetto)
const boxAvviso = (titolo, testo, livello = 'warn') => `<div class="avviso ${livello}"><b>${titolo}</b><span>${punto(testo)}</span></div>`;
const avviso = (t, col) => `<span class="ora-n"><span class="badge on" style="--acc:var(--${col})">${t}</span></span>`;
const dm = t => new Date(t * 1000).toLocaleString('it-IT', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
const durata = m => m < 90 ? `${m} min` : `${num(m / 60, 1)} h`;

const PAGINE = {dashboard: 'Dashboard', analisi: 'Analisi', efficienza: 'Efficienza', dispositivi: 'Dispositivi', impostazioni: 'Impostazioni'};
// pagine fuori dalla barra del telefono: raggiungibili da un link (Changelog)
const TITOLI = Object.assign({changelog: 'Changelog'}, PAGINE);
const ICONE = {
  dashboard: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7.5" height="9" rx="2"/><rect x="13.5" y="3" width="7.5" height="5.5" rx="2"/><rect x="13.5" y="12" width="7.5" height="9" rx="2"/><rect x="3" y="15.5" width="7.5" height="5.5" rx="2"/></svg>',
  analisi: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3v18h18"/><path d="M7 15l4-5 3 3 5-7"/></svg>',
  efficienza: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z"/></svg>',
  dispositivi: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="5" width="14" height="14" rx="3"/><rect x="9.5" y="9.5" width="5" height="5" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/></svg>',
  impostazioni: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>',
  changelog: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 6h12M8 12h12M8 18h12"/><circle cx="4" cy="6" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/></svg>',
  esci: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="M16 17l5-5-5-5"/><path d="M21 12H9"/></svg>',
};
const COL = {casa: '#ff6b57', acs: '#4da3ff', sbr: '#f2c94c', riposo: '#3a4558', nodati: 'url(#tratti)'};
const NOMI_BREVI = {casa: 'Risc.', acs: 'Acqua', sbr: 'Sbrin.', riposo: 'Riposo', nodati: 'Nessun dato'};
const NOMI = {casa: 'Riscaldamento casa', acs: 'Acqua calda', sbr: 'Sbrinamento', riposo: 'Riposo', nodati: 'Nessun dato'};
const PC = matchMedia('(min-width:761px)');      // nomi interi su computer, corti sul telefono
const nomeModo = k => !PC.matches ? NOMI_BREVI[k] : k === 'casa' ? 'Riscaldamento' : NOMI[k];
const FIN_PATH = 'M-3.2 -4.7H3.2V4.7H-3.2zM-3.2 -4.7L-7.2 -5.8V5.8L-3.2 4.7M-7.2 0H-3.2M3.2 -4.7L7.2 -5.8V5.8L3.2 4.7M7.2 0H3.2';   // disegno della finestrella (icona nei grafici e nei riquadri)

const leggiHash = () => location.hash.replace('#/', '').split('/');     // «#/impostazioni/avvisi» -> ['impostazioni', 'avvisi']
const S = {
  pagina: (leggiHash()[0] in TITOLI) ? leggiHash()[0] : 'dashboard',
  sub: leggiHash()[1] || '',
  range: ls.get('range', '24h'), rangeEff: ls.get('rangeEff', '7g'), custom: ls.get('custom', null),
  dati: null, sse: false, off: 0, solo: false,
};
const ora = () => Math.floor(Date.now() / 1000) + S.off;

// ---------- struttura ----------
function costruisci() {
  $('#app').innerHTML = `
  <div class="shell">
    <nav class="nav">
      <div class="brand"><img src="/icona.png" alt=""><span>Pompa di calore</span></div>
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
    if (e.target.dataset.conf) { S.confronto = !S.confronto; chips(); carica(); return; }  // non si ricorda: a ogni apertura e' spento
    const r = e.target.dataset.r; if (!r) return;
    if (S.pagina === 'efficienza') { S.rangeEff = r; ls.set('rangeEff', r); chips(); carica(); return; }
    S.range = r; S.zoom = null; S.fine = null; ls.set('range', r); ricordaFinestra(); chips();
    if (r === 'custom') apriCustom(); else { $('#custom').hidden = true; carica(); }
  });
  $('#c-adesso').addEventListener('click', () => { S.fine = null; S.zoom = null; chips(); carica(); });
  $('#c-ok').addEventListener('click', () => {
    const da = new Date($('#c-da').value).getTime() / 1000, a = new Date($('#c-a').value).getTime() / 1000;
    if (!isFinite(da) || !isFinite(a) || a <= da) { alert('Controlla le date: "A" deve venire dopo "Da".'); return; }
    S.custom = {da: Math.floor(da), a: Math.floor(a)}; S.zoom = null; S.fine = null; ls.set('custom', S.custom); carica();
  });
}

function loc(t) { const d = new Date(t * 1000); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); }
function apriCustom() {
  const c = S.custom || {da: ora() - 86400, a: ora()};
  $('#c-da').value = loc(c.da); $('#c-a').value = loc(c.a); $('#custom').hidden = false;
  if (!S.custom) { S.custom = c; ls.set('custom', c); carica(); }
}
const RANGE_EFF = {'1g': 1, '3g': 3, '7g': 7, '28g': 28};
function chips() {
  const el = $('#chips');
  el.hidden = S.pagina === 'impostazioni' || S.pagina === 'dispositivi' || S.pagina === 'changelog';
  const eff = S.pagina === 'efficienza';
  const lista = eff ? [['1g', '1 giorno'], ['3g', '3 giorni'], ['7g', '7 giorni'], ['28g', '28 giorni']]
                    : [['6h', '6h'], ['24h', '24h'], ['custom', 'Personalizzato']];
  const sel = eff ? S.rangeEff : S.range;
  const ind = $('#indietro'), dietro = !!S.fine && S.pagina === 'analisi';   // finestra spostata indietro: riga con l'intervallo e il tasto per tornare in diretta
  ind.hidden = !dietro;
  if (dietro) $('#i-t').innerHTML = `Stai guardando <b>${dm(S.fine - (S.range === '6h' ? 6 : 24) * 3600)} → ${dm(S.fine)}</b>`;
  el.innerHTML = lista.map(([r, t]) => `<button data-r="${r}" class="${sel === r ? 'on' : ''}">${t}</button>`).join('')
    + (eff ? `<button data-conf="1" class="conf-btn ${S.confronto ? 'on' : ''}" aria-pressed="${!!S.confronto}" title="Confronta con un periodo della stessa durata subito prima">Confronta</button>` : '');
}

function mostraPagina() {
  $('#titolo').textContent = TITOLI[S.pagina];
  document.querySelectorAll('.nav a').forEach(a => a.classList.toggle('on', a.dataset.p === S.pagina));
  S.fine = null; chips(); S.dati = null; S.dpag = null; S.zoom = null;
  { const st = document.querySelector('.stato'); if (st) st.hidden = S.pagina === 'changelog'; }
  $('#custom').hidden = !(S.pagina !== 'efficienza' && S.pagina !== 'impostazioni' && S.pagina !== 'dispositivi' && S.pagina !== 'changelog' && S.range === 'custom');
  S.sporco = false; S.mod = {};
  if (S.pagina === 'dashboard') { $('#pagina').innerHTML = scheletro(); }
  else if (S.pagina === 'analisi') { $('#pagina').innerHTML = scheletroAnalisi(); }
  else if (S.pagina === 'impostazioni') {
    $('#pagina').innerHTML = '<div id="imp-tabs"></div><div id="imp"><div class="card vuoto">Carico…</div></div><div id="reg" hidden></div>';
    vistaImp();
  }
  else if (S.pagina === 'dispositivi') { $('#pagina').innerHTML = '<div id="dsp"><div class="card vuoto">Carico…</div></div>'; }
  else if (S.pagina === 'changelog') { clDati = null; vistaChangelog(); }
  else { $('#pagina').innerHTML = '<div id="eff"><div class="card vuoto">Calcolo in corso…</div></div>'; }
}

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
    ${sc('e', '°C', 'est', 'Esterna', '<span>Min <b id="e-mn">—</b></span><span>Max <b id="e-mx">—</b></span>', '<button type="button" class="mt-bl" id="e-mt" data-meteo hidden aria-label="Dettaglio meteo"></button>')}
    ${sc('w', 'kWh', 'en', 'Energia', '<span id="w-per">Periodo</span><span>Ora <b id="w-pw">—</b></span><span id="w-eur-s" hidden>Costo <b id="w-eur">—</b></span>')}
    ${sc('c', '°C', 'amb', 'Casa · Smarther', '<span>Umidità <b id="c-um">—</b></span><span>Target <b id="c-tg">—</b></span>')}
  </div>
  <article class="card">
    <div class="ch"><h2>Modo di funzionamento</h2><div class="riep" id="tl-riep"></div></div>
    <div class="tlw" id="tlw"><div id="tl"></div><div class="tip" id="tip" hidden></div></div>
    <div class="assi" id="assi"></div>
    <div class="legenda" id="tl-leg"></div>
  </article>
  <div class="grid2">
    <div class="colonna">
      <article class="card"><div class="ch"><h2>Stato del sistema</h2><span id="cmd-lock"></span></div><div class="righe" id="sistema"></div></article>
      <article class="card"><div class="ch"><h2>Compressore e circuito</h2><span class="et" id="prest-et"></span></div><div class="tiles" id="prest"></div><div class="nota-sez" id="prest-rit"></div></article>
    </div>
    <article class="card curva"><div class="ch"><h2>Curva climatica</h2><span class="et" id="curva-zona">Zona 1</span></div><div id="curva"></div></article>
  </div>`;
}

// ---------- disegno ----------
function set(id, t) {
  const e = document.getElementById(id); if (!e) return;
  if (e.textContent !== t) {
    if (e.dataset.v) { e.classList.remove('flash'); void e.offsetWidth; e.classList.add('flash'); }
    e.textContent = t; e.dataset.v = '1';
  }
}
function badge(id, t, cls, tip) { const e = document.getElementById(id); if (e) { e.textContent = t || ''; e.className = 'badge ' + (cls || ''); if (tip) e.title = tip; else e.removeAttribute('title'); } }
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
  if (S.range === 'custom') return dm(d.da) + ' → ' + dm(d.a);
  return S.range === '6h' ? 'ultime 6 ore' : 'ultime 24 ore';
}

function disegna() {
  const d = S.dati; if (!d || S.dpag !== S.pagina) return;
  stato(); avvisi();
  if (S.pagina === 'analisi') return disegnaAnalisi(d);
  if (S.pagina === 'efficienza') return disegnaEfficienza(d);
  if (S.pagina === 'impostazioni') return disegnaImpostazioni(d);
  if (S.pagina === 'dispositivi') return disegnaDispositivi(d);
  const r = d.riscaldamento, a = d.acs, e = d.esterna, w = d.energia, c = d.casa;

  set('r-t', num(r.temp)); set('r-tg', gr(r.target)); set('r-rt', gr(r.ritorno)); set('r-dt', r.delta == null ? '—' : num(r.delta) + '°');
  badge('r-b', {attivo: 'In funzione', riposo: 'A riposo', spento: 'Spento', sbrinamento: 'Sbrinamento'}[r.stato], ({attivo: 'acceso', riposo: 'riposo', spento: 'spento', sbrinamento: 'warn'})[r.stato] || '',
    {attivo: 'Il compressore è in funzione per i termosifoni/pavimento', riposo: 'Pompa accesa ma compressore fermo: la casa non chiede calore', spento: 'La pompa di calore è spenta', sbrinamento: 'Sta sciogliendo il ghiaccio dall\'unità esterna'}[r.stato]);
  html('r-sp', spark(r.spark));

  set('a-t', num(a.temp)); set('a-tg', gr(a.target)); set('a-md', a.modo || '—');
  badge('a-b', {attivo: 'In riscaldamento', standby: 'Standby', spento: 'Spento'}[a.stato], ({attivo: 'acceso', standby: 'riposo', spento: 'spento'})[a.stato] || '',
    {attivo: 'Il compressore sta scaldando il bollitore', standby: 'Acqua calda attiva ma non sta scaldando: è già alla temperatura impostata', spento: 'La produzione di acqua calda è spenta'}[a.stato]);
  html('a-sp', spark(a.spark));

  set('e-t', num(e.temp)); set('e-mn', gr(e.min)); set('e-mx', gr(e.max)); html('e-sp', spark(e.spark)); meteoRiga(d.meteo);
  badge('e-b', 'Temperatura', 'tema', 'Temperatura dell\'aria esterna');
  html('e-n', e.ts && d.ora - e.ts > 7200 ? avviso('Dato delle ' + hhmm(e.ts) + ' (PdC ferma)', 'warn')
    : e.umidita != null ? `<span class="um-n" title="Umidità dell'aria esterna (stazione meteo vicina)">Umidità <b>${num(e.umidita, 0)}%</b></span>` : '');   // l'avviso, quando c'è, prende il posto dell'umidità

  set('w-t', num(w.kwh, w.kwh != null && w.kwh < 10 ? 2 : 1)); set('w-per', periodo(d)); set('w-pw', w.potenza_w == null ? '—' : num(w.potenza_w, 0) + ' W');
  { const e = document.getElementById('w-eur-s'); if (e) { e.hidden = !(w.prezzo_kwh > 0 && w.kwh != null); set('w-eur', w.kwh != null ? euro(w.kwh * w.prezzo_kwh) : '—'); const dt = w.dettaglio; e.title = dt ? `Riscaldamento ${euro(dt.casa)} · Acqua calda ${euro(dt.acs)} · Sbrinamento ${euro(dt.sbr)} · Standby ${euro(dt.riposo)}` : ''; } }
  badge('w-b', 'Consumo', 'tema', 'Energia elettrica consumata dalla pompa nel periodo scelto');
  html('w-sp', spark(w.spark));

  set('c-t', num(c.temp)); set('c-um', c.umidita == null ? '—' : num(c.umidita, 0) + '%');
  { const u = $('#c-um'), so = c.soglie_umidita || [60, 70]; if (u) u.className = c.umidita == null ? '' : c.umidita > so[1] ? 'um-rosso' : c.umidita > so[0] ? 'um-giallo' : ''; } set('c-tg', gr(c.target));
  logoTitolo(d);
  badge('c-b', c.temp == null ? '' : (c.richiesta ? 'Richiesta calore' : 'Nessuna richiesta'), c.richiesta ? 'caldo' : 'riposo',
    c.temp == null ? '' : (c.richiesta ? 'Lo Smarther sta chiedendo di scaldare la casa' : 'Lo Smarther non chiede calore: casa a temperatura o fuori fascia oraria'));
  html('c-sp', spark(c.spark));
  html('c-n', c.temp == null ? avviso('Smarther non collegato', 'bad') : (c.ts && d.ora - c.ts > 900) ? avviso('Ultimo dato delle ' + hhmm(c.ts), 'warn')
    : c.vent ? ventBox(c.vent)   // VENT
    : c.riparte ? `<span class="ora-n"><i class="ck"></i><span class="badge on">Riparte intorno alle ${hhmm(c.riparte)}</span></span>` : '');

  timeline(d.modi, d.da, d.a);
  sistema(d);
  prestazioni(d);
  curva(d.curva);
}

function timeline(m, da, a) {
  const W = 1000, H = 46, span = Math.max(1, a - da);
  const rects = [...m.segmenti].sort((x, y) => (x[2] === 'sbr') - (y[2] === 'sbr')).map(([s0, s1, mo]) =>   // sbrinamenti disegnati per ultimi: uno breve non viene coperto
    `<rect x="${((s0 - da) / span * W).toFixed(2)}" width="${Math.max(1.5, (s1 - s0) / span * W).toFixed(2)}" height="${H}" fill="${COL[mo]}"/>`).join('');
  html('tl', `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><defs><pattern id="tratti" width="12" height="12" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="12" height="12" fill="#161e2c"/><rect width="5" height="12" fill="#26324a"/></pattern></defs>${rects}</svg>`);
  const f = span > 36 * 3600 ? dm : hhmm;
  html('assi', [0, 1, 2, 3, 4, 5].map(i => `<span>${f(da + span * i / 5)}</span>`).join(''));
  const mi = m.minuti, parti = [];
  if (mi.casa) parti.push(`<span><b style="color:var(--casa)">${durata(mi.casa)}</b> ${nomeModo('casa').toLowerCase()}</span>`);
  if (mi.acs) parti.push(`<span><b style="color:var(--acs)">${durata(mi.acs)}</b> ${nomeModo('acs').toLowerCase()}</span>`);
  if (mi.sbr) parti.push(`<span><b style="color:var(--sbr)">${durata(mi.sbr)}</b> ${nomeModo('sbr').toLowerCase()}</span>`);
  parti.push(`<span><b>${durata(mi.riposo)}</b> riposo</span>`);
  html('tl-riep', parti.join(''));
  const pres = new Set(m.segmenti.map(s => s[2]));   // «Sbrin.» e «Nessun dato» solo se compaiono nella barra: cosi' la legenda sta su una riga anche su iPhone
  html('tl-leg', ['casa', 'acs', 'sbr', 'riposo', 'nodati'].filter(k => pres.has(k) || k === 'casa' || k === 'acs' || k === 'riposo')
    .map(k => `<span><i style="background:${k === 'nodati' ? '#2a3547' : COL[k]}"></i>${nomeModo(k)}</span>`).join(''));
  const w = $('#tlw');
  w._m = {m, da, span};
}

// VENT-INIZIO  («puoi chiudere» dopo una finestra aperta: si toglie con tutto cio' che e' marcato VENT, vedi docs/ventilazione-rimozione.md)
const VENT_COL = {corso: 'on', chiudi: 'acceso'};      // colori dei badge esistenti: tinta come la ripartenza = in corso, verde pieno = puoi chiudere
function ventBox(v) {
  const ic = `<svg viewBox="-8 -6.5 16 13" width="16" height="13" fill="none" stroke="#fff" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${FIN_PATH}"/></svg>`;
  const t = v.s === 'chiudi' ? 'Puoi chiudere' : 'Finestre aperte';      // senza la percentuale: c'e' gia' sopra, nella card
  const tip = v.s === 'chiudi' ? `L'umidità in casa (−${v.calo} punti da quando hai aperto) ormai scende molto più piano di prima: stare aperti serve a poco.` : `Umidità in casa ${num(v.um, 0)}%, −${v.calo} punti da quando hai aperto: sta ancora scendendo.`;
  return `<span class="ora-n" title="${tip}">${ic}<span class="badge ${VENT_COL[v.s]}">${t}</span></span>`;
}
// VENT-FINE

function tooltipTimeline(e) {
  const w = $('#tlw'); if (!w || !w._m) return;
  const {m, da, span} = w._m, r = w.getBoundingClientRect();
  const f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)), t = da + f * span;
  const i = m.segmenti.findIndex(x => t >= x[0] && t <= x[1]); if (i < 0) return;
  const s = m.segmenti[i], re = (m.reali || [])[i] || [s[0], s[1]], tip = $('#tip');   // orario e durata veri: il primo e l'ultimo tratto possono iniziare prima / finire dopo la finestra
  const g = (m.gruppi || [])[i];   // riscaldamento ripreso dopo l'acqua calda (compressore mai fermo): le info sono quelle totali, col primo tratto
  tip.innerHTML = g
    ? `<b style="color:${COL[s[2]]}">${NOMI[s[2]]}</b> · ${hhmm(g[0])}–${hhmm(g[1])} (${durata(g[2])})`
    : `<b style="color:${s[2] === 'nodati' || s[2] === 'riposo' ? 'var(--mut)' : COL[s[2]]}">${NOMI[s[2]]}</b> · ${hhmm(re[0])}–${hhmm(re[1])} (${durata(Math.round((re[1] - re[0]) / 60))})`;
  tip.hidden = false;
  const mezzo = tip.offsetWidth / 2 + 2;   // larghezza vera del tooltip: sta sempre dentro la barra
  tip.style.left = Math.max(mezzo, Math.min(r.width - mezzo, f * r.width)) + 'px';
}

function riga(k, v) { return `<div class="riga"><span>${k}</span><b>${v}</b></div>`; }
function tileHtml(et, val, sub, cf) { return `<div class="tile"><small>${et}</small><b>${val}</b>${sub ? `<small>${sub}</small>` : ''}${cf || ''}</div>`; }
const online = b => `<span class="pill ${b == null ? 'no' : b ? 'si' : 'off'}">${b == null ? '—' : b ? 'ONLINE' : 'OFFLINE'}</span>`;
const sino = b => `<span class="pill ${b ? 'si' : 'off'}">${b ? 'ACCESO' : 'SPENTO'}</span>`;
// ---- comandi: accendi/spegni (sbloccabili per 30 secondi) ----
S.opt = S.opt || {}; S.sblocco = S.sblocco || 0;
const MODI_NT = {schedule: 'programma', home: 'programma', manual: 'manuale', away: 'assente', hg: 'antigelo', off: 'spento', max: 'massimo'};
const COMANDI_UI = [['riscaldamento', 'Riscaldamento casa'], ['acqua', 'Acqua calda sanitaria'], ['smarther', 'Termostato Smarther']];
function statoCmd(cosa, s) {
  const reale = cosa === 'riscaldamento' ? s.riscaldamento_acceso : cosa === 'acqua' ? s.pdc_accesa
    : (s.smarther_modo ? !(['off', 'hg'].includes(s.smarther_modo) || s.smarther_modo_casa === 'hg') : null);
  const o = S.opt[cosa];
  if (o) { if (reale === o.v || Date.now() > o.fino) delete S.opt[cosa]; else return o.v; }
  return reale;
}
function rigaCmd(cosa, nome, s) {
  const v = statoCmd(cosa, s);
  if (v == null) return riga(nome, '<span class="mut">—</span>');
  // lo Smarther si comanda sempre; la pompa solo se la fonte dei dati sa scrivere
  const muto = cosa !== 'smarther' && !S.dati.fonte.comanda;
  const sbl = Date.now() < S.sblocco && !muto, occ = !!(S.occ && S.occ[cosa]);
  const mReale = s.smarther_modo_casa === 'hg' ? 'hg' : s.smarther_modo;
  const m = cosa === 'smarther' && mReale ? ` <small class="mut">· ${esc(MODI_NT[mReale] || mReale)}</small>` : '';
  return `<div class="riga"><span>${nome}${m}</span><b class="cmd">${occ ? '<span class="pill warn">ATTENDI…</span>' : sino(v)}<label class="sw ${sbl && !occ ? '' : 'bloccato'}" ${muto ? `title="Con ${esc(S.dati.fonte.nome)} la pompa non si comanda"` : ''}><input type="checkbox" data-cmd="${cosa}" aria-label="${nome}" ${v ? 'checked' : ''} ${sbl && !occ ? '' : 'disabled'}><span></span></label></b></div>`;
}
// lo sblocco dura 30 s dall'ULTIMA azione: ogni comando (e ogni conferma) riparte da capo
function armaSblocco() { clearTimeout(S.tLock); S.sblocco = Date.now() + 30000; S.tLock = setTimeout(() => { S.sblocco = 0; ridisegnaComandi(); }, 30200); }
function ridisegnaComandi() { if (S.dati && S.pagina === 'dashboard' && S.dati.sistema) sistema(S.dati); }
document.addEventListener('click', e => {
  if (!(e.target.closest && e.target.closest('#b-lock'))) return;
  clearTimeout(S.tLock);
  if (Date.now() < S.sblocco) S.sblocco = 0;
  else armaSblocco();
  ridisegnaComandi();
});
document.addEventListener('change', async e => {
  const i = e.target.closest && e.target.closest('input[data-cmd]'); if (!i) return;
  const cosa = i.dataset.cmd, acceso = i.checked, nome = (COMANDI_UI.find(c => c[0] === cosa) || ['', cosa])[1];
  if (!acceso && !window.confirm('Spegnere: ' + nome + '?')) { i.checked = true; armaSblocco(); ridisegnaComandi(); return; }
  armaSblocco();
  S.occ = S.occ || {}; S.occ[cosa] = true; S.opt[cosa] = {v: acceso, fino: Date.now() + 120000};
  ridisegnaComandi();  // badge giallo "Attendi…" finche' il comando non e' finito
  try {
    const r = await inviaPost('/api/controlli', {cosa, acceso});
    if (r.ok) toast(nome + ': comando inviato');
    else { delete S.opt[cosa]; toast(r.errore || 'Comando non riuscito', true); }
  } catch { delete S.opt[cosa]; toast('Comando non riuscito: il pannello non risponde', true); }
  delete S.occ[cosa];
  armaSblocco(); ridisegnaComandi();
});

function sistema(d) {
  const s = d.sistema, sbl = Date.now() < S.sblocco;
  html('cmd-lock', `<button type="button" class="sec piccolo ${sbl ? 'sbloccato' : ''}" id="b-lock">${sbl ? 'Comandi sbloccati · Blocca' : 'Sblocca comandi'}</button>`);
  html('sistema', [
    ...COMANDI_UI.map(([k, n]) => rigaCmd(k, n, s)),
    riga('Modo acqua calda', esc(d.acs.modo || '—')),
    riga('Valvola deviatrice', s.valvola === 'room' ? 'Verso il riscaldamento' : s.valvola ? 'Verso il bollitore' : '—'),
    riga('Sbrinamento', s.sbrinamento ? '<span class="pill warn">IN CORSO</span>' : 'No'),
    riga(`Collegamento ${esc(S.dati.fonte.nome)}`, online(s.salute === 'online' ? true : s.salute ? false : null)),
    riga('Collegamento Smarther', online(s.smarther === 'si' ? true : s.smarther ? false : null)),
  ].join(''));
}

function notaRefresh(f) {
  if (!f || !f.attivo) return '';
  const col = f.stato === 'attivo' ? 'var(--ok,#62eba6)' : 'var(--mut2)';
  if (f.stato === 'permesso') return boxAvviso('Refresh fermo', esc(f.messaggio || 'manca il permesso di comando'));
  if (f.stato === 'errore') return boxAvviso('Refresh in pausa', esc(f.messaggio || 'errore'));
  const t = f.stato === 'attivo' ? `refresh attivo ogni ${f.ogni} s`
    : f.stato === 'a riposo' ? 'refresh pronto (parte quando la pompa lavora)'
    : 'refresh attivo';
  return `<span class="rf"><i style="background:${col}"></i>${esc(t)}</span>`;
}
function prestazioni(d) {
  const p = d.prestazioni, vecchio = !d.prestazioni_ts || d.ora - d.prestazioni_ts > 900;
  const attivo = (p.freq_compressore || 0) > 0;
  const rt = document.getElementById('prest-rit'), r = d.ritardo_ciclo, et = document.getElementById('prest-et');
  const m = d.prestazioni_ts ? Math.round((d.ora - d.prestazioni_ts) / 60) : null;
  // con una fonte in ritardo il compressore arriva dopo qualche minuto: si dice quanti, cosi' non sembra un errore
  if (et) {
    et.textContent = m == null || (!attivo && m <= 20) ? '' : m < 2 ? 'dato aggiornato' : 'dato di ' + (m < 90 ? m + ' min' : Math.round(m / 60) + ' ore') + ' fa';
    et.className = 'et' + (m != null && m > 20 ? ' vecchio-et' : '');
  }
  if (!attivo) {
    // compressore fermo: invece di una fila di zeri, una riga sull'ultimo ciclo
    const u = d.ultimo_ciclo, stesso = u && new Date(u.inizio * 1000).toDateString() === new Date(d.ora * 1000).toDateString();
    const minuti = u ? Math.max(1, Math.round((u.fine - u.inizio) / 60)) : 0;
    const dur = minuti >= 90 ? num(minuti / 60, 1) + ' ore' : minuti + ' min';
    const giorno = u && !stesso ? new Date(u.inizio * 1000).toLocaleDateString('it-IT', {day: '2-digit', month: '2-digit'}) + ' ' : '';
    const tile = (et, v) => `<div class="tile"><small>${et}</small><b class="t-txt">${v}</b></div>`;
    html('prest', `<div class="fermo-w"><div class="fermo-t"><span class="pill up">Fermo</span><span class="fermo-q">${u ? `Ultimo ciclo · ${giorno}${hhmm(u.inizio)}–${hhmm(u.fine)}` : 'Nessun ciclo negli ultimi 3 giorni'}</span></div>` +
      (u ? `<div class="fermo-g${(u.modo || '').includes('+') ? ' due' : ''}">${tile('Per', (u.modo || 'casa').split('+').map((x, k) => { const n = x === 'acs' ? 'Acqua calda' : 'Riscaldamento'; return k ? n.toLowerCase() : n; }).join(' + '))}${tile('Durata', dur)}${u.kwh != null ? tile('Energia', num(u.kwh, 1) + ' <i>kWh</i>') : ''}</div>` : '') + '</div>');
    if (rt) rt.textContent = '';
    return;
  }
  const rf = notaRefresh(d.refresh);
  if (rt) rt.innerHTML = (r ? `<span class="rt-t">Ritardo dei dati · ultime 24 ore</span><span class="nw">tipico <b>${num(r.tipico_min, 1)} min</b></span><span class="nw">massimo <b>${num(r.max_min, 1)} min</b></span>` : '') + rf;
  const t = (et, v, u, dec = 0) => `<div class="tile ${vecchio ? 'vecchio' : ''}"><small>${et}</small><b>${v == null ? '—' : num(v, dec)}</b><i>${u}</i></div>`;
  html('prest', t('Compressore', p.freq_compressore, 'Hz') + t('Pompa', p.vel_pompa, '%') + t('Portata', p.portata, 'L/min', 1) +
    (p.scarico == null ? '' : t('Gas di scarico', p.scarico, '°C')) + `<div class="tile"><small>Potenza</small><b>${d.energia.potenza_w == null ? '—' : num(d.energia.potenza_w, 0)}</b><i>W</i></div>`);
}

function nice(a, b, step) { const o = []; for (let v = Math.ceil(a / step) * step; v <= b + 1e-9; v += step) o.push(v); return o; }
function curva(c) {
  if (!c) { html('curva', '<div class="vuoto">Le impostazioni della curva non sono ancora state lette dalla PdC.</div>'); return; }
  const zn = $('#curva-zona'); if (zn) { zn.textContent = c.zona === 2 ? 'Zona 2' : 'Zona 1 · pavimento'; zn.title = c.zona_fonte ? 'Zona dedotta da: ' + c.zona_fonte : ''; }
  const W = 480, H = 300, L = 46, R = 0, T = 16, B = 44;   // R = 0: la fine del grafico sta sul bordo dei riquadri sotto (l'ultimo numero dell'asse finisce sul bordo)
  const xs = [-10, 25, c.basso.esterna - 3, c.alto.esterna + 3, ...c.punti.map(p => p[0])];
  const ys = [20, 60, c.alto.mandata - 4, c.basso.mandata + 6, ...c.punti.map(p => p[1])];
  const x0 = Math.floor(Math.min(...xs) / 5) * 5, x1 = Math.ceil(Math.max(...xs) / 5) * 5;
  const y0 = Math.floor(Math.min(...ys) / 10) * 10, y1 = Math.ceil(Math.max(...ys) / 10) * 10;
  const X = v => L + (v - x0) / (x1 - x0) * (W - L - R), Y = v => T + (1 - (v - y0) / (y1 - y0)) * (H - T - B);
  let g = '';
  nice(x0, x1, 5).forEach(v => { g += `<line x1="${X(v)}" x2="${X(v)}" y1="${T}" y2="${H - B}" stroke="rgba(255,255,255,.06)"/><text class="ass" x="${X(v)}" y="${H - B + 16}" text-anchor="${X(v) > W - 12 ? 'end' : 'middle'}">${v}°</text>`; });   // l'ultimo numero finisce sul bordo, non sporge
  nice(y0, y1, 10).forEach(v => { g += `<line x1="${L}" x2="${W - R}" y1="${Y(v)}" y2="${Y(v)}" stroke="rgba(255,255,255,.06)"/><text class="ass" x="${L - 8}" y="${Y(v) + 4}" text-anchor="end">${v}°</text>`; });
  const A = c.basso, Z = c.alto;
  const pts = c.punti.map((p, i) => `<circle data-pc="${i}" cx="${X(p[0]).toFixed(1)}" cy="${Y(p[1]).toFixed(1)}" r="2.6" fill="#ff6b57" fill-opacity=".38"/>`).join('');
  let ora_ = '';
  if (c.ora.esterna != null && c.ora.mandata != null) {
    const ox = X(Math.max(x0, Math.min(x1, c.ora.esterna))), oy = Y(c.ora.mandata);
    ora_ = `<line x1="${ox}" x2="${ox}" y1="${T}" y2="${H - B}" stroke="#fff" stroke-opacity=".35" stroke-dasharray="3 4"/>
      <circle cx="${ox}" cy="${oy}" r="6" fill="#0b0f17" stroke="#fff" stroke-width="2"/>
      <text x="${ox}" y="${T + 11}" text-anchor="${ox > W - 70 ? 'end' : 'start'}" dx="${ox > W - 70 ? -6 : 6}" fill="#fff">Ora</text>`;
  }
  const lab = (x, y, t, col) => `<circle cx="${X(x)}" cy="${Y(y)}" r="6" fill="${col}" stroke="#0b0f17" stroke-width="2"/><text x="${X(x)}" y="${Y(y) - 12}" text-anchor="middle" fill="#e8edf5" style="font-size:12.5px;font-weight:650">${t}</text>`;
  html('curva', `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Curva climatica">${g}${pts}
    <path d="M${X(x0)},${Y(A.mandata)} L${X(A.esterna)},${Y(A.mandata)}" stroke="#4da3ff" stroke-opacity=".5" stroke-width="2.4" stroke-dasharray="5 5" fill="none"/>
    <path d="M${X(Z.esterna)},${Y(Z.mandata)} L${X(x1)},${Y(Z.mandata)}" stroke="#34d3b0" stroke-opacity=".5" stroke-width="2.4" stroke-dasharray="5 5" fill="none"/>
    <path d="M${X(A.esterna)},${Y(A.mandata)} L${X(Z.esterna)},${Y(Z.mandata)}" stroke="url(#gc)" stroke-width="3.2" fill="none" stroke-linecap="round"/>
    <defs><linearGradient id="gc" x1="0" x2="1"><stop offset="0" stop-color="#4da3ff"/><stop offset="1" stop-color="#34d3b0"/></linearGradient></defs>
    ${ora_}${lab(A.esterna, A.mandata, num(A.mandata, 0) + '°C', '#4da3ff')}${lab(Z.esterna, Z.mandata, num(Z.mandata, 0) + '°C', '#34d3b0')}
    <text x="${(L + W - R) / 2}" y="${H - 6}" text-anchor="middle">Temperatura esterna (°C)</text>
    <text transform="translate(8.5 ${(T + H - B) / 2}) rotate(-90)" text-anchor="middle">Mandata (°C)</text>
</svg><div class="tip" id="tipc" hidden></div>
    <div class="box2">
      <div class="bx tn c-acs"><small class="eti">Freddo</small><p><b>${num(A.mandata, 0)}°C</b><span>mandata a <strong>${num(A.esterna, 0)}°C</strong> esterni</span></p></div>
      <div class="bx tn c-est"><small class="eti">Mite</small><p><b>${num(Z.mandata, 0)}°C</b><span>mandata a <strong>${num(Z.esterna, 0)}°C</strong> esterni</span></p></div>
      ${c.ora.esterna != null ? `<div class="bx tn c-casa"><small class="eti">Adesso</small><p><b>${num(c.ora.mandata)}°C</b><span>${c.ora.vera ? 'obiettivo della pompa con' : 'mandata prevista a'} <strong>${num(c.ora.esterna)}°C</strong> esterni</span></p></div>` : ''}
    </div>
    <ul class="nota-cv">
      <li><i class="lg"></i>Linea dalle impostazioni della PdC</li>
      <li><i class="pt"></i>Puntini: mandate misurate mentre scaldava</li>
      <li><i class="in"></i>Offset del pannello non leggibile</li>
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
  const quando = m.lungo ? `${new Date(p[2] * 1000).toLocaleDateString('it-IT', {day: 'numeric', month: 'numeric'})} ${hhmm(p[2])}` : hhmm(p[2]);
  tip.innerHTML = `<b>${quando}</b><br>${num(p[0])}°C esterni · mandata ${num(p[1])}°C`;
  tip.hidden = false;
  const wr = w.getBoundingClientRect(), x = r.left + m.X(p[0]) * k - wr.left, y = r.top + m.Y(p[1]) * k - wr.top, mezzo = tip.offsetWidth / 2 + 2;
  tip.style.left = Math.max(mezzo, Math.min(wr.width - mezzo, x)) + 'px';
  tip.style.top = (y < 56 ? y + 14 : y - 8) + 'px';           // vicino al bordo alto compare sotto il puntino
  tip.style.transform = y < 56 ? 'translate(-50%,0)' : '';
}

// i titoli degli avvisi della fonte dei dati arrivano dal server
const TIT_AVVISI = {nt_webhook: 'Webhook Netatmo non attivi',
  boost_ripristino: 'Boost non ripristinato', pannello_script: 'Errore nei controlli automatici'};
function avvisi() {
  html('avvisi', (S.dati.eventi || []).map(e => {
    const t = TIT_AVVISI[e.codice] || S.dati.fonte.avvisi[e.codice];   // senza titolo noto, il testo intero fa da titolo
    return `<div class="av2 ${e.livello === 'errore' ? '' : 'warn'}"><i>!</i><div class="t"><b>${esc(t || e.testo)}</b>${t ? `<small>${esc(e.testo)}</small>` : ''}</div><small class="o">dalle ${hhmm(e.ts)}</small></div>`;
  }).join(''));
}

function stato() {
  const d = S.dati; if (!d) return;
  const et = ora() - (d.ultimo_ok || 0);
  let cls = 'ok', t = d.ultimo_ok ? 'Aggiornato ' + hhmm(d.ultimo_ok) : 'In attesa dei primi dati';
  if ((d.eventi || []).some(e => e.livello === 'errore')) cls = 'bad';
  else if (!d.ultimo_ok || et > Math.max(240, d.intervallo * 3) || !S.sse) cls = 'warn';
  if (!S.sse) t += ' · tempo reale non collegato';
  if (d.demo) t = 'DEMO · ' + t;
  $('#dot').className = 'dot ' + cls; $('#agg').textContent = t;
}

// ---------- grafici (Analisi) ----------
const COLS = {casa: COL.casa, acs: COL.acs, sbr: COL.sbr, fin: '#3ddc97', est: '#34d3b0', en: '#ffb547', amb: '#a78bfa', ritorno: '#f59ac7', umid: '#7dd3fc'};
const tz = () => -new Date().getTimezoneOffset() * 60;

function scalaNice(lo, hi, nmax = 4) {
  if (!isFinite(lo) || !isFinite(hi)) return {lo: 0, hi: 1, tick: [0, 1]};
  if (hi - lo < 1e-9) { lo -= 1; hi += 1; }
  const pad = (hi - lo) * 0.08; lo -= pad; hi += pad;
  const grezzo = (hi - lo) / nmax, mag = Math.pow(10, Math.floor(Math.log10(grezzo)));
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
  const d = new Date(t * 1000);
  if (step >= 86400) return d.toLocaleDateString('it-IT', {day: '2-digit', month: '2-digit'});
  const h = hhmm(t);
  return h === '00:00' ? d.toLocaleDateString('it-IT', {day: '2-digit', month: '2-digit'}) : h;
}
function percorso(punti, X, Y, buco) {
  let s = '', prec = null;
  for (const [t, v] of punti) {
    s += (prec === null || t - prec > buco ? 'M' : 'L') + X(t).toFixed(1) + ' ' + Y(v).toFixed(1) + ' ';
    prec = t;
  }
  return s;
}
function fasce(modi, da, a, X, y0, h) {
  return (modi || []).filter(s => s[2] === 'casa' || s[2] === 'acs').map(([s0, s1, m]) =>
    `<rect x="${X(Math.max(s0, da)).toFixed(1)}" y="${y0}" width="${Math.max(1, X(Math.min(s1, a)) - X(Math.max(s0, da))).toFixed(1)}" height="${h}" fill="${COLS[m]}" opacity=".10"/>`).join('');
}
function fasceRichiesta(r, da, a, X, y0, h, op = .13) {
  const iv = [];     // intervalli di richiesta; i campioni consecutivi si fondono in un blocco solo
  for (let i = 0; i < r.length; i++) {
    if (r[i][1] < 0.5) continue;
    const t0 = r[i][0], t1 = i + 1 < r.length ? Math.min(r[i + 1][0], t0 + 900) : t0 + 300, ult = iv[iv.length - 1];
    if (ult && t0 <= ult[1] + 1) ult[1] = Math.max(ult[1], t1); else iv.push([t0, t1]);
  }
  return iv.map(([t0, t1]) => `<rect x="${X(Math.max(t0, da)).toFixed(1)}" y="${y0}" width="${Math.max(1.5, X(Math.min(t1, a)) - X(Math.max(t0, da))).toFixed(1)}" height="${h}" fill="${COLS.casa}" opacity="${op}"${op > .5 ? ' rx="2"' : ''}/>`).join('');
}

// finestre aperte: fascia dietro le linee (come le altre fasce) e iconcina in alto per toccarla; indice = posizione in d.finestre
function fasceFinestre(fin, da, a, X, y0, h) {
  return fin.filter(f => f.a > da && f.da < a).map(f => {      // confermata: piena; da confermare: tenue con i bordi tratteggiati
    const x0 = X(Math.max(f.da, da)), x1 = X(Math.min(f.a, a)), ok = f.stato === 'si';
    return `<rect x="${x0.toFixed(1)}" y="${y0}" width="${Math.max(2, x1 - x0).toFixed(1)}" height="${h}" fill="${COLS.fin}" opacity="${ok ? .2 : .08}"/>`
      + (ok ? '' : [[f.da, x0], [f.a, x1]].filter(([t]) => t > da + 1 && t < a - 1).map(([, x]) => `<line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${y0}" y2="${y0 + h}" class="bordo-vuoto fin"/>`).join(''));
  }).join('');
}
// scelta a mano di una finestra: due clic sul grafico della temperatura ambiente (S.finScegli: 0 spento, 1 aspetta l'inizio, 2 aspetta la fine)
function finSelSvg(sel, da, a, X, y0, h) {
  if (!sel) return '';
  const x0 = X(Math.max(sel[0], da)), x1 = X(Math.min(sel[1], a));
  return `<rect x="${x0.toFixed(1)}" y="${y0}" width="${Math.max(2, x1 - x0).toFixed(1)}" height="${h}" fill="${COLS.fin}" opacity=".12"/>`
    + [sel[0], sel[1]].filter(t => t > da && t < a).map(t => `<line x1="${X(t).toFixed(1)}" x2="${X(t).toFixed(1)}" y1="${y0}" y2="${y0 + h}" class="bordo-vuoto fin"/>`).join('');
}
function finSelAgg() {      // aggiorna la fascia senza ridisegnare il grafico
  const svg = document.querySelector('#grafici svg[data-id="casa"]'), d = S.dati; if (!svg || !d) return;
  const L = +svg.dataset.l, pw = +svg.dataset.pw, g = svg.querySelector('.fin-sel'); if (!g) return;
  g.innerHTML = finSelSvg(S.finSel, d.da, d.a, t => L + (t - d.da) / (d.a - d.da) * pw, +svg.dataset.t0, +svg.dataset.ph);
}
function finHint() {
  const h = $('#fin-hint'); if (!h) return;
  h.textContent = !S.finScegli ? '' : S.finScegli === 1 ? (S.finSel ? 'Fatto: correggi con i campi se serve e premi «Segnala finestra». Un nuovo clic sul grafico ricomincia.' : 'Clicca sul grafico Temperatura ambiente l’inizio della finestra.') : 'Ora clicca la fine della finestra.';
}
function finScegliChiudi() { S.finScegli = 0; S.finSel = null; document.body.classList.remove('fin-scegli'); finSelAgg(); finHint(); }
function iconeFinestre(fin, da, a, X, xmin, xmax, y) {
  if (S.tel || a - da > 7 * 86400) return '';      // su telefono solo le fasce (si guarda e basta); su periodi lunghi le icone si accavallano: restano le fasce
  return fin.map((f, i) => {
    if (f.a <= da || f.da >= a) return '';
    const x = Math.min(Math.max(X((Math.max(f.da, da) + Math.min(f.a, a)) / 2), xmin), xmax), ok = f.stato === 'si';
    return `<g data-fin="${i}" role="button" tabindex="0" aria-label="${ok ? 'Finestra aperta' : 'Possibile finestra aperta'}" transform="translate(${x.toFixed(1)} ${y})"><circle r="13" fill="transparent"/><circle r="12" fill="${ok ? COLS.fin : 'var(--card)'}" stroke="${COLS.fin}" stroke-width="1.2"/><g transform="scale(1.2)" fill="none" stroke="${ok ? '#06101d' : COLS.fin}" stroke-width="1.15" stroke-linecap="round" stroke-linejoin="round"><path d="${FIN_PATH}"/></g></g>`;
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
      <span class="mut" id="fin-hint" style="flex-basis:100%;font-size:13px"></span>
    </div>
    <div id="grafici"></div>
    <ul class="nota-cv lun"><li><i class="in"></i><span>Le zone colorate dietro le linee indicano quando la PdC scalda la casa (rosso) o l'acqua (blu); le righe oblique grigie, i periodi senza dati.</span></li>
      <li><i class="in"></i><span>Fascia verde nel grafico della temperatura ambiente: una finestra aperta. Piena = confermata da te; tenue con i bordi tratteggiati = da confermare (da computer, toccando l’iconcina).</span></li>
      <li><i class="in"></i><span>Tocca o passa il mouse su un grafico per leggere i valori: i grafici sono sincronizzati.</span></li>
      <li class="pc"><i class="in"></i><span>Su computer: pizzica sul trackpad per ingrandire il tempo, scorri con due dita in orizzontale per spostarti, doppio clic per tornare alla vista intera.</span></li>
      <li class="tt"><i class="in"></i><span>Su telefono: pizzica con due dita per ingrandire il tempo, trascina con un dito per spostarti, doppio tocco per tornare alla vista intera.</span></li></ul>`;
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
  const firma = d.da + ':' + d.a + ':' + d.ora + ':' + box.clientWidth + ':' + (S.zoom ? 'z' : '');
  if (box.dataset.f === firma) return;
  box.dataset.f = firma;
  const y0 = window.scrollY;
  const W = Math.max(280, box.clientWidth || 600), H = 168, tel = W < 480, Ws = tel ? W - 11 : W - 32;   // telefono: il grafico esce dal padding della card
  S.tel = tel;
  box.innerHTML = d.grafici.filter(g => g.linee.length).map(g => `
    <article class="card gr" data-g="${g.id}">
      <div class="ch"><h2>${g.titolo}</h2><div class="legg" data-l="${g.id}"></div></div>
      <div class="grw"${tel ? ' style="margin:0 -6px 0 -9px"' : ''}>${graficoLineare(g, d, Ws, H)}</div>${g.id === 'casa' && !tel ? '<div class="azioni"><button type="button" class="sec piccolo" id="fin-add" title="Segna a mano una finestra aperta">Segnala finestra</button></div>' : ''}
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
      p += (i === 0 ? 'M' + x + ' ' + y + ' ' : 'L' + x + ' ' + ultY + ' L' + x + ' ' + y + ' ');
      if (i === 0) x0 = x; ultY = y; x1 = x;
    });
    if (seg.length === 1) p += 'L' + x0 + ' ' + ultY + ' ';
    s += area ? p + 'L' + x1 + ' ' + base + ' L' + x0 + ' ' + base + ' Z ' : p;
  });
  return s;
}

let cvTesto = null;
function largTesto(t) {   // larghezza vera di un testo dei grafici (11 px, stesso font della pagina) misurata dal browser
  try {
    if (!cvTesto) { cvTesto = document.createElement('canvas').getContext('2d'); cvTesto.font = '11px ' + getComputedStyle(document.body).fontFamily; }
    return cvTesto.measureText(t).width;
  } catch { return t.length * 6.5; }
}
// colonna dei numeri dell'asse verticale, larga quanto serve. Telefono: stima (2 cifre ≈ 21 px); PC: misura vera col font della pagina,
// cosi' la prima cifra cade sulla prima lettera del titolo
// asse Y dei grafici di Efficienza: larghezza della colonna dei numeri e righe orizzontali con i valori (solo da zero in su)
const larghezzaNumeriY = (sc, tel) => colonnaNumeri(sc.tick.filter(v => v >= 0).map(v => num(v, 0)), tel);
const grigliaY = (sc, Y, L, W, R) => sc.tick.filter(v => v >= 0).map(v => `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" class="gl"/><text x="${L - 4}" y="${(Y(v) + 4).toFixed(1)}" text-anchor="end">${num(v, 0)}</text>`).join('');
function colonnaNumeri(et, tel) {
  return tel ? Math.ceil(Math.max(...et.map(t => t.length)) * 6.5) + 8 : Math.ceil(Math.max(...et.map(largTesto))) + 4;
}
function graficoLineare(g, d, W, H) {
  const doppio = g.linee.some(l => l.asse === 1), tel = W < 480, T = 8, B = 22, ph = H - T - B;
  let L = 40, R = 8, pw = W - L - R;
  const range = a => {
    let lo = Infinity, hi = -Infinity;
    g.linee.filter(l => (l.asse || 0) === a).forEach(l => l.punti.forEach(p => { if (p[1] < lo) lo = p[1]; if (p[1] > hi) hi = p[1]; }));
    return [lo, hi];
  };
  let [lo, hi] = range(0);
  if (g.id === 'circuito' || g.id === 'pot') lo = Math.min(lo, 0);
  const soglie = g.id === 'umid' ? (d.soglie_umidita || []).filter(v => hi > v - 10 && v > 0) : [];  // le linee delle soglie si vedono solo se i dati ci si avvicinano
  soglie.forEach(v => { if (v > hi) hi = v; });
  const sc = scalaNice(lo, hi, 4);
  let sc1 = null, Y1 = null;
  if (doppio) { const r = range(1); sc1 = scalaNice(Math.min(0, r[0]), r[1], 4); Y1 = v => T + ph - (v - sc1.lo) / (sc1.hi - sc1.lo) * ph; }
  {   // colonna dei numeri larga quanto serve. Telefono: stima (2 cifre ≈ 21 px, «4000» ≈ 34 px). PC: misura vera, così la prima cifra
    // cade sulla prima lettera del titolo
    const larg = sk => colonnaNumeri(sk.tick.map(v => num(v, sk.passo < 1 ? 1 : 0)), tel);
    L = larg(sc); R = doppio ? larg(sc1) : tel ? 7 : 8;
    pw = W - L - R;
  }
  const X = t => L + (t - d.da) / (d.a - d.da) * pw, Y = v => T + ph - (v - sc.lo) / (sc.hi - sc.lo) * ph;
  const tt = tickTempo(d.da, d.a, W < 480 ? 4 : 7), buco = g.id === 'pot' ? 3600 : Math.max(d.passo * 4, 1000);
  const mezzo = Math.max(d.passo, 120) / 2, colAsse1 = doppio ? COLS[(g.linee.find(l => l.asse === 1) || {}).col] : '';
  let s = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" data-l="${L}" data-pw="${pw}" data-id="${g.id}" data-t0="${T}" data-ph="${ph}" data-lo="${sc.lo}" data-hi="${sc.hi}"${doppio ? ` data-lo1="${sc1.lo}" data-hi1="${sc1.hi}"` : ''} data-buco="${buco}" data-mezzo="${g.gradini ? mezzo : 0}">`;
  // periodi senza dati: dove le linee di questo grafico si interrompono E la pompa risulta senza dati (così i grafici che hanno dati solo
  // quando il compressore lavora, come il gas, non segnano come «nessun dato» le pause normali). Righe oblique sottili, bordi = buco della linea.
  const ts = [...new Set(g.linee.flatMap(l => l.punti.map(p => p[0])))].sort((a, b) => a - b), mz = g.gradini ? mezzo : 0, buchi = [];
  if (!ts.length || ts[0] - d.da > buco) buchi.push([d.da, ts.length ? ts[0] - mz : d.a]);
  for (let k = 1; k < ts.length; k++) if (ts[k] - ts[k - 1] > buco) buchi.push([ts[k - 1] + mz, ts[k] - mz]);
  if (ts.length && d.a - ts[ts.length - 1] > buco) buchi.push([ts[ts.length - 1] + mz, d.a]);
  const senzaDati = ((d.modi || {}).segmenti || []).filter(m => m[2] === 'nodati'), vuoti = [];
  buchi.forEach(([a, b]) => senzaDati.forEach(([s0, s1]) => {
    const lo = Math.max(a, s0 - buco), hi = Math.min(b, s1 + buco);
    if (hi > lo && Math.min(b, s1) > Math.max(a, s0)) vuoti.push([lo, hi]);
  }));
  (S.vuoti = S.vuoti || {})[g.id] = vuoti;
  s += `<defs><pattern id="tr-${g.id}" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line x1="0" y1="0" x2="0" y2="8" stroke="#8793a8" stroke-opacity=".22" stroke-width="1"/></pattern></defs>`;
  s += vuoti.map(([s0, s1]) => {
    const r = `x="${X(Math.max(s0, d.da)).toFixed(1)}" y="${T}" width="${Math.max(1, X(Math.min(s1, d.a)) - X(Math.max(s0, d.da))).toFixed(1)}" height="${ph}"`;
    return `<rect ${r} fill="rgba(135,147,168,.05)"/><rect ${r} fill="url(#tr-${g.id})"/>` + [s0, s1].filter(u => u > d.da + 1 && u < d.a - 1).map(u => `<line x1="${X(u).toFixed(1)}" x2="${X(u).toFixed(1)}" y1="${T}" y2="${T + ph}" class="bordo-vuoto"/>`).join('');
  }).join('');
  s += g.id === 'casa' ? fasceRichiesta(d.richiesta || [], d.da, d.a, X, T, ph) : fasce(d.modi.segmenti, d.da, d.a, X, T, ph);
  if (g.id === 'casa') s += fasceFinestre(d.finestre || [], d.da, d.a, X, T, ph) + `<g class="fin-sel">${finSelSvg(S.finSel, d.da, d.a, X, T, ph)}</g>`;
  if (g.id === 'casa') s += fasceRichiesta(d.richiesta || [], d.da, d.a, X, T + ph - 7, 7, .9);   // striscia piena in basso: quando lo Smarther chiede caldo
  s += sc.tick.map(v => `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" class="gl"/><text x="${L - 4}" y="${(Y(v) + 4).toFixed(1)}" text-anchor="end">${num(v, sc.passo < 1 ? 1 : 0)}</text>`).join('');
  if (doppio) s += sc1.tick.map(v => `<text x="${W - R + 4}" y="${(Y1(v) + 4).toFixed(1)}" text-anchor="start" fill="${colAsse1}">${num(v, sc1.passo < 1 ? 1 : 0)}</text>`).join('');
  s += tt.tick.map(t => `<line x1="${X(t).toFixed(1)}" x2="${X(t).toFixed(1)}" y1="${T}" y2="${T + ph}" class="gv"/><text x="${X(t).toFixed(1)}" y="${H - 6}" text-anchor="middle">${etTempo(t, tt.step)}</text>`).join('');
  soglie.forEach((v, i) => { if (v >= sc.lo && v <= sc.hi) s += `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="${i ? 'var(--bad)' : 'var(--warn)'}" stroke-width="1.2" stroke-dasharray="2 4" opacity=".8"/>`; });
  g.linee.forEach(l => {
    const dash = l.tratti ? ' stroke-dasharray="5 4" opacity=".75"' : '', Yl = l.asse === 1 ? Y1 : Y;
    if (g.gradini) {
      if (l.area) s += `<path d="${percorsoGradini(l.punti, X, Yl, buco, mezzo, true, Yl(0).toFixed(1))}" fill="${COLS[l.col]}" opacity=".22" stroke="none"/>`;
      s += `<path d="${percorsoGradini(l.punti, X, Yl, buco, mezzo, false)}" fill="none" stroke="${COLS[l.col]}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"${dash}/>`;
      return;
    }
    s += `<path d="${percorso(l.punti, X, Yl, buco)}" fill="none" stroke="${COLS[l.col]}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"${dash}/>`;
    if (l.punti.length === 1) s += `<circle cx="${X(l.punti[0][0]).toFixed(1)}" cy="${Yl(l.punti[0][1]).toFixed(1)}" r="3" fill="${COLS[l.col]}"/>`;
  });
  s += g.linee.map((l, i) => `<circle class="cur-d" data-i="${i}" data-a="${l.asse || 0}" r="4.5" cx="0" cy="0" fill="${COLS[l.col]}" stroke="var(--card)" stroke-width="2" visibility="hidden"/>`).join('');
  s += `<line class="cur" x1="0" x2="0" y1="${T}" y2="${T + ph}" visibility="hidden"/>
    <g class="cur-t" visibility="hidden"><rect class="cur-bg" rx="6" height="19"/><text class="cur-tx"></text></g>
    <rect class="cattura" x="${L}" y="${T}" width="${pw}" height="${ph}" fill="transparent"/>${g.id === 'casa' ? iconeFinestre(d.finestre || [], d.da, d.a, X, L + 13, W - R - 13, T + ph - 24) : ''}</svg>`;
  return s;
}

// posizione del primo punto con tempo >= t (i punti sono in ordine di tempo; con l'elenco vuoto torna 0)
function primoDa(punti, t) {
  let lo = 0, hi = punti.length - 1;
  while (lo < hi) { const m = (lo + hi) >> 1; if (punti[m][0] < t) lo = m + 1; else hi = m; }
  return lo;
}
function valoreA(punti, t, tol) {
  if (!punti.length) return null;
  const lo = primoDa(punti, t);
  let best = punti[lo]; if (lo > 0 && Math.abs(punti[lo - 1][0] - t) < Math.abs(best[0] - t)) best = punti[lo - 1];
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
    return `<span><i style="background:${COLS[l.col]};${l.tratti ? 'opacity:.6' : ''}"></i>${l.nome} <b>${v == null ? '—' : num(v, u === 'W' || u === 'Hz' || u === '%' ? 0 : 1)}${u ? ' ' + u : ''}</b></span>`;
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
  const lo = primoDa(punti, t);
  let i = lo; if (lo > 0 && Math.abs(punti[lo - 1][0] - t) < Math.abs(punti[lo][0] - t)) i = lo - 1;
  const dist = Math.abs(punti[i][0] - t);
  if (dist <= mezzo) return punti[i][1];
  const vic = punti[i + (t > punti[i][0] ? 1 : -1)];
  return vic && Math.abs(vic[0] - punti[i][0]) <= buco ? punti[i][1] : null;
}
// etichetta del cursore (riquadro + testo): centrata su x, senza uscire dall'area del grafico
function piazzaEtichetta(tx, x, L, pw, T) {
  const txt = tx.querySelector('.cur-tx'), bg = tx.querySelector('.cur-bg');
  const w = txt.getComputedTextLength() + 16, bx = Math.max(L, Math.min(L + pw - w, x - w / 2));
  bg.setAttribute('x', bx.toFixed(1)); bg.setAttribute('y', T + 3); bg.setAttribute('width', w.toFixed(1));
  txt.setAttribute('x', (bx + 8).toFixed(1)); txt.setAttribute('y', T + 16);
}
function cursore(t) {
  const d = S.dati; if (!d || S.dpag !== 'analisi') return;
  document.querySelectorAll('#grafici svg').forEach(svg => {
    const L = +svg.dataset.l, pw = +svg.dataset.pw, x = L + (t - d.da) / (d.a - d.da) * pw;
    const c = svg.querySelector('.cur'), tx = svg.querySelector('.cur-t');
    c.setAttribute('x1', x); c.setAttribute('x2', x); c.setAttribute('visibility', 'visible');
    const g = (S.grafici || []).find(x => x.id === svg.dataset.id);
    if (g) {
      const T0 = +svg.dataset.t0, ph = +svg.dataset.ph, buco = +svg.dataset.buco, mezzo = +svg.dataset.mezzo;
      svg.querySelectorAll('.cur-d').forEach(c => {
        const pt = g.linee[+c.dataset.i].punti, v = mezzo ? valoreGradino(pt, t, buco, mezzo) : valoreInterp(pt, t, buco);
        if (v == null) { c.setAttribute('visibility', 'hidden'); return; }
        const dx = c.dataset.a === '1', lo = +svg.dataset[dx ? 'lo1' : 'lo'], hi = +svg.dataset[dx ? 'hi1' : 'hi'];
        c.setAttribute('cx', x.toFixed(1)); c.setAttribute('cy', (T0 + ph - (v - lo) / (hi - lo) * ph).toFixed(1)); c.setAttribute('visibility', 'visible');
      });
    }
    const vuoto = ((S.vuoti || {})[svg.dataset.id] || []).find(v => t >= v[0] && t < v[1]);     // sulle righe oblique: «nessun dato» + durata del buco
    const T0 = +svg.dataset.t0, txt = tx.querySelector('.cur-tx'), NS = 'http://www.w3.org/2000/svg';
    txt.textContent = '';
    [[dm(t), ''], ...(vuoto ? [[' · nessun dato' + (vuoto[1] - vuoto[0] >= 120 ? ' · ' + durata(Math.round((vuoto[1] - vuoto[0]) / 60)) : ''), 'nd']] : [])].forEach(([tt, cl]) => {
      const ts = document.createElementNS(NS, 'tspan'); if (cl) ts.setAttribute('class', cl); ts.textContent = tt; txt.appendChild(ts);
    });
    tx.setAttribute('visibility', 'visible');
    piazzaEtichetta(tx, x, L, pw, T0);
    c.setAttribute('y1', T0 + 22);
  });
  (S.grafici || []).forEach(g => legenda(g, t));
}
// Cursore dei grafici di Efficienza: come in Analisi (linea, puntini sulle linee, etichetta in alto, valori nella legenda)
const EF = {};
const curEf = (T, ph, cols = []) => cols.map(c => `<circle class="cur-d" r="4.5" fill="${c}" stroke="var(--card)" stroke-width="2" visibility="hidden"/>`).join('') +
  `<line class="cur" x1="0" x2="0" y1="${T}" y2="${T + ph}" visibility="hidden"/><g class="cur-t" visibility="hidden"><rect class="cur-bg" rx="6" height="19"/><text class="cur-tx"></text></g>`;
const vEf = (v, u, n = 1) => ` <b>${v == null ? '—' : num(v, n) + (u ? ' ' + u : '')}</b>`;
const vuotoEf = (u, n = 1) => !tipici(EF.d) ? '' : ` <b style="visibility:hidden">${n > 1 ? '0,00' : '00,0'}${u ? ' ' + u : ''}</b>`;   // segnaposto (solo con Confronta, dove la legenda e' lunga): a riposo occupa lo stesso spazio di quella coi valori, cosi' non va a capo solo al cursore
function legEf(k, i) {
  const d = EF.d, on = i != null, sp = (st, nome, v, ph) => `<span><i ${st}></i>${nome}${on ? v : ph}</span>`;
  if (k === 'en') {
    const g = on ? d.giorni[i] : {}, tp = tipici(d), t = on && tp ? tp[g.giorno] : null;   // i valori dei 4 segmenti li dice l'etichetta sul grafico: cosi' la legenda sta su una riga anche su iPhone
    return sp('style="background:var(--casa)"', nomeModo('casa'), '', '') + sp('style="background:var(--acs)"', nomeModo('acs'), '', '') + sp('style="background:var(--sbr)"', nomeModo('sbr'), '', '') + sp('style="background:#3a4558"', 'Standby', '', '') +
      (tp ? sp('class="tp"', 'Tipico', vEf(t && t.el, 'kWh'), vuotoEf('kWh')) + '<span><i class="an"></i>Sopra il normale</span>' : '');
  }
  if (k === 'cop') {
    const g = on ? d.giorni[i] : {}, t = on && tipici(d) ? tipici(d)[g.giorno] : null;
    return sp('style="background:var(--casa)"', nomeModo('casa'), vEf(g.cop_casa, '', 2), vuotoEf('', 2)) + sp('style="background:var(--acs)"', nomeModo('acs'), vEf(g.cop_acs, '', 2), vuotoEf('', 2)) +
      (tipici(d) ? sp('class="tp2"', 'Tipico', vEf(t && (t.cop_casa != null ? t.cop_casa : t.cop_acs), '', 2), vuotoEf('', 2)) : '');
  }
  const b = on ? EF.bin.bins[i] : null, f = m => b == null ? null : ((d.bins[m].find(x => x.da === b) || {}).cop);
  return sp('style="background:var(--casa)"', nomeModo('casa'), vEf(f('casa'), '', 2), vuotoEf('', 2)) + sp('style="background:var(--acs)"', nomeModo('acs'), vEf(f('acs'), '', 2), vuotoEf('', 2));
}
function cursoreEf(svg, e) {
  const k = svg.dataset.ef, c = EF[k]; if (!c || !c.xs.length) return;
  const r = svg.getBoundingClientRect(), x0 = (e.clientX - r.left) * (+svg.getAttribute('width') / r.width);
  let i = 0; c.xs.forEach((x, j) => { if (Math.abs(x - x0) < Math.abs(c.xs[i] - x0)) i = j; });
  const x = c.xs[i], ln = svg.querySelector('.cur'), tx = svg.querySelector('.cur-t'), txt = tx.querySelector('.cur-tx');
  ln.setAttribute('x1', x); ln.setAttribute('x2', x); ln.setAttribute('y1', c.T + 22); ln.setAttribute('visibility', 'visible');
  const ys = c.dots ? c.dots(i) : [];
  svg.querySelectorAll('.cur-d').forEach((p, j) => {
    if (ys[j] == null) { p.setAttribute('visibility', 'hidden'); return; }
    p.setAttribute('cx', x.toFixed(1)); p.setAttribute('cy', ys[j].toFixed(1)); p.setAttribute('visibility', 'visible');
  });
  svg.querySelectorAll('.vt[data-i]').forEach(t => t.setAttribute('visibility', +t.dataset.i === i ? 'hidden' : 'visible'));   // il numero sopra la barra sparirebbe sotto l'etichetta
  const et = c.seg ? c.seg(i, (e.clientY - r.top) * (+svg.getAttribute('height') / r.height)) : c.lab[i];
  if (et == null) tx.setAttribute('visibility', 'hidden');
  else { txt.textContent = et; tx.setAttribute('visibility', 'visible'); }
  ln.setAttribute('y1', et == null ? c.T : c.T + 22);
  if (et != null) piazzaEtichetta(tx, x, c.L, c.pw, c.T);
  const lg = document.getElementById('lg-' + k); if (lg) lg.innerHTML = legEf(k, i);
}
function togliCursoreEf() {
  document.querySelectorAll('#eff .cur, #eff .cur-t, #eff .cur-d').forEach(e => e.setAttribute('visibility', 'hidden'));
  document.querySelectorAll('#eff .vt[data-i]').forEach(t => t.setAttribute('visibility', 'visible'));
  if (EF.d) ['en', 'cop', 'bin'].forEach(k => { const lg = document.getElementById('lg-' + k); if (lg) lg.innerHTML = legEf(k, null); });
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
  const r = svg.getBoundingClientRect(), L = +svg.dataset.l, pw = +svg.dataset.pw;
  const f = Math.max(0, Math.min(1, (e.clientX - r.left - L) / pw));
  cursore(d.da + f * (d.a - d.da)); return true;
}


// ---------- spostarsi indietro nel tempo col mouse (6h / 24h): si trascina un grafico, al rilascio si caricano le ore di quel periodo ----------
let sposta = null;
function spostaGiu(e) {
  if (e.pointerType !== 'mouse' || e.button !== 0 || S.pagina !== 'analisi' || !S.dati || S.range === 'custom' || S.zoom || S.finScegli) return;
  const el = e.target.closest && e.target.closest('#grafici, #tlw'); if (!el) return;
  const svg = document.querySelector('#grafici svg'), pw = el.id === 'tlw' || !svg ? el.getBoundingClientRect().width : +svg.dataset.pw;
  sposta = {x0: e.clientX, dx: 0, on: false, sec: (S.dati.a - S.dati.da) / Math.max(1, pw)};
}
function spostaMuovi(e) {
  if (!sposta) return false;
  if (!(e.buttons & 1)) { spostaSu(); return false; }   // tasto rilasciato fuori dalla finestra: si chiude qui
  const dx = e.clientX - sposta.x0;
  if (!sposta.on && Math.abs(dx) < 6) return false;
  if (!sposta.on) { sposta.on = true; togliCursore(); const t = $('#tip'); if (t) t.hidden = true; document.body.style.userSelect = 'none'; }
  sposta.dx = dx; document.querySelectorAll('#grafici svg, #tlw').forEach(x => { x.style.transform = `translateX(${dx}px)`; x.style.opacity = '.55'; });
  return true;
}
function spostaSu() {
  if (!sposta) return;
  const s = sposta; sposta = null;
  document.querySelectorAll('#grafici svg, #tlw').forEach(x => { x.style.transform = x.style.opacity = ''; }); document.body.style.userSelect = '';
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
function fraz(el, x) {
  const svg = document.querySelector('#grafici svg');
  if (el.id === 'tlw' || !svg) { const r = el.getBoundingClientRect(); return (x - r.left) / r.width; }
  const r = svg.getBoundingClientRect(), L = +svg.dataset.l, pw = +svg.dataset.pw;
  return (x - r.left - L) / pw;
}
function zoomaGiu(e) {
  if (e.pointerType !== 'touch' || S.pagina !== 'analisi' || !S.dati) return;
  const el = e.target.closest && e.target.closest('#grafici, #tlw'); if (!el) return;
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
function impostaZoom(span, tc, f) {
  S.zoom = calcolaZoom(span, tc, f).zoom;
  if (!zoomaMuovi.rid) zoomaMuovi.rid = requestAnimationFrame(() => { zoomaMuovi.rid = 0; disegna(); });
}
function zoomaMuovi(e) {
  const p = dita.get(e.pointerId); if (!p) return false;
  p.x = e.clientX; p.y = e.clientY;
  if (!pizzico && dita.size === 1 && S.zoom && !mossoPizzico) {   // con lo zoom attivo, un dito che scorre in orizzontale sposta la finestra di tempo
    if (!trascina) {
      if (Math.abs(p.x - p.x0) < 8 || Math.abs(p.x - p.x0) < Math.abs(p.y - p.y0)) return false;
      trascina = {da: S.zoom.da, span: S.zoom.a - S.zoom.da, x0: p.x0};
      try { p.el.setPointerCapture(e.pointerId); } catch { /* dito gia' alzato */ }
      togliCursore(); tocco = null;
    }
    const o = S.dati.pieno || S.dati;
    const da = Math.min(o.a - trascina.span, Math.max(o.da, trascina.da + (fraz(p.el, trascina.x0) - fraz(p.el, p.x)) * trascina.span));
    S.zoom = {da: Math.round(da), a: Math.round(da + trascina.span)};
    if (!zoomaMuovi.rid) zoomaMuovi.rid = requestAnimationFrame(() => { zoomaMuovi.rid = 0; disegna(); });
    return true;
  }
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
const anteprimaZoom = s => document.querySelectorAll('#grafici .grw, #tl').forEach(x => { x.style.transformOrigin = gesto ? `${gesto.f * 100}% 50%` : ''; x.style.transform = s == null ? '' : `scaleX(${s})`; });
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
    if (g.fin) { S.zoom = g.fin.zoom; if (!zoomaMuovi.rid) zoomaMuovi.rid = requestAnimationFrame(() => { zoomaMuovi.rid = 0; disegna(); }); }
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
  tab.innerHTML = `<nav class="sub-tabs" aria-label="Sezioni">${TAB_IMP.map(([k, t]) => `<a href="#/impostazioni${k ? '/' + k : ''}" class="${k === cur ? 'on' : ''}">${t}</a>`).join('')}</nav>`;
  const reg = cur === 'registro';
  const att = tab.querySelector('a.on'); if (att && att.scrollIntoView) att.scrollIntoView({inline: 'center', block: 'nearest'});
  $('#imp').hidden = reg; $('#reg').hidden = !reg;
  document.querySelectorAll('#imp .imp-tab').forEach(g => { g.hidden = g.dataset.t !== (cur || 'stato'); });
  if (reg) caricaRegistro();
}
async function caricaRegistro() {
  const box = $('#reg'); if (!box) return;
  try {
    const r = await leggiJson('/api/registro?righe=150'); if (!r) return;
    S.reg = await r.json(); disegnaRegistro();
  } catch { box.innerHTML = '<article class="card"><div class="vuoto">Non riesco a leggere il registro: il pannello non risponde.</div></article>'; }
}
const pesoTxt = b => b >= 1e6 ? num(b / 1e6, 1) + ' MB' : num(b / 1e3, 0) + ' KB';
const righeRegistro = d => d.righe.filter(r => !S.solo || ['WARNING', 'ERROR', 'CRITICAL'].includes(r.livello));   // con «Solo avvisi ed errori» spuntato
function disegnaRegistro() {
  const box = $('#reg'), d = S.reg; if (!box || !d) return;
  const righe = righeRegistro(d);
  const dove = d.backup_bucket ? `nel bucket${d.backup_copie ? ` · ${d.backup_copie} in attesa` : ''}` : `${d.backup_copie} copie`;
  const bk = !d.backup_attivo ? 'spento' : (d.backup_ts ? `${esc(dataLunga(d.backup_ts))} · ${dove}` : 'ancora nessuno')
    + (d.backup_errore ? ` · <b>NON riuscito ${esc(dataLunga(d.backup_errore))}</b>` : '');
  const sc = box.querySelector('.reg-log'), inFondo = !sc || sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 24;
  box.innerHTML = `<article class="card"><div class="ch"><h2>Registro del pannello</h2>
      <div class="azioni-t"><button type="button" class="sec" id="reg-agg">Aggiorna</button><button type="button" class="sec" id="reg-copia">Copia</button></div></div>
    <div class="righe">
      ${riga('Versione', esc(d.versione) + ` <small class="mut">· acceso da ${daQuanto(d.avviato)}</small>`)}
      ${riga('Database', pesoTxt(d.db_byte))}
      ${riga('File del registro', pesoTxt(d.log_byte))}
      ${riga('Ultimo backup', bk)}
    </div>
    <label class="reg-filtro"><input type="checkbox" id="reg-solo" ${S.solo ? 'checked' : ''}> Solo avvisi ed errori</label>
    <div class="reg-log" tabindex="0">${righe.length ? righe.map(r => `<div class="rl ${esc(r.livello)}">${esc(r.testo)}</div>`).join('') : '<div class="vuoto">Nessuna riga da mostrare.</div>'}</div>
    <p class="nota f" style="margin:8px 0 0">Ultime ${d.righe.length} righe di <code>pdc_pannello.log</code>. I token e le password vengono nascosti, ma controlla comunque prima di incollare il testo in giro.</p></article>`;
  const n = box.querySelector('.reg-log'); if (n && inFondo) n.scrollTop = n.scrollHeight;
}
document.addEventListener('click', async e => {
  const t = e.target; if (!t.closest) return;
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
const NUV_PIOGGIA = '<path class="mt-n" transform="translate(5 1) scale(.8)" ' + NUV + '<path class="mt-p" d="M14.4 24.4l-1.2 2.6M19 24.4l-1.2 2.6M23.6 24.4l-1.2 2.6"/>';
const MT = {
  nuvola: '<path class="mt-n" ' + NUV,
  nuvolaP: '<path class="mt-n" transform="translate(6.5 7.5) scale(.72)" ' + NUV,
  nuvolaAlta: '<path class="mt-n" transform="translate(0 -3)" ' + NUV,
  sole: (cx, cy, r, ray) => `<circle class="mt-s" cx="${cx}" cy="${cy}" r="${r}"/>` + [0, 45, 90, 135, 180, 225, 270, 315].map(a => {
    const t = a * Math.PI / 180, c = Math.cos(t), n = Math.sin(t);
    return `<path class="mt-s" d="M${(cx + c * (r + 2.6)).toFixed(1)} ${(cy + n * (r + 2.6)).toFixed(1)}L${(cx + c * (r + 2.6 + ray)).toFixed(1)} ${(cy + n * (r + 2.6 + ray)).toFixed(1)}"/>`;
  }).join(''),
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
  neve: MT.nuvolaAlta + '<path class="mt-v" d="M12 26.5v.01M16.5 28.5v.01M21 26.5v.01"/>',
  nebbia: '<path class="mt-n" d="M7 11h14M5 16h20M9 21h16M7 26h10"/>',
};
const iconaMeteo = (nome, px) => `<svg class="mt-i" viewBox="0 0 32 32" width="${px}" height="${px}" fill="none" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONE_METEO[nome] || ICONE_METEO.nuvola}</svg>`;

// Versione corta della frase per la scheda (nel pannello c'e' quella completa): niente «pioggia» (c'e' l'icona) e niente «possibile»
// (lo dice il colore: arancio = possibile, azzurro = certa)
function meteoBreve(m) {
  if (m.livello !== 'certa' && m.livello !== 'possibile') return '';
  return (m.testo || '').replace(/^(possibile )?pioggia\s*/, '').replace('per il resto della giornata', 'tutto il giorno').replace(/^(\d+)–(\d+)$/, 'dalle $1 alle $2');
}
const gradi = v => v == null ? '—' : Math.round(v) + '°';     // gradi interi del meteo
function meteoRiga(m) {
  const el = document.getElementById('e-mt');
  if (!el) return;
  if (!m) { el.hidden = true; chiudiMeteo(); return; }
  el.hidden = false;
  const breve = meteoBreve(m).replace(/(\d)–(\d)/g, '$1⁠–⁠$2');
  el.title = m.testo ? m.testo.charAt(0).toUpperCase() + m.testo.slice(1) : '';
  html('e-mt', iconaMeteo(m.icona, 26) + `<b class="mt-g">${gradi(m.tmin)}–${gradi(m.tmax)}</b>` +
    (breve ? `<span class="mt-pi ${m.livello}">${esc(breve)}</span>` : ''));
  if (S.meteoAperto) disegnaPannelloMeteo(m);
}
function pannelloMeteoHtml(m) {
  const righe = (m.ore || []).map(o => {
    const mm = o.mm > 0 ? (o.mm < 0.1 ? '<0,1' : o.mm.toFixed(1).replace('.', ',')) + ' mm' : '';
    const pioggia = o.p === 'certa' ? (mm || 'pioggia') : o.p === 'possibile' ? 'possibile' + (mm ? ' · ' + mm : '') : 'asciutto';
    return `<div class="mt-r ${o.p || 'nessuna'}">${iconaMeteo(o.i || 'nuvola', 20)}<span class="mt-h">${String(o.h).padStart(2, '0')}:00</span><b>${gradi(o.t)}</b><span class="mt-mm">${pioggia}</span></div>`;
  }).join('');
  const NOMI = {italia_meteo_arpae_icon_2i: 'ICON-2I', ecmwf_ifs025: 'ECMWF'};
  const mod = (m.modelli_nomi || []).map(n => NOMI[n] || n).join(' + ');
  const agg = m.agg ? hhmm(m.agg) : '';
  return `<div class="eti">${esc(m.giorno)} · ogni 3 ore</div>${righe || '<div class="mt-r"><span class="mt-h">Nessun dettaglio orario</span></div>'}` +
    `<div class="mt-fo"><span>${esc(mod)}${agg ? ' · agg. ' + agg : ''}</span><span>Dati: <a href="https://open-meteo.com/" target="_blank" rel="noopener">Open-Meteo</a> (CC BY 4.0)</span></div>`;
}
// Pannello sospeso (fuori dalla scheda, cosi' non la allunga): si chiude toccando fuori, con Esc o scorrendo la pagina.
function disegnaPannelloMeteo(m) {
  let p = document.getElementById('mt-pan');
  if (!p) { p = document.createElement('div'); p.id = 'mt-pan'; p.className = 'mt-pan'; document.body.appendChild(p); }
  p.innerHTML = pannelloMeteoHtml(m);
  const ref = document.getElementById('e-mt'); if (!ref) return;
  const r = ref.closest('article').getBoundingClientRect(), w = Math.min(290, window.innerWidth - 20);
  p.style.width = w + 'px';
  p.style.left = Math.max(10, Math.min(window.innerWidth - w - 10, r.left + r.width / 2 - w / 2)) + 'px';
  const h = p.offsetHeight, sotto = r.bottom + 8;
  p.style.top = (sotto + h > window.innerHeight - 90 && r.top - h - 8 > 10 ? r.top - h - 8 : Math.max(10, sotto)) + 'px';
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
function finPannello(ic) {
  const f = ((S.dati || {}).finestre || [])[+ic.dataset.fin]; if (!f) return;
  const inf = (S.dati || {}).finestre_info || {};
  const ok = f.stato === 'si', righe = (e, v) => `<div class="riga"><span>${e}</span><b>${v}</b></div>`;
  const p = document.createElement('div'); p.id = 'fin-pan'; p.className = 'mt-pan';
  p.innerHTML = `<div class="eti">${ok ? 'Finestra aperta' : 'Possibile finestra aperta'}</div>
    ${righe('Orario', `${hhmm(f.da)}–${hhmm(f.a)}`)}
    ${f.calo != null ? righe('Calo di temperatura', `−${num(f.calo, 1)} °C`) : ''}
    ${f.ah != null ? righe('Umidità assoluta', `${Math.abs(f.ah) < 0.05 ? '' : f.ah > 0 ? '+' : '−'}${num(Math.abs(f.ah), 1)} g/m³`) : ''}
    <div class="riga rg-az"><span>${ok ? (f.manuale ? 'Segnalata da te.' : 'Confermata da te.') : 'Era una finestra aperta?'}</span>
      <div class="azioni-t" id="fin-az">${ok ? `<button type="button" class="sec" data-az="annulla">${f.manuale ? 'Elimina' : 'Togli la conferma'}</button>`
        : '<button type="button" class="sec" data-az="si">Sì</button><button type="button" class="sec" data-az="no">No</button>'}</div></div>
    <div class="mt-fo">${inf.tarato ? `Soglie tarate su ${inf.n} risposte.` : `Risposte date: ${inf.risposte || 0}<br>Per tarare servono 2 «sì» e 2 «no».`}</div>`;
  document.body.appendChild(p);
  const r = ic.getBoundingClientRect(), w = Math.min(280, window.innerWidth - 20); p.style.width = w + 'px';
  p.style.left = Math.max(10, Math.min(window.innerWidth - w - 10, r.left + r.width / 2 - w / 2)) + 'px';
  const h = p.offsetHeight, sotto = window.innerHeight - 70;      // 70: la barra in basso del telefono
  p.style.top = Math.max(10, r.bottom + 8 + h > sotto ? r.top - h - 8 : r.bottom + 8) + 'px';
  p.addEventListener('click', async ev => {
    const az = ev.target.dataset && ev.target.dataset.az; if (!az) return;
    const via = az === 'annulla' ? await finInvia('/api/finestre/annulla', {da: f.da})
      : await finInvia('/api/finestre/giudica', {da: f.da, a: f.a, calo: f.calo, ah: f.ah, stato: az});
    p.remove();
    if (via) { finRidisegna(); toast(az === 'si' ? 'Segnata come finestra aperta.' : az === 'no' ? 'Ok, non era una finestra.' : 'Fatto.'); }
  });
}
document.addEventListener('click', ev => {
  const t = ev.target, vecchio = document.getElementById('fin-pan'), ic = t.closest && t.closest('[data-fin]');
  if (t.id === 'fin-add') {
    const b = $('#fin-man'), a = ora();
    $('#fin-da').value = loc(a - 3600); $('#fin-a').value = loc(a); b.hidden = !b.hidden;
    if (b.hidden) finScegliChiudi(); else { S.finSel = null; S.finScegli = 1; document.body.classList.add('fin-scegli'); finHint(); b.scrollIntoView({block: 'center', behavior: 'smooth'}); }
    return;
  }
  if (t.id === 'fin-ok') {
    const da = new Date($('#fin-da').value).getTime() / 1000, a = new Date($('#fin-a').value).getTime() / 1000;
    if (!isFinite(da) || !isFinite(a) || a <= da || a - da > 86400) { toast('Controlla le date: "A" deve venire dopo "Da" (al massimo 24 ore).', true); return; }
    finInvia('/api/finestre/manuale', {da: Math.floor(da), a: Math.floor(a)}).then(v => { if (v) { $('#fin-man').hidden = true; finScegliChiudi(); finRidisegna(); toast('Finestra segnata.'); } });
    return;
  }
  const sv = S.finScegli && !ic && t.closest && t.closest('#grafici svg[data-id="casa"]'), d = S.dati;
  if (sv && d && S.dpag === 'analisi') {      // un clic sul grafico: prima l'inizio, poi la fine (se vengono al contrario si scambiano)
    const r = sv.getBoundingClientRect(), L = +sv.dataset.l, pw = +sv.dataset.pw, f = Math.max(0, Math.min(1, (ev.clientX - r.left - L) / pw));
    const tt = Math.round((d.da + f * (d.a - d.da)) / 60) * 60;
    if (S.finScegli === 1) { S.finSel = [tt, tt]; S.finScegli = 2; } else { S.finSel = [Math.min(S.finSel[0], tt), Math.max(S.finSel[0], tt)]; S.finScegli = 1; }
    $('#fin-da').value = loc(S.finSel[0]); $('#fin-a').value = loc(S.finSel[1]); finSelAgg(); finHint(); return;
  }
  if (vecchio && !(t.closest && t.closest('#fin-pan')) && !ic) vecchio.remove();
  if (ic) { if (vecchio) vecchio.remove(); finPannello(ic); }
});
document.addEventListener('change', ev => {
  if (!S.finScegli || (ev.target.id !== 'fin-da' && ev.target.id !== 'fin-a')) return;
  const da = new Date($('#fin-da').value).getTime() / 1000, a = new Date($('#fin-a').value).getTime() / 1000;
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
const CL_BREVE = [
  ['server', 'Il pannello su un server', 'Non serve più un PC acceso in casa: gira su un server Linux, senza tunnel Cloudflare, e le regolazioni della pompa si cambiano solo dal tunnel SSH.'],
  ['webhook', 'Smarther in tempo reale', 'Netatmo avvisa il pannello appena lo Smarther cambia: i valori arrivano in circa un secondo e le letture a vuoto spariscono.'],
  ['fin', 'Finestre aperte', 'Analisi: il pannello riconosce da solo i cali da finestra aperta, li segna con una fascia verde e impara dalle tue conferme.'],
  ['reg', 'Regolazioni della pompa', 'Dispositivi → Regolazioni: cambi gli FSV, l’acqua calda e il modo della pompa, solo dal tunnel SSH, con lucchetto e conferma.'],
];
const CL_IC = {server: '☁', euro: '€', refresh: '↻', ora: '◷', tipici: '≈', avviso: '!', sbr: '❄', login: '🔑', plugin: '🧩', reg: '✎', boost: '⚡', indietro: '⇤', fin: '▣', webhook: '⇄'};
const CHANGELOG = [
  {v: '0.30.8', quando: '19 dicembre 2026', titolo: 'Meno vuoto sotto gli avvisi', righe: [
    ['s', 'Riquadro in fondo a una scheda', 'Lo spazio sotto è dimezzato; nei riquadri di modifica niente più vuoto doppio.'],
  ]},
  {v: '0.30.6', quando: '19 dicembre 2026', titolo: 'Avvisi tutti uguali', righe: [
    ['s', 'Riquadro per i problemi', 'Avvisi ed errori con un testo hanno ora lo stesso riquadro in tutto il pannello: titolo colorato e motivo sotto, senza ripetere il nome. Le frasi finiscono col punto.'],
  ]},
  {v: '0.30.6', quando: '19 dicembre 2026', titolo: 'Avvisi del refresh più corti', righe: [
    ['s', 'Compressore e circuito', 'Gli avvisi del refresh sono più corti e, se vanno a capo, si dividono in righe equilibrate col pallino sulla prima.'],
  ]},
  {v: '0.30.5', quando: '19 dicembre 2026', titolo: 'Nomi interi su computer', righe: [
    ['s', 'Riquadro «Per» sul telefono', 'In «Compressore e circuito», «Riscaldamento + acqua calda» usciva dalla casella: ora sta su una riga sua.'],
    ['s', 'Legende e riepiloghi', 'Su computer i nomi sono scritti per intero (Riscaldamento, Acqua calda, Sbrinamento); sul telefono restano corti.'],
  ]},
  {v: '0.30.4', quando: '19 dicembre 2026', titolo: 'Sbrinamenti brevi sulla barra', righe: [
    ['s', 'Modo di funzionamento', 'Uno sbrinamento corto non compariva sulla barra: ora è disegnato in giallo con i suoi orari veri. Energia e COP si calcolano come prima.'],
  ]},
  {v: '0.30.3', quando: '17 dicembre 2026', titolo: 'Legenda dei modi su una riga', righe: [
    ['s', 'Zoom da trackpad molto più veloce', 'In Safari il pizzico faceva un solo scatto minuscolo a ogni gesto, perché il grafico veniva ridisegnato a metà del gesto. Ora durante il pizzico il grafico si ingrandisce in anteprima e il ridisegno vero arriva a fine gesto.'],
    ['s', 'Legenda sotto la barra', 'Nomi corti, e «Sbrinamento» e «Nessun dato» compaiono solo se nel periodo ci sono davvero: sull’iPhone la legenda sta su una riga.'],
  ]},
  {v: '0.30.2', quando: '17 dicembre 2026', titolo: 'Legende su una riga', righe: [
    ['s', 'Legende più corte sul telefono', 'Con la voce «Sbrin.» la legenda dei consumi e il riepilogo dei modi di funzionamento andavano a capo sull’iPhone: ora la legenda mostra solo i colori (i valori sono nell’etichetta toccando il grafico) e il riepilogo usa nomi corti.'],
  ]},
  {v: '0.30.1', quando: '17 dicembre 2026', titolo: 'Zoom col trackpad e sbrinamento', righe: [
    ['n', 'Sbrinamento come modalità', 'Nella barra del tempo lo sbrinamento ha il suo colore (giallo) e la sua energia è una voce a parte: esce dal riscaldamento e dal COP, il totale non cambia. Anche nel CSV, nel costo diviso e nei grafici dei consumi.'],
    ['n', 'Zoom sui grafici da Mac', 'In Analisi pizzica sul trackpad per ingrandire il tempo, scorri con due dita in orizzontale per spostarti, doppio clic per tornare alla vista intera.'],
  ]},
  {v: '0.30.0', quando: '13 dicembre 2026', titolo: 'Il diario dell’ESP32', righe: [
    ['n', 'Diario dettagliato', 'Con la fonte ESP32 il Registro racconta tutto ciò che di strano arriva: dati recuperati, buchi, righe scartate, riavvii, memoria e Wi-Fi. Si spegne dalle impostazioni della fonte.'],
    ['n', 'Dati persi in vista', 'Se la memoria dell’ESP32 si riempie e sovrascrive i dati più vecchi, il Registro lo scrive sempre.'],
    ['s', 'Valori vecchi ripetuti', 'Dopo un’interruzione un valore superato poteva restare sullo schermo: ora l’ESP32 manda tutto in ordine di tempo.'],
    ['m', 'Registro più corto', 'Tolta la riga oraria con le letture riuscite, fallite e i valori cambiati di ogni fonte. Guasti, ripristini e dati che smettono di arrivare si scrivono come prima.'],
  ]},
  {v: '0.29.2', quando: '12 dicembre 2026', titolo: 'Con l’ESP32 si salva tutto', righe: [
    ['n', 'Storico completo', 'Con la fonte ESP32 ora si salvano anche pressioni, temperature del compressore, ventilatore, corrente, resistenze e gli altri valori letti dalla pompa. Non hanno ancora un grafico.'],
  ]},
  {v: '0.29.1', quando: '12 dicembre 2026', titolo: 'Torna il viola', righe: [
    ['s', 'Scheda Casa', 'Con la 0.29.0 la barra viola in alto era sparita e il grafico era diventato bianco.'],
  ]},
  {v: '0.29.0', quando: '12 dicembre 2026', titolo: 'Pronto per l’ESP32', righe: [
    ['n', 'Fonte ESP32 completata', 'Legge anche numero di serie, versioni software e scambiatore interno dal bus della pompa. I dati fissi già letti restano visibili dopo il cambio di fonte, con scritto da dove vengono. Manca solo la prova con l’apparecchio vero.'],
    ['m', 'Strumenti di ogni fonte', 'I comandi di diagnostica che valgono per una sola fonte stanno nella sua cartella; «pdc_strumenti.py» si costruisce insieme al pannello.'],
    ['s', 'Analisi dei dati', 'Il comando «analisi» torna a calcolare efficienza e bollitore (con la 0.28.0 quelle parti davano errore).'],
    ['m', 'Ricircolo nelle impostazioni', 'Le fasce a ricircolo spento non sono più scritte nel programma: si mettono in config.json → bollitore. Senza, quel calcolo si salta.'],
    ['m', 'Registro più pulito', 'Un guasto che si ripete viene scritto una volta sola, non a ogni tentativo.'],
    ['m', 'Date nei nomi dei file', 'Esportazioni e analisi con giorno-mese-anno.'],
  ]},
  {v: '0.28.0', quando: '12 dicembre 2026', titolo: 'La fonte dei dati si sceglie', righe: [
    ['n', 'Fonti dei dati separate', 'Tutto ciò che dipende da dove arrivano i dati della pompa (lettura, comandi, impostazioni, avvisi, tempi) sta in una cartella a parte, una per fonte. Si sceglie con «fonte» nelle impostazioni generali di config.json. Per ora la fonte completa è SmartThings, e con quella il pannello si comporta come prima.'],
    ['n', 'Dato vero al posto della stima', 'Quando la fonte manda il calore prodotto, la mandata obiettivo o un contatore elettrico fitto, il pannello usa quelli; dove mancano continua a stimarli.'],
    ['n', 'Salute della fonte nel Registro', 'Una riga all’ora con letture riuscite, fallite e valori cambiati; una riga quando un dato smette di arrivare e quando torna.'],
  ]},
  {v: '0.27.2', quando: '9 dicembre 2026', titolo: 'Avvisi più leggibili', righe: [
    ['m', 'Avvisi della Dashboard', 'Ogni avviso ha un titolo corto in grassetto (per esempio «Pompa di calore offline»), la spiegazione in grigio sotto e l’ora a destra. Barretta colorata, icona col «!» e sfondo rosso o giallo più marcati ma meno «urlati» di prima. Testi in italiano corretto.'],
  ]},
  {v: '0.27.1', quando: '26 novembre 2026', titolo: 'Registro più chiaro', righe: [
    ['m', 'Backup più piccoli, anche nel cloud', 'Il backup notturno è un solo pacchetto .tar.xz (database, impostazioni, plugin e loghi), grande circa un decimo del database. Si può indicare un bucket (con rclone): il pacchetto va lì, il primo del mese anche in «mensili», e la copia sul disco si cancella; se non riesce resta e si riprova. Registro e pagina Registro dicono dove è finito o perché non è riuscito. Anche le copie fatte prima di un reset o di un ripristino sono compresse. Le copie .db di prima non si ripristinano più da qui (28 novembre).'],
    ['s', 'Finto «Riposo» nella barra', 'Quando la pompa passava dall’acqua calda al riscaldamento, il pannello poteva scartare un dato buono del compressore e mostrare 5 minuti di riposo mai avvenuti. Corretto anche nei giorni passati (28 novembre).'],
    ['m', 'Righe di avvio', 'Via il blocco senza data con «localhost»: l’avvio finisce con una sola riga, «Pannello pronto», con l’indirizzo pubblico (o quello locale se non c’è). I plugin avviati stanno in una riga sola.'],
    ['s', 'Iscrizione ai webhook', 'All’avvio il registro dice anche quando l’iscrizione a Netatmo c’è già («iscrizione già presente»): prima scriveva qualcosa solo quando doveva iscriversi.'],
  ]},
  {v: '0.27.0', quando: '26 novembre 2026', titolo: 'Versione per il server', righe: [
    ['m', 'Niente più tunnel Cloudflare', 'Il pannello gira su un server dietro un reverse proxy: tolti la procedura guidata, i comandi del tunnel e il programma cloudflared.'],
    ['m', 'IP e MAC scritti a mano', 'Il server non è nella rete di casa: il MAC non si cerca più, si scrive in Impostazioni → Dispositivi accanto all’IP.'],
    ['n', 'Login del reverse proxy', 'Se il proxy ha già controllato il tuo accesso (riga «chiave_proxy» di config.json), il pannello non ti richiede la sua password; i comandi di casa restano chiusi.'],
    ['m', 'Indirizzo pubblico', 'Webhook Netatmo e indirizzi dei plugin usano la riga «indirizzo_pubblico» di config.json (sezione generale).'],
    ['m', 'Testi per il server', 'Gli avvisi dicono «tunnel SSH» invece di «rete di casa», e per il riavvio indicano RunWisp.'],
    ['s', 'Spegnimento pulito su Linux', 'Quando il sistema ferma il pannello (Stop), si chiude come con Ctrl+C: ferma raccolta e plugin e lo scrive nel registro.'],
    ['s', 'Indirizzi dei plugin', 'In Integrazioni, dopo qualche secondo, gli indirizzi non diventano più quelli del browser (per esempio «localhost»): resta quello pubblico.'],
    ['m', 'Meteo da impostare', 'Nelle installazioni nuove le coordinate del meteo partono vuote: si scrivono in config.json (sezione meteo). Chi le ha già non nota niente.'],
    ['s', 'File per le analisi', 'Il file del comando «analisi» non contiene più il numero di serie della pompa né gli identificativi Netatmo di casa e stanza.'],
  ]},
  {v: '0.26.2', quando: '26 novembre 2026', titolo: 'Aggiornamenti senza aprire la pagina', righe: [
    ['m', 'Aggiornamento a caldo da script', 'Su Linux lo script che pubblica i file nuovi può chiedere al pannello di applicarli a caldo e ricaricare i plugin, senza login e senza aprire la pagina; l’esito finisce nel registro. Su Windows non cambia niente.'],
  ]},
  {v: '0.26.1', quando: '19 novembre 2026', titolo: 'Riprese del riscaldamento', righe: [
    ['s', 'Riscaldamento dopo l’acqua calda', 'Quando l’acqua calda parte a compressore acceso e, finita, il riscaldamento riprende senza che la pompa si sia fermata, quel secondo tratto non è più contato come un avvio nuovo: in Efficienza il numero di cicli, la durata media e i cicli brevi lo uniscono al riscaldamento di prima, e l’avviso «Cicli troppo brevi» non scatta più per queste riprese.'],
    ['s', 'Tooltip del grafico Modo di funzionamento', 'Passando sul riscaldamento che riprende dopo l’acqua calda, il tooltip mostra l’inizio del primo tratto, la fine dell’ultimo e la durata totale del riscaldamento, invece del solo secondo tratto.'],
    ['s', 'Scheda «Ultimo ciclo» a pompa ferma', 'Mostra l’intera corsa del compressore, dall’accensione allo spegnimento: se in mezzo c’è stata l’acqua calda, orario, durata ed energia sono quelli di tutta la corsa e il tipo diventa «Riscaldamento + acqua calda». Prima compariva solo l’ultimo tratto.'],
  ]},
  {v: '0.26.0', quando: '13 novembre 2026', titolo: 'Webhook Netatmo', righe: [
    ['n', 'Webhook Netatmo', 'Con il tunnel Cloudflare collegato, il pannello si fa avvisare da Netatmo appena lo Smarther cambia (temperatura, setpoint, caldaia): i valori arrivano dopo circa un secondo e lo Smarther si legge davvero solo ogni 15 minuti. Se il tunnel è spento, la registrazione salta o i dati non tornano, legge a intervalli come prima. Si spegne in Impostazioni → Netatmo. Non salviamo più «finestra aperta» e «richiesta di calore in %», che i webhook non portano e che non servivano. Nella pagina Dispositivi, scheda Termostato, una riga dice se sono attivi e perché no.'],
  ]},
  {v: '0.25.9', quando: '13 novembre 2026', titolo: 'Telegram, COP e radiazione solare', righe: [
    ['n', 'Messaggio «Puoi chiudere»', 'Quando dopo una finestra aperta nella Dashboard compare «Puoi chiudere», ti arriva anche un messaggio Telegram, con suoneria, una sola volta per apertura. Lo spegni o ne cambi il testo dalle impostazioni, in «Quando avvisarti».'],   // VENT
    ['n', 'Tilde sul COP', 'Quando il salto tra mandata e ritorno è piccolo (sotto i 5 °C) il COP si legge a gradini di 1 °C e può sbagliare fino al 20%: in Efficienza, nel grafico giornaliero e nel riepilogo Telegram il numero ha una «~» davanti. Con acqua calda e curva alta non compare.'],
    ['m', 'Sole dalla stazione', 'La radiazione solare ora è quella misurata dalla stazione meteo vicina, ogni 10 minuti, e non più la stima di Open-Meteo del giorno dopo. Si salva col nome «esterna.radsolare»: al primo avvio i giorni già salvati, anche quelli di Open-Meteo, passano al nome nuovo e lo storico resta in un unico campo. Non cambia niente di visibile: serve alle analisi.'],
    ['m', 'Impostazioni → Collegamenti', 'La sezione della stazione meteo ora dice che legge umidità e sole, non solo l’umidità.'],
    ['m', 'Due clic sul grafico', 'Premendo «Segnala finestra» ora basta cliccare sul grafico Temperatura ambiente l’inizio e poi la fine: una fascia verde mostra cosa stai segnando e i campi Da e A si riempiono da soli. A mano si può ancora correggere.'],
  ]},
  {v: '0.25.8', quando: '12 novembre 2026', titolo: 'Target della mandata', righe: [
    ['s', 'Target del riscaldamento giusto', 'Il «Target» della scheda Riscaldamento era sempre 25°: è il setpoint della modalità a temperatura fissa, che la pompa non usa. Ora è la mandata che chiede la curva climatica alla temperatura esterna di adesso.'],
    ['s', 'Linea «Target mandata» in Analisi', 'Da adesso la linea tratteggiata segue la curva climatica, con i valori FSV di quel momento: se cambi la curva si vede un gradino. I giorni già registrati restano com’erano (25° fissi).'],
  ]},
  {v: '0.25.7', quando: '12 novembre 2026', titolo: 'Finestre e analisi', righe: [
    ['s', '«Finestre aperte» dopo aver chiuso', 'Dopo aver chiuso, la stanza si scalda e l’umidità cala ancora un po’: l’indicazione tornava su «Finestre aperte». Ora sparisce quando la temperatura di casa risale, e un «Puoi chiudere» già comparso non torna più indietro.'],   // VENT
    ['s', 'Indicazione che spariva a metà', 'Mentre aeravi, una breve risalita dell’umidità faceva sparire l’indicazione per un attimo: una risalita conta come «hai chiuso» solo dopo che è comparso «Puoi chiudere».'],   // VENT
    ['n', 'Plugin «Analisi dei dati»', 'Plugin opzionale: un indirizzo di sola lettura, solo dalla rete di casa e con token, con i dati dell’analisi completa, per leggerli senza esportare il file a mano (vedi la documentazione dei plugin).'],
    ['m', 'Strumenti', 'Il comando «analisi» ha l’opzione --uscita, per scrivere il file dove vuoi.'],
  ]},
  {v: '0.25.6', quando: '11 novembre 2026', titolo: 'Controllo generale', righe: [
    ['s', 'Esci con la sessione scaduta', 'Premere «Esci» quando la sessione era già scaduta dava «errore interno»: ora porta alla pagina di accesso.'],
    ['s', 'Modelli dei messaggi Telegram', 'Un modello scritto male (per esempio {testo.x}) bloccava la coda dei messaggi, che riprovava all’infinito: ora viene rifiutato quando salvi, con il motivo.'],
    ['s', 'Richieste con il corpo non letto', 'Dopo una richiesta rifiutata prima di leggerne il contenuto la connessione si chiude: la richiesta successiva non si confonde più (contava soprattutto da fuori casa).'],
    ['s', 'Dopo un errore del server', 'Se il pannello rispondeva con un errore, la pagina poteva smettere di aggiornarsi fino al ricaricamento: ora tiene gli ultimi dati buoni e riprende da sola.'],
    ['s', 'Editor del Boost', 'Bloccando le modifiche con l’editor del Boost aperto, al prossimo sblocco ricompariva da solo: ora si chiude, e in Regolazioni resta aperto un editor alla volta.'],
    ['s', 'Neve a zero gradi', 'Con 0,0 °C esatti e pioggia l’icona del meteo non mostrava la neve.'],
    ['m', 'Accesso da internet più leggero', 'Lo stato del tunnel si rilegge ogni 5 secondi solo mentre guardi la scheda Accesso, non in tutte le Impostazioni.'],
    ['m', 'Qualche controllo in più', 'L’ID della zona Cloudflare e l’indirizzo dei dispositivi si controllano prima di usarli, e il limite di richieste dei plugin regge anche con più richieste insieme.'],
    ['m', 'Analisi completa più veloce', 'Il comando «analisi» degli strumenti ricalcolava gli stessi dati per ogni giorno: sul database di prova passa da 1,6 a 0,6 secondi, con lo stesso identico risultato.'],
    ['m', 'Alexa 1.4.2', 'Una richiesta scritta male riceve la risposta giusta invece di un errore interno nel registro.'],
    ['m', 'Codice più snello', 'Uniti i pezzi doppi di Python, JavaScript e CSS (icona del meteo, cursore dei grafici, editor delle regolazioni, elenchi a pagine): a vista non cambia niente.'],
  ]},
  {v: '0.25.5', quando: '11 novembre 2026', titolo: 'Puoi chiudere le finestre', righe: [   // VENT (la riga di changelog si toglie con il resto)
    ['n', 'Finestre aperte: «Puoi chiudere»', 'Nella card Smarther, durante e dopo una finestra aperta, un riquadro con l’iconcina della finestra dice «Finestre aperte» mentre l’umidità scende e «Puoi chiudere» quando è ferma da qualche minuto (o quando fuori c’è la stessa acqua che in casa). Sta nello stesso posto della ripartenza e la sostituisce solo finché serve. Si toglie con tutto ciò che è marcato VENT.'],
    ['s', 'Anche dopo la fine rilevata', 'Il calo di temperatura finisce prima di quando chiudi davvero: l’indicazione resta per 45 minuti dopo la fine della finestra rilevata.'],
  ]},
  {v: '0.25.4', quando: '9 novembre 2026', titolo: 'Controllo generale', righe: [
    ['m', 'Umidità esterna nello storico', 'Il pannello ora salva anche l’umidità letta dalla stazione meteo vicina: così, in Analisi completa, si può confrontare con quella di casa e capire da dove arriva l’umidità. Lo storico parte da adesso.'],
    ['m', 'Radiazione solare nello storico', 'Ogni notte il pannello salva da Open-Meteo la radiazione solare oraria del giorno appena finito (e rilegge gli ultimi 8 giorni, quando Open-Meteo sostituisce i dati provvisori con quelli definitivi). Non si vede in Dashboard: serve solo in Analisi completa, per capire quanto il sole scalda casa. Parte da adesso.'],
    ['s', 'Una finestra, non due', 'Se la temperatura fa un piccolo calo, risale un attimo e poi scende di nuovo, il pannello lo segna come un’unica finestra aperta: prima ne proponeva due di fila.'],
    ['s', 'Durata vera nel tooltip', 'Passando sulla barra dei cicli in Analisi, il primo e l’ultimo tratto mostrano orario e durata veri anche se iniziano prima (o finiscono dopo) la finestra: prima si vedeva solo il pezzo tagliato.'],
    ['s', 'Icona finestra in basso', 'Nel grafico della temperatura ambiente l’iconcina della finestra aperta sta ora in basso, sopra le barrette della richiesta caldo: prima in alto copriva l’etichetta dell’orario quando ci passavi sopra.'],
    ['s', 'Numeri strani nei campi', 'Scrivere «nan», «inf» o un numero enorme in un campo di FSV, regolazioni o Boost dava «errore interno»: ora risponde con il solito messaggio, senza mandare nulla alla pompa.'],
    ['s', 'Tunnel che si ferma di continuo', 'Se cloudflared non riusciva a ripartire, Avvia, Ferma e Riavvia restavano bloccati fino a 5 minuti: ora rispondono subito.'],
    ['s', 'Boost non ripristinato', 'Se dopo 30 tentativi il Boost non riesce a rimettere i valori di prima, il pannello apre un’anomalia (con avviso Telegram) invece di rinunciare in silenzio.'],
    ['s', 'Richieste rifiutate', 'Dopo una richiesta rifiutata (non consentita, troppo grande, login bloccato) la connessione si chiude: niente più errori 400 a caso sulla richiesta successiva.'],
    ['s', 'Pulsanti che restavano spenti', 'Se il server non rispondeva, i pulsanti di Accesso da internet e della password restavano disabilitati: ora tornano attivi e compare l’avviso.'],
    ['s', 'Password da config.json', 'Una password scritta a mano in config.json ora deve avere almeno 10 caratteri, come quella cambiata dal pannello (prima ne bastavano 8).'],
    ['m', 'Password più robuste', 'Le nuove password si proteggono con 600.000 passaggi invece di 200.000. Quelle già impostate continuano a funzionare.'],
    ['m', 'Registro senza segreti', 'Gli errori delle rotte dei plugin non scrivono più l’indirizzo segreto nel registro, e il registro mostrato in Impostazioni lo nasconde comunque.'],
    ['m', 'cloudflared scaricato con controllo', 'Il programma si confronta con l’impronta SHA-256 pubblicata da GitHub: se non corrisponde viene scartato.'],
    ['m', 'Telegram spento', 'Con Telegram spento i messaggi in coda più vecchi di un’ora si buttano: alla riaccensione non arriva più una raffica di avvisi vecchi.'],
    ['m', 'Alexa 1.4.1', 'Con la verifica firma su «Attiva», una richiesta la cui firma non si può controllare ora viene rifiutata.'],
    ['m', 'Grafici più fluidi', 'Trascinando o toccando un grafico, il pannello aggiorna una volta per fotogramma invece che a ogni minimo movimento.'],
    ['m', 'Integrazioni più leggere', 'La scheda Integrazioni, che si aggiorna ogni 5 secondi, ora chiede solo lo stato dei plugin e non tutte le impostazioni.'],
    ['m', 'Python 3.10', 'Ora serve Python 3.10 o più recente: se è più vecchio, il pannello lo dice subito all’avvio invece di rompersi più avanti.'],
  ]},
  {v: '0.25.3', quando: '9 novembre 2026', titolo: 'Puntini della curva', righe: [
    ['n', 'Ora sui puntini della curva', 'Nella Dashboard, passando il mouse o toccando un puntino della curva climatica compaiono l’ora (il giorno e l’ora se il periodo supera le 24 ore), la temperatura esterna e la mandata di quella misura.'],
    ['m', 'Portata a 36 byte', 'Anche il formato a 36 byte legge la portata dai byte 6 e 7 insieme, come da guida; vale solo per le installazioni nuove.'],
  ]},
  {v: '0.25.2', quando: '8 novembre 2026', titolo: 'Portata e COP', righe: [
    ['s', 'Portata dei cicli', 'La portata sta nei byte 6 e 7 insieme (un numero a 16 bit), non nel solo byte 7. Dal 5 novembre la pompa rimanda a volte lo stesso istante con il valore corrotto (17-24 L/min senza senso): il COP sembrava peggiorare ma era solo il dato. Ora si leggono i due byte e tutto sopra 60 L/min si scarta. Per rimettere a posto i giorni passati: backup e ridecodifica.'],
    ['n', 'Diagnostica delle versioni', 'Quando la pompa rimanda lo stesso istante con byte diversi, il pannello lo scrive (una riga per versione) in dati/diag_versioni_ciclo.txt, senza toccare nessun dato.'],
  ]},
  {v: '0.25.1', quando: '8 novembre 2026', titolo: 'Avvisi finti e dati esterni', righe: [
    ['s', 'Browser che si stacca', 'Se il browser chiudeva la connessione a metà risposta (ricaricando la pagina, per esempio), il registro mostrava un errore con tutta la traccia anche se non c’era niente da correggere: ora viene ignorato, come già succedeva per gli altri distacchi.'],
    ['s', 'Meteo e stazione sempre aggiornati', 'La previsione e l’umidità della stazione vicina si leggono ora anche con la Dashboard chiusa, da un solo lavoro di fondo: niente buco alla riapertura (nemmeno per Alexa e il widget) e niente avvisi finti di «dato vecchio».'],
    ['s', 'Lampo bianco all’apertura', 'Aprendo dall’icona nella Home non compare più il lampo bianco: subito lo sfondo scuro con il simbolo. Per vederlo togli l’icona dalla Home e rimettila.'],
    ['m', 'Avviso «mandata lontana» più giusto', 'Ora ha due soglie: 12 °C sopra la curva, dove la PdC sta spesso, e 8 °C sotto, che di solito è un problema vero. Le cambi in Impostazioni → Avvisi, nel riquadro «Mandata lontana dalla curva».'],
    ['m', 'MAC dei dispositivi', 'Un MAC trovato si ricorda per una settimana, invece di 10 minuti; se non c’è (dispositivo spento) si riprova dopo 2 minuti.'],
    ['m', 'Apertura più veloce', 'I file restano nel browser senza ricontrolli e la Dashboard arriva già dentro la pagina: due richieste in meno all’apertura, soprattutto da fuori casa.'],
  ]},
  {v: '0.25', quando: '7 novembre 2026', titolo: 'Finestre aperte', righe: [
    ['n', 'Finestre aperte sul grafico', 'In Analisi, nel grafico della temperatura ambiente, il pannello cerca i cali più rapidi di quelli naturali, guardando anche l’umidità assoluta, che con la finestra aperta scende. Li segna con una fascia verde, anche sui giorni già registrati.'],
    ['n', 'Confermate e da confermare', 'La fascia piena è una finestra confermata da te; quella tenue, con i bordi tratteggiati, è ancora da confermare. Su computer c’è anche una iconcina (piena o vuota): toccala e rispondi Sì o No. I «No» spariscono, i «Sì» si possono togliere.'],
    ['n', 'Segnala finestra', 'Il tasto sotto il grafico, da computer, segna a mano una finestra scegliendo da quando a quando. Da telefono le finestre si vedono soltanto, senza icone.'],
    ['n', 'Impara dalle risposte', 'Dopo 10 risposte il pannello sceglie da solo le soglie (calo minimo e umidità) che sbagliano meno rispetto a quello che gli hai detto. Per ora le finestre le mostra soltanto: le statistiche non le escludono ancora.'],
  ]},
  {v: '0.24', quando: '5 novembre 2026', titolo: 'Grafici indietro nel tempo e «1 giorno»', righe: [
    ['n', 'Costo diviso', 'In Efficienza, toccando «Costo stimato» compare il costo di riscaldamento, acqua calda e standby; nella scheda del mese lo stesso con «Dettaglio». In Dashboard, il mouse su «Costo» (card Energia) mostra lo stesso. La somma fa sempre il totale.'],
    ['n', '«1 giorno» in Efficienza', 'Accanto a 3, 7 e 28 giorni c’è «1 giorno»: la giornata di oggi.'],
    ['n', 'Trascina per tornare indietro', 'Analisi, da computer, con 6h o 24h: tieni premuto il mouse su un grafico (o sulla barra dei modi) e trascinalo verso destra per vedere le ore prima, verso sinistra per tornare avanti. Quando rilasci il pannello carica quel periodo; finché sei indietro non si aggiorna da solo, e «Torna ad adesso» in alto rimette la diretta. Da telefono resta lo zoom.'],
  ]},
  {v: '0.23', quando: '5 novembre 2026', titolo: 'Bollitore anche di giorno', righe: [
    ['n', 'Perdita a riposo di giorno', 'Nella «Salute del bollitore» accanto alla perdita di notte c’è quella di giorno (dalle 6 alle 23): si guardano solo i tratti tranquilli di almeno un’ora, senza riscaldo dell’acqua e senza prelievi. Utile per confrontare le ore con e senza ricircolo.'],
    ['m', 'Codice più snello', 'Tolti pezzi di codice e di stile duplicati o mai usati: a vista non cambia niente, ma il file è più corto e più facile da correggere.'],
  ]},
  {v: '0.22.2', quando: '5 novembre 2026', titolo: 'Gas di scarico', righe: [
    ['m', 'Gas di scarico finalmente letto', 'La temperatura del gas di scarico del compressore stava in un byte diverso da quello che il pannello leggeva (sempre vuoto): ora viene letta e compare nella scheda Ciclo. Per averla anche nei giorni passati: python pdc_pannello.py ridecodifica.'],
  ]},
  {v: '0.22.1', quando: '5 novembre 2026', titolo: 'Limite del codice 4013', righe: [
    ['m', 'FSV 4013 fino a 45 °C', 'La temperatura esterna oltre la quale il riscaldamento si ferma può arrivare a 45 °C: prima oltre 35 °C compariva «fuori limiti», anche se la pompa li accetta.'],
  ]},
  {v: '0.22', quando: '5 novembre 2026', titolo: 'Modifica delle impostazioni installatore', righe: [
    ['n', 'Modifiche solo da casa', 'Tutte le modifiche della scheda Regolazioni (FSV, temperatura e modo dell’acqua calda, Boost, modo della pompa) si fanno solo dalla rete di casa: da fuori (tunnel Cloudflare) non compare nemmeno «Sblocca modifiche» e il pannello rifiuta la richiesta.'],
    ['m', 'Testi degli FSV rivisti', 'Nomi e scelte dei codici FSV riscritti in modo più chiaro e controllati sul manuale Samsung: «mandata» per l’acqua dell’impianto, «Fuori casa» per le impostazioni di assenza, «Miscelatrice» davanti ai codici della valvola. Premendo la matita compare una spiegazione breve del codice.'],
    ['m', 'Box chiusi centrati', 'Nei box chiusi del pannello Regolazioni il testo ora è centrato in verticale, e i valori stanno sempre a destra accanto alla matita.'],
    ['n', 'Boost acqua calda', 'Nella scheda Regolazioni → Acqua calda: ⚡ avvia un boost come Dwellsee (setpoint all’obiettivo scelto, poi modo «Forzato»). Finisce quando l’acqua arriva all’obiettivo o dopo 2 ore, e rimette modo e setpoint di prima; se il pannello si riavvia, il ripristino riparte da solo. ■ lo ferma a mano.'],
    ['n', 'Modifica degli FSV dal pannello', 'In Dispositivi → Installatore: «Sblocca modifiche» (30 secondi, come i comandi), la matita sulla riga, il nuovo valore e una conferma. Si accettano solo i codici e i limiti del manuale, e un valore alla volta.'],
    ['n', 'Scheda «Regolazioni»', 'La scheda Installatore si chiama ora Regolazioni: in alto temperatura e modo dell’acqua calda e modo della pompa (Riscaldamento, Raffrescamento, Automatico), con lo stesso lucchetto e le stesse conferme; sotto, gli FSV.'],
    ['n', 'Cronologia delle modifiche', 'In fondo alla scheda: ogni cambio visto, con il valore di prima e quello di dopo, e se l’ha fatto il pannello o è stato letto dalla pompa.'],
    ['m', 'Zona della curva climatica', 'La scheda «Curva climatica» dice se è la zona 1 (pavimento) o la 2: la prende dal codice 2041 se SmartThings lo comunica, altrimenti assume la zona 1.'],
    ['m', 'Rilettura con calma', 'Dopo una modifica la riga dice «in attesa» finché la pompa non conferma il valore nuovo: SmartThings può metterci un po’ ad aggiornarlo.'],
    ['s', 'Prudenza', 'Il comando per scrivere un FSV lo chiede il pannello a SmartThings: se non lo capisce non scrive niente e mostra cosa ha trovato.'],
  ]},
  {v: '0.21.3', quando: '4 novembre 2026', titolo: 'Ripartenza più stabile', righe: [
    ['m', 'Ripartenza prevista ferma', 'L’orario non salta più avanti e indietro a ogni decimo di grado del sensore: cambia solo se la stima si sposta davvero (oltre 30 minuti da lontano, sempre meno man mano che la ripartenza si avvicina).'],
  ]},
  {v: '0.21.2', quando: '4 novembre 2026', titolo: 'Ritocchi', righe: [
    ['m', 'Icona della scheda', 'Nel browser (Safari, Chrome) l’icona è solo il simbolo, più grande e senza il quadrato scuro; quella della Home dell’iPhone non cambia.'],
    ['m', 'Messaggi Telegram di sbrinamento', 'Anche gli avvisi di inizio e fine sbrinamento hanno la riga «Pompa di calore» in grassetto, come tutti gli altri messaggi.'],
  ]},
  {v: '0.21.1', quando: '4 novembre 2026', titolo: 'Changelog dei plugin', righe: [
    ['n', 'Tab «Plugin» nel Changelog', 'Il Changelog ha due tab: Pannello (come prima) e Plugin, con la cronologia di ogni plugin, tutti insieme in ordine di data o uno alla volta con il filtro. La versione che hai installata è segnata «Installato».'],
    ['m', 'Pannello più veloce da fuori', 'Le pagine (app.js e app.css) si scaricano una volta sola e, se non cambiano, il browser riceve soltanto «invariato»: meno dati sul tunnel e caricamento più rapido, soprattutto da telefono.'],
    ['m', 'Indirizzi dei plugin più protetti', 'Anche gli indirizzi sbagliati hanno un limite di tentativi al minuto, come quelli giusti.'],
    ['m', 'Plugin nuovi senza lavoro in più', 'Ogni plugin porta la sua cronologia nel proprio file (lista CHANGELOG): un plugin nuovo compare da solo nella tab.'],
  ]},
  {v: '0.21', quando: '4 novembre 2026', titolo: 'Umidità esterna', righe: [
    ['n', 'Umidità esterna', 'Nella card Esterna, sotto Min/Max, compare «Umidità 78%», letta da una stazione meteo vicina (WeatherLink). Sta nella riga degli avvisi: se appare «Dato delle… (PdC ferma)» prende il suo posto. Le dimensioni della Dashboard non cambiano. Si accende incollando l’indirizzo dei dati in Impostazioni → Collegamenti; senza indirizzo o senza dato la riga non compare.'],
  ]},
  {v: '0.20', quando: '4 novembre 2026', titolo: 'Integrazioni e Alexa', righe: [
    ['n', 'Integrazioni a plugin', 'Impostazioni → Integrazioni: i collegamenti opzionali sono file nella cartella «plugin», con interruttore, campi e stato. Un plugin nuovo parte spento, si ricarica con un tasto e, se si rompe, non ferma mai il pannello.'],
    ['n', 'Alexa', 'Il primo plugin: con le Routine di Alexa chiedi temperatura e umidità, se il riscaldamento è acceso e quando riparte, cosa fa la PdC, acqua calda e mandata, oppure accendi e spegni lo Smarther. Non devi pronunciare il nome della skill.'],
    ['n', 'Indirizzo protetto per Alexa', 'L’indirizzo che dai ad Amazon contiene un segreto, accetta solo la tua skill e richieste fresche e uniche; con «Verifica firma Amazon» controlla anche che arrivino davvero da Amazon.'],
    ['m', 'Stato dei plugin in diretta', 'Stato, contatore e ultima richiesta si aggiornano da soli ogni pochi secondi, senza toccare quello che stai scrivendo.'],
    ['m', 'Indirizzo da fuori casa', 'Gli indirizzi pubblici dei plugin si mostrano già con il tuo indirizzo Cloudflare, pronti da copiare.'],
  ]},
  {v: '0.19', quando: '3 novembre 2026', titolo: 'Ripartenza prevista e giorni tipici', righe: [
    ['n', 'Ripartenza prevista', 'Nella card Smarther: l’ora in cui il riscaldamento dovrebbe ripartire, stimata dallo storico della casa.'],
    ['n', 'Giorni tipici', 'Efficienza → Confronta: nei grafici dei giorni compaiono consumo e COP normali per quel freddo, e un puntino sui giorni peggiori del normale.'],
    ['n', 'Avviso se il pannello non si apre da fuori', 'Telegram ti scrive se da internet il pannello non risponde per qualche minuto; quando torna tutto a posto lo chiude da solo.'],
    ['n', 'Programma dello Smarther', 'In Dispositivi: il programma orario che il termostato ha in memoria, a fasce oppure sempre fisso.'],
    ['n', 'Zoom sui grafici', 'Analisi, da telefono: pizzica con due dita per ingrandire il tempo (tutti i grafici insieme), trascina con un dito per spostarti, doppio tocco per tornare alla vista intera. In più i grafici sono più larghi, con i numeri degli assi in una colonna stretta.'],
    ['n', 'Elenco degli sbrinamenti', 'In Efficienza → Cicli di funzionamento: il riquadro «Sbrinamenti» dice anche quanta energia hanno usato; toccalo per l’elenco a scomparsa con ora, durata, consumo approssimato e temperatura esterna.'],
    ['n', 'Cursore nei grafici di Efficienza', 'Passando il mouse o toccando un grafico di Efficienza compare, come in Analisi, la linea con i puntini e l’etichetta in alto; i valori di quel giorno (o di quella fascia di temperatura) si leggono nella legenda.'],
    ['n', 'Avvisi Telegram di sbrinamento', 'Un messaggio senza suoneria quando la PdC entra in sbrinamento e uno quando finisce (durata e consumo). Si accendono e si spengono a parte in Impostazioni → Avvisi, e i testi si possono cambiare.'],
    ['m', 'Avvisi di Efficienza in alto', 'Dati incompleti e l’avviso di Confronta ora stanno subito sotto «Aggiornato», così li vedi appena premi il tasto.'],
    ['m', 'Note e legende più ordinate', 'In Analisi le note sono un elenco con icona e la legenda di «Modo di funzionamento» sta su una riga; l’icona «i» è la stessa dappertutto.'],
    ['m', 'Riquadri di Impostazioni', 'Quando sono aperti hanno meno spazio vuoto, uguale sopra e sotto.'],
    ['m', 'Avvisi nelle card', '«Smarther non collegato» in rosso, «Ultimo dato delle…» in giallo, nello stesso box della ripartenza (anche per la PdC ferma nella card Esterna).'],
    ['m', 'Meteo sempre di oggi', 'Il dettaglio mostra 3 righe da 3 ore a partire da adesso, sempre con «Oggi», mai «Domani».'],
    ['m', 'Card Smarther stabile', 'Su PC la card ha sempre la stessa altezza, con o senza la riga della ripartenza: niente più saltelli.'],
    ['s', 'Password chiesta a ogni apertura', 'Su iPhone, se l’icona della Home era stata salvata mentre eri sulla pagina di accesso, ogni apertura mostrava il modulo di login anche con la sessione ancora valida (30 giorni). Ora, se sei già dentro, «/login» ti porta subito alla dashboard. Il login, i tentativi massimi e la sicurezza dei cookie non sono cambiati.'],
  ]},
  {v: '0.18', quando: '3 novembre 2026', titolo: 'Meteo, costo del mese e dati più freschi', righe: [
    ['n', 'Meteo', 'Nella scheda Esterna: icona e forchetta di oggi, due modelli a confronto; toccala per il dettaglio ogni 3 ore.'],
    ['n', 'Costo del mese', 'In Efficienza: speso finora, stima a fine mese e confronto col mese scorso.'],
    ['n', 'Refresh dei dati', 'Impostazioni → Collegamenti: la pompa viene interrogata ogni minuto mentre lavora, per dati meno in ritardo.'],
    ['n', 'Azzera il database', 'Impostazioni → Dati: riparte da zero, tenendo impostazioni e password, dopo una copia di sicurezza.'],
    ['m', 'Curva climatica', 'Riquadri Freddo, Mite e Adesso allineati, note brevi con il loro simbolo.'],
    ['m', 'Efficienza ordinata', 'Cicli a gruppi colorati, note brevi con il loro simbolo, formule a scomparsa e pulsanti per l’Excel.'],
    ['m', 'Ritocchi ai testi', 'Più coerenti in tutto il pannello e nei messaggi Telegram.'],
    ['m', 'Impostazioni rifatte', 'Campi corti in linea, aiuto sotto ogni campo, riquadri chiusi su due colonne che si ricordano come li hai lasciati.'],
    ['m', 'Più leggero e leggibile', 'Pagine e dati compressi (da 124 a circa 40 KB); nei grafici i periodi senza dati hanno le righe oblique.'],
    ['s', 'Stato più pronto', '«A riposo» e «Riscaldamento» si aggiornano in 1–2 minuti. Tolto l’avviso «Resistenza elettrica»: non c’è nell’impianto.'],
  ]},
  {v: '0.17', quando: '3 novembre 2026', titolo: 'Aggiornare senza fermare i dati', righe: [
    ['n', 'Applica aggiornamento', 'Impostazioni → Stato: le parti di interfaccia entrano a caldo e la lettura dei dati non si ferma mai.'],
    ['m', 'Più chiaro', 'Se è cambiato il nucleo (dati, Telegram, tunnel, backup) il pannello lo dice, e il riavvio serve come prima.'],
    ['s', 'File con errori', 'Se il file nuovo ha un errore non cambia niente: continua il codice di prima, col motivo scritto in chiaro.'],
  ]},
  {v: '0.16', quando: '3 novembre 2026', titolo: 'Cartelle in ordine', righe: [
    ['m', 'Ogni cosa al suo posto', 'Database in «dati», backup in «dati/backup», loghi in «dati/loghi», registro in «log»; in radice solo i file che usi.'],
    ['m', 'Si sistema da solo', 'Al primo avvio sposta i file vecchi (non copia né cancella) e, se qualcosa non torna, rimette tutto com’era.'],
    ['m', 'Documenti', 'README e PIANO vanno nella cartella «docs».'],
  ]},
  {v: '0.15', quando: '3 novembre 2026', titolo: 'Un solo grafico per compressore, portata e pompa', righe: [
    ['n', 'Grafico unico', 'Analisi: compressore, pompa e portata insieme, a gradini come arrivano i dati, con i valori al passaggio del mouse.'],
    ['n', 'Richiesta di caldo', 'Una striscia rossa sotto il grafico dello Smarther, con «sì/no» all’ora scelta.'],
    ['m', 'Compressore da fermo', 'Dashboard: stato «Fermo» e tre riquadri sull’ultimo ciclo: per cosa, quanto dura, quanta energia.'],
    ['m', 'Nota sul ritardo', 'Su una riga ordinata, senza «min» rimasto a capo.'],
    ['s', 'Gas di scarico', 'Compare solo se la pompa lo manda davvero.'],
  ]},
  {v: '0.14', quando: '3 novembre 2026', titolo: 'Umidità in casa: soglie e avvisi', righe: [
    ['n', 'Avvisi sull’umidità', 'Telegram avvisa sopra il 60 % e il 70 %; soglie e attese si cambiano in Impostazioni → Avvisi.'],
    ['n', 'Riepilogo con la notte', 'Il riepilogo del mattino racconta anche la notte, ma solo se è successo qualcosa di nuovo.'],
    ['m', 'Colori e soglie', 'L’umidità diventa gialla e rossa in Dashboard, e due linee tratteggiate la accompagnano nel grafico.'],
    ['m', 'Grafici', 'La potenza è una linea a gradini, e passando il mouse ogni linea ha il suo puntino.'],
  ]},
  {v: '0.13', quando: '3 novembre 2026', titolo: 'Impostazioni in tab', righe: [
    ['n', 'Sei tab', 'Stato, Collegamenti, Avvisi, Accesso, Dati e Registro; i riquadri restano aperti o chiusi come li lasci.'],
    ['n', 'Nuovi riquadri', 'In Dati: litri del bollitore e backup. In Cloudflare: «Invia il link su Telegram».'],
    ['m', 'Errori chiari', 'Un valore non valido apre il riquadro giusto, segnato in rosso.'],
    ['m', 'Telefono', 'Dispositivi più ordinato; grafici Smarther rinominati «Temperatura ambiente» e «Umidità»; «acceso da 2 minuti».'],
  ]},
  {v: '0.12', quando: '3 novembre 2026', titolo: 'Confronto, bollitore, registro e ripristino', righe: [
    ['n', 'Confronta', 'Efficienza: il periodo accanto al precedente, di pari durata: COP, energia, calore e cicli di funzionamento.'],
    ['n', 'Salute del bollitore', 'Quanto calore perde di notte e quanto ci mette a scaldarsi.'],
    ['n', 'Registro e ripristino', 'Impostazioni → Registro, e il comando «ripristina» per rimettere un backup salvato.'],
    ['s', 'Più robusto', 'Disco pieno o database non scrivibile non fermano più la raccolta: riprova da sola e lo scrive nel registro.'],
    ['s', 'Più sicuro', 'config.json leggibile solo dal proprietario, login che rifiuta richieste da altri siti, tempo reale di Safari che si ricollega.'],
  ]},
  {v: '0.11', quando: '2 novembre 2026', titolo: 'Accendere e spegnere dal pannello', righe: [
    ['n', 'Interruttori', 'Riscaldamento, Acqua calda e Smarther: bloccati finché non premi «Sblocca comandi», con conferma allo spegnimento.'],
    ['n', 'Costi e dati', 'Costo in euro (prezzo in Impostazioni), esportazione CSV per Excel, backup notturno, pagina Changelog.'],
    ['m', 'Ritardo misurato', 'Il pannello misura e mostra il ritardo dei dati, e non dice più «Standby» mentre la pompa parte.'],
    ['s', 'Smarther', 'Capisce se è spento dal pannello o dall’app, e verifica ogni comando su Netatmo.'],
  ]},
  {v: '0.10', titolo: 'Impostazioni installatore', righe: [
    ['n', 'Scheda Installatore', 'In Dispositivi: le impostazioni FSV in sola lettura, con l’intervallo del manuale, l’avviso se escono e «Copia elenco».'],
  ]},
  {v: '0.9', titolo: 'Pagina Dispositivi', righe: [
    ['n', 'Pompa e Smarther', 'Modello, versioni, identificativi con «Copia», IP e MAC, stato, storico delle firmware e loghi tuoi.'],
    ['m', 'Si aggiorna da sola', 'Dopo un aggiornamento le pagine rimaste aperte si ricaricano da sole.'],
    ['s', 'Stato corretto', '«A riposo» non compare più a pompa in marcia, nemmeno per il ritardo dei dati.'],
  ]},
  {v: '0.8', titolo: 'Colori e dettagli', antico: true, righe: [
    ['m', 'Badge di stato', 'A colori pieni, sempre sotto il titolo delle schede.'],
    ['s', 'Acqua calda', 'Non va più in «Standby» durante un ciclo.'],
  ]},
  {v: '≤ 0.7', titolo: 'Come è nato', antico: true, righe: [
    ['n', 'Il nucleo', 'Lettura della pompa (SmartThings) e dello Smarther (Netatmo), database e decodifica del ciclo.'],
    ['n', 'Il sito', 'Server web con login, Dashboard con curva climatica, tempo reale, modalità demo.'],
    ['n', 'Analisi ed Efficienza', 'Grafici sincronizzati, COP stimato, energia al giorno, cicli.'],
    ['n', 'Telegram', 'Avvisi sulle anomalie e riepilogo del mattino.'],
    ['n', 'Impostazioni e accesso', 'Config dal pannello, password, tunnel Cloudflare, README, compattazione dello storico.'],
  ]},
];

const clRiga = r => `<li><span class="pill tg ${ {n: 'c-ok', m: 'c-acs', s: 'c-en'}[r[0]] }">${CL_TIPI[r[0]]}</span><span class="cl-tx"><b>${esc(r[1])}</b> ${esc(r[2])}</span></li>`;   // una riga del Changelog (Pannello e Plugin)
function disegnaChangelogPannello() {
  const voce = (c, attuale) => `<section class="cl-v${attuale ? ' att' : ''}"><div class="cl-h"><span class="cl-n">${esc(c.v)}</span>` +
    `${attuale ? '<span class="pill en">Attuale</span>' : ''}<span class="cl-ti">${esc(c.titolo)}</span>${c.quando ? `<span class="cl-d">${esc(c.quando)}</span>` : ''}</div>` +
    `<ul>${c.righe.map(clRiga).join('')}</ul></section>`;
  const recenti = CHANGELOG.filter((c, k) => k < 3), prima = CHANGELOG.filter((c, k) => k >= 3 && !c.antico), antiche = CHANGELOG.filter(c => c.antico);
  const breve = `<div class="cl-breve"><div class="eti">In breve</div>${CL_BREVE.map(b => `<div class="cl-bi">${CL_IC[b[0]] ? `<span class="cl-ic">${CL_IC[b[0]]}</span>` : iconaMeteo(b[0], 22)}<span><b>${esc(b[1])}</b> ${esc(b[2])}</span></div>`).join('')}</div>`;
  return `${breve}<div class="cl-tl">${recenti.map((c, k) => voce(c, k === 0)).join('')}` +
    `<details class="cl-vecchie"><summary>Versioni precedenti</summary>${prima.map(c => voce(c)).join('')}` +
    `<div class="eti">Le prime versioni</div>${antiche.map(c => voce(c)).join('')}</details></div>`;
}

// Changelog: due tab, Pannello (qui sopra) e Plugin (la cronologia che ogni plugin dichiara nel suo file, dall'API)
S.clPlugin = S.clPlugin || '';      // filtro della tab Plugin: '' = tutti, altrimenti il nome del plugin
let clDati = null;
const MESI_IT = ['gennaio', 'febbraio', 'marzo', 'aprile', 'maggio', 'giugno', 'luglio', 'agosto', 'settembre', 'ottobre', 'novembre', 'dicembre'];
const dataIt = d => { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(d || ''); return m ? `${+m[3]} ${MESI_IT[+m[2] - 1]} ${m[1]}` : ''; };
function disegnaChangelogPlugin() {
  if (!clDati) return '<div class="card vuoto">Carico…</div>';
  const plug = clDati.plugin || [];
  if (!plug.length) return '<div class="card vuoto">Nessun plugin con una cronologia. Un plugin la dichiara con la lista <code>CHANGELOG</code> nel suo file.</div>';
  const filtro = plug.some(p => p.nome === S.clPlugin) ? S.clPlugin : '';
  const chips = `<div class="chips cl-filtro">${[['', 'Tutti']].concat(plug.map(p => [p.nome, p.titolo])).map(([k, t]) =>
    `<button data-clp="${esc(k)}" class="${k === filtro ? 'on' : ''}">${esc(t)}</button>`).join('')}</div>`;
  const voci = [];
  for (const p of plug) if (!filtro || p.nome === filtro) for (const c of p.changelog) voci.push({p, c});
  voci.sort((a, b) => (b.c.data || '').localeCompare(a.c.data || ''));   // stabile: a pari data resta l'ordine del plugin
  const corpo = voci.map(({p, c}) => {
    const att = c.v === p.versione;
    return `<section class="cl-v${att ? ' att' : ''}"><div class="cl-h">${filtro ? '' : `<span class="pill up">${esc(p.titolo)}</span>`}<span class="cl-n">${esc(c.v)}</span>` +
      `${att ? '<span class="pill en">Installato</span>' : ''}<span class="cl-ti">${esc(c.titolo)}</span>${c.data ? `<span class="cl-d">${esc(dataIt(c.data))}</span>` : ''}</div>` +
      `<ul>${c.righe.map(clRiga).join('')}</ul></section>`;
  }).join('');
  return `${chips}<div class="cl-tl">${corpo}</div>`;
}
function vistaChangelog() {
  const plugin = S.sub === 'plugin';
  const tabs = `<nav class="sub-tabs cl-tabs" aria-label="Sezioni"><a href="#/changelog" class="${plugin ? '' : 'on'}">Pannello</a><a href="#/changelog/plugin" class="${plugin ? 'on' : ''}">Plugin</a></nav>`;
  $('#pagina').innerHTML = `<div class="changelog">${tabs}${plugin ? disegnaChangelogPlugin() : disegnaChangelogPannello()}</div>`;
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

// ---------- Efficienza ----------
const euro = v => v == null ? '—' : v.toLocaleString('it-IT', {style: 'currency', currency: 'EUR'});
const fm = (v, n = 1) => v == null ? '—' : num(v, n);
const giornoBreve = g => { const [, m, d] = g.giorno.split('-'); return `${d}/${m}`; };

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
  return `<div class="conf-r"><span>Prima <b>${fmt(prima)}</b></span><span class="conf-d ${buono}">${p == null ? '—' : segno + ' ' + num(Math.abs(p), 0) + '%'}</span></div>`;
}
const notaTip = d => tipici(d) ? '' : ' Il consumo «tipico» nei grafici comparirà quando ci saranno almeno 3 giorni con lo stesso freddo.';
// avviso di Confronta: sta in cima alla pagina, sotto «Aggiornato», cosi' si vede appena premi il tasto
function avvisoConf(d) {
  if (!S.confronto || !d.prec || d.prec.completo) return '';
  return boxAvviso('Confronto non ancora disponibile', `Il pannello non ha ancora dati per tutto il periodo di confronto (${esc(dataLunga(d.prec.da))} – ${esc(dataLunga(d.prec.a))}): il confronto comparirà quando ci saranno.${notaTip(d)}`);
}
function notaConf(d) {
  if (!S.confronto || !d.prec || !d.prec.completo) return '';
  const da = dataLunga(d.prec.da), a = dataLunga(d.prec.a), tip = notaTip(d);
  const dm = d.prec.nodati_min;
  return `<p class="nota f conf-nota">Confronto con il periodo di pari durata subito prima: dal ${esc(da)} al ${esc(a)}.${dm > 120 ? ` In quel periodo mancano circa ${durata(dm)} di dati: il confronto è meno preciso.` : ''}${tip}</p>`;
}
function cardBollitore(d) {
  const b = d.bollitore, pb = S.confronto && d.prec && d.prec.completo ? d.prec.bollitore : null;
  const conf = (v, fmtv) => pb === undefined || !S.confronto || !d.prec || !d.prec.completo ? '' : `<small class="conf-t">${v == null ? 'Prima: dati insufficienti' : 'Prima ' + fmtv(v)}</small>`;
  const t = tileHtml;
  const p = b && b.perdita, sa = b && b.salita, g = b && b.giorno, pp_ = pb && pb.perdita, ps = pb && pb.salita, pg = pb && pb.giorno;
  const tiles = (p ? t('Perdita di notte', num(p.gradi_ora, 2) + ' °C/h', `circa ${num(p.watt, 0)} W · ${p.notti} notti`,
      conf(pp_ ? pp_.gradi_ora : null, v => num(v, 2) + ' °C/h')) : t('Perdita di notte', '—', 'servono almeno 2 notti senza acqua calda'))
    + (g ? t('Perdita di giorno', num(g.gradi_ora, 2) + ' °C/h', `circa ${num(g.watt, 0)} W · ${num(g.ore, 1)} ore`,
      conf(pg ? pg.gradi_ora : null, v => num(v, 2) + ' °C/h')) : t('Perdita di giorno', '—', 'servono almeno 2 ore tranquille'))
    + (sa ? t('Tempo per salire di 10 °C', durata(sa.min_per_10), `${num(sa.gradi_ora, 1)} °C/h · ${sa.cicli} cicli`,
      conf(ps ? ps.min_per_10 : null, v => durata(v))) : t('Tempo per salire di 10 °C', '—', 'servono almeno 2 cicli completi'))
    + (sa ? t('Ciclo tipico', '+' + num(sa.gradi, 1) + ' °C', `in ${durata(sa.minuti)}`, conf(ps ? ps.gradi : null, v => '+' + num(v, 1) + ' °C')) : '');
  return `<article class="card"><h2>Salute del bollitore</h2><div class="tiles tc c-acs">${tiles}</div>
    <ul class="nota-cv"><li><i class="in"></i><span>Stime dalla sonda dell'acqua calda (${b ? b.litri : 300} litri). Sono indicazioni, non diagnosi. <button type="button" class="come-b" data-come="boll" aria-expanded="false">Come leggerli</button></span></li></ul>
    <p class="come-t" id="come-boll" hidden>La <b>perdita</b> dice quanto si raffredda l'acqua del bollitore quando la pompa non la scalda: di notte si guarda il tratto più lungo tra le 23 e le 6, di giorno (6–23) solo i tratti tranquilli di almeno un’ora, senza docce o rubinetti aperti, quindi ce ne sono meno e il valore è meno preciso. Il confronto tra i due mostra quanto pesano i consumi e il ricircolo. Se col tempo aumenta, può esserci un problema di isolamento o di ricircolo. Il <b>tempo per salire di 10 °C</b> dice quanto ci mette la pompa a scaldare l'acqua di 10 gradi: se si allunga, la pompa rende meno oppure c'è più acqua da scaldare.</p></article>`;
}
// Costo del mese in corso (non dipende dal periodo scelto): stima a fine mese e confronto col mese scorso
function meseCosto(m) {
  if (!m) return '';
  return `<article class="card acc" style="--acc:var(--en)"><div class="ch"><span class="et">Costo di ${MESI_IT[m.mese - 1]}</span></div>
      <div class="val"><div class="n"><span>${euro(m.euro)}</span></div></div>
      <div class="sub">${m.stima_euro != null ? `<span>Stima a fine mese <b>${euro(m.stima_euro)}</b></span>` : ''}${m.scorso_euro != null ? `<span>${MESI_IT[m.mese_scorso - 1]} <b>${euro(m.scorso_euro)}</b></span>` : ''}</div>
      <div class="nota">Stima: media dei giorni passati, indicativa.${m.dettaglio ? ' <span class="come-b" data-come="eurm" role="button" tabindex="0" aria-expanded="false">Dettaglio</span>' : ''}</div>${m.dettaglio ? `<p class="come-t" id="come-eurm" hidden><span class="nw">Riscaldamento <b>${euro(m.dettaglio.casa)}</b></span><span class="nw">Acqua calda <b>${euro(m.dettaglio.acs)}</b></span><span class="nw">Sbrinamento <b>${euro(m.dettaglio.sbr)}</b></span><span class="nw">Standby <b>${euro(m.dettaglio.riposo)}</b></span></p>` : ''}</article>`;
}
const ICONA_SCARICA = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11M7 11l5 5 5-5M5 20h14"/></svg>';
const copApprossimato = (d, ...dt) => dt.some(x => x != null && x < d.cop_dt_min);   // stessa soglia del server
function disegnaEfficienza(d) {
  EF.d = d;
  const t = d.tot, nodati = d.giorni.reduce((a, g) => a + g.nodati_min, 0);
  const cop = v => v == null ? '—' : num(v, 2);
  const copT = (v, ...dt) => cop(v) === '—' || !copApprossimato(d, ...dt) ? cop(v) : '~' + cop(v);   // «~» se il salto termico e' piccolo: COP approssimato
  const pt = d.prec ? d.prec.tot : {};
  const cov = d.copertura, bassa = [cov.casa, cov.acs].some(v => v != null && v < 80);
  const avvDati = bassa || nodati > 120 ? boxAvviso('Dati incompleti', `${bassa ? `Per il calcolo del COP ho potenza e portata solo per il ${Math.min(cov.casa ?? 100, cov.acs ?? 100)}% del tempo di funzionamento` : ''}${nodati > 120 ? ` ${bassa ? '(mancano' : 'Mancano'} circa ${durata(nodati)} di dati nel periodo${bassa ? ')' : ''}` : ''}. I valori sono più bassi o meno precisi del reale.`) : '';
  const html_ = `
  ${avvisoConf(d)}${avvDati}
  <div class="cards c5">
    <article class="card acc" style="--acc:var(--est)"><div class="ch"><span class="et">COP medio</span></div>
      <div class="val"><div class="n"><span>${copT(t.cop, t.dt_casa, t.dt_acs)}</span></div></div>
      <div class="sub"><span>${nomeModo('casa')} <b>${copT(t.cop_casa, t.dt_casa)}</b></span><span>${nomeModo('acs')} <b>${copT(t.cop_acs, t.dt_acs)}</b></span></div>${rigaConf(d, t.cop, pt.cop, cop, 'su', 0.1)}</article>
    <article class="card acc" style="--acc:var(--en)"><div class="ch"><span class="et">Energia elettrica</span></div>
      <div class="val"><div class="n"><span>${fm(t.el_casa + t.el_acs + t.el_sbr + t.el_riposo)}</span><i>kWh</i></div></div>
      <div class="sub"><span>${nomeModo('casa')} <b>${fm(t.el_casa)}</b></span><span>${nomeModo('acs')} <b>${fm(t.el_acs)}</b></span><span>${nomeModo('sbr')} <b>${fm(t.el_sbr)}</b></span><span>Standby <b>${fm(t.el_riposo)}</b></span>${d.prezzo_kwh > 0 ? `<span><span class="come-b" data-come="eur" role="button" tabindex="0" aria-expanded="false">Costo stimato</span> <b>${euro((t.el_casa + t.el_acs + t.el_riposo) * d.prezzo_kwh)}</b></span>` : ''}</div>${d.prezzo_kwh > 0 ? `<p class="come-t" id="come-eur" hidden><span class="nw">Riscaldamento <b>${euro(t.el_casa * d.prezzo_kwh)}</b></span><span class="nw">Acqua calda <b>${euro(t.el_acs * d.prezzo_kwh)}</b></span><span class="nw">Standby <b>${euro(t.el_riposo * d.prezzo_kwh)}</b></span></p>` : ''}${rigaConf(d, t.el_casa + t.el_acs + t.el_riposo, pt.el_casa + pt.el_acs + pt.el_riposo, v => fm(v) + ' kWh', 'giu', 1)}</article>
    ${meseCosto(d.mese)}
    <article class="card acc" style="--acc:var(--casa)"><div class="ch"><span class="et">Calore prodotto${{stimato: ' (stima)', 'in parte': ' (in parte stimato)'}[d.calore] || ''}</span></div>
      <div class="val"><div class="n"><span>${fm(t.calore_casa + t.calore_acs)}</span><i>kWh</i></div></div>
      <div class="sub"><span>${nomeModo('casa')} <b>${fm(t.calore_casa)}</b></span><span>${nomeModo('acs')} <b>${fm(t.calore_acs)}</b></span></div>${rigaConf(d, t.calore_casa + t.calore_acs, pt.calore_casa + pt.calore_acs, v => fm(v) + ' kWh', '', 1)}</article>
    <article class="card acc" style="--acc:var(--acs)"><div class="ch"><span class="et">Ore di funzionamento</span></div>
      <div class="val"><div class="n"><span>${fm(t.ore_casa + t.ore_acs)}</span><i>h</i></div></div>
      <div class="sub"><span>${nomeModo('casa')} <b>${fm(t.ore_casa)}</b></span><span>${nomeModo('acs')} <b>${fm(t.ore_acs)}</b></span></div>${rigaConf(d, t.ore_casa + t.ore_acs, pt.ore_casa + pt.ore_acs, v => fm(v) + ' h', '', 0.5)}</article>
  </div>
  ${notaConf(d)}
  <ul class="nota-cv alto"><li><i class="in"></i><span>${d.calore === 'misurato' ? 'Il calore è quello misurato dalla pompa.' : d.calore === 'in parte' ? 'Il calore è misurato dalla pompa; dove il dato manca è stimato.' : 'Il calore è una stima, non una misura.'} <button type="button" class="come-b" data-come="calc" aria-expanded="false">Come si calcola</button></span></li></ul>
  <p class="come-t alto" id="come-calc" hidden>${d.calore === 'stimato' ? 'Il calore si stima così:' : 'Dove non è misurato, il calore si stima così:'} portata dell'acqua × differenza di temperatura tra mandata e ritorno × 0,0698 (il risultato è in kW, con la portata in L/min e la temperatura in °C). Il COP è il calore prodotto diviso l'energia elettrica assorbita, e si calcola solo quando la pompa lavora (riscaldamento e acqua calda): lo standby non conta. Il totale dell'energia elettrica, invece, comprende anche lo standby.${d.energia_contatore != null ? ` Contatore della PdC nel periodo: ${fm(d.energia_contatore, 1)} kWh.` : ''}</p>
  <div class="grid2 uguali">
    <article class="card"><div class="ch"><h2>Energia elettrica al giorno</h2><div class="legg" id="lg-en">${legEf('en', null)}</div></div><div id="g-en"></div></article>
    <article class="card"><div class="ch"><h2>COP al giorno</h2><div class="legg" id="lg-cop">${legEf('cop', null)}</div></div><div id="g-cop"></div></article>
  </div>
  <div class="grid2 uguali">
    <article class="card"><div class="ch"><h2>COP in base alla temperatura esterna</h2><div class="legg" id="lg-bin">${legEf('bin', null)}</div></div><div id="g-bin"></div>
      <ul class="nota-cv"><li><i class="in"></i>Un punto = fascia di 2 °C, se la PdC ha lavorato almeno mezz'ora.</li></ul></article>
    <article class="card"><h2>Cicli di funzionamento</h2><div id="cicli">${cicliHtml(d)}</div>
      <ul class="nota-cv"><li><i class="in"></i>Un ciclo è un tratto continuo di lavoro.</li><li><i class="av"></i>Tanti cicli brevi: la PdC parte e si ferma troppo spesso.</li></ul></article>
  </div>
  ${cardBollitore(d)}
  <article class="card"><h2>Esporta per Excel</h2><div class="exp">
    <a href="/api/esporta.csv?tipo=giorni&giorni=${d.n_giorni}" download>${ICONA_SCARICA}<span><b>Riepilogo per giorno</b><small>${d.n_giorni === 1 ? 'oggi, una riga' : d.n_giorni + ' giorni, una riga al giorno'}</small></span></a>
    <a href="/api/esporta.csv?tipo=misure&giorni=7" download>${ICONA_SCARICA}<span><b>Dati grezzi</b><small>ultimi 7 giorni, ogni misura</small></span></a>
  </div></article>`;
  const box = $('#eff'); const f = JSON.stringify([d.ora, d.n_giorni, box.clientWidth]);
  if (box.dataset.f === f) return;
  box.dataset.f = f; const y0 = window.scrollY; box.innerHTML = html_;
  (S.comeAperti || []).forEach(id => apriCome(box, id, true));
  const w0 = box.querySelector('#g-en').clientWidth || 320, tel = w0 < 480, w = tel ? w0 + 15 : w0;   // telefono: i grafici escono dal padding, come in Analisi
  if (tel) ['g-en', 'g-cop', 'g-bin'].forEach(id => { $('#' + id).style.margin = '0 -6px 0 -9px'; });
  $('#g-en').innerHTML = barreGiorni(d.giorni, w, tipici(d), tel);
  $('#g-cop').innerHTML = lineeGiorni(d.giorni, w, tipici(d), tel);
  $('#g-bin').innerHTML = curvaCop(d.bins, w, tel);
  if (window.scrollY !== y0) window.scrollTo(0, y0);
}
// «Come leggerli» / «Come si calcola»: testo a scomparsa che si ricorda se era aperto
function apriCome(radice, id, apri) {
  const t = radice.querySelector('#come-' + id), b = radice.querySelector('[data-come="' + id + '"]');
  if (!t || !b) return;
  t.hidden = !apri; b.classList.toggle('on', apri); b.setAttribute('aria-expanded', apri ? 'true' : 'false');
  if (!S.comeAperti) S.comeAperti = new Set();
  apri ? S.comeAperti.add(id) : S.comeAperti.delete(id);
}
document.addEventListener('click', ev => {
  const b = ev.target.closest && ev.target.closest('[data-come]'); if (!b) return;
  apriCome(document, b.dataset.come, b.getAttribute('aria-expanded') !== 'true');
});

function cicliHtml(d) {
  const c = d.cicli, t = tileHtml;
  const dm = x => x == null ? '—' : durata(Math.round(x));
  const gr = (cl, tit, righe) => `<div class="cg ${cl}"><h3 class="eti"><i></i>${tit}</h3><div class="tiles">${righe}</div></div>`;
  return gr('c-casa', 'Riscaldamento', t('Cicli', c.casa.n) + t('Durata media', dm(c.casa.media_min))) +
    gr('c-acs', 'Acqua calda', t('Cicli', c.acs.n) + t('Durata media', dm(c.acs.media_min)) +
      (d.prezzo_kwh > 0 && c.acs.n > 0 ? t('Costo medio di un ciclo', euro(d.tot.el_acs * d.prezzo_kwh / c.acs.n)) : '')) +
    gr('c-en', 'Da tenere d’occhio', t('Cicli brevi (<10 min)', c.casa.brevi) + sbrinamentiTile(d.sbr)) + sbrinamentiElenco(d.sbr);
}
// Riquadro «Sbrinamenti» (numero · kWh): se ce ne sono, al tocco apre l'elenco a scomparsa (stesso meccanismo di «Come si calcola»)
function sbrinamentiTile(s) {
  if (!s || !s.n) return `<div class="tile"><small>Sbrinamenti</small><b>${s ? 0 : '—'}</b></div>`;
  return `<div class="tile" data-come="sbr" role="button" tabindex="0" aria-expanded="false"><small>Sbrinamenti</small><b>${s.n}</b>${s.kwh != null ? `<i>· <b>${num(s.kwh, 1)}</b> kWh</i>` : ''}</div>`;
}
function sbrinamentiElenco(s) {
  if (!s || !s.n) return '';
  const gr = v => num(Math.round(v) + 0, 0) + ' °C', quando = t => new Date(t * 1000).toLocaleDateString('it-IT', {day: 'numeric', month: 'short'}) + ' · ' + hhmm(t);
  const riga = x => `<div class="sr"><span>${quando(x.ts)}</span><span>${x.incorso ? 'in corso' : x.min + ' min'}</span><span>${x.kwh != null ? '~' + num(x.kwh, 2) : '—'}</span><span>${x.esterna != null ? gr(x.esterna) : '—'}</span></div>`;
  const v = [s.media_min != null ? num(s.media_min, 0) + ' min' : '', s.kwh != null && s.n ? '~' + num(s.kwh / s.n, 2) + ' kWh' : '', s.esterna != null ? gr(s.esterna) : ''].filter(Boolean).map(t => `<span class="pill">${t}</span>`);
  const testa = `<div class="tiles"><div class="tile"><span class="mut">Media</span> ${v.join(' ')}</div></div>`;
  return `<div class="come-t sbr" id="come-sbr" hidden>${testa}<div>${s.elenco.map(riga).join('')}</div></div>`;
}

// Giorni "tipici" (solo con Confronta): per ogni giorno, consumo e COP normali per il suo freddo. Vuoto se non ce ne sono abbastanza.
const tipici = d => S.confronto && d.tipici && Object.keys(d.tipici).length ? d.tipici : null;
function barreGiorni(giorni, W, tip, tel) {
  const H = 210, R = tel ? 7 : 6, T = 14, B = 24, ph = H - T - B, n = giorni.length;
  let L = 34, pw = W - L - R;
  const tot = g => g.el_casa + g.el_acs + g.el_sbr + g.el_riposo, mx = Math.max(1, ...giorni.map(tot), ...(tip ? Object.values(tip).map(t => t.el) : []));
  const sc = scalaNice(0, mx, 4); sc.lo = 0;
  L = larghezzaNumeriY(sc, tel); pw = W - L - R;
  const Y = v => T + ph - v / sc.hi * ph, bw = Math.min(46, pw / n * 0.7), cx = i => L + pw / n * (i + 0.5);
  let s = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" data-ef="en">`;
  EF.en = {xs: giorni.map((_, i) => cx(i)), lab: giorni.map(giornoBreve), L, pw, T,
    // etichetta = valore del segmento (rosso, blu, standby) sotto il dito; sopra la barra niente (il totale e' gia' scritto sulla barra)
    seg: (i, yy) => { const g = giorni[i]; let y0 = Y(0);
      for (const [k, nome] of [['el_riposo', 'Standby'], ['el_sbr', nomeModo('sbr')], ['el_acs', nomeModo('acs')], ['el_casa', nomeModo('casa')]]) { const h = g[k] / sc.hi * ph; if (yy >= y0 - h || k === 'el_riposo' && yy >= y0) return `${nome} ${num(g[k], 1)} kWh`; y0 -= h; }
      return null; }};
  s += grigliaY(sc, Y, L, W, R);
  giorni.forEach((g, i) => {
    let y = Y(0);
    [['el_riposo', '#3a4558'], ['el_sbr', COLS.sbr], ['el_acs', COLS.acs], ['el_casa', COLS.casa]].forEach(([k, c]) => {
      const h = g[k] / sc.hi * ph; if (h <= 0) return; y -= h;
      s += `<rect x="${(cx(i) - bw / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(0.5, h).toFixed(1)}" fill="${c}" rx="2"><title>${giornoBreve(g)}: ${k.replace('el_', '')} ${num(g[k], 1)} kWh</title></rect>`;
    });
    const t = tip && tip[g.giorno];
    if (t && Y(t.el) < y && y - Y(t.el) < 15) y = Y(t.el);
    if (t) {
      const yt = Y(t.el).toFixed(1), tt = `${giornoBreve(g)}: ${num(tot(g), 1)} kWh · tipico per ${num(t.esterna, 0)}°C esterni: ${num(t.el, 1)} kWh (da ${t.n} giorni simili)`;
      s += `<line x1="${(cx(i) - bw / 2 - 3).toFixed(1)}" x2="${(cx(i) + bw / 2 + 3).toFixed(1)}" y1="${yt}" y2="${yt}" class="tip-l"><title>${tt}</title></line>`;
      if (t.sopra) s += `<circle cx="${cx(i).toFixed(1)}" cy="${(y - (n <= 10 ? 17 : 8)).toFixed(1)}" r="3.2" class="tip-a"><title>${tt} — sopra il normale</title></circle>`;
    }
    if (n <= 10) s += `<text x="${cx(i).toFixed(1)}" y="${(y - 4).toFixed(1)}" text-anchor="middle" class="vt" data-i="${i}">${num(tot(g), 1)}</text>`;
    if (n <= 10 || i % Math.ceil(n / 7) === 0) s += `<text x="${cx(i).toFixed(1)}" y="${H - 7}" text-anchor="middle">${giornoBreve(g)}</text>`;
  });
  return s + curEf(T, ph) + '</svg>';
}

function lineeGiorni(giorni, W, tip, tel) {
  const H = 210, R = tel ? 7 : 6, T = 14, B = 24, ph = H - T - B, n = giorni.length;
  let L = 34, pw = W - L - R;
  const vals = giorni.flatMap(g => [g.cop_casa, g.cop_acs, ...(tip && tip[g.giorno] ? [tip[g.giorno].cop_casa, tip[g.giorno].cop_acs] : [])]).filter(v => v != null);
  const sc = scalaNice(0, Math.max(5, ...(vals.length ? vals : [0])), 5); sc.lo = 0;
  L = larghezzaNumeriY(sc, tel); pw = W - L - R;
  const Y = v => T + ph - v / sc.hi * ph, X = i => n === 1 ? L + pw / 2 : L + pw * i / (n - 1);
  let s = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" data-ef="cop">`;
  EF.cop = {xs: giorni.map((_, i) => X(i)), lab: giorni.map(giornoBreve), L, pw, T, dots: i => ['cop_casa', 'cop_acs'].map(k => giorni[i][k] == null ? null : Y(giorni[i][k]))};
  s += grigliaY(sc, Y, L, W, R);
  giorni.forEach((g, i) => { if (n <= 10 || i % Math.ceil(n / 7) === 0) s += `<text x="${X(i).toFixed(1)}" y="${H - 7}" text-anchor="${i === n - 1 && n > 1 ? 'end' : 'middle'}">${giornoBreve(g)}</text>`; });
  [['cop_casa', COLS.casa], ['cop_acs', COLS.acs]].forEach(([k, c]) => {
    let p = '', prec = false;
    giorni.forEach((g, i) => { if (g[k] == null) { prec = false; return; } p += (prec ? 'L' : 'M') + X(i).toFixed(1) + ' ' + Y(g[k]).toFixed(1) + ' '; prec = true; });
    if (tip) {   // COP tipico per il freddo di ciascun giorno: linea tratteggiata sottile
      let q = '', pq = false;
      giorni.forEach((g, i) => { const v = tip[g.giorno] && tip[g.giorno][k]; if (v == null) { pq = false; return; } q += (pq ? 'L' : 'M') + X(i).toFixed(1) + ' ' + Y(v).toFixed(1) + ' '; pq = true; });
      if (q) s += `<path d="${q}" fill="none" stroke="${c}" stroke-width="1.4" stroke-dasharray="4 4" opacity=".6"/>`;
    }
    s += `<path d="${p}" fill="none" stroke="${c}" stroke-width="2.2" stroke-linejoin="round"/>`;
    giorni.forEach((g, i) => { if (g[k] != null) { const tv = tip && tip[g.giorno] && tip[g.giorno][k];
      s += `<circle cx="${X(i).toFixed(1)}" cy="${Y(g[k]).toFixed(1)}" r="${n > 14 ? 2.5 : 3.5}" fill="${c}"><title>${giornoBreve(g)}: COP ${copApprossimato(EF.d, g[k === 'cop_casa' ? 'dt_casa' : 'dt_acs']) ? '~' : ''}${num(g[k], 2)}${tv != null ? ` · tipico per ${num(tip[g.giorno].esterna, 0)}°C esterni: ${num(tv, 2)}` : ''}</title></circle>`; } });
  });
  return s + curEf(T, ph, [COLS.casa, COLS.acs]) + '</svg>';
}

function curvaCop(bins, W, tel) {
  const H = 210, R = tel ? 7 : 6, T = 14, B = 34, ph = H - T - B;
  let L = 34, pw = W - L - R;
  const tutti = [...bins.casa, ...bins.acs];
  if (!tutti.length) return '<div class="vuoto">Servono più ore di funzionamento per questo grafico.</div>';
  const x0 = Math.min(...tutti.map(b => b.da)), x1 = Math.max(...tutti.map(b => b.a)), mx = Math.max(5, ...tutti.map(b => b.cop));
  const sc = scalaNice(0, mx, 5); sc.lo = 0;
  L = larghezzaNumeriY(sc, tel); pw = W - L - R;
  const X = t => L + (t - x0) / Math.max(1, x1 - x0) * pw, Y = v => T + ph - v / sc.hi * ph;
  let s = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" data-ef="bin">`;
  const das = [...new Set(tutti.map(b => b.da))].sort((a, b) => a - b);
  EF.bin = {bins: das, xs: das.map(t => X(t + 1)), lab: das.map(t => `${t}…${t + 2} °C`), L, pw, T,
    dots: i => ['casa', 'acs'].map(m => { const b = bins[m].find(x => x.da === das[i]); return b ? Y(b.cop) : null; })};
  s += grigliaY(sc, Y, L, W, R);
  for (let t = Math.ceil(x0 / 2) * 2; t <= x1; t += (x1 - x0 > 20 ? 5 : 2)) s += `<text x="${X(t).toFixed(1)}" y="${H - 16}" text-anchor="${X(t) > W - 14 ? 'end' : 'middle'}">${t}°</text>`;
  s += `<text x="${(L + pw / 2).toFixed(1)}" y="${H - 2}" text-anchor="middle" class="ass">Temperatura esterna</text>`;
  [['casa', COLS.casa], ['acs', COLS.acs]].forEach(([k, c]) => {
    const b = bins[k]; if (!b.length) return;
    const P = b.map(x => [X((x.da + x.a) / 2), Y(x.cop)]);
    s += `<path d="${P.map((p, i) => (i ? 'L' : 'M') + p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join(' ')}" fill="none" stroke="${c}" stroke-width="2.2" stroke-linejoin="round"/>`;
    b.forEach((x, i) => { s += `<circle cx="${P[i][0].toFixed(1)}" cy="${P[i][1].toFixed(1)}" r="4" fill="${c}"><title>${x.da}…${x.a} °C esterni: COP ${num(x.cop, 2)} (${num(x.ore, 1)} h)</title></circle>`;
      if (b.length <= 12) s += `<text x="${P[i][0].toFixed(1)}" y="${(P[i][1] + (k === 'casa' ? -8 : 15)).toFixed(1)}" text-anchor="middle" class="vt">${num(x.cop, 1)}</text>`; });   // rosso: valore sopra il punto, blu: sotto
  });
  return s + curEf(T, ph, [COLS.casa, COLS.acs]) + '</svg>';
}

// ---------- Impostazioni ----------
function fa(t) { if (!t) return 'mai'; const s = ora() - t; return s < 90 ? 'adesso' : s < 5400 ? Math.round(s / 60) + ' min fa' : s < 172800 ? Math.round(s / 3600) + ' ore fa' : Math.round(s / 86400) + ' giorni fa'; }
// "da quanto" (senza "fa"): acceso da 2 minuti, da 3 ore, da 4 giorni
function daQuanto(t) {
  if (!t) return '—'; const s = Math.max(0, ora() - t), n = (v, u, p) => `${v} ${v === 1 ? u : p}`;
  if (s < 90) return 'meno di un minuto';
  if (s < 5400) return n(Math.round(s / 60), 'minuto', 'minuti');
  if (s < 172800) return n(Math.round(s / 3600), 'ora', 'ore');
  return n(Math.round(s / 86400), 'giorno', 'giorni');
}
const SEP = ' <span class="sep">·</span> ';
const pallino = (cls, t) => `<span class="pill ${cls}">${t}</span>`;

function statoImpostazioni(st) {
  const s = st.fonte, n = st.netatmo, t = st.telegram, db = st.database;
  const x = s && s.accesso;
  const acc = x ? esc(x.testo) + (x.stato ? SEP + pallino(x.cls, x.stato) : '') + (x.ora ? `${SEP}<small class="mut">${esc(x.nota)} ${hhmm(x.ora)}</small>` : '') : '';
  const ok = (v, msg) => v ? pallino('si', 'OK') : pallino('bad', msg || 'Problema');
  return [
    ...(s ? [...(acc ? [riga(`${esc(s.nome)} · accesso`, acc)] : []),
    s.messaggio ? boxAvviso(`${esc(s.nome)} · ${esc(s.lettura || 'ultima lettura')} non riuscita`, esc(s.messaggio), 'errore')
      : riga(`${esc(s.nome)} · ${esc(s.lettura || 'ultima lettura')}`, `${ok(s.ultimo_ok)}${SEP}<small class="mut">${fa(s.ultimo_ok)}</small>`),
    ...s.righe.map(r => riga(`${esc(s.nome)} · ${esc(r.et)}`, pallino(r.cls, esc(r.testo)) + (r.nota ? `${SEP}<small class="mut">${esc(r.nota)}</small>` : '')))] : []),
    n.configurato && n.messaggio ? boxAvviso('Netatmo · Smarther: problema', esc(n.messaggio), 'errore')
      : riga('Netatmo · Smarther', !n.configurato ? pallino('no', 'non configurato') : `${ok(n.ultimo_ok)}${SEP}<small class="mut">${fa(n.ultimo_ok)}</small>`),
    ...(st.fonte_dal ? [riga('Dati della pompa', `${esc(st.fonte_dal.nome)}${SEP}<small class="mut">dal ${dm(st.fonte_dal.ts)}</small>`)] : []),
    t.abilitato && (t.problema || t.messaggio) ? boxAvviso(t.problema ? 'Telegram da configurare' : 'Telegram: ultimo invio fallito', esc(t.problema || t.messaggio), 'errore')
      : riga('Telegram', !t.abilitato ? pallino('off', 'spento') : pallino('si', 'attivo') + (t.ultimo_ok ? `${SEP}<small class="mut">ultimo messaggio ${fa(t.ultimo_ok)}</small>` : '')),
    riga('Database', `${num(db.righe, 0)} misure${db.mb != null ? ' · ' + num(db.mb, 1) + ' MB' : ''}${db.dal ? ' <small class="mut">dal ' + dm(db.dal).slice(0, 5) + '</small>' : ''}`),
    riga('Anomalie aperte', st.eventi_aperti ? pallino('bad', st.eventi_aperti) : pallino('si', 'nessuna')),
    riga('Versione', `${esc(st.versione)} <small class="mut">· Python ${esc(st.python)} · acceso da ${daQuanto(st.avviato)}</small>${SEP}<a class="lnk" href="#/changelog">Changelog</a>`),
  ].join('');
}

// ---------- Dispositivi ----------
const dataLunga = t => new Date(t * 1000).toLocaleString('it-IT', {day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit'});
const logoImg = (d, nome, alt, cls = '') => {
  const u = d.loghi && d.loghi[nome];
  return u ? `<img class="dev-logo lg-${esc(nome)} ${cls} ${d.loghi_bianchi ? 'bianco' : ''}" src="${esc(u)}" alt="${esc(alt)}">` : '';
};
function logoTitolo(d) {
  const el = document.getElementById('c-et'); if (!el) return;
  const u = d.loghi && d.loghi.smarther, k = (u || '') + '|' + d.loghi_bianchi;
  if (el.dataset.k === k) return;
  el.dataset.k = k;
  el.innerHTML = u ? `Casa · <img class="logo-et ${d.loghi_bianchi ? 'bianco' : ''}" src="${esc(u)}" alt="Smarther">` : 'Casa · Smarther';
}
// dove nel testo c'e' la parola "Netatmo", se l'utente ha il suo logo lo mostro al posto della scritta
function conLogo(d, testo) {
  const u = d.loghi && d.loghi.netatmo, t = esc(testo);
  return u ? t.replace(/Netatmo/g, `<img class="nel-testo ${d.loghi_bianchi ? 'bianco' : ''}" src="${esc(u)}" alt="Netatmo">`) : t;
}
function rigaDisp(r, d) {
  let v;
  if (r.v == null) v = '<span class="mut">—</span>';
  else if (r.k === 'd') v = esc(dataLunga(r.v));
  else if (r.k === 'b') v = `<span class="pill ${esc(r.cls)}">${esc(r.v)}</span>`;
  else if (r.k === 'l') v = `<span class="marca-riga">${logoImg(d, r.logo, r.v, 'in-riga') || esc(r.v)}${r.nota ? `<span class="mut con">${conLogo(d, r.nota)}</span>` : ''}</span>`;
  else if (r.k === 'c') v = `<span class="cv"><span class="val-c">${esc(r.v)}</span><button type="button" class="copia" data-copia="${esc(r.v)}" title="Copia" aria-label="Copia ${esc(r.et)}">Copia</button></span>`;
  else v = esc(r.v);
  return `<div class="riga"><span>${esc(r.et).replace(/Wi-Fi/g, 'Wi\u2011Fi')}</span><b>${v}${r.nota && r.k !== 'l' ? `<small class="mut nota-r">${esc(r.nota)}</small>` : ''}</b></div>`;
}
function schedaDisp(s, d) {
  const marca = logoImg(d, s.loghi[0], s.marca) || `<span class="dev-marca">${esc(s.marca)}</span>`;
  return `<article class="card dev">
    <div class="dev-head">
      <div class="dev-id">${marca}<div><h2>${esc(s.titolo)}</h2><small class="mut">${conLogo(d, s.sotto)}</small></div></div>
      <div class="dev-st"><span class="pill ${esc(s.stato.cls)}">${esc(s.stato.testo.toUpperCase())}</span><small class="mut">ultimo dato ${s.ultimo_dato ? fa(s.ultimo_dato) : 'mai'}</small></div>
    </div>
    ${s.gruppi.map(g => `<section class="dev-gr"><h3 class="eti">${esc(g.titolo)}</h3>${g.righe.map(r => rigaDisp(r, d)).join('')}</section>`).join('')}
  </article>`;
}
const TAB_DISP = [['', 'Dispositivi'], ['installatore', 'Regolazioni']];
const tabsDisp = () => `<nav class="sub-tabs" aria-label="Sezioni">${TAB_DISP.map(([k, t]) => `<a href="#/dispositivi${k ? '/' + k : ''}" class="${S.sub === k || (k === '' && S.sub !== 'installatore') ? 'on' : ''}">${t}</a>`).join('')}</nav>`;
S.fsvAperti = S.fsvAperti || new Set(['20']);
document.addEventListener('toggle', e => {
  const g = e.target && e.target.dataset && e.target.dataset.fsv; if (!g) return;
  if (e.target.open) S.fsvAperti.add(g); else S.fsvAperti.delete(g);
}, true);
// ---- impostazioni installatore: lettura, cronologia e modifica (lucchetto di 30 s, poi matita, poi conferma) ----
// la matita ✎ sulla riga: attiva solo con le modifiche sbloccate e da casa
const bottoneMatita = (attr, sbl, occ, aria, titolo) => `<button type="button" class="matita" ${attr} ${sbl && !occ && !S.fuori ? '' : 'disabled'} aria-label="${aria}" title="${S.fuori ? 'Solo dal tunnel SSH' : sbl ? titolo : 'Prima sblocca le modifiche'}">✎</button>`;
S.sbloccoFsv = S.sbloccoFsv || 0; S.fsvMod = S.fsvMod || null; S.fsvVal = S.fsvVal || ''; S.fsvErr = S.fsvErr || ''; S.fsvOcc = false;
// chiude gli editor aperti nella scheda Regolazioni (FSV, regolazione, boost): se ne tiene aperto uno alla volta
function chiudiEditor() { S.fsvMod = null; S.fsvErr = ''; S.regMod = null; S.regErr = ''; S.boostApri = false; S.boostErr = ''; }
function armaSbloccoFsv() { clearTimeout(S.tLockFsv); S.sbloccoFsv = Date.now() + 30000; S.tLockFsv = setTimeout(() => { S.sbloccoFsv = 0; chiudiEditor(); ridisegnaInstallatore(); }, 30200); }
function ridisegnaInstallatore() { if (S.dati && S.pagina === 'dispositivi' && S.sub === 'installatore') disegnaDispositivi(S.dati); }
function trovaFsv(id) { const i = S.dati && S.dati.installatore; if (!i) return null; for (const g of i.gruppi) { const r = g.righe.find(x => x.id === id); if (r) return r; } return null; }
const bottoniEditor = (k, conferma) => `<div class="fe-b"><button type="button" class="sec piccolo" data-${k}-annulla ${S[k + 'Occ'] ? 'disabled' : ''}>Annulla</button><button type="button" class="piccolo cambia" data-${k}-conf ${S[k + 'Occ'] ? 'disabled' : ''}>${S[k + 'Occ'] ? 'Invio…' : conferma}</button></div>`;
const numero = s => Number(String(s).replace(',', '.'));     // «21,5» o «21.5» -> 21.5 (NaN se non e' un numero)
function editorFsv(r) {
  const campo = r.opzioni
    ? `<select data-fsv-val aria-label="Nuovo valore di ${esc(r.id)}">${r.opzioni.map(([k, t]) => `<option value="${k}" ${String(k) === String(S.fsvVal) ? 'selected' : ''}>${esc(t)} · ${k}</option>`).join('')}</select>`
    : `<input type="number" inputmode="numeric" step="1" min="${r.lo}" max="${r.hi}" data-fsv-val value="${esc(S.fsvVal)}" aria-label="Nuovo valore di ${esc(r.id)}"> <span class="mut">${esc(r.unita)}</span>`;
  return `<div class="fsv-edit"><div class="fe-t">Modifica ${esc(r.id)} · ${esc(r.nome)}</div>
    <div class="fe-r"><span class="mut">Ora</span><b>${esc(r.v)}</b></div>
    <div class="fe-r"><span class="mut">Nuovo valore</span><span>${campo}</span></div>
    ${r.nota ? `<small class="mut">${esc(r.nota)}</small>` : ''}
    ${r.limiti ? `<small class="mut">Limiti del manuale: ${esc(r.limiti)}</small>` : ''}
    <small class="mut">Il valore parte dal pannello alla pompa tramite ${esc(S.dati.fonte.nome)}. Poi va riletto: finché la pompa non lo conferma, la riga dice «in attesa».</small>
    ${S.fsvErr ? boxAvviso('Da controllare', esc(S.fsvErr), 'errore') : ''}
    ${bottoniEditor('fsv', 'Cambia nella pompa')}</div>`;
}
function rigaFsv(r) {
  const sbl = Date.now() < S.sbloccoFsv;
  const fuori = r.fuori ? ' <span class="pill bad" title="Fuori dai limiti indicati dal manuale">fuori limiti</span>' : '';
  const note = [];
  if (r.limiti) note.push(esc(r.limiti));
  const cambio = r.cambio ? `<small class="mut nota-r">visto cambiato il ${esc(dataLunga(r.cambio.ts))} (prima: ${esc(r.cambio.prima)})</small>` : '';
  const attesa = r.attesa ? `<small class="nota-r in-attesa">in attesa: richiesto ${esc(r.attesa.dopo)} alle ${esc(hhmm(r.attesa.ts))}${r.attesa.vecchia ? ', la pompa non l’ha ancora confermato (controlla sul suo pannello).' : ''}</small>` : '';
  const matita = r.modificabile && !S.fuori ? bottoneMatita(`data-fsv-mod="${esc(r.id)}"`, sbl, S.fsvOcc, `Modifica ${esc(r.id)}`, 'Modifica questa impostazione') : '';
  const riga = `<div class="riga"><span><i class="fsv-id">${esc(r.id)}</i>${esc(r.nome)}</span><b><span class="val-c">${esc(r.v)}${fuori}</span>${note.length ? `<small class="mut nota-r nw">${note.join(' · ')}</small>` : ''}${cambio}${attesa}</b>${matita}</div>`;
  return riga + (sbl && S.fsvMod === r.id ? editorFsv(r) : '');
}
const PER_PAG_FSV = 6;
function cronologiaFsv(lista) {
  if (!lista || !lista.length) return `<article class="card dev"><div class="ch"><h2>Cronologia modifiche</h2></div><p class="nota-sez">Nessun cambio visto da quando il pannello osserva.</p></article>`;
  const [pagina, nav] = paginaDi(lista, 'pagFsv', PER_PAG_FSV);
  const righe = pagina.map(v => {
    const fonte = v.fonte === 'pannello'
      ? (v.stato === 'in attesa' ? `chiesto dal pannello, in attesa della pompa` : v.stato === 'non confermata' ? `chiesto dal pannello, la pompa non l’ha confermato` : v.stato ? 'chiesto dal pannello (già a quel valore)' : `cambiato dal pannello${v.ip ? ' (' + esc(v.ip) + ')' : ''}`)
      : 'letto dalla pompa';
    return `<div class="riga"><span>${esc(dataLunga(v.ts))}</span><b>${esc(v.id)} · ${esc(v.nome)}<small class="mut nota-r">${esc(v.prima)} → ${esc(v.dopo)}</small><small class="mut nota-r">${fonte}</small></b></div>`;
  }).join('');
  return `<article class="card dev"><div class="ch"><h2>Cronologia modifiche</h2></div>
    <p class="nota-sez">I cambi che il pannello ha visto nelle impostazioni, con il valore di prima. La data è quella in cui il pannello ha visto il valore nuovo: ${esc(S.dati.fonte.nome)} può essere in ritardo rispetto alla pompa.</p>${righe}${nav}</article>`;
}
function disegnaInstallatore(d) {
  S.fuori = d.da_casa === false;     // da fuori casa: FSV, temperatura/modo dell'acqua e boost restano bloccati
  const i = d.installatore, testa = cardRegolazioni(d);
  if (!i || !i.totale) return testa + `<article class="card dev"><div class="vuoto">La pompa non ha ancora comunicato impostazioni installatore. Appena ${esc(S.dati.fonte.nome)} le manda, compaiono qui (il pannello le legge ogni ora circa).</div></article>`;
  const testo = i.gruppi.map(g => `${g.titolo}\n` + g.righe.map(r => `${r.id}  ${r.nome}: ${r.v}`).join('\n')).join('\n\n');
  const sommario = [`<b>${i.totale}</b> impostazioni`, i.cambiati ? `<b>${i.cambiati}</b> cambiate da quando il pannello osserva` : '', i.fuori ? `<b class="rosso">${i.fuori}</b> fuori limiti` : '', i.letto ? `lette ${esc(fa(i.letto))}` : ''].filter(Boolean).join(' · ');
  return testa + `<article class="card dev">
    <div class="ch"><h2>Impostazioni installatore (FSV)</h2><span class="ch-b"><button type="button" class="copia" data-copia="${esc(testo)}" title="Copia tutto l'elenco">Copia elenco</button></span></div>
    <p class="nota-sez">${sommario}</p>
    <p class="nota-sez">Sono i valori che la pompa comunica tramite ${esc(S.dati.fonte.nome)} (i codici FSV del manuale). L'intervallo sotto ogni valore è quello del manuale Samsung EHS Mono e può variare da modello a modello. ${S.fuori ? '' : 'Per cambiarne uno: «Sblocca modifiche» in alto, la matita ✎ della riga, il nuovo valore e la conferma.'}</p>
  </article>` + i.gruppi.map(g => `<details class="card dev fsv-gr" data-fsv="${esc(g.id)}" ${S.fsvAperti.has(g.id) || (S.fsvMod && g.righe.some(r => r.id === S.fsvMod)) ? 'open' : ''}><summary><span class="t">${esc(g.titolo)}</span><span class="d">${g.righe.length} impostazioni</span></summary>${g.righe.map(rigaFsv).join('')}</details>`).join('') + cronologiaFsv(i.cronologia);
}
// pagine «‹ 1 di N ›» (cronologia FSV e registro comandi): chiave = campo di S che tiene la pagina corrente
const pagNav = (k, tot) => tot > 1 ? `<div class="pager"><button type="button" data-pag="${k}:-1" ${S[k] === 0 ? 'disabled' : ''} aria-label="Più recenti">‹</button><span>${S[k] + 1} di ${tot}</span><button type="button" data-pag="${k}:1" ${S[k] >= tot - 1 ? 'disabled' : ''} aria-label="Meno recenti">›</button></div>` : '';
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
    clearTimeout(S.tLockFsv);
    if (Date.now() < S.sbloccoFsv) { S.sbloccoFsv = 0; chiudiEditor(); } else armaSbloccoFsv();
    ridisegnaInstallatore(); return;
  }
  const m = t.closest('[data-fsv-mod]');
  if (m && !m.disabled) {
    const r = trovaFsv(m.dataset.fsvMod); if (!r) return;
    chiudiEditor(); S.fsvMod = r.id; S.fsvVal = r.n == null ? '' : String(r.n);
    armaSbloccoFsv(); ridisegnaInstallatore(); return;
  }
  if (t.closest('[data-fsv-annulla]')) { S.fsvMod = null; S.fsvErr = ''; armaSbloccoFsv(); ridisegnaInstallatore(); return; }
  if (t.closest('[data-fsv-conf]')) confermaFsv();
});
async function confermaFsv() {
  const r = trovaFsv(S.fsvMod); if (!r || S.fsvOcc) return;
  const nuovo = numero(S.fsvVal);
  const err = m => { S.fsvErr = m; armaSbloccoFsv(); ridisegnaInstallatore(); };
  if (S.fsvVal === '' || !Number.isFinite(nuovo)) return err('Scrivi o scegli un valore.');
  if (nuovo !== Math.round(nuovo)) return err('Queste impostazioni vanno a numeri interi.');
  if (nuovo === r.n) return err('È già a questo valore.');
  if (!r.opzioni && (nuovo < r.lo || nuovo > r.hi)) return err('Fuori dai limiti del manuale (' + r.limiti + ').');
  const opz = r.opzioni && r.opzioni.find(o => Number(o[0]) === nuovo);
  const descr = opz ? `${opz[1]} · ${nuovo}` : `${nuovo} ${r.unita}`.trim();
  armaSbloccoFsv();
  if (!window.confirm(`Stai per cambiare un'impostazione installatore della pompa di calore.\n\n${r.id} · ${r.nome}\nOra: ${r.v}\nNuovo: ${descr}\n\nUn valore sbagliato può far lavorare male la pompa. Confermi?`)) return;
  inviaOp('fsv', '/api/fsv', {codice: r.id, valore: nuovo}, `${r.id}: modifica inviata, aspetto che la pompa la confermi`, () => { S.fsvMod = null; }, 'Modifica non riuscita', 'la modifica è partita, controlla la cronologia');
}
// invio di un cambio alla pompa (FSV, regolazione, boost): k = prefisso dello stato in S (fsv/reg/boost: Occ = in corso, Err = messaggio)
async function inviaOp(k, url, corpo, okMsg, fine, erroreDef, partito) {
  S[k + 'Occ'] = true; S[k + 'Err'] = ''; ridisegnaInstallatore();
  try {
    const x = await inviaPost(url, corpo);
    if (x.ok) { toast(okMsg); fine(); carica(); }
    else { S[k + 'Err'] = x.errore || erroreDef; toast(erroreDef, true); }
  } catch { S[k + 'Err'] = `Il pannello non risponde: non so se ${partito}.`; toast('Il pannello non risponde', true); }
  S[k + 'Occ'] = false; armaSbloccoFsv(); ridisegnaInstallatore();
}
// ---- regolazioni: temperatura e modo dell'acqua calda, modo della pompa (stesso lucchetto degli FSV) ----
S.regMod = S.regMod || null; S.regVal = S.regVal || ''; S.regErr = S.regErr || ''; S.regOcc = false;
function trovaReg(cosa) { return S.dati && S.dati.regolazioni ? S.dati.regolazioni[cosa] : null; }
function editorReg(r) {
  const opz = r.opzioni && r.opzioni.find(o => String(o[0]) === String(S.regVal));
  const campo = r.opzioni
    ? `<select data-reg-val aria-label="Nuovo valore: ${esc(r.nome)}">${r.opzioni.map(o => `<option value="${esc(o[0])}" ${String(o[0]) === String(S.regVal) ? 'selected' : ''}>${esc(o[1])}</option>`).join('')}</select>`
    : `<input type="number" inputmode="numeric" step="1" min="${r.lo}" max="${r.hi}" data-reg-val value="${esc(S.regVal)}" aria-label="Nuovo valore: ${esc(r.nome)}"> <span class="mut">${esc(r.unita)}</span>`;
  return `<div class="fsv-edit"><div class="fe-t">Modifica · ${esc(r.nome)}</div>
    <div class="fe-r"><span class="mut">Ora</span><b>${esc(r.testo)}</b></div>
    <div class="fe-r"><span class="mut">Nuovo valore</span><span>${campo}</span></div>
    ${r.lo != null ? `<small class="mut">Limiti della pompa: da ${r.lo} a ${r.hi} ${esc(r.unita)}</small>` : ''}
    ${opz && opz[2] ? boxAvviso('Attenzione', esc(opz[2])) : ''}
    <small class="mut">Il comando parte dal pannello alla pompa tramite ${esc(S.dati.fonte.nome)}. Poi va riletto: finché la pompa non lo conferma, la riga dice «in attesa».</small>
    ${S.regErr ? boxAvviso('Da controllare', esc(S.regErr), 'errore') : ''}
    ${bottoniEditor('reg', 'Cambia nella pompa')}</div>`;
}
function rigaReg(r) {
  if (!r) return '';
  const sbl = Date.now() < S.sbloccoFsv;
  const attesa = r.attesa ? `<small class="nota-r in-attesa">in attesa: richiesto ${esc(r.attesa.dopo)} alle ${esc(hhmm(r.attesa.ts))}, la pompa non l’ha ancora confermato.</small>` : '';
  const matita = r.modificabile && !S.fuori ? bottoneMatita(`data-reg-mod="${esc(r.cosa)}"`, sbl, S.regOcc, `Modifica: ${esc(r.nome)}`, 'Modifica') : '';
  return `<div class="riga"><span>${esc(r.nome)}</span><b><span class="val-c">${esc(r.testo)}</span>${attesa}</b>${matita}</div>` + (sbl && S.regMod === r.cosa ? editorReg(r) : '');
}
function cardRegolazioni(d) {
  const g = d.regolazioni; if (!g) return '';
  const sbl = Date.now() < S.sbloccoFsv;
  const lock = S.fuori ? '' : `<span class="ch-b"><button type="button" class="sec piccolo ${sbl ? 'sbloccato' : ''}" id="b-lock-fsv" ${S.dati.fonte.comanda ? '' : 'disabled'}>${sbl ? 'Modifiche sbloccate · Blocca' : 'Sblocca modifiche'}</button></span>`;
  const testo = !S.dati.fonte.comanda ? `Qui sotto i valori della pompa. Con ${esc(S.dati.fonte.nome)} per ora non si possono cambiare.`
    : S.fuori ? 'Qui sotto i valori attuali della pompa.'
    : `Per cambiare un valore (qui sotto o negli FSV): «Sblocca modifiche» (restano sbloccate 30 secondi dall’ultima azione), la matita ✎, il nuovo valore e la conferma. La pompa deve poi comunicare il valore nuovo: ${esc(S.dati.fonte.nome)} può metterci un po’, e finché non lo fa la riga dice «in attesa».`;
  const avviso = S.fuori ? boxAvviso('Sola lettura', 'Sei collegato da internet: le modifiche (FSV, acqua calda, Boost, modo della pompa) si fanno solo aprendo il pannello dal tunnel SSH.') : '';
  return `<article class="card dev"><div class="ch"><h2>Regolazioni</h2>${lock}</div>
    <p class="nota-sez">${testo}</p></article>${avviso}
    <article class="card dev"><div class="ch"><h2>Acqua calda</h2></div>${rigaReg(g.acs_setpoint)}${rigaReg(g.acs_modo)}${rigaBoost(d.boost)}</article>
    <article class="card dev"><div class="ch"><h2>Pompa</h2></div>${rigaReg(g.pompa_modo)}<p class="nota-sez">Il modo «Riscaldamento» è quello giusto d’inverno; «Raffrescamento» serve d’estate.</p></article>`;
}
async function confermaReg() {
  const r = trovaReg(S.regMod); if (!r || S.regOcc) return;
  const err = m => { S.regErr = m; armaSbloccoFsv(); ridisegnaInstallatore(); };
  let valore = S.regVal, descr, avviso = '';
  if (r.opzioni) {
    const o = r.opzioni.find(x => String(x[0]) === String(valore)); if (!o) return err('Scegli un valore.');
    descr = o[1]; avviso = o[2] || '';
    if (String(o[0]) === String(r.valore)) return err('È già a questo valore.');
  } else {
    const n = numero(valore);
    if (valore === '' || !Number.isFinite(n)) return err('Scrivi un valore.');
    if (n !== Math.round(n)) return err('La temperatura va a gradi interi.');
    if (n < r.lo || n > r.hi) return err(`Fuori dai limiti della pompa (da ${r.lo} a ${r.hi} ${r.unita}).`);
    if (n === Number(r.valore)) return err('È già a questo valore.');
    valore = n; descr = `${n} ${r.unita}`;
  }
  armaSbloccoFsv();
  if (!window.confirm(`Stai per cambiare una regolazione della pompa di calore.\n\n${r.nome}\nOra: ${r.testo}\nNuovo: ${descr}\n${avviso ? '\n' + avviso + '\n' : ''}\nConfermi?`)) return;
  inviaOp('reg', '/api/regolazioni', {cosa: r.cosa, valore}, `${r.nome}: comando inviato, aspetto che la pompa lo confermi`, () => { S.regMod = null; }, 'Comando non riuscito', 'il comando è partito, controlla più tardi');
}
document.addEventListener('click', e => {
  const t = e.target; if (!t.closest) return;
  const m = t.closest('[data-reg-mod]');
  if (m && !m.disabled) {
    const r = trovaReg(m.dataset.regMod); if (!r) return;
    chiudiEditor(); S.regMod = r.cosa;
    S.regVal = r.opzioni ? String(r.valore) : (r.valore == null ? '' : String(r.valore));
    armaSbloccoFsv(); ridisegnaInstallatore(); return;
  }
  if (t.closest('[data-reg-annulla]')) { S.regMod = null; S.regErr = ''; armaSbloccoFsv(); ridisegnaInstallatore(); return; }
  if (t.closest('[data-reg-conf]')) confermaReg();
});
// il campo del valore nuovo (FSV, regolazione, boost): si tiene nello stato S mentre lo scrivi
for (const ev of ['input', 'change']) document.addEventListener(ev, e => {
  const t = e.target, k = t.matches && ['fsv', 'reg', 'boost'].find(x => t.matches(`[data-${x}-val]`)); if (!k) return;
  S[k + 'Val'] = t.value; S[k + 'Err'] = ''; armaSbloccoFsv();
  if (k === 'reg' && ev === 'change' && t.tagName === 'SELECT') ridisegnaInstallatore();
});
// ---- Boost acqua calda (come Dwellsee: setpoint più alto + modo «forzato»; a fine boost si rimette tutto com'era) ----
S.boostApri = false; S.boostVal = ''; S.boostErr = ''; S.boostOcc = false;
function rigaBoost(b) {
  if (!b) return '';
  const sbl = Date.now() < S.sbloccoFsv;
  const fermaB = S.fuori ? '' : `<button type="button" class="matita" data-boost-ferma ${sbl && !S.boostOcc ? '' : 'disabled'} title="${sbl ? 'Ferma il boost' : 'Prima sblocca le modifiche'}" aria-label="Ferma il boost">■</button>`;
  const avviaB = S.fuori ? '' : `<button type="button" class="matita" data-boost-apri ${sbl && !S.boostOcc ? '' : 'disabled'} title="${sbl ? 'Avvia un boost' : 'Prima sblocca le modifiche'}" aria-label="Avvia un boost">⚡</button>`;
  if (b.attivo) {
    const t = b.temperatura != null ? ` · ora ${(Math.round(b.temperatura * 10) / 10).toString().replace('.', ',')} °C` : '';
    const err = b.errore ? boxAvviso('Problema', esc(b.errore), 'errore') : '';
    return `<div class="riga"><span>Boost</span><b><span class="val-c">attivo · obiettivo ${b.obiettivo} °C${t}</span><small class="nota-r">finisce quando l’acqua arriva all’obiettivo, al più tardi alle ${esc(hhmm(b.scade))}; poi torna a ${esc(String(b.sp_prima))} °C e al modo di prima.</small></b>${fermaB}</div>${err}${S.boostErr ? boxAvviso('Da controllare', esc(S.boostErr), 'errore') : ''}`;
  }
  const riga = `<div class="riga"><span>Boost</span><b><span class="val-c">spento</span></b>${avviaB}</div>`;
  if (!(sbl && S.boostApri)) return riga;
  return riga + `<div class="fsv-edit"><div class="fe-t">Boost acqua calda</div>
    <div class="fe-r"><span class="mut">Temperatura obiettivo</span><span><input type="number" inputmode="numeric" step="1" data-boost-val value="${esc(S.boostVal)}" aria-label="Temperatura obiettivo del boost"> <span class="mut">°C</span></span></div>
    <small class="mut">Come Dwellsee: il pannello alza il setpoint a questo valore e mette il modo «Forzato». Finito il boost (acqua arrivata all’obiettivo, o dopo ${b.massimo_min} minuti al massimo) rimette il modo e il setpoint di adesso. Il ripristino riparte anche se il pannello si riavvia.</small>
    ${S.boostErr ? boxAvviso('Da controllare', esc(S.boostErr), 'errore') : ''}
    ${bottoniEditor('boost', 'Avvia il boost')}</div>`;
}
const inviaBoost = (corpo, okMsg) => inviaOp('boost', '/api/boost', corpo, okMsg, () => { S.boostApri = false; }, 'Comando non riuscito', 'il comando è partito, controlla più tardi');
document.addEventListener('click', e => {
  const t = e.target; if (!t.closest) return;
  const b = S.dati && S.dati.boost;
  if (t.closest('[data-boost-apri]')) {
    chiudiEditor(); S.boostApri = true;
    S.boostVal = String(b && b.predefinito != null ? b.predefinito : 50); armaSbloccoFsv(); ridisegnaInstallatore(); return;
  }
  if (t.closest('[data-boost-annulla]')) { S.boostApri = false; S.boostErr = ''; armaSbloccoFsv(); ridisegnaInstallatore(); return; }
  if (t.closest('[data-boost-conf]')) {
    const n = numero(S.boostVal);
    if (S.boostVal === '' || !Number.isFinite(n) || n !== Math.round(n)) { S.boostErr = 'Scrivi una temperatura a gradi interi.'; armaSbloccoFsv(); ridisegnaInstallatore(); return; }
    armaSbloccoFsv();
    if (!window.confirm(`Stai per avviare un BOOST dell’acqua calda.\n\nObiettivo: ${n} °C\nModo: Forzato (poi torna a quello di prima)\n\nConfermi?`)) return;
    inviaBoost({azione: 'avvia', obiettivo: n}, 'Boost avviato: la pompa lo conferma tra poco');
    return;
  }
  if (t.closest('[data-boost-ferma]')) {
    armaSbloccoFsv();
    if (!window.confirm('Fermo il boost e rimetto modo e setpoint di prima?')) return;
    inviaBoost({azione: 'ferma'}, 'Boost fermato: rimetto le impostazioni di prima');
  }
});
function disegnaDispositivi(d) {
  const box = $('#dsp'); if (!box) return;
  if (S.sub === 'installatore') {
    if ((S.fsvMod || S.regMod || S.boostApri) && box.contains(document.activeElement) && document.activeElement.matches && document.activeElement.matches('[data-fsv-val],[data-reg-val],[data-boost-val]')) return;  // si sta scrivendo un valore
    const h2 = tabsDisp() + disegnaInstallatore(d);
    if (box.dataset.h !== h2) { box.dataset.h = h2; box.innerHTML = h2; }
    return;
  }
  const sto = d.storico, ini = sto.iniziale.length ? Math.min(...sto.iniziale.map(e => e.ts)) : null;
  const righe = sto.cambi.map(e => `<div class="riga"><span>${esc(dataLunga(e.ts))}</span><b>${esc(e.dispositivo)} · ${esc(e.cosa)}<small class="mut nota-r">${esc(e.prima)} → ${esc(e.dopo)}</small></b></div>`).join('')
    || `<div class="vuoto">Nessun cambio di versione da quando il pannello osserva${ini ? ' (dal ' + esc(dataLunga(ini)) + ')' : ''}.</div>`;
  const inizio = sto.iniziale.length ? `<details class="iniz"><summary>Versioni viste alla prima lettura (${esc(dataLunga(ini))})</summary>${sto.iniziale.map(e => `<div class="riga"><span>${esc(e.dispositivo)} · ${esc(e.cosa)}</span><b>${esc(e.valore)}</b></div>`).join('')}</details>` : '';
  const h = tabsDisp() + `<div class="dev-griglia">${d.schede.map(s => schedaDisp(s, d)).join('')}</div>
    ${cardComandi(d.comandi)}
    <article class="card dev"><div class="ch"><h2>Storico delle versioni</h2></div>
    <p class="nota-sez">Il pannello segna ogni volta che cambia una versione (per esempio quando la pompa si aggiorna). Le date partono da quando il pannello ha iniziato a guardare.</p>${righe}${inizio}</article>`;
  if (box.dataset.h !== h) { box.dataset.h = h; box.innerHTML = h; }
}
const PER_PAG = 5;
function cardComandi(lista) {
  if (!lista || !lista.length) return '';
  const [pagina, nav] = paginaDi(lista, 'pagCmd', PER_PAG);
  const righe = pagina.map(c => `<div class="riga"><span>${esc(dataLunga(c.ts))}</span><b>${esc(c.cosa)} · ${c.testo ? esc(c.testo) : c.acceso ? 'acceso' : 'spento'}<small class="mut nota-r">da ${esc(c.ip)} · ${esc(c.esito)}</small></b></div>`).join('');
  return `<article class="card dev"><div class="ch"><h2>Comandi dati dal pannello</h2></div>${righe}${nav}</article>`;
}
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

function campoHtml(c) {
  const id = 'f-' + c.chiave.replace(/\./g, '_');
  const h = c.aiuto ? `<small class="aiuto">${esc(c.aiuto)}</small>` : '';
  let ctl;
  if (c.tipo === 'bool') ctl = `<label class="sw"><input type="checkbox" id="${id}" data-k="${c.chiave}" ${c.valore ? 'checked' : ''}><span></span></label>`;
  else if (c.tipo === 'scelta') ctl = `<select id="${id}" data-k="${c.chiave}">${c.opzioni.map(([v, t]) => `<option value="${esc(v)}" ${v === c.valore ? 'selected' : ''}>${esc(t)}</option>`).join('')}</select>`;
  else if (c.tipo === 'segreto') ctl = `<input type="password" id="${id}" data-k="${c.chiave}" autocomplete="new-password" placeholder="${c.impostato ? '•••••• impostato' : 'non impostato'}">`;
  else if (c.tipo === 'lungo') ctl = `<textarea id="${id}" data-k="${c.chiave}" rows="${Math.min(7, Math.max(2, String(c.valore).split('\n').length + 1))}" spellcheck="false">${esc(c.valore)}</textarea>`;
  else if (c.tipo === 'int' || c.tipo === 'float') ctl = `<input type="text" inputmode="decimal" id="${id}" data-k="${c.chiave}" value="${esc(String(c.valore).replace('.', ','))}">`;
  else ctl = `<input type="${c.tipo === 'ora' ? 'time' : 'text'}" id="${id}" data-k="${c.chiave}" value="${esc(c.valore)}" class="${/_id$/.test(c.chiave) ? 'mono' : ''}" autocapitalize="none" autocorrect="off" spellcheck="false">`;
  const corto = ['bool', 'scelta', 'int', 'float', 'ora'].includes(c.tipo);
  return `<div class="campo ${corto ? 'in' : 'lg'}"><label for="${id}">${esc(c.et)}</label>${ctl}${h}<small class="err" data-e="${c.chiave}"></small></div>`;
}

// Riquadri collassabili: lo stato aperto/chiuso si ricorda per ogni riquadro (per il primo di ogni tab, aperto di partenza)
function impAperti() { try { return JSON.parse(localStorage.getItem('pdc_imp_aperti2') || '{}') || {}; } catch { return {}; } }
function impRicorda(id, aperto) { try { const m = impAperti(); m[id] = aperto; localStorage.setItem('pdc_imp_aperti2', JSON.stringify(m)); } catch { /* niente */ } }
function riquadro(id, titolo, corpo, primo, extra = '') {
  const m = impAperti(), ap = id in m ? m[id] : false;   // chiusi di partenza; poi si ricorda cosa apri
  return `<details class="card imp riq" data-id="${id}" ${ap ? 'open' : ''}><summary><h2>${esc(titolo)}</h2>${extra}</summary><div class="riq-c">${corpo}</div></details>`;
}
document.addEventListener('toggle', e => { const t = e.target; if (t.classList && t.classList.contains('riq') && t.dataset.id) { const m = impAperti(); if (t.open !== (t.dataset.id in m ? m[t.dataset.id] : false)) impRicorda(t.dataset.id, t.open); } }, true);
// mostra un campo (per esempio con un errore): apre i riquadri che lo contengono e passa al tab giusto
function mostraCampo(el) {
  let n = el; while ((n = n.closest && n.closest('details'))) { n.open = true; n = n.parentElement; }
  const g = el.closest('.imp-tab'); if (g && g.hidden) location.hash = '#/impostazioni' + (g.dataset.t === 'stato' ? '' : '/' + g.dataset.t);
}
// Mette i riquadri di ogni scheda in due colonne indipendenti, a turno da sinistra e nell'ordine di partenza: aprire o chiudere un riquadro
// normale non sposta mai gli altri. I riquadri "larghi" (testi, avvisi) stanno in colonna da chiusi; da aperti passano a tutta riga.
// Su telefono è una colonna sola, nell'ordine di prima.
function riquadroLargo(f) { return !!(f.querySelector('textarea') || f.dataset.id === 'allarmi'); }
function disponiColonne() {
  document.querySelectorAll('#imp .imp-tab:not([data-t=stato])').forEach(tab => {
    tab.querySelectorAll(':scope > details.riq, :scope .imp-col > details.riq').forEach((f, n) => { if (f.dataset.ix === undefined) f.dataset.ix = n; });
    const tutti = [...tab.querySelectorAll('details.riq')].sort((a, b) => a.dataset.ix - b.dataset.ix);
    const altri = [...tab.children].filter(c => !c.matches('details.riq') && !c.classList.contains('imp-cols'));
    tab.querySelectorAll(':scope > .imp-cols').forEach(c => c.remove());
    let gruppo = [], ord = 0;
    const fine = () => {
      if (!gruppo.length) return;
      const box = document.createElement('div'); box.className = 'imp-cols';
      const cols = [document.createElement('div'), document.createElement('div')];
      cols.forEach(c => { c.className = 'imp-col'; box.appendChild(c); });
      gruppo.forEach((g, i) => { g.style.order = ord++; cols[i % 2].appendChild(g); });
      tab.appendChild(box); gruppo = [];
    };
    tutti.forEach(f => {
      f.classList.remove('largo');
      if (riquadroLargo(f) && f.open) { fine(); f.classList.add('largo'); f.style.order = ''; tab.appendChild(f); }
      else gruppo.push(f);
    });
    fine();
    altri.forEach(a => tab.appendChild(a));
    tab.querySelectorAll(':scope > .cima').forEach(a => tab.prepend(a));
  });
}
document.addEventListener('toggle', e => { const t = e.target; if (t.classList && t.classList.contains('riq') && riquadroLargo(t) && t.closest('#imp')) disponiColonne(); }, true);
// ---------- Impostazioni > Integrazioni (plugin) ----------
const PLG_STATO = {attivo: ['si', 'attivo'], spento: ['no', 'spento'], errore: ['bad', 'errore']};
function pluginRighe(p) {
  const base = p.base || location.origin;      // l'indirizzo pubblico, se è scritto in config.json
  const rotte = p.rotte.map(r => `<span class="cv"><span class="val-c">${esc(base + r)}</span><button type="button" class="copia" data-copia="${esc(base + r)}" aria-label="Copia l'indirizzo">Copia</button></span>`).join('<br>');
  return [
    p.messaggio ? riga('Stato', esc(p.messaggio)) : '',
    p.errore ? boxAvviso('Problema', esc(p.errore), 'errore') : '',
    riga('File', `<span>${esc(p.file)}${SEP}<small class="mut">${p.versione ? 'versione ' + esc(p.versione) + SEP : ''}${esc(p.sha)}</small></span>`),
    p.rotte.length ? riga('Indirizzi pubblici', rotte) : '',
    p.rotte.length ? riga('Richieste', `<span>${num(p.richieste, 0)}${SEP}<small class="mut">ultima ${fa(p.ultima)}</small></span>`) : '',
  ].join('');
}
function pluginPillola(p) { const [cl, tx] = PLG_STATO[p.stato] || ['no', p.stato]; return pallino(cl, tx); }
function pluginRiquadro(s) {
  const p = s.plugin;
  return riquadro('s-' + s.id, s.titolo, `${s.nota ? `<p class="nota-sez">${esc(s.nota)}</p>` : ''}<div class="righe plg">${pluginRighe(p)}</div>
      ${s.campi.length ? `<div class="campi">${s.campi.map(campoHtml).join('')}</div>` : ''}`, false, pluginPillola(p));
}
// Stato e contatore dei plugin si aggiornano da soli (ogni 5 s, solo se guardi la scheda Integrazioni): si rifanno le righe e il badge,
// mai i campi, cosi' quello che stai scrivendo e i riquadri aperti restano com'erano.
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
      const righe = det.querySelector('.righe.plg'), pill = det.querySelector('summary .pill'), sel = window.getSelection && window.getSelection();
      if (righe && !(sel && !sel.isCollapsed && righe.contains(sel.anchorNode))) {      // non toccare un testo che stai selezionando
        const nuovo = pluginRighe(x.plugin);
        if (righe.innerHTML !== nuovo) righe.innerHTML = nuovo;
      }
      if (pill) { const n = pluginPillola(x.plugin); if (pill.outerHTML !== n) pill.outerHTML = n; }
    });
  } catch { /* al prossimo giro */ } finally { plgOccupato = false; }
}
setInterval(plgAggiorna, 5000);
function pluginTab(d) {
  const lista = d.sezioni.filter(s => s.tab === 'integrazioni');
  return `<article class="card cima"><div class="ch"><h2>Integrazioni</h2><button type="button" class="sec piccolo" id="plg-ricarica">Ricarica i plugin</button></div>
      <p class="nota-sez">Le integrazioni sono file nella cartella <code>plugin</code>, accanto a <code>pdc_pannello.py</code>: si aggiungono e si aggiornano senza toccare il pannello.
      Un plugin nuovo parte spento; un errore dentro un plugin non ferma mai il pannello. Dopo aver cambiato un file premi «Ricarica i plugin».${lista.length ? '' : '<br><b>Nessun plugin trovato.</b>'}</p></article>${lista.map(pluginRiquadro).join('')}`;
}
function disegnaImpostazioni(d) {
  const box = $('#imp'); if (!box) return;
  const stato_ = $('#imp-stato'); if (stato_) stato_.innerHTML = statoImpostazioni(d.stato);
  { const z = $('#stz-st'); if (z) z.textContent = d.stato.stazione || ''; }                 // riga di stato della stazione meteo vicina
  if (box.dataset.pronto && S.sporco) return;            // non cancellare quello che stai scrivendo
  if (box.dataset.pronto === '1' && !S.ricarica) return;
  S.ricarica = false; box.dataset.pronto = '1';
  const sez = t => d.sezioni.filter(s => s.tab === t).sort((a, b) => (a.id === 'testi') - (b.id === 'testi')).map((s, i) => riquadro('s-' + s.id, s.titolo, `
      ${s.nota ? `<p class="nota-sez">${esc(s.nota)}</p>` : ''}
      <div class="campi">${s.campi.map(campoHtml).join('')}</div>
      ${s.id === 'stazione' ? `<p class="nota-sez" id="stz-st">${esc(d.stato.stazione || '')}</p>` : ''}
      ${s.prova ? '<div class="azioni"><button type="button" class="sec" id="b-prova">Invia messaggio di prova</button><small class="mut">Usa i valori già salvati: salva prima.</small></div>' : ''}`, i === 0)).join('');
  const all = d.allarmi.map(a => `
    <details class="allarme"><summary><span class="t">${esc(a.titolo)}</span><span class="d">${esc(a.descrizione)}</span></summary>
      <div class="campi">${a.campi.map(campoHtml).join('')}</div></details>`).join('');
  const pw = `<div class="campi">
      <div class="campo lg"><label for="p-ut">Utente</label><input id="p-ut" type="text" autocomplete="username" value="${esc(d.utente || '')}" autocapitalize="none"></div>
      <div class="campo lg"><label for="p-at">Password attuale</label><input id="p-at" type="password" autocomplete="current-password"></div>
      <div class="campo lg"><label for="p-nu">Nuova password (almeno 10 caratteri)</label><input id="p-nu" type="password" autocomplete="new-password"></div></div>
      <div class="azioni"><button type="button" class="sec" id="b-pw">Cambia password</button><small class="msg" id="pw-msg"></small></div>`;
  box.innerHTML = `
    <div class="imp-tab" data-t="stato">
      <article class="card" id="agg"><div class="ch"><h2>Aggiornamento</h2><button type="button" class="sec piccolo" id="agg-ricontrolla">Controlla</button></div><div id="agg-corpo" class="agg-corpo">Controllo…</div></article>
      <article class="card"><div class="ch"><h2>Stato</h2><button type="button" class="sec piccolo" id="b-agg">Aggiorna</button></div><div class="righe" id="imp-stato">${statoImpostazioni(d.stato)}</div></article>
    </div>
    <div class="imp-tab" data-t="collegamenti" hidden>${sez('collegamenti')}</div>
    <div class="imp-tab" data-t="avvisi" hidden>${sez('avvisi')}
      ${riquadro('allarmi', 'Quando avvisarti', `<p class="nota-sez">Tocca un avviso per cambiarne le soglie o spegnerlo.</p><div class="lista-allarmi">${all}</div>`, false)}</div>
    <div class="imp-tab" data-t="integrazioni" hidden>${pluginTab(d)}</div>
    <div class="imp-tab" data-t="accesso" hidden>
      ${riquadro('password', 'Password del pannello', pw, true)}</div>
    <div class="imp-tab" data-t="dati" hidden>${sez('dati')}
      ${riquadro('reset', 'Azzera il database', `<p class="nota-sez">Cancella <b>tutti i dati raccolti</b> (storico, grafici, anomalie) e riparte da zero. Restano le impostazioni, la password e i collegamenti.<br>Prima di cancellare il pannello fa una <b>copia di sicurezza</b> nella cartella dei backup (<code>prima-del-reset-…db</code>); se la copia non riesce, non cancella niente. Si rimette con <code>python pdc_pannello.py ripristina</code>.</p>
        <div class="azioni"><button type="button" class="sec pericolo" id="rst-apri">Azzera il database…</button></div>
        <div id="rst-form" hidden><div class="campi">
          <div class="campo lg"><label for="rst-parola">Per confermare scrivi RESETTA</label><input id="rst-parola" type="text" autocomplete="off" autocapitalize="characters"></div>
          <div class="campo lg"><label for="rst-pw">La tua password</label><input id="rst-pw" type="password" autocomplete="current-password"></div></div>
          <div class="azioni"><button type="button" class="pericolo" id="rst-vai">Sì, cancella tutto</button><button type="button" class="sec" id="rst-annulla">Annulla</button><small class="msg" id="rst-msg"></small></div></div>`, false)}</div>
    <div class="barra-salva" id="barra" hidden><span id="barra-t">Modifiche non salvate</span><button type="button" class="sec" id="b-annulla">Annulla</button><button type="button" id="b-salva">Salva</button></div>`;
  S.mod = {}; S.sporco = false;
  disponiColonne();
  vistaImp();
  aggCarica();
}

function segnaModifica(e) {
  const k = e.target.dataset && e.target.dataset.k; if (!k) return;
  S.mod[k] = e.target.type === 'checkbox' ? e.target.checked : e.target.value;
  S.sporco = true; $('#barra').hidden = false;
  const er = document.querySelector(`[data-e="${k}"]`); if (er) er.textContent = '';
}
function toast(t, cattivo) {
  let el = $('#toast'); if (!el) { el = document.createElement('div'); el.id = 'toast'; document.body.appendChild(el); }
  el.textContent = punto(t); el.className = 'on' + (cattivo ? ' bad' : ''); clearTimeout(toast.t); toast.t = setTimeout(() => el.className = '', cattivo ? 12000 : 4200);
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
// ---------- Aggiornamento a caldo ----------
async function aggCarica() {
  const box = $('#agg-corpo'); if (!box || box.dataset.occupato) return;
  try {
    const r = await leggiJson('/api/aggiornamento'); if (!r) return;
    const a = await r.json(), cosa = (a.parti || []).map(p => esc(p.titolo)).join(', ');
    box.innerHTML = a.stato === 'applicabile'
      ? `<p class="agg-ok"><b>È pronta la versione ${esc(a.versione_disco)}</b> (cambiato: ${cosa}).<br>Si applica subito, <b>senza fermare la raccolta dei dati</b>.</p><div class="azioni"><button type="button" id="agg-applica">Applica aggiornamento</button></div>`
      : a.stato === 'riavvio'
        ? boxAvviso(`Per la versione ${esc(a.versione_disco)} serve il riavvio completo`, `${cosa ? 'Cambiato: ' + cosa + '.<br>' : ''}La raccolta dei dati continua finché non riavvii il pannello (da RunWisp: Stop, poi Start).${a.messaggio ? '<br>' + esc(a.messaggio) : ''}`)
        : a.stato === 'errore' ? boxAvviso('Controllo non riuscito', esc(a.messaggio || 'Non riesco a controllare.'))
        : `<p class="agg-ok">Il pannello è aggiornato (versione ${esc(a.versione)}). Quando sostituisci il file, qui compare cosa è cambiato e se si può applicare a caldo.</p>`;
  } catch { box.textContent = 'Non riesco a controllare gli aggiornamenti.'; }
}
setInterval(() => { if (S.pagina === 'impostazioni' && !S.sub && !document.hidden) aggCarica(); }, 20000);
// bottone disattivato mentre lavora; se il pannello non risponde lo dice
async function conBottone(b, f) { b.disabled = true; try { await f(); } catch { toast('Server non raggiungibile', true); } b.disabled = false; }
async function azioniImpostazioni(e) {
  const id = e.target.id;
  if (id === 'agg-ricontrolla') { aggCarica(); return; }
  if (id === 'agg-applica') {
    const box = $('#agg-corpo'); e.target.disabled = true; box.dataset.occupato = '1';
    try {
      const r = await inviaPost('/api/aggiornamento/applica', {});
      if (r.ok) { toast(r.messaggio || 'Aggiornato'); setTimeout(() => location.reload(), 900); return; }
      toast(r.messaggio || 'Non è stato possibile aggiornare', true);
    } catch { toast('Il pannello non risponde: riprova fra qualche secondo', true); }
    delete box.dataset.occupato; aggCarica(); return;
  }
  if (id === 'rst-apri' || id === 'rst-annulla') {
    const f = $('#rst-form'); if (f) { f.hidden = id === 'rst-annulla'; if (id === 'rst-annulla') { $('#rst-parola').value = ''; $('#rst-pw').value = ''; $('#rst-msg').textContent = ''; } }
    return;
  }
  if (id === 'rst-vai') {
    const msg = $('#rst-msg'); e.target.disabled = true; msg.textContent = '';
    try {
      const r = await inviaPost('/api/database/reset', {conferma: $('#rst-parola').value, password: $('#rst-pw').value});
      if (r.ok) { toast(r.messaggio || 'Fatto'); setTimeout(() => location.reload(), 1500); return; }
      msg.textContent = r.messaggio || 'Non è stato possibile.'; toast(msg.textContent, true);
    } catch { toast('Il pannello non risponde: riprova fra qualche secondo', true); }
    e.target.disabled = false; return;
  }
  if (id === 'b-agg') { S.ricarica = false; carica(); toast('Stato aggiornato'); }
  else if (id === 'b-annulla') { S.sporco = false; S.ricarica = true; disegnaImpostazioni(S.dati); }
  else if (id === 'b-salva') {
    e.target.disabled = true;
    try {
      const r = await inviaPost('/api/impostazioni/salva', {modifiche: S.mod});
      document.querySelectorAll('.err').forEach(x => x.textContent = '');
      if (r.ok) { toast(r.riavvio ? 'Salvato. Gli intervalli nuovi valgono dal prossimo riavvio.' : 'Salvato!'); S.sporco = false; S.ricarica = true; await carica(); }
      else if (r.errori) {
        Object.entries(r.errori).forEach(([k, m]) => { const el = document.querySelector(`[data-e="${k}"]`); if (el) { el.textContent = punto(m); mostraCampo(el); } });
        toast('Controlla i campi in rosso', true);
      } else toast(r.errore || 'Non salvato', true);
    } catch { toast('Server non raggiungibile', true); }
    e.target.disabled = false;
  } else if (id === 'b-prova') {
    await conBottone(e.target, async () => { const r = await inviaPost('/api/impostazioni/telegram-prova', {}); toast(r.messaggio || 'Fatto', !r.ok); });
  } else if (id === 'plg-ricarica') {
    await conBottone(e.target, async () => { const r = await inviaPost('/api/plugin/ricarica', {}); toast(r.ok ? `Plugin riletti: ${r.plugin}` : 'Non riuscito', !r.ok); S.sporco = false; S.ricarica = true; await carica(); });
  } else if (id === 'b-pw') {
    const r = await inviaPost('/api/impostazioni/password', {utente: $('#p-ut').value, attuale: $('#p-at').value, nuova: $('#p-nu').value});
    $('#pw-msg').textContent = r.messaggio ? punto(r.messaggio) : ''; $('#pw-msg').className = 'msg ' + (r.ok ? 'ok' : 'bad');
    if (r.ok) { $('#p-at').value = ''; $('#p-nu').value = ''; }
  }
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
    if (!r.ok) throw new Error('risposta ' + r.status);      // errore del server: restano a schermo gli ultimi dati buoni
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
  es.addEventListener('ciao', () => { vivo(); S.sse = true; stato(); });
  es.addEventListener('ping', vivo);
  es.addEventListener('dati', () => { vivo(); presto(); });
  es.addEventListener('anomalia', () => { vivo(); carica(); });
  es.onerror = () => {
    S.sse = false; stato();
    if (es.readyState === 2) setTimeout(() => { if (flusso === es) collega(); }, 3000);  // chiuso del tutto: il browser non riprova
  };
}
function controllaFlusso() {
  if (!window.EventSource) return;
  if (!flusso || flusso.readyState === 2 || Date.now() - ultimoMsg > 45000) collega();
}

function avvia() {
  costruisci();
  mostraPagina();
  window.addEventListener('hashchange', () => {
    const [p, sub = ''] = leggiHash();
    if (p in TITOLI && p !== S.pagina) { S.pagina = p; S.sub = sub; mostraPagina(); carica(); }
    else if (p === S.pagina && sub !== S.sub) {
      S.sub = sub;
      if (p === 'impostazioni') vistaImp();
      else if (p === 'changelog') vistaChangelog();
      else if (S.dati) { const b = $('#dsp'); if (b) b.dataset.h = ''; disegna(); }
    }
  });
  // i movimenti si elaborano una volta per fotogramma (l'ultimo di ogni dito), non a ogni evento: il browser ne manda anche piu' di uno per fotogramma
  // barra dei modi o curva climatica sotto il puntatore: mostra il loro tooltip e torna true
  const tooltipSotto = e => {
    const cv = e.target.closest && e.target.closest('#curva svg'); if (!cv) togliTipCurva();
    if (e.target.closest && e.target.closest('#tlw')) tooltipTimeline(e);
    else if (cv) tooltipCurva(e);
    else return false;
    return true;
  };
  const muoviPunt = e => {
    if (spostaMuovi(e) || zoomaMuovi(e) || dita.size > 1) return;
    if (!tooltipSotto(e)) { const t = $('#tip'); if (t) t.hidden = true; if (!muoviCursore(e)) togliCursore(); }
  };
  const inAttesa = new Map();
  document.addEventListener('pointermove', e => {
    if (!inAttesa.size) requestAnimationFrame(() => { const l = [...inAttesa.values()]; inAttesa.clear(); l.forEach(muoviPunt); });
    inAttesa.set(e.pointerId, e);
  });
  document.addEventListener('pointerleave', togliCursore);
  document.addEventListener('wheel', zoomaRuota, {passive: false});
  for (const ev of ['gesturestart', 'gesturechange', 'gestureend']) document.addEventListener(ev, zoomaGesto, {passive: false});
  document.addEventListener('dblclick', e => { if (S.zoom && sulGrafico(e)) { S.zoom = null; disegna(); togliCursore(); } });
  document.addEventListener('input', segnaModifica); document.addEventListener('change', segnaModifica);
  document.addEventListener('click', e => { if (e.target.closest && e.target.closest('#imp') && e.target.tagName === 'BUTTON') {
    Promise.resolve(azioniImpostazioni(e))
      .catch(() => { toast('Server non raggiungibile', true); e.target.disabled = false; }); } });
  let rid = null;
  window.addEventListener('resize', () => { clearTimeout(rid); rid = setTimeout(() => { if (S.dati && S.pagina !== 'dashboard') { const b = $('#grafici') || $('#eff'); if (b) b.dataset.f = ''; disegna(); } }, 250); });
  document.addEventListener('pointerdown', e => { spostaGiu(e); zoomaGiu(e); if (dita.size > 1) return; if (!tooltipSotto(e)) muoviCursore(e); });
  for (const ev of ['pointerup', 'pointercancel']) document.addEventListener(ev, e => { spostaSu(); zoomaSu(e); });
  if (S.range === 'custom' && S.pagina !== 'efficienza') { $('#custom').hidden = false; if (S.custom) { $('#c-da').value = loc(S.custom.da); $('#c-a').value = loc(S.custom.a); } }
  ricordaFinestra();
  datiIniziali() || carica();
  collega();
  setInterval(() => { if (!document.hidden && finestra().live) carica(); }, 60000);   // scheda nascosta: niente carico, al ritorno si ricarica da sola (visibilitychange)
  setInterval(stato, 15000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { controllaFlusso(); if (finestra().live) carica(); } });
  window.addEventListener('pageshow', controllaFlusso); window.addEventListener('online', controllaFlusso);
  setInterval(controllaFlusso, 10000);
}
avvia();
})();
''',
    'index.html': r'''<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0f17">
<meta name="color-scheme" content="dark">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="PDC">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/icona.png">
<link rel="icon" type="image/png" href="/favicon.png">
<link rel="apple-touch-startup-image" media="(device-width: 440px) and (device-height: 956px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1320x2868.png">
<link rel="apple-touch-startup-image" media="(device-width: 430px) and (device-height: 932px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1290x2796.png">
<link rel="apple-touch-startup-image" media="(device-width: 428px) and (device-height: 926px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1284x2778.png">
<link rel="apple-touch-startup-image" media="(device-width: 420px) and (device-height: 912px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1260x2736.png">
<link rel="apple-touch-startup-image" media="(device-width: 414px) and (device-height: 896px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1242x2688.png">
<link rel="apple-touch-startup-image" media="(device-width: 414px) and (device-height: 896px) and (-webkit-device-pixel-ratio: 2) and (orientation: portrait)" href="/avvio/828x1792.png">
<link rel="apple-touch-startup-image" media="(device-width: 414px) and (device-height: 736px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1242x2208.png">
<link rel="apple-touch-startup-image" media="(device-width: 402px) and (device-height: 874px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1206x2622.png">
<link rel="apple-touch-startup-image" media="(device-width: 393px) and (device-height: 852px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1179x2556.png">
<link rel="apple-touch-startup-image" media="(device-width: 390px) and (device-height: 844px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1170x2532.png">
<link rel="apple-touch-startup-image" media="(device-width: 375px) and (device-height: 812px) and (-webkit-device-pixel-ratio: 3) and (orientation: portrait)" href="/avvio/1125x2436.png">
<link rel="apple-touch-startup-image" media="(device-width: 375px) and (device-height: 667px) and (-webkit-device-pixel-ratio: 2) and (orientation: portrait)" href="/avvio/750x1334.png">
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
<meta name="theme-color" content="#0b0f17">
<meta name="color-scheme" content="dark">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="PDC">
<link rel="apple-touch-icon" href="/icona.png">
<link rel="icon" type="image/png" href="/favicon.png">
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
}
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
#@@PARTE telegram@@
# ==========================================================================
# PEZZO 4: TELEGRAM E SENTINELLA (controlli automatici)
# ==========================================================================

import fnmatch

TITOLI = {
    "nt_conn_rete": "Collegamento a Netatmo (internet)",
    "nt_conn_auth": "Accesso a Netatmo (token)",
    "nt_conn_pagamento": "Servizio Netatmo",
    "nt_conn_limite": "Limite di richieste Netatmo",
    "nt_conn_server": "Server Netatmo",
    "nt_conn_richiesta": "Richiesta a Netatmo",
    "nt_webhook": "Webhook Netatmo",
    "nt_config": "Configurazione Netatmo",
    "nt_script": "Script (lettura Netatmo)",
    "pannello_script": "Controlli automatici del pannello",
    "nessun_dato": "Dati dalla PdC",
    "pdc_ferma_con_richiesta": "Pompa ferma con richiesta di calore",
    "casa_fredda": "Temperatura in casa",
    "umidita_alta": "Umidità alta",
    "umidita_molto_alta": "Umidità molto alta",
    "cicli_brevi": "Cicli troppo brevi",
    "portata_bassa": "Portata dell'acqua",
    "mandata_lontana": "Mandata lontana dalla curva",
    "acs_bassa": "Acqua calda sanitaria",
    "cop_basso": "Efficienza (COP)",
    "sbrinamenti_frequenti": "Sbrinamenti frequenti",
    "sbrinamento_inizio": "Sbrinamento iniziato",
    "sbrinamento_fine": "Sbrinamento finito",
    "finestre_chiudi": "Puoi chiudere le finestre",   # VENT
    **{c: n for f in FONTI.values() for c, n in f.get("avvisi", {}).items()},     # gli avvisi delle fonti
}

MESSAGGI_DEFAULT = {
    "_nota": "Testi dei messaggi Telegram (HTML semplice: <b>grassetto</b>, <i>corsivo</i>). Segnaposto: "
             "{impianto} {testo} {titolo} {codice} {ora} {data} {durata}. Per cambiare il testo di UN solo "
             "allarme usa per_codice, es.: \"per_codice\": {\"casa_fredda\": {\"apertura\": \"Brrr! {testo}\"}}",
    "apertura_errore": "🚨 <b>{impianto}</b>\n{testo}\n<i>dalle {ora}</i>",
    "apertura_avviso": "⚠️ <b>{impianto}</b>\n{testo}\n<i>dalle {ora}</i>",
    "ripristino": "✅ <b>{impianto}</b>\n{titolo}: tutto di nuovo regolare.\n<i>il problema è durato {durata}</i>",
    "promemoria": "⏰ <b>{impianto}</b>\nCi siamo ancora: {testo}\n<i>da {durata}</i>",
    "riepilogo": "☀️ <b>{impianto} · ieri, {data}</b>\n"
                 "⚡ Energia: <b>{energia} kWh</b> · COP <b>{cop}</b>\n"
                 "🔥 Riscaldamento {ore_casa} h · 🚿 Acqua calda {ore_acs} h ({cicli} cicli)\n"
                 "🏠 In casa {casa_min}–{casa_max} °C · fuori {esterna} °C\n{anomalie}",
    "prova": "👋 <b>{impianto}</b>\nProva riuscita! Da qui arriveranno gli avvisi del pannello.",
    "sbrinamento_inizio": "🧊 <b>{impianto}</b>\nSbrinamento iniziato: esterna {esterna}\n<i>dalle {ora}</i>",
    "sbrinamento_fine": "✅ <b>{impianto}</b>\nSbrinamento finito\n<i>dopo {durata}, {consumo}</i>",
    "finestre_chiudi": "🪟 <b>{impianto}</b>\nPuoi chiudere le finestre\n<i>umidità scesa di {calo} punti, ora {um}</i>",   # VENT
    "troppi": "🤐 <b>{impianto}</b>\nStanno arrivando troppi messaggi: per un po' ne salto alcuni (li trovi sempre nel pannello).",
    "per_codice": {},
}

ALLARMI_DEFAULT = {
    "_nota": "Ogni allarme si spegne con \"attivo\": false. I minuti sono 'da quanto tempo la condizione deve durare'. "
             "Per spegnere anche gli allarmi di collegamento aggiungi una voce col codice (o con * : \"nt_conn_*\"): "
             "{\"attivo\": false}. Gli allarmi compaiono sempre anche nel pannello; qui decidi solo cosa va su Telegram.",
    "nessun_dato": {"attivo": True, "minuti": 20},
    "pdc_ferma_con_richiesta": {"attivo": True, "minuti": 60},
    "casa_fredda": {"attivo": True, "sotto_gradi": 17.0, "minuti": 30},
    "umidita_alta": {"attivo": True},
    "umidita_molto_alta": {"attivo": True},
    "cicli_brevi": {"attivo": True, "durata_minima_min": 10, "quanti": 4, "ore": 3},
    "portata_bassa": {"attivo": True, "sotto_lmin": 6.0, "minuti": 15},
    # sopra la curva la PdC ci sta spesso (il compressore resta a bassa frequenza: mediana +8 °C sui dati reali), sotto e' raro e vero
    "mandata_lontana": {"attivo": True, "scarto_sopra_gradi": 12.0, "scarto_gradi": 8.0, "minuti": 40},
    "acs_bassa": {"attivo": True, "sotto_gradi": 35.0, "minuti": 30},
    "cop_basso": {"attivo": True, "sotto": 2.0, "ore_minime": 3},
    "sbrinamenti_frequenti": {"attivo": True, "quanti": 6, "ore": 3},
    "sbrinamento_inizio": {"attivo": True},     # non sono anomalie: avvisi informativi, sempre senza suoneria
    "sbrinamento_fine": {"attivo": True},
    "finestre_chiudi": {"attivo": True},        # VENT: informativo, ma con suoneria (serve proprio quando non guardi il telefono)
}

TELEGRAM_DEFAULT = {
    "_nota": "Puoi scrivere bot_token e chat_id qui, OPPURE indicare un tuo file .json che li contiene "
             "(file_credenziali, con i nomi delle chiavi). Prova: python pdc_pannello.py telegram-prova",
    "abilitato": True,
    "bot_token": "", "chat_id": "",
    "file_credenziali": "", "chiave_token": "bot_token", "chiave_chat": "chat_id",
    "nome_impianto": "Pompa di calore",
    "promemoria_ore": 6,
    "max_messaggi_ora": 20,
    "silenzio_notturno": {"attivo": False, "da": "23:00", "a": "07:00", "anche_errori": False, "oscillazione_gradi": 2.0},
    "riepilogo_mattina": {"attivo": False, "ora": "08:00"},
    "messaggi": MESSAGGI_DEFAULT,
}


def _cerca_chiave(dati, percorso):
    v = _leggi_percorso(dati, str(percorso))
    return v if isinstance(v, (str, int)) and str(v).strip() else None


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


class Telegram:
    """Invia i messaggi in un thread a parte: se Telegram non risponde il pannello non si blocca."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.coda = []                       # elementi: dict(due, tipo, codice, livello, testo, tentativi)
        self.ult_invio = []                  # timestamp degli ultimi invii (limite orario)
        self.troppi_ts = 0
        self.stato = {"ultimo_ok": None, "ultimo_errore": None, "messaggio": None}
        self.promemoria = {}                 # codice -> ts dell'ultimo messaggio (apertura o promemoria)
        try:
            self.notificati = set(json.loads(app.db.meta_get("tg_notificati", "[]")))
        except ValueError:
            self.notificati = set()
        self.fermo = threading.Event()
        self.thread = threading.Thread(target=self._lavora, daemon=True, name="telegram")
        self._cache_file = (None, None, None)

    # ----- configurazione -----
    def cfg(self):
        return self.app.cfg.leggi()["telegram"]

    def credenziali(self):
        """-> (token, chat, errore). Il file dell'utente ha la precedenza se indicato."""
        c = self.cfg()
        f = (c.get("file_credenziali") or "").strip()
        if f:
            p = Path(f)
            p = p if p.is_absolute() else self.app.base / p
            try:
                mt = p.stat().st_mtime
                if self._cache_file[0] != (str(p), mt):
                    self._cache_file = ((str(p), mt), json.loads(p.read_text(encoding="utf-8-sig")), None)
                dati = self._cache_file[1]
            except OSError:
                return None, None, f"Non trovo il file delle credenziali Telegram: {p}"
            except ValueError:
                return None, None, f"Il file {p.name} non e' un JSON valido."
            tok = _cerca_chiave(dati, c.get("chiave_token") or "bot_token")
            chat = _cerca_chiave(dati, c.get("chiave_chat") or "chat_id")
            if tok is None or chat is None:
                return None, None, (f"In {p.name} non trovo le chiavi '{c.get('chiave_token')}' / "
                                    f"'{c.get('chiave_chat')}'. Chiavi presenti: {', '.join(_chiavi_file(dati)) or 'nessuna'}. "
                                    "Correggi chiave_token e chiave_chat in config.json.")
            return str(tok).strip(), str(chat).strip(), None
        tok, chat = (c.get("bot_token") or "").strip(), str(c.get("chat_id") or "").strip()
        if not tok or not chat:
            return None, None, "Telegram non e' configurato (bot_token/chat_id vuoti)."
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
    def formatta(self, tipo, codice, livello, testo, durata_s=0, extra=None):
        c = self.cfg()
        m = c["messaggi"]
        chiave = {"apertura": "apertura_errore" if livello == "errore" else "apertura_avviso"}.get(tipo, tipo)
        sp = (m.get("per_codice") or {}).get(codice, {})
        modello = sp.get(tipo) or sp.get(chiave) or m.get(chiave) or MESSAGGI_DEFAULT.get(chiave, "{testo}")
        titoli = dict(TITOLI)
        titoli.update(m.get("titoli", {}) if isinstance(m.get("titoli"), dict) else {})
        ora = time.time()
        valori = {"impianto": esc_html(c["nome_impianto"]), "testo": esc_html(testo), "codice": codice,
                  "titolo": esc_html(titoli.get(codice, codice)), "ora": time.strftime("%H:%M", time.localtime(ora)),
                  "data": time.strftime("%d/%m/%Y", time.localtime(ora)), "durata": durata_it(durata_s)}
        if extra:
            valori.update(extra)
        try:
            return modello.format_map(_Sicuro(valori))
        except (ValueError, IndexError, AttributeError, KeyError, TypeError):     # modello scritto male in config.json: il messaggio parte lo stesso
            return f"{valori['impianto']}: {valori['testo']}"

    # ----- coda -----
    def accoda(self, tipo, codice, livello, testo, ritardo=0, durata_s=0, extra=None, forza=False, muto=False):
        with self.lock:
            self.coda.append({"due": time.time() + ritardo, "tipo": tipo, "codice": codice, "livello": livello,
                              "testo": testo, "durata_s": durata_s, "extra": extra, "tentativi": 0, "forza": forza,
                              "muto": muto})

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
                in_attesa = [e for e in self.coda if e["codice"] == codice and e["tipo"] == "apertura"]
                for e in in_attesa:      # risolto prima ancora di avvisare: niente messaggi
                    self.coda.remove(e)
            if codice in self.notificati and not in_attesa:
                self.accoda("ripristino", codice, "info", testo, 0, self._durata_evento(codice))

    def _durata_evento(self, codice):
        with closing(self.app.db._c()) as c:
            r = c.execute("SELECT ts, chiuso_ts FROM eventi WHERE codice=? ORDER BY id DESC LIMIT 1", (codice,)).fetchone()
        return max(0, (r[1] or int(time.time())) - r[0]) if r else 0

    def _segna(self, codice, si):
        if si:
            self.notificati.add(codice)
        else:
            self.notificati.discard(codice)
        self.app.db.meta_set("tg_notificati", json.dumps(sorted(self.notificati)))

    def silenzioso(self, livello):
        s = self.cfg()["silenzio_notturno"]
        if not s.get("attivo"):
            return False
        if livello == "errore" and not s.get("anche_errori"):
            return False
        try:
            da = _minuti(s["da"])
            a = _minuti(s["a"])
        except (ValueError, KeyError):
            return False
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
                         {"Content-Type": "application/x-www-form-urlencoded"}, dati, timeout=20)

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

    def _limite_ok(self, forza):
        c = self.cfg()
        adesso = time.time()
        self.ult_invio = [t for t in self.ult_invio if adesso - t < 3600]
        if forza or len(self.ult_invio) < int(c["max_messaggi_ora"]):
            return True
        if adesso - self.troppi_ts > 3600:
            self.troppi_ts = adesso
            self.invia_ora(self.formatta("troppi", "troppi", "avviso", ""))
        return False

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
            if not self.attivo():
                if e["tentativi"] > 0 or adesso - e["due"] > 3600:     # a Telegram spento la coda non si accumula per sempre
                    self._togli(e)
                continue
            if not self._limite_ok(e["forza"]):
                self._togli(e)
                continue
            testo = self.formatta(e["tipo"], e["codice"], e["livello"], e["testo"], e["durata_s"], e["extra"])
            ok, msg = self.invia_ora(testo, e.get("muto") or self.silenzioso(e["livello"]))
            if ok:
                self.ult_invio.append(time.time())
                self._togli(e)
                if e["tipo"] == "apertura":
                    self._segna(e["codice"], True)
                    self.promemoria[e["codice"]] = time.time()
                elif e["tipo"] == "ripristino":
                    self._segna(e["codice"], False)
                    self.promemoria.pop(e["codice"], None)
            else:
                e["tentativi"] += 1
                self.stato.update(ultimo_errore=int(time.time()), messaggio=msg)
                log.warning("Telegram: invio non riuscito (%d): %s", e["tentativi"], msg)
                if e["tentativi"] >= 6:
                    self._togli(e)
                else:
                    e["due"] = time.time() + min(900, 30 * 2 ** e["tentativi"])

    def _togli(self, e):
        with self.lock:
            if e in self.coda:
                self.coda.remove(e)

    def promemoria_aperti(self):
        """Se un'anomalia resta aperta, ogni N ore un promemoria (0 = mai)."""
        ore = float(self.cfg().get("promemoria_ore") or 0)
        if ore <= 0:
            return
        adesso = time.time()
        for ts, codice, livello, testo, chiuso in self.app.db.eventi_recenti(50):
            if chiuso is not None or codice not in self.notificati or not self.allarme_attivo(codice):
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
        return f"{s / 3600:.1f} ore".replace(".", ",")
    return f"{round(s / 86400)} giorni"


def _minuti(hhmm):
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


TG_BASE = "https://api.telegram.org/bot"


# --------------------------------------------------------------------------
# Sentinella: controlla i dati ogni minuto e apre/chiude le anomalie
# --------------------------------------------------------------------------

class Sentinella(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True, name="sentinella")
        self.app = app
        self.fermo = threading.Event()
        self.da = {}          # nome regola -> da quando la condizione e' vera (ts) o None
        self.falso_da = {}    # codice -> da quando la condizione e' falsa
        self.ult_cop = 0
        self.avvio, self.ferme = time.time(), []     # salute della fonte (vedi salute)
        self.cop_cond = False
        self.sbr_primo = True   # primo controllo dopo l'avvio: uno sbrinamento gia' in corso non si riannuncia
        self.vent_primo = True  # VENT: idem per un «puoi chiudere» gia' comparso prima dell'avvio

    def run(self):
        self.fermo.wait(45)    # lascia partire i raccoglitori
        while not self.fermo.is_set():
            try:
                self.valuta()
                self.salute()
                self.avvisa_sbrinamento()
                self.avvisa_finestre()   # VENT
                self.app.eventi.chiudi("pannello_script")
                if getattr(self.app, "telegram", None):
                    self.app.telegram.promemoria_aperti()
                    self.riepilogo()
            except Exception:
                tb = traceback.format_exc()
                log.error("errore nella sentinella:\n%s", tb)
                try:
                    self.app.eventi.apri("pannello_script", "Errore nei controlli automatici: " + tb.strip().splitlines()[-1])
                except Exception:
                    log.exception("non riesco nemmeno a segnalare l'errore (database non scrivibile?)")
            self.fermo.wait(60)

    def salute(self):
        """Nel registro, quando cambia: quali dati che la fonte deve mandare sono fermi (o non sono mai arrivati)."""
        ora, fonte = time.time(), self.app.fonte
        if ora - self.avvio < 900:      # all'avvio i dati sono quelli di prima: si aspetta
            return
        ult = self.app.db.ultimi_dict()
        limite = max(3600, fonte["tempi"]["buco"])
        ferme = [s for s in fonte.get("attese", []) if s not in ult or ora - ult[s][1] > limite]
        if ferme != self.ferme:
            quando = {s: f"{(ora - ult[s][1]) / 3600:.0f} h fa" if s in ult else "mai arrivato" for s in ferme}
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
            return r[2] if r and r[2] is not None and ora - r[1] <= max_eta else None

        def txt(s):
            r = ult.get(s)
            return r[3] if r else None

        def on(nome):
            r = al.get(nome)
            return isinstance(r, dict) and r.get("attivo", True)

        tol = tolleranza(app)
        modo = modo_corrente(db, ora, tol)
        pdc_on, risc_on = txt("pdc.acceso") == "on", txt("risc.acceso") == "on"

        if on("nessun_dato"):
            r = al["nessun_dato"]
            ts = ult.get("acs.temperatura", (None, 0))[1] or db.cambio_fonte()     # dopo un cambio il silenzio si conta da li'
            collegamento = f"{app.fonte.get('sigla')}_conn_"
            causa_nota = any(db.evento_aperto(c) for c in app.fonte.get("spiegano_silenzio", [])) or \
                any(e[1].startswith(collegamento) and e[4] is None for e in db.eventi_recenti(30))
            vecchio = ora - ts > float(r["minuti"]) * 60
            if ts and vecchio and not causa_nota:
                m = round((ora - ts) / 60)
                self.imposta("nessun_dato", True, f"Non arrivano dati nuovi dalla pompa di calore da {m} minuti.", "errore")
            else:
                self.imposta("nessun_dato", False, "")

        if on("pdc_ferma_con_richiesta") and risc_on and pdc_on:
            r = al["pdc_ferma_con_richiesta"]
            richiesta = num("casa.richiesta_calore", 1200) == 1.0
            m = self.durata("ferma", richiesta and modo == "riposo", ora)
            self.imposta("pdc_ferma_con_richiesta", m >= float(r["minuti"]),
                         f"Lo Smarther chiede calore da {round(m)} minuti ma la pompa di calore è ferma.")

        if on("casa_fredda"):
            r = al["casa_fredda"]
            t = num("casa.temperatura", 1800)
            m = self.durata("fredda", t is not None and t < float(r["sotto_gradi"]), ora)
            self.imposta("casa_fredda", m >= float(r["minuti"]),
                         f"In casa ci sono {num_it(t)} °C (soglia {num_it(r['sotto_gradi'])} °C).")

        # umidita' (Smarther): scatta sopra la soglia per N minuti, rientra 2 punti sotto la soglia (isteresi)
        umid = num("casa.umidita", 1800)
        cu = app.cfg.leggi().get("umidita") or {}
        for (cod, livello), soglia in zip((("umidita_alta", "avviso"), ("umidita_molto_alta", "errore")), soglie_umidita(app), strict=True):
            if on(cod):
                aperto = db.evento_aperto(cod)
                cond = umid is not None and (umid > soglia or (aperto and umid > soglia - float(cu.get("rientro_punti", 2))))
                m = self.durata(cod, cond, ora)
                self.imposta(cod, m >= float(cu.get("minuti", 30)),
                             f"L'umidità in casa è {num_it(umid, 0)} % (soglia {num_it(soglia, 0)} %).", livello)

        if on("cicli_brevi"):
            r = al["cicli_brevi"]
            da = ora - int(float(r["ore"]) * 3600)
            brevi = [c for c in unisci_riprese(cicli_compressore(db, da, ora, ora))     # una ripresa dopo l'acqua calda non e' un ciclo nuovo
                     if c[2] == "casa" and c[3] < float(r["durata_minima_min"]) * 60]
            self.imposta("cicli_brevi", len(brevi) >= int(r["quanti"]),
                         f"{len(brevi)} cicli di riscaldamento sotto i {r['durata_minima_min']} minuti nelle ultime "
                         f"{num_it(r['ore'], 0)} ore: la pompa parte e si ferma troppo spesso.")

        if on("portata_bassa"):
            r = al["portata_bassa"]
            p, hz = num("ciclo.portata", 900), num("ciclo.freq_compressore", 900)
            m = self.durata("portata", p is not None and (hz or 0) > 0 and p < float(r["sotto_lmin"]), ora)
            self.imposta("portata_bassa", m >= float(r["minuti"]),
                         f"La portata dell'acqua è {num_it(p)} L/min (soglia {num_it(r['sotto_lmin'])}): "
                         "filtro sporco, aria nel circuito o valvole chiuse?")

        if on("mandata_lontana"):
            r = al["mandata_lontana"]
            curva = dati_curva(db, ult, ora - 3600, ora, num("ciclo.esterna", 1800))
            att = curva["ora"]["mandata"] if curva else None
            man = num("ciclo.mandata", 900)
            in_casa = self.durata("casa_run", modo == "casa", ora) >= 20
            sotto = float(r["scarto_gradi"])
            sopra = float(r.get("scarto_sopra_gradi", sotto))
            lim = sopra if (man is not None and att is not None and man > att) else sotto
            fuori = in_casa and att is not None and man is not None and abs(man - att) > lim
            m = self.durata("mandata", fuori, ora)
            self.imposta("mandata_lontana", m >= float(r["minuti"]),
                         f"La mandata è {num_it(man)} °C, {'la pompa punta a' if curva['ora']['vera'] else 'la curva prevede'} {num_it(att)} °C (scarto oltre "
                         f"{num_it(lim)} °C).")

        if on("acs_bassa") and pdc_on:
            r = al["acs_bassa"]
            t = num("acs.temperatura", 1800)
            m = self.durata("acs", t is not None and t < float(r["sotto_gradi"]), ora)
            self.imposta("acs_bassa", m >= float(r["minuti"]),
                         f"L'acqua calda è a {num_it(t)} °C (soglia {num_it(r['sotto_gradi'])} °C).")

        if on("sbrinamenti_frequenti"):
            r = al["sbrinamenti_frequenti"]
            da = ora - int(float(r["ore"]) * 3600)
            n = sum(1 for _, v in q_cambi(db, "pdc.sbrinamento", da, ora)[1:] if v == "on")
            self.imposta("sbrinamenti_frequenti", n >= int(r["quanti"]),
                         f"{n} sbrinamenti nelle ultime {num_it(r['ore'], 0)} ore.")

        if on("cop_basso") and ora - self.ult_cop > 1800:
            self.ult_cop = ora
            r = al["cop_basso"]
            da = ora - 86400
            da -= da % 300
            e = calcola_efficienza(db, da, ora, tol, ora)
            t, cop = e["tot"], e["tot"]["cop"]
            ore_lav = t["ore_casa"] + t["ore_acs"]
            cov = [v for v in e["copertura"].values() if v is not None]
            valido = cop is not None and ore_lav >= float(r["ore_minime"]) and (not cov or min(cov) >= 60)
            if valido:
                self.cop_cond = cop < float(r["sotto"]) if not self.cop_cond else cop < float(r["sotto"]) + 0.3
            self.imposta("cop_basso", valido and self.cop_cond,
                         f"Negli ultimi giorni il COP{'' if e['calore'] == 'misurato' else ' stimato'} è {num_it(cop, 2)} (soglia {num_it(r['sotto'])}): "
                         "la pompa rende meno del solito.")

    # ----- sbrinamento: due avvisi informativi (inizio e fine), sempre senza suoneria -----
    def avvisa_sbrinamento(self):
        """Segue lo stato pdc.sbrinamento. L'inizio dello sbrinamento annunciato resta in 'tg_sbr_inizio': dopo un riavvio
        non si riannuncia l'inizio, ma la fine si'. Non sono anomalie: niente eventi, niente promemoria."""
        db, tg = self.app.db, self.app.telegram
        ora = int(time.time())
        r = db.ultimi_dict().get("pdc.sbrinamento")
        primo, self.sbr_primo = self.sbr_primo, False
        if not r or r[3] not in ("on", "off") or ora - r[1] > 900:
            return
        try:
            inizio = int(db.meta_get("tg_sbr_inizio", "0") or 0)
        except ValueError:
            inizio = 0
        if inizio and ora - inizio > 3 * 3600:      # dimenticato da ore (pannello spento): non si racconta
            inizio = 0
            db.meta_set("tg_sbr_inizio", "0")
        if r[3] == "on" and not inizio:
            on_ts = [t for t, v in q_cambi(db, "pdc.sbrinamento", ora - 6 * 3600, ora) if v == "on"]
            inizio = on_ts[-1] if on_ts else ora
            db.meta_set("tg_sbr_inizio", str(inizio))
            if not primo and tg.allarme_attivo("sbrinamento_inizio"):
                est = db.ultimi_dict().get("ciclo.esterna")
                est_t = f"{num_it(est[2], 0)} °C" if est and est[2] is not None and ora - est[1] <= 1800 else "n.d."
                tg.accoda("sbrinamento_inizio", "sbrinamento_inizio", "info", "", extra={"esterna": est_t,
                          "ora": time.strftime("%H:%M", time.localtime(inizio))}, muto=True)
        elif r[3] == "off" and inizio:
            db.meta_set("tg_sbr_inizio", "0")
            if tg.allarme_attivo("sbrinamento_fine"):
                x = [e for e in elenco_sbrinamenti(db, inizio - 1, ora, ora)["elenco"] if not e["incorso"]]
                minuti = x[0]["min"] if x else max(1, round((ora - inizio) / 60))
                kwh = x[0]["kwh"] if x else None
                tg.accoda("sbrinamento_fine", "sbrinamento_fine", "info", "", extra={
                    "durata": f"{minuti} min",
                    "consumo": f"consumo circa {num_it(kwh, 2)} kWh" if kwh is not None else "consumo non disponibile"}, muto=True)

    # VENT-INIZIO  (messaggio «puoi chiudere»: si toglie con tutto cio' che e' marcato VENT)
    def avvisa_finestre(self):
        """Quando l'indicazione della Dashboard passa a «Puoi chiudere», un solo messaggio per ogni apertura (si riconosce dall'istante
        in cui e' iniziata). Dopo un riavvio un «puoi chiudere» gia' comparso non si riannuncia. Non e' un'anomalia: niente eventi."""
        db, tg = self.app.db, self.app.telegram
        ora = int(time.time())
        primo, self.vent_primo = self.vent_primo, False
        ult = db.ultimi_dict()
        stz = stazione_info(self.app)
        num = lambda k: (ult.get(k) or (None, None, None))[2]
        v = vent_stato(db, ora, (stz or {}).get("umidita"), num("ciclo.esterna"), num("casa.temperatura"))
        if not v or v["s"] != "chiudi":
            return
        if str(db.meta_get("tg_vent_da", "")) == str(v["da"]):
            return
        db.meta_set("tg_vent_da", str(v["da"]))
        if primo or not tg.allarme_attivo("finestre_chiudi"):
            return
        tg.accoda("finestre_chiudi", "finestre_chiudi", "info", "", extra={"calo": str(v["calo"]), "um": f"{num_it(v['um'], 0)}%"})
    # VENT-FINE

    # ----- riepilogo del mattino: cosa e' successo durante il silenzio notturno -----
    def _finestra_notte(self, ora):
        """(inizio, fine) dell'ultima notte silenziosa gia' finita, oppure None."""
        s = self.app.telegram.cfg()["silenzio_notturno"]
        if not s.get("attivo"):
            return None
        try:
            da, a = _minuti(s["da"]), _minuti(s["a"])
        except (ValueError, KeyError):
            return None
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
        soglia = float((cfg["telegram"]["silenzio_notturno"].get("oscillazione_gradi") or 2.0))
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
                righe.append(f"💧 Umidità fino a {num_it(v_max, 0)} % (alle {time.strftime('%H:%M', time.localtime(ts_max))})")
        hm = lambda x: time.strftime("%H:%M", time.localtime(x))
        for ts, cod, _liv, _testo, chiuso in reversed(db.eventi_recenti(100)):
            if ini <= ts < fin:
                fino = f"alle {hm(chiuso)}" if chiuso else "ancora aperto"
                righe.append(f"⚠️ {esc_html(TITOLI.get(cod, cod))}: dalle {hm(ts)} {fino}")
        return "\n".join(righe)

    def riepilogo(self):
        tg = self.app.telegram
        c = tg.cfg()["riepilogo_mattina"]
        if not c.get("attivo") or not tg.attivo():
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
        self.app.db.meta_set("tg_riepilogo_giorno", oggi)
        oggi0 = _ore_locali(lt)
        ieri0 = oggi0 - 86400
        ora = int(time.time())
        tol = tolleranza(self.app)
        e = calcola_efficienza(self.app.db, ieri0, oggi0, tol, ora)
        g = e["giorni"][0] if e["giorni"] else None
        if not g:
            return
        casa = [v for _, v in q_serie(self.app.db, "casa.temperatura", ieri0, oggi0)]
        est = [v for _, v in q_serie(self.app.db, "ciclo.esterna", ieri0, oggi0)]
        aperti = [x for x in self.app.db.eventi_recenti(30) if x[4] is None]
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


def num_it(v, d=1):
    return "—" if v is None else f"{float(v):.{d}f}".replace(".", ",")


def avvia_telegram_e_sentinella(app):
    app.telegram = Telegram(app)
    app.telegram.collega()
    app.sentinella = Sentinella(app)
    app.sentinella.start()
    ok, err = (app.telegram.attivo(), app.telegram.credenziali()[2])
    if app.cfg.leggi()["telegram"]["abilitato"] and not ok:
        log.info("Telegram: avvisi non attivi (%s)", err)
    elif ok:
        log.info("Telegram: avvisi attivi")

#@@PARTE impostazioni@@
# ==========================================================================
# PEZZO 5: PAGINA IMPOSTAZIONI (stato dei collegamenti + modifica di config.json dal pannello)
# ==========================================================================

import string

AVVIO = time.time()

# Tipi di campo: testo, segreto (si scrive ma non si rilegge), bool, int, float, ora (HH:MM), lungo (testo su piu' righe),
# scelta (menu a tendina: opzioni = [[valore, etichetta], ...])
def _c(chiave, tipo, et, aiuto="", **kw):
    d = {"chiave": chiave, "tipo": tipo, "et": et, "aiuto": aiuto}
    d.update(kw)
    return d


ETICHETTE_ALLARME = {
    "minuti": ("Per quanti minuti di fila", "int", 1, 1440),
    "sotto_gradi": ("Avvisa sotto (°C)", "float", -30, 90),
    "sotto_lmin": ("Avvisa sotto (L/min)", "float", 0, 60),
    "scarto_sopra_gradi": ("Scarto sopra la curva (°C)", "float", 1, 40),
    "scarto_gradi": ("Scarto sotto la curva (°C)", "float", 1, 40),
    "durata_minima_min": ("Un ciclo è 'breve' se dura meno di (minuti)", "int", 1, 120),
    "quanti": ("Quanti eventi fanno scattare l'avviso", "int", 1, 100),
    "ore": ("Periodo controllato (ore)", "float", 0.5, 48),
    "sotto": ("Avvisa sotto (COP)", "float", 0.5, 10),
    "ore_minime": ("Ore minime di lavoro per valutarlo", "float", 0.5, 24),
    "ritardo_minuti": ("Aspetta prima di avvisare (minuti)", "int", 0, 1440),
}

DESCRIZIONI_ALLARME = {
    "nessun_dato": "Non arrivano dati dalla pompa di calore.",
    "pdc_ferma_con_richiesta": "Lo Smarther chiede calore ma la pompa è ferma.",
    "casa_fredda": "La temperatura in casa è troppo bassa.",
    "umidita_alta": "L'umidità in casa supera la soglia di guardia (giallo nella Dashboard).",
    "umidita_molto_alta": "L'umidità in casa è molto alta (rosso nella Dashboard).",
    "cicli_brevi": "La pompa parte e si ferma troppo spesso.",
    "portata_bassa": "Poca acqua nel circuito (filtro, aria, valvole).",
    "mandata_lontana": "La mandata è lontana da quella prevista dalla curva climatica, con una soglia per sopra e una per sotto.",
    "acs_bassa": "L'acqua calda sanitaria è troppo fredda.",
    "cop_basso": "L'efficienza (COP) è bassa.",
    "sbrinamenti_frequenti": "Troppi sbrinamenti ravvicinati.",
    "sbrinamento_inizio": "Un messaggio, senza suoneria, quando la pompa entra in sbrinamento.",
    "sbrinamento_fine": "Un messaggio, senza suoneria, quando lo sbrinamento finisce (durata e consumo).",
    "finestre_chiudi": "Un messaggio, con suoneria, quando dopo una finestra aperta compare «Puoi chiudere» nella Dashboard.",   # VENT
}

AVVISI_INFORMATIVI = ("sbrinamento_inizio", "sbrinamento_fine", "finestre_chiudi")    # non sono anomalie: solo interruttore, niente soglie né ritardo


MODELLI_SMARTHER = [
    ["", "Non specificato"],
    ["XW8002", "XW8002 · da incasso"],
    ["XM8002", "XM8002 · da incasso"],
    ["XG8002", "XG8002 · da incasso"],
    ["XW8002W", "XW8002W · da parete (solo bianco)"],
]


def schema_impostazioni():
    sezioni = [
        {"id": "telegram", "titolo": "Telegram", "nota": "Dove arrivano gli avvisi. Il token del bot si può inserire qui oppure in un "
         "tuo file .json (riquadro sotto): se il file è indicato ha la precedenza.", "prova": True, "campi": [
            _c("telegram.abilitato", "bool", "Invia gli avvisi su Telegram"),
            _c("telegram.bot_token", "segreto", "Token del bot", "Quello che ti ha dato BotFather."),
            _c("telegram.chat_id", "testo", "Chat ID", "Il tuo numero di chat con il bot."),
            _c("telegram.nome_impianto", "testo", "Nome mostrato nei messaggi"),
        ]},
        {"id": "telegram_file", "titolo": "Telegram: credenziali da un tuo file (facoltativo)", "nota": "Se il token e la chat sono già in un tuo "
         "file .json (per esempio quello di un altro bot), scrivi qui dove sta e come si chiamano le chiavi.", "campi": [
            _c("telegram.file_credenziali", "testo", "Percorso del file", "Per es. /opt/pdc/telegram.json"),
            _c("telegram.chiave_token", "testo", "Chiave del token nel file", "Per chiavi annidate: a.b"),
            _c("telegram.chiave_chat", "testo", "Chiave della chat nel file"),
        ]},
        {"id": "telegram_limiti", "titolo": "Telegram: promemoria e limiti", "campi": [
            _c("telegram.promemoria_ore", "float", "Promemoria ogni (ore)", "Se l'anomalia resta aperta. 0 = mai.", min=0, max=168),
            _c("telegram.max_messaggi_ora", "int", "Massimo messaggi all'ora", min=1, max=200),
        ]},
        {"id": "orari", "titolo": "Silenzio notturno", "nota": "Di notte i messaggi arrivano senza suoneria.", "campi": [
            _c("telegram.silenzio_notturno.attivo", "bool", "Silenzio notturno attivo"),
            _c("telegram.silenzio_notturno.da", "ora", "Dalle"),
            _c("telegram.silenzio_notturno.a", "ora", "Alle"),
            _c("telegram.silenzio_notturno.anche_errori", "bool", "Silenzia anche gli errori gravi"),
            _c("telegram.silenzio_notturno.oscillazione_gradi", "float", "Oscillazione notturna da segnalare (°C)",
               "Nel riepilogo del mattino (se attivo) aggiungo cosa è successo durante il silenzio: temperatura in casa variata di almeno questi gradi, umidità sopra la soglia gialla, avvisi scattati.", min=0.5, max=20),
        ]},
        {"id": "riepilogo", "titolo": "Riepilogo del mattino", "campi": [
            _c("telegram.riepilogo_mattina.attivo", "bool", "Riepilogo di ieri ogni mattina"),
            _c("telegram.riepilogo_mattina.ora", "ora", "Ora del riepilogo"),
        ]},
        {"id": "testi", "titolo": "Testi dei messaggi", "nota": "HTML semplice (<b>grassetto</b>, <i>corsivo</i>). Segnaposto: "
         "{impianto} {testo} {titolo} {ora} {data} {durata}. Il riepilogo ha i suoi: {energia} {cop} {ore_casa} "
         "{ore_acs} {cicli} {casa_min} {casa_max} {esterna} {anomalie}.", "campi": [
            _c("telegram.messaggi.apertura_errore", "lungo", "Problema grave"),
            _c("telegram.messaggi.apertura_avviso", "lungo", "Avviso"),
            _c("telegram.messaggi.ripristino", "lungo", "Tutto risolto"),
            _c("telegram.messaggi.promemoria", "lungo", "Promemoria"),
            _c("telegram.messaggi.riepilogo", "lungo", "Riepilogo del mattino"),
            _c("telegram.messaggi.sbrinamento_inizio", "lungo", "Sbrinamento iniziato", "Segnaposto: {impianto} {esterna} {ora}."),
            _c("telegram.messaggi.sbrinamento_fine", "lungo", "Sbrinamento finito", "Segnaposto: {impianto} {durata} {consumo}."),
            _c("telegram.messaggi.finestre_chiudi", "lungo", "Puoi chiudere le finestre", "Segnaposto: {impianto} {calo} {um}."),   # VENT
        ]},
        *[dict(s, fonte=i) for i, f in FONTI.items() for s in f.get("impostazioni", [])],     # sezioni delle fonti (conf.json)
        {"id": "netatmo", "titolo": "Netatmo (Smarther)", "campi": [
            _c("netatmo.home_id", "testo", "ID della casa"),
            _c("netatmo.room_id", "testo", "ID della stanza (Smarther)"),
            _c("generale.intervallo_netatmo_secondi", "int", "Leggi lo Smarther ogni (secondi)", min=30, max=3600),
            _c("netatmo.webhook_attivo", "bool", "Usa i webhook di Netatmo (serve l’indirizzo pubblico in config.json)",
               "Netatmo avvisa il pannello appena lo Smarther cambia qualcosa, e lo Smarther si legge davvero solo ogni 15 minuti. "
               "Se manca l’indirizzo o qualcosa non torna, il pannello legge come prima."),
        ]},
        {"id": "stazione", "titolo": "Stazione meteo vicina (umidità e sole)", "nota": "Facoltativo. Incolla l'indirizzo dei dati grezzi di una "
         "stazione WeatherLink vicina (non quello della pagina: lo trovi con «python pdc_strumenti.py meteo-prova», che lo stampa pronto da incollare; "
         "se la stazione cambia, rilancialo). Il pannello ogni 10 minuti legge l'umidità, che mostra nella card Esterna della Dashboard, e la radiazione solare, che salva per le analisi. "
         "Vuoto = funzione spenta.", "campi": [
            _c("stazione.url", "testo", "Indirizzo dei dati", "Deve iniziare con https:// e stare su weatherlink.com."),
        ]},
        {"id": "accessoweb", "titolo": "Login del pannello", "campi": [
            _c("generale.sessione_giorni", "int", "Giorni prima di rifare il login", min=1, max=365),
        ]},
        {"id": "umidita", "titolo": "Umidità in casa", "nota": "Soglie dell'umidità (dallo Smarther): sopra la prima il valore diventa giallo "
         "in Dashboard e parte l'avviso Telegram «Umidità alta»; sopra la seconda diventa rosso e parte «Umidità molto alta». "
         "Valgono per tutto: Dashboard, grafico e Telegram. Gli avvisi si possono spegnere in «Quando avvisarti».", "campi": [
            _c("umidita.giallo", "float", "Soglia gialla (%)", "Predefinita 60.", min=20, max=100),
            _c("umidita.rosso", "float", "Soglia rossa (%)", "Predefinita 70. Deve essere maggiore della gialla.", min=20, max=100),
            _c("umidita.minuti", "int", "Avvisa dopo (minuti di fila)", "Evita gli avvisi per un picco breve (una doccia).", min=1, max=1440),
            _c("umidita.rientro_punti", "float", "Rientro sotto la soglia di (punti)", "Evita messaggi continui se l'umidità oscilla attorno alla soglia.", min=0, max=20),
        ]},
        {"id": "tariffa", "titolo": "Costo dell'energia", "nota": "Se metti il prezzo, il pannello mostra quanto costa l'energia "
         "della pompa (stima: kWh della pompa per il prezzo, senza quota fissa).", "campi": [
            _c("tariffa.prezzo_kwh", "float", "Prezzo dell'energia (€ per kWh)", "Per esempio 0.28. Con 0 i costi non si vedono.", min=0, max=5),
        ]},
        {"id": "dispositivi", "titolo": "Dispositivi", "nota": "Per la pagina Dispositivi. Tutto facoltativo. I loghi non li fornisco io: "
         "metti i tuoi file nella cartella \"dati/loghi\" (smarther.svg, samsung.svg, netatmo.svg, bticino.svg; "
         "vanno bene anche .png).", "campi": [
            _c("dispositivi.ip_pdc", "testo", "IP della pompa di calore", "Per es. 192.168.1.50. La pompa non lo comunica: "
               "serve solo per mostrarlo nella pagina Dispositivi."),
            _c("dispositivi.mac_pdc", "testo", "MAC della pompa di calore", "Per es. 28:6B:B4:00:00:00. Lo trovi nel router."),
            _c("dispositivi.ip_smarther", "testo", "IP dello Smarther", "Per es. 192.168.1.51."),
            _c("dispositivi.mac_smarther", "testo", "MAC dello Smarther", "Se lo lasci vuoto si usa quello che comunica Netatmo."),
            _c("dispositivi.modello_smarther", "scelta", "Modello dello Smarther", "Netatmo dice solo \"BNS\": qui scegli "
               "l'articolo che hai (è scritto sulla scatola o sul retro).", opzioni=MODELLI_SMARTHER),
            _c("dispositivi.loghi_bianchi", "bool", "Mostra i loghi in bianco",
               "Utile se un logo è scuro e sul tema scuro non si legge."),
        ]},
        {"id": "bollitore", "titolo": "Bollitore", "nota": "Serve alla «Salute del bollitore» (pagina Efficienza) per trasformare "
         "il calo di temperatura di notte in watt.", "campi": [
            _c("bollitore.litri", "int", "Litri del bollitore", "Per es. 300.", min=50, max=2000),
        ]},
        {"id": "backup", "titolo": "Backup", "nota": "Ogni notte il pannello fa un pacchetto .tar.xz con database, config.json, plugin e loghi nella cartella \"dati/backup\"; "
         "se in config.json è indicato un bucket lo carica lì e cancella la copia locale. Per rimettere una copia: python pdc_pannello.py ripristina (a pannello fermo).", "campi": [
            _c("backup.attivo", "bool", "Backup automatico notturno"),
            _c("backup.copie", "int", "Quante copie tenere sul disco", "Le più vecchie vengono cancellate. Con il bucket è il tetto delle copie non ancora caricate (la scadenza di quelle caricate la decide il bucket).", min=1, max=60),
        ]},
        {"id": "storico", "titolo": "Storico dei dati", "nota": "Più indietro dei giorni indicati tengo una media ogni N "
         "minuti invece di un punto al minuto: i grafici vecchi restano ma il database non cresce all'infinito.", "campi": [
            _c("conservazione.dati_completi_giorni", "int", "Giorni con dati dettagliati", min=30, max=3650),
            _c("conservazione.media_minuti", "int", "Dopo, una media ogni (minuti)", min=5, max=240),
        ]},
    ]
    allarmi = []
    for codice, regola in ALLARMI_DEFAULT.items():
        if not isinstance(regola, dict):
            continue
        campi = [_c(f"allarmi.{codice}.attivo", "bool", "Attivo")]
        for k in regola:
            if k in ETICHETTE_ALLARME:
                et, tipo, mn, mx = ETICHETTE_ALLARME[k]
                campi.append(_c(f"allarmi.{codice}.{k}", tipo, et, min=mn, max=mx))
        if codice not in AVVISI_INFORMATIVI:
            et, tipo, mn, mx = ETICHETTE_ALLARME["ritardo_minuti"]
            campi.append(_c(f"allarmi.{codice}.ritardo_minuti", tipo, et, "Se si risolve prima, non ti scrivo.", min=mn, max=mx))
        allarmi.append({"id": codice, "titolo": TITOLI.get(codice, codice), "descrizione": DESCRIZIONI_ALLARME.get(codice, ""),
                        "campi": campi})
    for s in sezioni:  # in quale tab della pagina sta ogni riquadro
        s["tab"] = TAB_SEZIONI.get(s["id"], "dati")
    sezioni += sezioni_plugin()
    return sezioni, allarmi


TAB_SEZIONI = {"telegram": "avvisi", "telegram_file": "avvisi", "telegram_limiti": "avvisi", "orari": "avvisi", "riepilogo": "avvisi", "testi": "avvisi", "umidita": "avvisi", "collegamenti": "collegamenti", "refresh": "collegamenti", "netatmo": "collegamenti", "stazione": "collegamenti", "accessoweb": "collegamenti",
               "dispositivi": "collegamenti", "tariffa": "dati", "bollitore": "dati", "backup": "dati", "storico": "dati"}


def _tutti_i_campi():
    sezioni, allarmi = schema_impostazioni()
    return {c["chiave"]: c for s in sezioni + allarmi for c in s["campi"]}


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
    if i["umidita"] is None and i["ts"] and not i["errore"]:
        return "La stazione non manda dati nuovi dalle " + datetime.fromtimestamp(i["ts"]).strftime("%H:%M")
    if i["umidita"] is None:
        return "In attesa del primo dato…" if not i["errore"] else "Non riesco a leggere la stazione: " + i["errore"]
    quando = datetime.fromtimestamp(i["ts"]).strftime("%H:%M") if i["ts"] else "?"
    return f"Umidità esterna {num_it(i['umidita'])} % · ultimo dato della stazione alle {quando}" + (" · ultima lettura non riuscita" if i["errore"] else "")


def stato_collegamenti(app, ora):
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
                  "righe": app.fonte["righe_stato"](app) if "righe_stato" in app.fonte else []} if "lettore" in app.fonte else None,
        "fonte_dal": {"nome": app.fonte["nome"], "ts": app.db.cambio_fonte()} if app.db.cambio_fonte() else None,
        "netatmo": {**sv("nt"), "token_scade": int(float(nt.get("expires_at") or 0)) or None,
                    "configurato": bool(nt.get("client_id") and nt.get("refresh_token"))},
        "telegram": {"abilitato": bool(cfg["telegram"]["abilitato"]), "attivo": tg.attivo(), "problema": err,
                     "ultimo_ok": tg.stato["ultimo_ok"], "messaggio": tg.stato["messaggio"]},
        "stazione": stato_stazione(app),
        "database": info_database(app),
        "eventi_aperti": sum(1 for e in app.db.eventi_recenti(50) if e[4] is None),
    }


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
                c["valore"] = v if v is not None else ("" if c["tipo"] in ("testo", "lungo", "ora", "scelta") else (False if c["tipo"] == "bool" else 0))
    plugin_con_base(sezioni, cfg)
    out = cornice(app, ora)
    out.update({"stato": stato_collegamenti(app, ora), "sezioni": sezioni, "allarmi": allarmi,
                "utente": cfg["accesso"].get("utente") or ""})
    return out


def _valida(c, v):
    """-> (valore_pulito, errore)"""
    t = c["tipo"]
    if t == "bool":
        return (v, None) if isinstance(v, bool) else (None, "Valore non valido")
    if t in ("int", "float"):
        try:
            x = float(str(v).replace(",", "."))
        except ValueError:
            return None, "Scrivi un numero"
        if not math.isfinite(x) or x < c.get("min", -1e9) or x > c.get("max", 1e9):
            return None, f"Deve stare tra {c.get('min')} e {c.get('max')}"
        return (int(round(x)) if t == "int" else x), None
    if t == "ora":
        try:
            m = _minuti(str(v))
        except ValueError:
            return None, "Scrivi l'ora come HH:MM"
        if not (0 <= m < 1440) or len(str(v)) != 5:
            return None, "Scrivi l'ora come HH:MM"
        return str(v), None
    if t == "scelta":
        return (v, None) if any(v == o[0] for o in c.get("opzioni", [])) else (None, "Scelta non valida")
    s = str(v if v is not None else "")
    if len(s) > 4000:
        return None, "Testo troppo lungo"
    if t == "lungo":
        try:
            s.format_map(_Sicuro({}))
            campi = [nome for _, nome, _, _ in string.Formatter().parse(s) if nome is not None]
        except (ValueError, IndexError, AttributeError, KeyError, TypeError):
            return None, "Le parentesi graffe non tornano: i segnaposto vanno scritti come {testo}"
        if not all(re.fullmatch(r"\w+", nome) for nome in campi):       # niente {testo.qualcosa} o {testo[0]}: solo il nome
            return None, "I segnaposto vanno scritti come {testo}: solo il nome tra le graffe"
        return s, None
    s = s.strip()
    if c["chiave"] == "stazione.url" and s and not stazione_url_valido(s):
        return None, "Scrivi un indirizzo https:// di weatherlink.com"
    if c["chiave"] in ("dispositivi.ip_pdc", "dispositivi.ip_smarther") and s:
        try:
            ipaddress.IPv4Address(s)
        except ValueError:
            return None, "Scrivi un indirizzo IP, per es. 192.168.1.50"
    if c["chiave"] in ("dispositivi.mac_pdc", "dispositivi.mac_smarther") and s:
        mac = _mac_normale(s)
        if not mac or len(s) != 17:
            return None, "Scrivi un indirizzo MAC, per es. 28:6B:B4:00:00:00"
        return mac, None
    return s, None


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
        cu = app.cfg.leggi().get("umidita") or {}
        g = puliti.get("umidita.giallo", cu.get("giallo", 60))
        r = puliti.get("umidita.rosso", cu.get("rosso", 70))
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
        return {"ok": False, "messaggio": "In modalità demo non si invia nulla."}
    tg, err = telegram_pronto(app)
    if err:
        return {"ok": False, "messaggio": err}
    ok, msg = tg.invia_ora(tg.formatta("prova", "prova", "info", ""))
    return {"ok": ok, "messaggio": "Messaggio inviato: guarda Telegram." if ok else msg}


@api_post("/api/impostazioni/password")
def cambia_password(app, corpo, h):
    if app.demo:
        return {"ok": False, "messaggio": "In modalità demo non si cambia la password."}
    ip = ip_client(h)
    if app.limite.bloccato(ip, da_casa(h)):
        return {"ok": False, "messaggio": "Troppi tentativi. Riprova più tardi."}
    acc = app.cfg.leggi()["accesso"]
    if not verifica_password(str(corpo.get("attuale", "")), acc.get("password_hash") or ""):
        app.limite.fallito(ip)
        time.sleep(1.0)
        return {"ok": False, "messaggio": "La password attuale non è corretta."}
    nuova = str(corpo.get("nuova", ""))
    if len(nuova) < PASSWORD_MIN:
        return {"ok": False, "messaggio": f"La nuova password deve avere almeno {PASSWORD_MIN} caratteri."}
    nuovo_hash = hash_password(nuova)
    utente = str(corpo.get("utente", "")).strip() or acc.get("utente")
    app.cfg.aggiorna(lambda raw: raw.setdefault("accesso", {}).update(password_hash=nuovo_hash, utente=utente, password=""))
    app.sessioni.elimina_altre(h._cookie("pdc_sid"))
    app.limite.ok(ip)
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
        "backup_ts": float(app.db.meta_get("backup_ts", 0) or 0) or None,
        "backup_copie": len(copie), "backup_bucket": bool(cfg_b.get("bucket")),
        "backup_errore": float(app.db.meta_get("backup_errore", 0) or 0) or None, "backup_attivo": bool(cfg_b.get("attivo", True)),
        "versione": VERSIONE, "avviato": int(AVVIO), "ora": int(time.time()),
    }


@api_post("/api/database/reset")
def reset_database(app, corpo, h):
    """Azzera i dati raccolti (misure, stati, cicli, anomalie). Restano config.json, la password e i login.
    Prima di toccare qualcosa fa una copia del database; se la copia non riesce non cancella niente."""
    if app.demo:
        return {"ok": False, "messaggio": "In modalità demo non si azzera niente."}
    ip = ip_client(h)
    if app.limite.bloccato(ip, da_casa(h)):
        return {"ok": False, "messaggio": "Troppi tentativi. Riprova più tardi."}
    if str(corpo.get("conferma", "")).strip() != "RESETTA":
        return {"ok": False, "messaggio": "Per confermare scrivi esattamente RESETTA (tutto maiuscolo)."}
    acc = app.cfg.leggi()["accesso"]
    if not verifica_password(str(corpo.get("password", "")), acc.get("password_hash") or ""):
        app.limite.fallito(ip)
        time.sleep(1.0)
        return {"ok": False, "messaggio": "La password non è corretta: non ho cancellato niente."}
    cart = cartella_backup(app)
    copia = cart / f"prima-del-reset-{time.strftime('%d-%m-%Y-%H%M%S')}.db"
    try:
        cart.mkdir(parents=True, exist_ok=True)
        with closing(app.db._c()) as src, closing(sqlite3.connect(str(copia))) as dst:
            src.backup(dst)
        if not copia.exists() or copia.stat().st_size < 4096:
            raise OSError("la copia è vuota")
        copia = comprimi_db(copia)
    except Exception as e:
        copia.unlink(missing_ok=True)
        log.error("Reset database annullato: copia non riuscita (%s)", e)
        return {"ok": False, "messaggio": f"Non sono riuscito a fare la copia di sicurezza ({e}): non ho cancellato niente."}
    with app.db.lock, closing(app.db._c()) as c, c:
        for tab in ("misure", "stati", "ultimo", "ciclo", "eventi", "finestre"):
            c.execute(f"DELETE FROM {tab}")
        c.execute("DELETE FROM meta WHERE k IN ('ciclo_ultimo_ts', 'tg_notificati', 'fin_soglie')")
    try:
        vacuum(app.db)
    except Exception:
        log.exception("reset: compattazione non riuscita (non è grave)")
    log.warning("DATABASE AZZERATO dal pannello (da %s). Copia di sicurezza: %s", ip, copia.name)
    for s in app.servizi:
        s.sveglia.set()     # rileggi subito: i primi dati ricompaiono in pochi secondi
    return {"ok": True, "messaggio": "Database azzerato. I dati ricominciano da adesso.", "copia": copia.name}
#@@PARTE manutenzione@@
# ==========================================================================
# PEZZO 7: MANUTENZIONE DELLO STORICO (il database non cresce all'infinito)
# ==========================================================================

CONSERVAZIONE_DEFAULT = {
    "_nota": "Gli ultimi 'dati_completi_giorni' giorni restano dettagliati (un punto al minuto circa). Più indietro "
             "il pannello tiene una media ogni 'media_minuti' minuti: i grafici vecchi restano, il file non cresce. "
             "Lo fa da solo, di notte. Su richiesta: python pdc_pannello.py compatta",
    "dati_completi_giorni": 365,
    "media_minuti": 15,
    "elimina_dati_grezzi_ciclo": True,
}
BACKUP_DEFAULT = {
    "_nota": "Ogni notte il pannello fa un pacchetto .tar.xz (database, config.json, plugin e loghi) nella cartella indicata (di solito dati/backup). "
             "Senza 'bucket' resta li' (sullo stesso computer: copialo ogni tanto altrove) e si tengono le ultime 'copie'. Con 'bucket' "
             "(destinazione di rclone, per es. 'backup:nome-bucket') il pacchetto va in giornalieri/ (il primo del mese anche in mensili/) e la copia "
             "locale si cancella; la scadenza la decide il bucket. Se il caricamento non riesce la copia resta (al massimo 'copie') e si riprova. "
             "'rclone_config': file di configurazione di rclone, se non e' quello predefinito. Su richiesta: python pdc_pannello.py backup",
    "attivo": True,
    "cartella": "dati/backup",
    "copie": 7,
    "bucket": "",
    "rclone_config": "",
}
SERIE_CUMULATIVE = ("en.totale_wh", "en.calore_wh")     # contatori che crescono: si tiene l'ultimo valore, non la media


def compatta_storico(db, giorni, minuti, ora=None, elimina_blob=True, blocco_giorni=5, progresso=None):
    """Sostituisce i punti piu' vecchi di 'giorni' con una media ogni 'minuti' minuti. Si puo' rilanciare: non fa danni."""
    ora = int(ora or time.time())
    passo = max(60, int(minuti) * 60)
    limite = ora - int(giorni) * 86400
    limite -= limite % passo
    prima = dopo_cancellati = 0
    with closing(db._c()) as c:
        series = [r[0] for r in c.execute("SELECT DISTINCT serie FROM ultimo")]
        primo = c.execute("SELECT MIN(ts) FROM misure").fetchone()[0]
    if primo is None or primo >= limite:
        return {"prima": 0, "tolti": 0, "blob": 0, "limite": limite}
    for serie in series:
        t0 = primo - primo % passo
        while t0 < limite:
            t1 = min(limite, t0 + blocco_giorni * 86400 // passo * passo)   # fine blocco sempre su un confine di media: altrimenti una media verrebbe tagliata a meta'
            with db.lock, closing(db._c()) as c, c:
                gruppi = c.execute(
                    "SELECT ts/?1 AS b, COUNT(*), AVG(valore), MAX(ts) FROM misure WHERE serie=?2 AND ts>=?3 AND ts<?4 "
                    "GROUP BY b HAVING COUNT(*)>1", (passo, serie, t0, t1)).fetchall()
                for b, n, media, ultimo_ts in gruppi:
                    valore = media
                    if serie in SERIE_CUMULATIVE:
                        valore = c.execute("SELECT valore FROM misure WHERE serie=? AND ts=?", (serie, ultimo_ts)).fetchone()[0]
                    c.execute("DELETE FROM misure WHERE serie=? AND ts>=? AND ts<?", (serie, b * passo, (b + 1) * passo))
                    c.execute("INSERT OR REPLACE INTO misure VALUES(?,?,?)", (serie, b * passo + passo // 2, round(valore, 3)))
                    prima += n
                    dopo_cancellati += n - 1
            t0 = t1
        if progresso:
            progresso(serie)
    blob = 0
    if elimina_blob:
        with db.lock, closing(db._c()) as c, c:
            blob = c.execute("DELETE FROM ciclo WHERE ts<?", (limite,)).rowcount
    with db.lock, closing(db._c()) as c, c:
        c.execute("DELETE FROM sessioni WHERE scade<?", (ora,))
        c.execute("DELETE FROM eventi WHERE chiuso_ts IS NOT NULL AND chiuso_ts<?", (ora - 730 * 86400,))
    return {"prima": prima, "tolti": dopo_cancellati, "blob": blob, "limite": limite}


def cartella_backup(app):
    """La cartella dei backup (config backup.cartella, di solito dati/backup), come percorso assoluto."""
    cart = Path((app.cfg.leggi().get("backup") or BACKUP_DEFAULT).get("cartella") or "dati/backup")
    return cart if cart.is_absolute() else app.base / cart


class ErroreBackup(Exception):
    pass


def _rclone(c, *argomenti):
    """Lancia rclone e restituisce quello che scrive; ErroreBackup se non riesce."""
    cmd = ["rclone"] + (["--config", c["rclone_config"]] if c.get("rclone_config") else []) + ["--retries", "2"] + [str(a) for a in argomenti]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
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
            with closing(app.db._c()) as src, closing(sqlite3.connect(str(copia))) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ErroreBackup("la copia del database non e' integra")
            tmp.touch()
            riservato(tmp)
            with tarfile.open(tmp, "w:xz") as tar:     # xz livello 6 (il predefinito)
                tar.add(copia, "pdc.db")
                tar.add(app.cfg.path, "config.json")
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
    c = app.cfg.leggi().get("backup") or BACKUP_DEFAULT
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


class Manutenzione(threading.Thread):
    """Ogni notte (tra le 3 e le 6) compatta lo storico; se il pannello era spento, recupera al primo avvio utile."""

    def __init__(self, app):
        super().__init__(daemon=True, name="manutenzione")
        self.app = app
        self.fermo = threading.Event()

    def run(self):
        self.fermo.wait(300)
        while not self.fermo.is_set():
            try:
                self.controlla()
            except Exception:
                log.exception("errore nella manutenzione dello storico")
            try:
                self.controlla_backup()
            except Exception:
                log.exception("errore nel backup")
            self.fermo.wait(3600)

    def controlla_backup(self):
        db = self.app.db
        c = self.app.cfg.leggi().get("backup") or {}
        if not c.get("attivo", True):
            return
        ultimo = float(db.meta_get("backup_ts", 0) or 0)
        notte = 3 <= time.localtime().tm_hour < 6
        if time.time() - ultimo > 20 * 3600 and (notte or time.time() - ultimo > 3 * 86400):
            riuscito, righe = esegui_backup(self.app)
            if riuscito:
                for r in righe:
                    log.info("Backup: %s", r)
            else:
                log.error("Backup NON riuscito: %s. Le copie non caricate restano in %s; riprovo piu' tardi.", righe[0], cartella_backup(self.app))

    def controlla(self):
        db = self.app.db
        ultimo = float(db.meta_get("manutenzione_ts", 0) or 0)
        lt = time.localtime()
        scaduta = time.time() - ultimo > 36 * 3600
        notte = 3 <= lt.tm_hour < 6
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
    """Da un pacchetto .tar.xz o da una copia .db.xz -> (database, config.json o None) dentro la cartella 'lavoro'."""
    db, cfg = Path(lavoro) / "pdc.db", None
    if percorso.name.endswith(".tar.xz"):
        with tarfile.open(percorso, "r:xz") as tar:
            for nome in ("pdc.db", "config.json"):      # si leggono solo questi due, per nome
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
    else:
        with lzma.open(percorso, "rb") as f, open(db, "wb") as g:
            shutil.copyfileobj(f, g)
    return db, cfg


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
        print(f"Copie trovate in {cart}:\n")
        valide = []
        for i, f in enumerate(copie, 1):
            try:
                with tempfile.TemporaryDirectory() as lavoro:
                    info = _info_copia(_estrai_copia(f, lavoro)[0])
            except (OSError, EOFError, lzma.LZMAError, tarfile.TarError):
                info = None
            if info:
                n, ultimo = info
                fino = time.strftime("%d/%m/%Y %H:%M", time.localtime(ultimo)) if ultimo else "nessun dato"
                print(f"  {i}. {f.name}   {f.stat().st_size / 1e6:.1f} MB   dati fino al {fino}")
            else:
                print(f"  {i}. {f.name}   NON VALIDA (danneggiata o incompleta)")
            valide.append(info is not None)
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
        da_parte = None
        cart.mkdir(parents=True, exist_ok=True)
        dbp = Path(app.db.path)
        if dbp.exists():
            dest = cart / f"prima-del-ripristino-{stamp}.db"
            try:
                with closing(sqlite3.connect(str(dbp))) as sr, closing(sqlite3.connect(str(dest))) as ds:
                    sr.backup(ds)  # include anche i dati ancora nel file -wal
            except sqlite3.Error:  # database guasto: si tiene com'e', per eventuali recuperi a mano
                dest.unlink(missing_ok=True)
                shutil.copy2(dbp, dest)
            da_parte = dest
            print(f"Database attuale messo da parte in {dest}.xz")
        for estr in ("-wal", "-shm"):
            try:
                Path(str(dbp) + estr).unlink()
            except OSError:
                pass
        with tempfile.TemporaryDirectory() as lavoro:
            db_c, cfg_c = _estrai_copia(scelta_f, lavoro)
            tmp = dbp.with_name(dbp.name + ".tmp")
            shutil.copy2(db_c, tmp)
            riservato(tmp)
            os.replace(tmp, dbp)
            print(f"Fatto: il database e' tornato a {scelta_f.name}.")
            if cfg_c:
                print("\nNella copia c'e' anche config.json. ATTENZIONE: i token rinnovabili (Netatmo e quelli della fonte dei dati) in una copia vecchia "
                      "possono essere scaduti o gia' usati, e il pannello poi non si collega piu'.")
                if leggi("Rimetto anche config.json? (s/N): ").strip().lower() in ("s", "si", "y", "yes"):
                    shutil.copy2(app.cfg.path, cart / f"prima-del-ripristino-{stamp}-config.json")
                    riservato(cart / f"prima-del-ripristino-{stamp}-config.json")
                    shutil.copy2(cfg_c, app.cfg.path)
                    riservato(app.cfg.path)
                    print("config.json ripristinato (quello di prima e' nella cartella backup).")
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
# PEZZO 8 (v0.9): PAGINA DISPOSITIVI (pompa di calore e Smarther: identita', versioni, rete, storico delle versioni)
# ==========================================================================

LOGHI_NOMI = ("smarther", "samsung", "netatmo", "bticino")
LOGHI_ESTENSIONI = ("svg", "png", "webp", "jpg", "jpeg")


def elenco_loghi(app):
    """I loghi che l'utente ha messo nella cartella dati/loghi: {nome: url}. Non ne fornisco io."""
    out = {}
    for nome in LOGHI_NOMI:
        for est in LOGHI_ESTENSIONI:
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


WIFI_QUALITA = ((56, "ottima", "si"), (71, "buona", "si"), (86, "sufficiente", "warn"), (999, "debole", "off"))     # soglie di Netatmo (= -dBm)
MODI_SMARTHER = {"schedule": "Programma", "home": "Programma (in casa)", "manual": "Manuale", "away": "Assente",
                 "hg": "Antigelo", "off": "Spento", "max": "Massimo"}

# dal catalogo BTicino "Smarther2 with Netatmo": dati comuni a tutti gli articoli
CATALOGO_SMARTHER = (
    ("Alimentazione", "110-240 V~ 50/60 Hz, 2 W max"),
    ("Uscita", "1 contatto in scambio libero da potenziale, 5(2) A"),
    ("Regolazione", "5-40 °C, passi di 0,5 °C"),
    ("Wi-Fi", "802.11 b/g/n, 2,4 GHz, WPA/WPA2"),
    ("Funzioni sul termostato", "Temperatura manuale e Boost (30, 60 o 90 minuti)"),
    ("Senza internet", "Continua a seguire il programma impostato (la app non funziona da remoto)"),
)
CATALOGO_ARTICOLI = {
    "XW8002": ("Da incasso (scatole 503E o tonde art. 500; cartongesso PB503/PB502)", "Bianco, nero o sabbia (secondo l'articolo)"),
    "XM8002": ("Da incasso (scatole 503E o tonde art. 500; cartongesso PB503/PB502)", "Bianco, nero o sabbia (secondo l'articolo)"),
    "XG8002": ("Da incasso (scatole 503E o tonde art. 500; cartongesso PB503/PB502)", "Bianco, nero o sabbia (secondo l'articolo)"),
    "XW8002W": ("Da parete (viti e tasselli)", "Solo bianco"),
}


def _stato_connessione(ult, ora, serie_stato, valore_ok, serie_dato, tol):
    """-> (testo, classe) per l'etichetta Online/Offline."""
    r = ult.get(serie_stato)
    d = ult.get(serie_dato)
    if r and r[3] is not None and r[3] != valore_ok:
        return "Offline", "off"
    if d and ora - d[1] > tol:
        return "Dati non recenti", "warn"
    if r and r[3] == valore_ok:
        return "Online", "si"
    return ("Online", "si") if d and ora - d[1] <= tol else ("—", "no")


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


def _scheda_pdc(app, ult, cfg, ora, tol):
    def t(s):
        r = ult.get(s)
        return r[3] if r else None
    testo, cls = _stato_connessione(ult, ora, "pdc.salute", "online", "acs.temperatura", tol)
    anno = t("info.pdc.anno")
    try:
        anno = str(2000 + int(anno)) if anno else None
    except ValueError:
        pass
    agg = t("info.pdc.aggiornamento")
    e = app.fonte.get("dispositivi", {})     # etichette e righe che esistono solo per la fonte in uso
    id_dev = cfg
    for k in e.get("id_config", []):
        id_dev = id_dev.get(k) or {}
    gruppi = [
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
    gruppi[0]["righe"] += [_riga(et, t(serie)) for serie, et in e.get("altre", {}).items()]     # righe solo di questa fonte
    if e.get("solo_con_dato"):      # spariscono le righe senza dato (quelle con una nota spiegano perche' mancano)
        gruppi = [dict(g, righe=righe) for g in gruppi if (righe := [x for x in g["righe"] if x["v"] is not None or x["nota"]])]
    storia = app.db.storia_fonte()
    cambio = app.db.cambio_fonte()
    vecchi = [r for s, r in ult.items() if s.startswith("info.pdc.") and r[1] < cambio]
    if vecchi:      # dati fissi rimasti da prima del cambio di fonte: si dice da dove vengono
        quando = max(r[1] for r in vecchi)
        gruppi[0]["righe"].append(_riga("Dati fissi letti da",
                                        f"{FONTI[fonte_in(storia, quando)]['nome']}, il {datetime.fromtimestamp(quando).strftime('%d/%m/%Y')}"))
    r = ult.get("acs.temperatura")
    return {"id": "pdc", "titolo": "Pompa di calore", "sotto": e.get("sotto", f"Samsung EHS · via {app.fonte['nome']}"),
            "loghi": ["samsung"], "marca": "Samsung",
            "stato": {"testo": testo, "cls": cls}, "ultimo_dato": r[1] if r else None, "gruppi": gruppi}


def _scheda_smarther(app, ult, cfg, ora, tol):
    def t(s):
        r = ult.get(s)
        return r[3] if r else None

    def num(s):
        r = ult.get(s)
        return r[2] if r else None
    dc = cfg["dispositivi"]
    testo, cls = _stato_connessione(ult, ora, "casa.raggiungibile", "si", "casa.temperatura", tol * 2)
    w = num("casa.wifi")
    if w is None:
        wifi = _riga("Qualità del Wi-Fi", None)
    else:
        parola, colore = qualita_wifi(w)
        wifi = _riga("Qualità del Wi-Fi", f"{parola} ({int(w)})", "b", colore,
                     "Il numero è quello di Netatmo: più è basso, meglio è.")
    richiesta = num("casa.richiesta_calore")
    mod = dc.get("modello_smarther", "")
    arti = CATALOGO_ARTICOLI.get(mod)
    id_mod = t("info.nt.id")
    mac_nt = _mac_normale(id_mod) if id_mod else None
    inst = t("info.nt.installato")
    modo = t("casa.modo") or t("info.nt.modo_termico")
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
        {"titolo": "Stato", "righe": [
            _riga("Richiesta di calore", "Sì" if richiesta == 1.0 else "No" if richiesta == 0.0 else None, "b",
                  "warn" if richiesta == 1.0 else "no"),
            _riga("Modalità", MODI_SMARTHER.get(modo, modo)),
            (lambda vn: _riga("Programma orario", vn[0], nota=vn[1]))(_testo_programma(t("info.nt.programma"))),
            wifi,
            _riga_webhook(app),
        ]},
        {"titolo": "Identificativi", "righe": [
            _riga("ID modulo Netatmo" + (" (è il MAC)" if mac_nt else ""), id_mod, "c"),
            _riga("ID casa Netatmo", cfg["netatmo"].get("home_id") or t("info.nt.casa_id"), "c"),
            _riga("ID stanza Netatmo", cfg["netatmo"].get("room_id") or None, "c"),
            _riga("Installato su Netatmo", int(inst) if (inst or "").isdigit() else None, "d"),
        ]},
        {"titolo": "Rete", "righe": _riga_rete(dc.get("ip_smarther", ""), _mac_normale(dc.get("mac_smarther", "")) or mac_nt)},
        {"titolo": "Dal catalogo BTicino", "righe": (
            ([_riga("Installazione", arti[0]), _riga("Colorazione", arti[1])] if arti else []) +
            [_riga(a, b) for a, b in CATALOGO_SMARTHER])},
    ]
    r = ult.get("casa.temperatura")
    return {"id": "smarther", "titolo": "Termostato", "sotto": "via Netatmo",
            "loghi": ["smarther"], "marca": "Smarther",
            "stato": {"testo": testo, "cls": cls}, "ultimo_dato": r[1] if r else None, "gruppi": gruppi}


def _riga_webhook(app):
    """Riga di stato dei webhook Netatmo (lo Smarther avvisa il pannello appena cambia qualcosa)."""
    nt = next((s for s in app.servizi if getattr(s, "sigla", "") == "nt"), None)
    if nt is None:
        return _riga("Webhook Netatmo", None)
    s = nt.wh.stato()
    ev = ("Ultimo evento: " + datetime.fromtimestamp(s["ultimo_evento"]).strftime("%H:%M:%S") + ".") if s["ultimo_evento"] else "Nessun evento ricevuto da quando il pannello è partito."
    if s["attivo"]:
        return _riga("Webhook Netatmo", "Attivi", "b", "si", ev + " Lo Smarther si legge davvero ogni 15 minuti.")
    return _riga("Webhook Netatmo", "Non attivi", "b", "no", (s["motivo"] or "in avvio").capitalize() + ". Intanto il pannello legge lo Smarther a intervalli, come prima.")


GIORNI_BREVI = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]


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
    g = lambda v: (f"{v:.1f}".rstrip("0").rstrip(".")).replace(".", ",") + "°"
    nome = f"«{p['nome']}»" if p.get("nome") else "A fasce"
    temps = {x[1] for x in fasce}
    if len(temps) == 1:
        return f"Fisso a {g(fasce[0][1])}", "Stessa temperatura 24 ore su 24, 7 giorni su 7: nessuna fascia."
    giorni = []
    for d in range(7):
        prima = [x for x in fasce if x[0] < d * 1440]
        riga = [(x[0] % 1440, x[1]) for x in fasce if d * 1440 <= x[0] < (d + 1) * 1440]
        if (not riga or riga[0][0] > 0) and (prima or fasce):
            riga.insert(0, (0, (prima[-1] if prima else fasce[-1])[1]))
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


# --------------------------------------------------------------------------
# Impostazioni installatore (FSV): quello che la pompa comunica, in sola lettura
# --------------------------------------------------------------------------
# Codice: (nome, unita', valore di riferimento, minimo, massimo). Le etichette sono mie, in italiano; il significato
# dei codici viene dal manuale Samsung EHS Mono (riassunto nella guida FSV di Dwellsee). Il valore di riferimento e'
# quello "di fabbrica" di quel manuale: puo' variare da modello a modello, quindi e' solo un'indicazione.
FSV_MENU = {
    "10": "Limiti impostabili dal telecomando",
    "20": "Curva climatica (Water Law)",
    "30": "Acqua calda sanitaria",
    "40": "Riscaldamento",
    "50": "Altro",
}
FSV_CATALOGO = {
    "1011": ("Raffrescamento: massima temperatura dell'acqua impostabile", "°C", 25, 18, 25),
    "1012": ("Raffrescamento: minima temperatura dell'acqua impostabile", "°C", 16, 5, 18),
    "1021": ("Raffrescamento: massima temperatura ambiente impostabile", "°C", 30, 28, 30),
    "1022": ("Raffrescamento: minima temperatura ambiente impostabile", "°C", 18, 18, 28),
    "1031": ("Riscaldamento: massima temperatura dell'acqua impostabile", "°C", 70, 37, 70),
    "1032": ("Riscaldamento: minima temperatura dell'acqua impostabile", "°C", 25, 15, 37),
    "1041": ("Riscaldamento: massima temperatura ambiente impostabile", "°C", 30, 18, 30),
    "1042": ("Riscaldamento: minima temperatura ambiente impostabile", "°C", 16, 16, 18),
    "1051": ("Acqua calda: massima temperatura impostabile", "°C", 55, 50, 70),
    "1052": ("Acqua calda: minima temperatura impostabile", "°C", 40, 30, 40),
    "2011": ("Curva riscaldamento: temperatura esterna, punto freddo", "°C", -10, -20, 5),
    "2012": ("Curva riscaldamento: temperatura esterna, punto caldo", "°C", 15, 10, 20),
    "2021": ("Curva riscaldamento zona 1: temperatura di mandata al punto freddo", "°C", 40, 17, 65),
    "2022": ("Curva riscaldamento zona 1: temperatura di mandata al punto caldo", "°C", 25, 17, 65),
    "2031": ("Curva riscaldamento zona 2: temperatura di mandata al punto freddo", "°C", 50, 17, 65),
    "2032": ("Curva riscaldamento zona 2: temperatura di mandata al punto caldo", "°C", 35, 17, 65),
    "2041": ("Curva climatica del riscaldamento: tipo di impianto", "", 1, 1, 2),
    "2051": ("Curva raffrescamento: temperatura esterna, punto freddo", "°C", 30, 25, 35),
    "2052": ("Curva raffrescamento: temperatura esterna, punto caldo", "°C", 40, 35, 45),
    "2061": ("Curva raffrescamento zona 1: temperatura di mandata più alta", "°C", 25, 5, 25),
    "2062": ("Curva raffrescamento zona 1: temperatura di mandata più bassa", "°C", 18, 5, 25),
    "2071": ("Curva raffrescamento zona 2: temperatura di mandata più alta", "°C", 18, 5, 25),
    "2072": ("Curva raffrescamento zona 2: temperatura di mandata più bassa", "°C", 5, 5, 25),
    "2081": ("Curva climatica del raffrescamento: tipo di impianto", "", 1, 1, 2),
    "2091": ("Termostato esterno 1 (zona 1, pavimento)", "", 0, 0, 4),
    "2092": ("Termostato esterno 2 (zona 2, ventilconvettori)", "", 0, 0, 4),
    "2093": ("Sensore ambiente del telecomando", "", 4, 1, 4),
    "3011": ("Acqua calda: bollitore e criterio di avvio", "", 1, 0, 2),
    "3021": ("Acqua calda: temperatura massima raggiunta dalla sola pompa di calore", "°C", 55, 45, 55),
    "3022": ("Acqua calda: spegnimento della pompa sotto il massimo", "°C", 0, 0, 10),
    "3023": ("Acqua calda: scarto tra spegnimento e riaccensione della pompa", "°C", 5, 5, 30),
    "3024": ("Riscaldamento: tempo minimo di funzionamento tra due cicli acqua calda", "min", 5, 1, 20),
    "3025": ("Acqua calda: durata massima di un ciclo prima di tornare al riscaldamento", "min", 30, 5, 95),
    "3026": ("Riscaldamento: durata massima dopo un ciclo acqua calda", "ore", 3, 0.5, 10),
    "3031": ("Acqua calda: resistenza nel bollitore (BSH)", "", 1, 0, 1),
    "3032": ("Acqua calda: ritardo prima che parta la resistenza del bollitore", "min", 20, 20, 95),
    "3033": ("Acqua calda: spegnimento della resistenza del bollitore sopra l'obiettivo", "°C", 0, 0, 4),
    "3041": ("Disinfezione anti-legionella", "", 1, 0, 1),
    "3042": ("Disinfezione: giorno della settimana", "", 5, 0, 7),
    "3043": ("Disinfezione: ora di avvio", "ore", 23, 0, 23),
    "3044": ("Disinfezione: temperatura da raggiungere", "°C", 70, 40, 70),
    "3045": ("Disinfezione: tempo di mantenimento", "min", 10, 5, 60),
    "3046": ("Disinfezione: durata massima del ciclo", "ore", 8, 1, 24),
    "3051": ("Acqua calda: modo Forzato a tempo", "", 0, 0, 1),
    "3052": ("Acqua calda: durata del modo Forzato", "×10 min", 6, 3, 30),
    "3061": ("Acqua calda: pannello solare", "", 0, 0, 2),
    "3071": ("Valvola a 3 vie: posizione a riposo", "", 0, 0, 1),
    "3081": ("Potenza della resistenza di integrazione (BUH), primo stadio", "kW", 2, 1, 6),
    "3082": ("Potenza della resistenza di integrazione (BUH), secondo stadio", "kW", 2, 0, 6),
    "3083": ("Potenza della resistenza del bollitore (BSH)", "kW", 3, 1, 6),
    "4011": ("Priorità tra riscaldamento e acqua calda", "", 0, 0, 1),
    "4012": ("Priorità al riscaldamento: temperatura esterna sotto la quale vale", "°C", 0, -15, 20),
    "4013": ("Riscaldamento: temperatura esterna oltre la quale si ferma", "°C", 35, 14, 45),
    "4021": ("Resistenza di integrazione (BUH) per il riscaldamento", "", 0, 0, 2),
    "4022": ("Se ci sono due resistenze: quale parte per prima", "", 2, 0, 2),
    "4023": ("Resistenza di integrazione: usata solo con temperatura esterna bassa", "", 1, 0, 1),
    "4024": ("Resistenza di integrazione: temperatura esterna sotto la quale può partire", "°C", 0, -25, 35),
    "4025": ("Sbrinamento: temperatura dell'acqua sotto la quale parte la resistenza", "°C", 15, 10, 55),
    "4031": ("Caldaia di supporto", "", 0, 0, 1),
    "4032": ("Caldaia di supporto: priorità", "", 0, 0, 1),
    "4033": ("Caldaia di supporto: temperatura esterna sotto la quale entra", "°C", -15, -20, 5),
    "4041": ("Valvola miscelatrice", "", 0, 0, 2),
    "4042": ("Miscelatrice: salto di temperatura (ΔT) obiettivo in riscaldamento", "°C", 10, 5, 15),
    "4043": ("Miscelatrice: salto di temperatura (ΔT) obiettivo in raffrescamento", "°C", 10, 5, 15),
    "4044": ("Miscelatrice: fattore di controllo (più alto = più reattiva)", "", 2, 1, 5),
    "4045": ("Miscelatrice: intervallo di controllo (più basso = più reattiva)", "min", 2, 1, 30),
    "4046": ("Miscelatrice: tempo di corsa", "×10 s", 9, 6, 24),
    "4051": ("Pompa di circolazione a velocità variabile", "", 1, 0, 2),
    "4052": ("Pompa a velocità variabile: salto di temperatura (ΔT) obiettivo tra mandata e ritorno", "°C", 5, 2, 8),
    "4053": ("Pompa a velocità variabile: fattore di controllo", "", 2, 1, 3),
    "4061": ("Controllo a due zone (telecomando cablato Samsung)", "", 0, 0, 1),
    "5011": ("Fuori casa: temperatura dell'acqua in raffrescamento", "°C", 25, 5, 25),
    "5012": ("Fuori casa: temperatura ambiente in raffrescamento", "°C", 30, 18, 30),
    "5013": ("Fuori casa: temperatura dell'acqua in riscaldamento", "°C", 15, 15, 55),
    "5014": ("Fuori casa: temperatura ambiente in riscaldamento", "°C", 16, 16, 30),
    "5015": ("Fuori casa: temperatura dell'acqua, raffrescamento con curva climatica zona 1", "°C", 25, 5, 25),
    "5016": ("Fuori casa: temperatura dell'acqua, raffrescamento con curva climatica zona 2", "°C", 25, 5, 25),
    "5017": ("Fuori casa: temperatura dell'acqua, riscaldamento con curva climatica zona 1", "°C", 15, 15, 55),
    "5018": ("Fuori casa: temperatura dell'acqua, riscaldamento con curva climatica zona 2", "°C", 15, 15, 55),
    "5019": ("Fuori casa: temperatura del bollitore", "°C", 30, 30, 70),
    "5021": ("Acqua calda in modo Eco: di quanto si abbassa la temperatura", "°C", 5, 0, 40),
    "5022": ("Acqua calda in modo Eco: funzione risparmio", "", 0, 0, 1),
    "5023": ("Acqua calda in modo Eco: temperatura di riaccensione", "°C", 25, 0, 40),
    "5041": ("Limitazione nei picchi di consumo", "", 0, 0, 1),
    "5042": ("Componenti spenti durante un picco", "", 0, 0, 3),
    "5043": ("Segnale di picco: livello che lo attiva", "", 1, 0, 1),
    "5051": ("Controllo del rapporto di frequenza (0–10 V o Modbus)", "", 0, 0, 1),
    "5061": ("Ripartizione della capacità tra riscaldamento e acqua calda", "", None, None, None),
    "5081": ("Controllo con fotovoltaico", "", 0, 0, 1),
    "5082": ("Fotovoltaico: scarto di temperatura in raffrescamento", "°C", 1, 0, 5),
    "5083": ("Fotovoltaico: scarto di temperatura in riscaldamento", "°C", 1, 0, 5),
    "5091": ("Rete intelligente (smart grid)", "", 0, 0, 1),
    "5092": ("Rete intelligente: aumento della temperatura di riscaldamento", "°C", 2, 2, 5),
    "5093": ("Rete intelligente: aumento della temperatura dell'acqua calda", "°C", 5, 2, 5),
    "5094": ("Rete intelligente: temperatura massima dell'acqua calda", "", 0, 0, 1),
}

# Spiegazioni brevi sotto il nome (dal manuale Samsung EHS Mono / Gen 6 e dalla guida FSV di Dwellsee)
FSV_NOTE = {
    "2041": "Quale curva climatica vale per il riscaldamento: la 1 (pavimento) o la 2 (ventilconvettori).",
    "2091": "Con 0 comanda il telecomando della pompa (metti a 0 sia 2091 sia 2092). Con 1 il compressore segue solo il "
            "termostato; da 2 a 4 segue il termostato o la curva climatica, il primo che scatta, e il numero decide la pompa di "
            "circolo a richiesta finita: ferma (2), accesa (3), 7 minuti ferma e 3 accesa (4).",
    "2092": "Come 2091, per la seconda zona.",
    "2093": "Con 1 il compressore segue solo il sensore ambiente del telecomando; da 2 a 4 segue il sensore o la curva climatica, e la pompa di circolo a richiesta finita fa come in 2091.",
    "3011": "0 = nessun bollitore. 1 = l'acqua calda riparte quando scende alla temperatura di accensione, 2 = a quella di spegnimento.",
    "3021": "Oltre questa temperatura il bollitore si scalda solo con la resistenza, se c'è.",
    "3022": "La pompa si ferma a: massimo (o obiettivo) meno questo valore.",
    "3023": "Isteresi: la pompa riparte quando l'acqua scende di questo valore sotto la temperatura di spegnimento.",
    "3024": "Vale solo quando riscaldamento e acqua calda sono richiesti insieme.",
    "3025": "Vale solo quando riscaldamento e acqua calda sono richiesti insieme: poi si torna al riscaldamento.",
    "3026": "Vale solo quando riscaldamento e acqua calda sono richiesti insieme.",
    "3031": "Serve la resistenza elettrica dentro il bollitore.",
    "3032": "Non conta nei modi Potenza e Forzato. In modo Eco la resistenza non si usa. Tienilo sotto il valore di 3025.",
    "3033": "La resistenza si spegne a: obiettivo più questo valore.",
    "3041": "Richiede la resistenza nel bollitore: riscalda il bollitore ad alta temperatura contro la legionella.",
    "3051": "Con 1 il modo Forzato dell'acqua calda finisce da solo dopo la durata di 3052.",
    "3071": "Dove sta la valvola a 3 vie quando nessuno la comanda: 0 = riscaldamento, 1 = bollitore.",
    "4011": "Con 1 il riscaldamento ha la precedenza solo se fuori fa meno di 4012.",
    "4012": "Conta solo se 4011 = 1.",
    "4023": "Con 1 la resistenza di integrazione parte solo sotto la temperatura esterna di 4024.",
    "4041": "Solo se c'è una valvola miscelatrice nell'impianto.",
    "4051": "Con 2 la pompa di circolazione non supera il 70% della velocità.",
    "4061": "Serve il telecomando cablato Samsung. Non serve con un termostato di terzi e vuole 2091 e 2092 a 0.",
    "5021": "Si toglie dalla temperatura impostata per l'acqua calda quando il modo è Eco.",
    "5041": "Non può essere attivo insieme al controllo con fotovoltaico (5081).",
}
_FSV_SINO = {"3031", "3041", "3051", "4023", "4031", "4061", "5022", "5041", "5051", "5081", "5091"}
_TERM = {0: "Non usato", 1: "Solo il termostato", 2: "Termostato o curva, pompa ferma",
         3: "Termostato o curva, pompa accesa", 4: "Termostato o curva, pompa 7 min ferma e 3 accesa"}
_FSV_VALORI = {
    "2091": _TERM,
    "2092": _TERM,
    "2093": {1: "Solo il sensore ambiente", 2: "Sensore o curva, pompa ferma", 3: "Sensore o curva, pompa accesa",
             4: "Sensore o curva, pompa 7 min ferma e 3 accesa"},
    "3011": {0: "Bollitore non usato", 1: "Parte quando scende alla temperatura di accensione",
             2: "Parte quando scende alla temperatura di spegnimento"},
    "4011": {0: "Priorità all'acqua calda", 1: "Priorità al riscaldamento sotto la temperatura esterna di 4012"},
    "4021": {0: "Nessuna resistenza di integrazione", 1: "Resistenza a due stadi", 2: "Resistenza a uno stadio"},
    "4022": {0: "Partono insieme", 1: "Prima la resistenza di integrazione", 2: "Prima la resistenza del bollitore"},
    "4041": {0: "Non installata", 1: "Controllo con salto di temperatura fisso (4042 e 4043)",
             2: "Controllo con il salto di temperatura della curva climatica"},
    "4051": {0: "Non usata", 1: "Fino al 100% della velocità", 2: "Fino al 70% della velocità"},
    "2041": {1: "Zona 1: pavimento radiante", 2: "Zona 2: ventilconvettori o radiatori"},
    "2081": {1: "Zona 1: pavimento radiante", 2: "Zona 2: ventilconvettori"},
    "3042": {0: "Domenica", 1: "Lunedì", 2: "Martedì", 3: "Mercoledì", 4: "Giovedì", 5: "Venerdì", 6: "Sabato",
             7: "Ogni giorno"},
    "3071": {0: "Verso il riscaldamento", 1: "Verso il bollitore"},
    "5043": {0: "Segnale basso", 1: "Segnale alto"},
    "5094": {0: "Solo pompa di calore (55 °C)", 1: "Pompa e resistenza del bollitore (70 °C)"},
}
_FSV_MOLT = {"×10 min": (10, "min"), "×10 s": (10, "s")}


def _num_it(x):
    if isinstance(x, float) and x == int(x):
        x = int(x)
    return str(x).replace(".", ",")


def _fsv_numero(txt):
    try:
        return float(str(txt).replace(",", "."))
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
        n = float(str(valore).replace(",", "."))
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
            for k, (rts, _rprima, rdopo, rip, _) in enumerate(richieste.get(cod, [])):
                if (cod, k) not in usate and rts <= ts <= rts + 172800 and _fsv_numero(rdopo) == _fsv_numero(dopo):
                    usate.add((cod, k))
                    fonte, ip, chiesta = "pannello", rip, rts
                    break
            voci.append({"ts": ts, "id": cod, "nome": nomi.get(cod, "Codice non in elenco"),
                         "prima": _fsv_t(cod, prima, unita.get(cod, "")),
                         "dopo": _fsv_t(cod, dopo, unita.get(cod, "")),
                         "fonte": fonte, "ip": ip, "chiesta": chiesta})
    for cod, lista in richieste.items():
        for k, (rts, rprima, rdopo, rip, _) in enumerate(lista):
            if (cod, k) in usate:
                continue
            attuale = storia.get(cod, [(0, "")])[-1][1]
            fatto = _fsv_numero(attuale) == _fsv_numero(rdopo)
            voci.append({"ts": rts, "id": cod, "nome": nomi.get(cod, "Codice non in elenco"),
                         "prima": _fsv_t(cod, rprima, unita.get(cod, "")),
                         "dopo": _fsv_t(cod, rdopo, unita.get(cod, "")),
                         "fonte": "pannello", "ip": rip, "chiesta": rts,
                         "stato": "gia' uguale" if fatto else ("in attesa" if adesso - rts < 7200 else "non confermata")})
    voci.sort(key=lambda v: -v["ts"])
    return voci[:60]


def impostazioni_installatore(app, ult, cron_regolazioni=None):
    """Tutti i parametri FSV letti dalla pompa, raggruppati per menu, con la cronologia dei cambi.
    Le modifiche partono da /api/fsv (8_controlli.py); qui si legge soltanto.
    cron_regolazioni: la cronologia delle regolazioni, se chi chiama l'ha gia' calcolata (altrimenti si legge qui)."""
    codici = sorted(k[4:] for k in ult if k.startswith("fsv."))
    with closing(app.db._c()) as c:
        righe = c.execute("SELECT serie, ts, valore FROM stati WHERE serie LIKE 'fsv.%' ORDER BY serie, ts").fetchall()
        mod = c.execute("SELECT serie, ts, valore FROM stati WHERE serie LIKE 'fsvmod.%' ORDER BY ts").fetchall()
    storia = {}
    for serie, ts, v in righe:
        storia.setdefault(serie[4:], []).append((ts, v))
    richieste = {}
    for serie, ts, v in mod:
        parti = (v.split("|") + ["", "", "", ""])[:4]
        if parti[3].startswith("inviato"):   # le richieste rifiutate non sono modifiche: stanno nel registro dei comandi
            richieste.setdefault(serie[7:], []).append((ts, parti[0], parti[1], parti[2], parti[3]))
    gruppi, letto, nomi, unita = {}, 0, {}, {}
    adesso = int(time.time())
    for cod in codici:
        r = ult["fsv." + cod]
        grezzo = r[3] if r[3] not in (None, "") else (_num_it(r[2]) if r[2] is not None else "")
        n = _fsv_numero(grezzo) if grezzo != "" else None
        cat = FSV_CATALOGO.get(cod)
        nome, un, rif, lo, hi = cat if cat else ("Codice non in elenco", "", None, None, None)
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
            rts, rprima, rdopo, rip, _ = rq[-1]
            if n is not None and _fsv_numero(rdopo) != n and (not st or st[-1][0] <= rts) and adesso - rts < 172800:
                riga["attesa"] = {"ts": rts, "dopo": _fsv_t(cod, rdopo, un),
                                  "vecchia": adesso - rts >= 7200}
        letto = max(letto, r[1] or 0)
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
REGOLAZIONI = {     # come le scrive la fonte sta nel suo conf.json
    "acs_setpoint": {"nome": "Temperatura obiettivo acqua calda", "gruppo": "Acqua calda", "serie": "acs.setpoint", "tipo": "num", "unita": "°C"},
    "acs_modo": {"nome": "Modo acqua calda", "gruppo": "Acqua calda", "serie": "pdc.modo", "tipo": "txt", "unita": ""},
    "pompa_modo": {"nome": "Modo della pompa", "gruppo": "Pompa", "serie": "risc.modo", "tipo": "txt", "unita": ""},
}
REG_MODI = {   # valore, nome, avviso da mostrare nella conferma
    "acs_modo": [("eco", "Eco", "Scalda con la sola pompa di calore e tiene l'acqua un po' più fredda (vedi FSV 5021)."),
                 ("std", "Standard", ""),
                 ("power", "Potenza", "Scalda più in fretta: la resistenza del bollitore, se c'è, parte subito."),
                 ("force", "Forzato", "Scalda subito al massimo dello sforzo (lo usa anche il Boost). Se l'FSV 3051 è "
                                      "attivo si ferma da solo dopo la durata di 3052.")],
    "pompa_modo": [("heat", "Riscaldamento", ""),
                   ("cool", "Raffrescamento", "Manda acqua FREDDA nel circuito: d'inverno la casa si raffredda."),
                   ("auto", "Automatico", "La pompa sceglie da sola tra caldo e freddo.")],
}


def reg_limiti_acs(ult):
    """Limiti del setpoint dell'acqua calda: sono gli FSV 1052 (minimo) e 1051 (massimo); senza, 40-55."""
    lo, hi = _fsv(ult, "1052"), _fsv(ult, "1051")
    return (int(lo) if lo is not None else 40), (int(hi) if hi is not None else 55)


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


def regolazioni_dati(app, ult, adesso):
    """Valori attuali, scelte possibili e modifiche in attesa. -> ({cosa: {...}}, cronologia)"""
    mod = app.db.tutti("SELECT serie, ts, valore FROM stati WHERE serie LIKE 'regmod.%' ORDER BY ts")
    richieste = {}
    for serie, ts, v in mod:
        parti = (v.split("|") + ["", "", "", ""])[:4]
        if parti[3].startswith("inviato"):
            richieste.setdefault(serie[7:], []).append((ts, parti[0], parti[1], parti[2]))
    out, cronologia = {}, []
    lo, hi = reg_limiti_acs(ult)
    for cosa, d in REGOLAZIONI.items():
        r = ult.get(d["serie"])
        cur = (r[2] if d["tipo"] == "num" else r[3]) if r else None
        riga = {"cosa": cosa, "nome": d["nome"], "gruppo": d["gruppo"], "valore": cur, "testo": reg_testo(cosa, cur),
                "unita": d["unita"], "attesa": None,
                "opzioni": [[k, n, av] for k, n, av in REG_MODI[cosa]] if cosa in REG_MODI else None,
                "lo": lo if cosa == "acs_setpoint" else None, "hi": hi if cosa == "acs_setpoint" else None,
                "modificabile": cur is not None}
        rq = richieste.get(cosa, [])
        if rq and cur is not None:
            rts, rprima, rdopo, rip = rq[-1]
            if not _reg_uguali(cosa, rdopo, cur) and adesso - rts < 7200:
                riga["attesa"] = {"ts": rts, "dopo": reg_testo(cosa, rdopo)}
        for rts, rprima, rdopo, rip in rq:
            cronologia.append({"ts": rts, "id": d["gruppo"], "nome": d["nome"], "prima": reg_testo(cosa, rprima),
                               "dopo": reg_testo(cosa, rdopo), "fonte": "pannello", "ip": rip, "chiesta": rts})
        out[cosa] = riga
    return out, cronologia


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
        "boost": boost_dati(app, ult, ora),
        "da_casa": (q.get("_casa") or ["1"])[0] == "1",
        "comandi": elenco_comandi(app),
        "loghi": elenco_loghi(app),
        "loghi_bianchi": bool(cfg["dispositivi"].get("loghi_bianchi")),
    })
    return out
#@@PARTE controlli@@
# ==========================================================================
# PEZZO 9 (v0.10): COMANDI (accendi / spegni riscaldamento, acqua calda, Smarther)
# ==========================================================================
# Servono i permessi di SCRITTURA: quelli della fonte per la pompa, write_smarther di Netatmo per lo Smarther.
# Senza, il comando viene rifiutato e il pannello lo dice in italiano; la lettura continua a funzionare.

NOME_COMANDO = {"riscaldamento": "Riscaldamento casa", "acqua": "Acqua calda sanitaria", "smarther": "Termostato Smarther"}
_lock_comandi = threading.Lock()
_ultime_azioni = {}


def _troppo_presto(chiave, secondi):
    """Antirimbalzo: True se la stessa azione e' partita meno di `secondi` fa; altrimenti la segna come partita adesso."""
    with _lock_comandi:
        if time.time() - _ultime_azioni.get(chiave, 0) < secondi:
            return True
        _ultime_azioni[chiave] = time.time()
        return False


def _servizio(app, sigla):
    return next((s for s in app.servizi if s.sigla == sigla), None)


def _sveglia_tra(sv, *ritardi):
    """Fa rileggere il servizio dopo ciascun ritardo (secondi): il servizio a volte e' lento ad aggiornare."""
    for ritardo in ritardi:
        t = threading.Timer(ritardo, sv.sveglia.set)
        t.daemon = True
        t.start()


def _rileggi_dopo(app, sigla):
    """Dopo un comando si rilegge lo stato dopo qualche secondo (e ancora un po' piu' tardi), cosi' la pagina si allinea."""
    sv = _servizio(app, sigla)
    if not sv:
        return
    sv.ult_info = 0  # Netatmo: rilegge anche la modalita' della casa (homesdata)
    _sveglia_tra(sv, 4, 20)


def _nt_chiama(app, percorso, dati, come_json=False):
    """Una chiamata di scrittura a Netatmo. Se non va, ErroreAPI con la risposta vera di Netatmo (non una mia ipotesi)."""
    for tentativo in (1, 2):
        token = app.token_nt.get()
        if come_json:
            h = {"Authorization": "Bearer " + token, "Accept": "application/json", "Content-Type": "application/json"}
            code, js = http_json("POST", NT_BASE + percorso, h, json.dumps(dati).encode())
        else:
            h = {"Authorization": "Bearer " + token, "Accept": "application/json",
                 "Content-Type": "application/x-www-form-urlencoded"}
            code, js = http_json("POST", NT_BASE + percorso, h, dati)
        testo = json.dumps(js, ensure_ascii=False)[:200] if js else ""
        # il token si rinnova solo se Netatmo dice che e' il token il problema (un 403 puo' avere altri motivi)
        if tentativo == 1 and (code == 401 or (code == 403 and "token" in testo.lower())):
            app.token_nt.invalida()
            continue
        break
    if code >= 400 or (isinstance(js, dict) and "error" in js):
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


def _comando_nt(app, acceso):
    cfg = app.cfg.leggi()["netatmo"]
    home, room = cfg.get("home_id"), cfg.get("room_id")
    if not home or not room:  # li scrive la lettura quando trova la casa
        ult = app.db.ultimi_dict()
        home = home or (ult.get("info.nt.casa_id") or (0, 0, 0, ""))[3]
        room = room or (ult.get("info.nt.stanza_id") or (0, 0, 0, ""))[3]
    if not home or not room:
        raise ErroreAPI("richiesta", 0, "Netatmo: non conosco ancora la casa e la stanza. Aspetta una lettura e riprova, "
                                        "oppure scrivi home_id e room_id in config.json.")
    # Lo Smarther puo' risultare spento in due modi: dal pannello la CASA va in antigelo (hg) e la stanza resta in
    # "home"; dalla sua app invece e' la STANZA ad andare in hg con la casa in "schedule". Per accendere vanno
    # quindi sistemate tutte e due: casa in programma E stanza in "home".
    def stato_reale():
        sv = _servizio(app, "nt")
        homes = (sv._get("/api/homesdata").get("body") or {}).get("homes") or []
        casa = next((h.get("therm_mode") for h in homes if h.get("id") == home), None)
        stanze = ((sv._get("/api/homestatus", {"home_id": home}).get("body") or {}).get("home") or {}).get("rooms") or []
        st = next((r.get("therm_setpoint_mode") for r in stanze if r.get("id") == room), None)
        return casa, st

    def verifica():
        casa, st = stato_reale()
        if casa is None and st is None:
            return None
        if acceso:
            return casa == "schedule" and st not in ("hg", "off")
        return casa == "hg" or st in ("hg", "off")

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
    metodo = _prova_in_ordine(tentativi, verifica)
    _rileggi_dopo(app, "nt")
    return metodo


def _scrivi_stato(app, serie, valore):
    """Una riga nel registro dei cambi (tabella stati): e' li' che stanno comandi, modifiche FSV e regolazioni."""
    with app.db.lock, closing(app.db._c()) as c, c:
        c.execute("INSERT OR REPLACE INTO stati VALUES(?,?,?)", (serie, int(time.time()), valore))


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
    apri = app.fonte.get("comandi")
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
    except ErroreAPI as e:
        _registra_comando(app, cosa, acceso, ip, "non riuscito: " + e.messaggio)
        return {"ok": False, "errore": e.messaggio}
    except ErroreConfig as e:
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
        parti = (v.split("|") + ["", "", ""])[:3]
        if serie.startswith("cmd.fsv") or serie.startswith("cmd.reg"):   # modifica non riuscita: il testo dice cosa e valori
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
    prima = r[3] if r[3] not in (None, "") else (_num_it(r[2]) if r[2] is not None else "")
    if _fsv_numero(prima) == n:
        return {"ok": False, "errore": "E' gia' a questo valore."}
    if app.demo:   # nella demo il valore cambia davvero nel database finto, cosi' si vede tutto il giro
        t = int(time.time())
        with app.db.lock, closing(app.db._c()) as c, c:
            c.execute("INSERT OR REPLACE INTO stati VALUES(?,?,?)", (f"fsv.{codice}", t, str(n)))
            c.execute("INSERT INTO ultimo(serie,ts,num,txt) VALUES(?,?,NULL,?) ON CONFLICT(serie) DO UPDATE SET "
                      "ts=excluded.ts, txt=excluded.txt", (f"fsv.{codice}", t, str(n)))
        _registra_fsv(app, codice, prima, str(n), ip, "inviato (demo)")
        return {"ok": True, "demo": True, "prima": prima, "dopo": str(n)}
    if _troppo_presto("fsv", 5):
        return {"ok": False, "errore": "Un attimo: la modifica precedente e' appena partita."}
    try:
        pompa = _pompa(app)
        comando = pompa.fsv(codice, n)
    except ErroreAPI as e:
        _registra_fsv_rifiutata(app, codice, prima, n, ip, e.messaggio)
        return {"ok": False, "errore": e.messaggio}
    except ErroreConfig as e:
        _registra_fsv_rifiutata(app, codice, prima, n, ip, str(e))
        return {"ok": False, "errore": str(e)}
    _registra_fsv(app, codice, prima, str(n), ip, f"inviato ({comando})")
    pompa.rileggi(4, 20, 60, 180, 600)
    return {"ok": True, "prima": prima, "dopo": str(n)}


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
        n = float(str(valore).replace(",", "."))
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
    d = REGOLAZIONI[cosa]
    r = ult.get(d["serie"])
    prima = (r[2] if d["tipo"] == "num" else r[3]) if r else None
    if prima is None:
        return {"ok": False, "errore": "La pompa non ha ancora comunicato il valore di adesso: non modifico."}
    if _reg_uguali(cosa, prima, v):
        return {"ok": False, "errore": "E' gia' a questo valore."}
    if app.demo:
        _reg_manda(app, None, cosa, v)
        _registra_reg(app, cosa, prima, v, ip, "inviato (demo)")
        return {"ok": True, "demo": True}
    if _troppo_presto("reg", 3):
        return {"ok": False, "errore": "Un attimo: la modifica precedente e' appena partita."}
    try:
        pompa = _pompa(app)
        comando = _reg_manda(app, pompa, cosa, v)
    except ErroreAPI as e:
        _registra_reg_rifiutata(app, cosa, prima, v, ip, e.messaggio)
        return {"ok": False, "errore": e.messaggio}
    except ErroreConfig as e:
        _registra_reg_rifiutata(app, cosa, prima, v, ip, str(e))
        return {"ok": False, "errore": str(e)}
    _registra_reg(app, cosa, prima, v, ip, f"inviato ({comando})")
    pompa.rileggi(4, 20, 60, 180)
    return {"ok": True}


@api_post("/api/regolazioni")
def api_regolazioni(app, corpo, gestore):
    if _fuori_casa(gestore, str(corpo.get("cosa"))):
        return {"ok": False, "errore": SOLO_CASA}
    return modifica_regolazione(app, corpo.get("cosa"), corpo.get("valore"), ip_client(gestore))


# --------------------------------------------------------------------------
# Boost acqua calda: come Dwellsee. Setpoint piu' alto, POI modo "force"; alla fine modo e setpoint di prima.
# Lo stato sta nel database (stati 'boost.attivo'), cosi' il ripristino riparte anche dopo un riavvio.
# --------------------------------------------------------------------------
BOOST_MAX_S = 7200          # dopo 2 ore si ripristina comunque
BOOST_PREDEFINITO = 50
BOOST_PAUSA_S = 20          # ogni quanto il pannello controlla se il boost e' finito
_boost_thread = [None]
_boost_lock = threading.Lock()


def _boost_leggi(app):
    r = app.db.uno("SELECT valore FROM stati WHERE serie='boost.attivo' ORDER BY ts DESC LIMIT 1")
    try:
        d = json.loads(r[0]) if r and r[0] else None
    except ValueError:
        d = None
    return d or None


def _boost_scrivi(app, d):
    with app.db.lock, closing(app.db._c()) as c, c:
        c.execute("DELETE FROM stati WHERE serie='boost.attivo'")      # la chiave e' (serie, ts): si tiene una riga sola
        c.execute("INSERT OR REPLACE INTO stati VALUES(?,?,?)", ("boost.attivo", int(time.time()), json.dumps(d) if d else ""))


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
    """Rimette modo e setpoint di prima (nell'ordine di Dwellsee: modo, poi setpoint). -> (ok, errore)"""
    with _boost_lock:
        b = _boost_leggi(app)
        if not b:
            return True, None
        try:
            pompa = _pompa(app)
            ora_sp = app.db.ultimi_dict().get("acs.setpoint")
            if b.get("modo_prima"):
                _reg_manda(app, pompa, "acs_modo", b["modo_prima"])
                _registra_reg(app, "acs_modo", "force", b["modo_prima"], ip, f"inviato (fine boost: {motivo})")
            if b.get("sp_prima") is not None:
                _reg_manda(app, pompa, "acs_setpoint", int(b["sp_prima"]))
                _registra_reg(app, "acs_setpoint", ora_sp[2] if ora_sp else "", int(b["sp_prima"]), ip,
                              f"inviato (fine boost: {motivo})")
        except (ErroreAPI, ErroreConfig) as e:
            msg = getattr(e, "messaggio", None) or str(e)
            b["errore"] = f"Ripristino non riuscito ({msg}). Riprovo da solo."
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
        motivo = None
        if ora >= b["scade"]:
            motivo = "tempo massimo"
        elif t and t[2] is not None and ora - b["inizio"] > 120 and ora - t[1] < 900 and t[2] >= b["obiettivo"]:
            motivo = f"acqua a {t[2]:g} °C"
        if motivo:
            ok, _ = _boost_ripristina(app, motivo)
            if not ok and int(b.get("tentativi", 0)) >= 30:
                _boost_scrivi(app, None)          # dopo troppi tentativi si rinuncia (resta il registro dei comandi)
                log.error("boost: ripristino abbandonato dopo 30 tentativi: modo e setpoint di prima NON rimessi")
                app.eventi.apri("boost_ripristino", f"Il boost è finito ma non sono riuscito a rimettere i valori di prima (modo «{b.get('modo_prima')}», "
                                f"setpoint {b.get('sp_prima')} °C) dopo 30 tentativi: la pompa potrebbe essere rimasta in «Forzato». "
                                "Controlla e rimettili da Controlli.", "errore")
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


def boost_dati(app, ult, adesso):
    b = _boost_leggi(app)
    if not b:
        return {"attivo": False, "massimo_min": BOOST_MAX_S // 60, "predefinito": BOOST_PREDEFINITO}
    t = ult.get("acs.temperatura")
    return {"attivo": True, "inizio": b["inizio"], "scade": b["scade"], "obiettivo": b["obiettivo"],
            "sp_prima": b.get("sp_prima"), "modo_prima": b.get("modo_prima"), "errore": b.get("errore"),
            "temperatura": t[2] if t else None, "massimo_min": BOOST_MAX_S // 60, "predefinito": BOOST_PREDEFINITO}


def boost_avvia(app, obiettivo, ip):
    ult = app.db.ultimi_dict()
    if _boost_leggi(app):
        return {"ok": False, "errore": "C'e' gia' un boost in corso."}
    try:
        n = float(str(obiettivo).replace(",", "."))
    except (TypeError, ValueError):
        return {"ok": False, "errore": "La temperatura non e' un numero."}
    lo, hi = reg_limiti_acs(ult)
    if not math.isfinite(n) or n != int(n) or not (lo <= n <= hi):
        return {"ok": False, "errore": f"La temperatura va a gradi interi, da {lo} a {hi} °C."}
    n = int(n)
    sp, modo, temp = ult.get("acs.setpoint"), ult.get("pdc.modo"), ult.get("acs.temperatura")
    if not sp or sp[2] is None or not modo or not modo[3]:
        return {"ok": False, "errore": "La pompa non ha ancora comunicato setpoint e modo di adesso: non parto."}
    if temp and temp[2] is not None and temp[2] >= n:
        return {"ok": False, "errore": f"L'acqua e' gia' a {temp[2]:g} °C: il boost non serve."}
    if _troppo_presto("reg", 3):
        return {"ok": False, "errore": "Un attimo: la modifica precedente e' appena partita."}
    prima_sp, prima_modo = int(sp[2]), str(modo[3])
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
    except ErroreAPI as e:
        _registra_reg_rifiutata(app, "acs_modo", prima_modo, "force", ip, e.messaggio)
        return {"ok": False, "errore": e.messaggio}
    except ErroreConfig as e:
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
#   CAMPI = [{"chiave": "segreto", "tipo": "segreto", "et": "...", "aiuto": "...", "default": ...}, ...]   (facoltativo)
#   CHANGELOG = [{"v": "1.1", "data": "2026-11-04T18:00", "titolo": "...", "righe": [["n", "Titoletto", "Una frase."], ...]}, ...]   (facoltativo)
#       la cronologia del plugin, la piu' recente in alto: compare in Changelog > Plugin. Tipo riga: n = Novita', m = Migliorato, s = Sistemato.
#   def avvia(ctx): ...        (deve tornare subito; per lavori lunghi si usa un thread)
#   def ferma(ctx): ...        (facoltativa)
# Il campo «attivo» (interruttore) lo aggiunge il pannello: un plugin nuovo parte SPENTO.
# `ctx` (ContestoPlugin) e' tutto quello che il plugin puo' usare del pannello: config, dati, comandi, rotte pubbliche, registro.

PLUGIN_INTERFACCIA = 1
PLUGIN_MAX_FILE = 500_000       # byte
PLUGIN_MAX_CORPO = 65_536       # byte di una richiesta pubblica
PLUGIN_RICHIESTE_MIN = 60       # richieste al minuto, per plugin e per indirizzo
PLUGIN_ATTESA_AVVIO = 10        # secondi concessi a avvia()
_RX_NOME_PLUGIN = re.compile(r"[a-z][a-z0-9_]{0,23}")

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
        self.messaggio = ""            # una riga che il plugin puo' mostrare in Impostazioni (ctx.stato)
        self.richieste, self.ultima = 0, None
        self.ultimo_errore = ""


class Richiesta:
    """Cio' che una rotta pubblica di un plugin riceve."""
    def __init__(self, metodo, percorso, query, corpo, intestazioni, ip):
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
        (codice, testo_o_byte, tipo). Il pannello limita dimensione e frequenza delle richieste; l'autenticazione e' del plugin."""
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
            campi.append({"chiave": c["chiave"], "tipo": c.get("tipo", "testo"), "et": str(c.get("et", c["chiave"])),
                          "aiuto": str(c.get("aiuto", "")), "default": c.get("default"),
                          **{k: c[k] for k in ("min", "max", "opzioni") if k in c}})
        p.campi, p.modulo = campi, modulo
        p.changelog = _pulisci_changelog(getattr(modulo, "CHANGELOG", None))
        p.stato = "spento"
    except BaseException as e:            # anche SystemExit: un plugin non deve mai fermare il pannello
        if isinstance(e, KeyboardInterrupt):
            raise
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
        except BaseException as e:
            esito["errore"] = _riassunto(e)
            log.exception("Plugin %s: errore in avvia()", p.nome)
    th = threading.Thread(target=lavoro, daemon=True, name="plugin-" + p.nome)
    th.start()
    th.join(PLUGIN_ATTESA_AVVIO)
    if th.is_alive():
        esito["errore"] = f"avvia() non è tornata entro {PLUGIN_ATTESA_AVVIO} secondi (per i lavori lunghi serve un thread)"
    if esito.get("errore"):
        _togli_rotte(p.nome)
        p.stato, p.errore, p.avviato = "errore", esito["errore"], False
        return
    p.ctx, p.avviato, p.stato, p.errore = ctx, True, "attivo", ""


def _ferma_plugin(p):
    _togli_rotte(p.nome)
    f = getattr(p.modulo, "ferma", None)
    if p.avviato and callable(f):
        try:
            f(p.ctx)
        except BaseException as e:
            if isinstance(e, KeyboardInterrupt):
                raise
            log.warning("Plugin %s: errore in ferma() (%s)", p.nome, _riassunto(e))
    if p.avviato:
        log.info("Plugin %s fermato", p.nome)
    p.avviato = False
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
            if voglio and not p.avviato:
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


def plugin_pubblico(app, h, p, q):
    """Risponde alle rotte pubbliche dei plugin (chiamata dal server web PRIMA del controllo del login)."""
    voce = PLUGIN_ROTTE.get(p)
    plug = PLUGIN.get(voce[0]) if voce else None
    if not voce or not plug or not plug.avviato:
        h._chiudi = True       # i rifiuti qui sotto avvengono prima di leggere il corpo: la connessione non si riusa
        if _troppo_veloce("-", ip_client(h)):      # anche gli indirizzi sbagliati hanno un limite: niente tentativi a raffica
            return h._json({"errore": "troppe richieste"}, 429)
        return h._invia(404, "Non trovato", "text/plain; charset=utf-8")
    _, funzione, metodi = voce
    h._chiudi = True
    if h.command not in metodi:
        return h._invia(405, "Metodo non consentito", "text/plain; charset=utf-8")
    ip = ip_client(h)
    if _troppo_veloce(plug.nome, ip):
        return h._json({"errore": "troppe richieste"}, 429)
    try:
        n = int(h.headers.get("Content-Length", "0"))
    except ValueError:
        n = -1
    if n < 0 or n > PLUGIN_MAX_CORPO:
        return h._json({"errore": "richiesta non valida" if n < 0 else "richiesta troppo grande"}, 400 if n < 0 else 413)
    h._chiudi = False
    corpo = h.rfile.read(n) if n else b""
    plug.richieste, plug.ultima = plug.richieste + 1, int(time.time())
    req = Richiesta(h.command, p, q, corpo, {k.lower(): v for k, v in h.headers.items()}, ip)
    try:
        r = funzione(req)
    except Exception as e:
        plug.ultimo_errore = _riassunto(e)
        log.exception("Plugin %s: errore in una sua rotta pubblica (percorso omesso dal registro)", plug.nome)
        return h._json({"errore": "errore interno"}, 500)
    plug.ultimo_errore = ""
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
NOMI_PARTI = {"nucleo": "nucleo della raccolta dati", "web": "pagine e API", "telegram": "avvisi Telegram",
              "impostazioni": "Impostazioni", "manutenzione": "backup e manutenzione",
              "dispositivi": "Dispositivi", "controlli": "comandi a pompa e Smarther", "plugin": "plugin e integrazioni", "aggiorna": "aggiornamento a caldo",
              "comandi": "avvio e comandi"}
_RX_PARTE = re.compile(r"^#@@PARTE (\w+)@@\n", re.M)
_RX_VERSIONE = re.compile(r'^VERSIONE = "([^"]*)"$', re.M)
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
        codici = {}
        for n in cambiate:                      # 1) il codice nuovo deve almeno compilare
            sorg, righe = parti[n]
            try:
                codici[n] = compile("\n" * righe + sorg, str(Path(__file__).resolve()), "exec")
            except SyntaxError as e:
                return {"ok": False, "messaggio": f"Il file nuovo ha un errore (parte «{NOMI_PARTI.get(n, n)}», riga {e.lineno}): "
                        f"{e.msg}. Non ho cambiato nulla, il pannello continua con la versione di prima."}
        g = globals()
        prima = dict(g)                         # 2) per tornare indietro se l'esecuzione fallisce
        nuova = _RX_VERSIONE.search(testo)
        try:
            if nuova:
                g["VERSIONE"] = nuova.group(1)
            for n in [n for n in parti if n in codici]:
                exec(codici[n], g)
        except Exception as e:
            for k in set(g) | set(prima):
                if prima.get(k, g) is not g.get(k, prima):
                    if k in prima:
                        g[k] = prima[k]
                    else:
                        g.pop(k, None)
            log.exception("aggiornamento a caldo fallito")
            return {"ok": False, "messaggio": f"Il codice nuovo si e' fermato per un errore ({type(e).__name__}: {e}). "
                    "Ho rimesso quello di prima."}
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
        return {"ok": True, "versione": VERSIONE, "parti": titoli,
                "messaggio": f"Aggiornato alla versione {VERSIONE} senza fermare la raccolta dei dati."}
    finally:
        _lock_aggiorna.release()


def aggiorna_da_segnale(app):
    """Come «Applica aggiornamento» + «Ricarica i plugin», chiesto dal sistema con il segnale SIGHUP (Linux: lo manda
    chi pubblica i file nuovi, senza login). L'esito finisce nel registro con la riga «Segnale di aggiornamento: ...»."""
    try:
        r = applica_aggiornamento(app)
        if r.get("ok"):
            if "plugin_ricarica" in globals():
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
    aperti = [e for e in app.db.eventi_recenti(30) if e[4] is None]
    for _, cod, _liv, testo, _ in aperti:
        print(f"ANOMALIA APERTA [{cod}]: {testo}")


def cmd_diagnostica(app):
    da = int(time.time()) - 72 * 3600
    out = {"versione": VERSIONE, "generato": datetime.now().isoformat(timespec="seconds"), "serie": {}, "stati": {}}
    for f in FONTI.values():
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
        p1 = getpass.getpass("Password (minimo 10 caratteri, non si vede mentre scrivi): ")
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


def main(argv=None, base=AQUI):
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Pannello locale pompa di calore Samsung EHS")
    ap.add_argument("comando", nargs="?", default="avvia",
                    choices=["avvia", "stato", "ridecodifica", "esporta-diagnostica", "imposta-password", "telegram-prova", "compatta", "backup", "ripristina"])
    ap.add_argument("--una-volta", action="store_true", help="una sola lettura e poi mostra i valori")
    ap.add_argument("--demo", action="store_true", help="dati finti per provare l'interfaccia (nessun login)")
    ap.add_argument("--porta", type=int, help="porta web (altrimenti quella di config.json, 7000)")
    ap.add_argument("--host", help="indirizzo di ascolto (altrimenti quello di config.json)")
    ap.add_argument("--versione", action="store_true")
    a = ap.parse_args(argv)
    if a.versione:
        print(VERSIONE)
        return 0

    base = Path(base)
    cfg = Config(base / "config.json")
    if not cfg.esiste():
        cfg.crea_modello()
        print(f"Ho creato config.json (vuoto) in:\n  {base}\n"
              f"Aprilo con un editor di testo, compila almeno la sezione {fonte_predefinita()} (e netatmo), poi rilancia.")
        if not a.demo:
            return 0
    imposta_log(base)
    if not a.demo:
        try:
            if cfg.completa():
                print("config.json aggiornato: ho aggiunto le impostazioni nuove (le tue non sono state toccate).")
        except ErroreConfig as e:
            print("ERRORE:", e)
            return 1
    try:
        if a.demo:
            for n in ("dati/demo.db", "dati/demo.db-wal", "dati/demo.db-shm", "demo.db"):
                (base / n).unlink(missing_ok=True)
        app = App(base, demo=a.demo, tollera_db=(a.comando == "ripristina"))
    except ErroreConfig as e:
        print("ERRORE:", e)
        return 1

    if a.comando == "stato":
        cmd_stato(app)
        return 0
    if a.comando == "esporta-diagnostica":
        cmd_diagnostica(app)
        return 0
    if a.comando == "ridecodifica":
        righe = valori = 0
        for f in FONTI.values():
            if "ridecodifica" in f:
                r, v = f["ridecodifica"](app)
                righe, valori = righe + r, valori + v
        print(f"Rifatta la decodifica di {righe} campioni ({valori} valori).")
        return 0
    if a.comando == "imposta-password":
        cmd_imposta_password(app)
        return 0
    if a.comando == "compatta":
        cmd_compatta(app)
        return 0
    if a.comando == "backup":
        return cmd_backup(app)
    if a.comando == "ripristina":
        return cmd_ripristina(app)
    if a.comando == "telegram-prova":
        tg, err = telegram_pronto(app)
        if err:
            print("PROBLEMA:", err)
            return 1
        ok, msg = tg.invia_ora(tg.formatta("prova", "prova", "info", ""))
        print("Messaggio di prova inviato: controlla Telegram." if ok else f"NON inviato -> {msg}")
        return 0 if ok else 1

    if not a.demo and not app.blocca_istanza():
        print("Un'altra copia del pannello e' gia' attiva (o la porta_lock e' occupata). Chiudila prima.")
        return 1
    log.info("Pannello %s avviato, fonte dei dati: %s", VERSIONE, app.fonte["nome"])
    ac = None if a.demo else info_accesso(app)
    if ac:
        log.info("%s: accesso con %s", app.fonte["nome"], ac["registro"])
    srv = None
    try:
        if a.una_volta:
            for s in app.servizi:
                s.esegui_una_volta()
                if s.stato["messaggio"]:
                    print(f"{NOMI[s.sigla]}: PROBLEMA: {s.stato['messaggio']}")
            cmd_stato(app)
            return 0
        if a.demo:
            print("MODO DEMO: dati finti (30 giorni generati adesso), nessuna password.")
            sim = riempi_demo(app.db)
            RaccoltaDemo(app, sim).start()
        else:
            avvia_telegram_e_sentinella(app)
            avvia_manutenzione(app)
            esterni_assicura(app)
            app.avvia()
        try:
            srv, _ = avvia_web(app, a.host, a.porta)
        except OSError as e:
            msg = f"Non riesco ad aprire la porta web ({e}). Un altro programma la usa? Cambia generale.porta in config.json."
            print(msg)
            log.error(msg)
            app.ferma()
            return 1
        try:
            plugin_ricarica(app)
        except Exception:
            log.exception("caricamento dei plugin fallito (il pannello parte lo stesso)")
        try:
            boost_riprendi(app)
        except Exception:
            log.exception("boost: ripresa dopo il riavvio")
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
        return 0
    finally:
        srv = getattr(app, "server_web", None) or srv
        if srv is not None:
            srv.shutdown()
        app.sblocca_istanza()


if __name__ == "__main__":
    sys.exit(main())
