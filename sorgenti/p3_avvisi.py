# ==========================================================================
# AVVISI, testi e regole di fabbrica (l'invio e la sentinella sono nei file accanto)
# ==========================================================================


from p1_nucleo import DATO, FONTI

TITOLI = {**DATO("avvisi.titoli"),
          **{c: n for f in FONTI.values() for c, n in f.get("avvisi", {}).items()}}     # gli avvisi delle fonti

MESSAGGI_DEFAULT = DATO("avvisi.messaggi")

# descrizione, soglie mostrate con l'avviso e regola di fabbrica di ogni allarme (dati/avvisi.json)
# «informativo»: non e' un'anomalia, solo interruttore. Sbrinamenti sempre senza suoneria; finestre con (serve proprio quando non guardi il telefono)
# mandata_lontana: sopra la curva la PdC ci sta spesso (compressore a bassa frequenza: mediana +8 °C sui dati reali), sotto e' raro e vero
ALLARMI = DATO("avvisi.allarmi")
ALLARMI_DEFAULT = {"_nota": DATO("avvisi.nota"), **{c: a["regola"] for c, a in ALLARMI.items()}}

TELEGRAM_DEFAULT = DATO("config.telegram")

# Regole degli avvisi, uguali per tutte le destinazioni (Telegram e notifiche dei dispositivi)
AVVISI_DEFAULT = {**DATO("config.avvisi"), "messaggi": MESSAGGI_DEFAULT}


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
