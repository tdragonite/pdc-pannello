import threading
import time
import traceback
from types import SimpleNamespace

from p1_nucleo import Giro, _ore_locali, log, hhmm
from p2_web_calcoli import (
    dati_curva,
    el_totale,
    modo_corrente,
    q_cambi,
    q_serie,
    soglie_umidita,
    tolleranza,
)
from p2_web_casa import vent_adesso
from p2_web_efficienza import (
    calcola_efficienza,
    cicli_compressore,
    cop_approssimato,
    elenco_sbrinamenti,
    unisci_riprese,
)
from p2_web_meteo import stazione_info
from p3_avvisi import TITOLI, _minuti, esc_html, fascia_silenzio, num_it
from p3_avvisi_invio import Telegram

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
