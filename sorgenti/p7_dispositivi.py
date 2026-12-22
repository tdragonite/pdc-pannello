# ==========================================================================
# PAGINA DISPOSITIVI (pompa di calore e Smarther: identita', versioni, rete, storico delle versioni)
# ==========================================================================

import json
import re
import time
from datetime import datetime

from p1_nucleo import DATO, FONTI, colonna, fonte_in, log
from p2_web import api, LOGHI_NOMI, LOGHI_TIPI
from p2_web_efficienza import cornice
from p7_dispositivi_fsv import impostazioni_installatore, regolazioni_dati, _num_it
from p8_controlli import boost_dati, boost_riprendi, elenco_comandi
import contextlib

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


WIFI_QUALITA = DATO("smarther.wifi")     # soglie di Netatmo (= -dBm)
MODI_SMARTHER = DATO("smarther.modi")

# dal catalogo BTicino "Smarther2 with Netatmo": dati comuni a tutti gli articoli
CATALOGO_SMARTHER = DATO("smarther.catalogo")
CATALOGO_ARTICOLI = DATO("smarther.articoli")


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


GIORNI_BREVI = DATO("testi.giorni_brevi")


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
