# Come partono gli avvisi: notifiche push e Telegram
import base64
import fnmatch
import html
import json
import re
import secrets
import threading
import time
import unicodedata
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from p1_nucleo import Config, ErroreAPI, http_json, log, hhmm
from p3_avvisi import (
    INVIO_TIMEOUT,
    MESSAGGI_DEFAULT,
    PUSH_FIRMA,
    PUSH_MANCA,
    PUSH_MAX,
    PUSH_TTL,
    TG_BASE,
    TITOLI,
    fascia_silenzio,
    _Sicuro,
    durata_it,
    esc_html,
)
from p1_nucleo import _leggi_percorso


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
