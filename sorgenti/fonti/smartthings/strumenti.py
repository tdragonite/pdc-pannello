
# --- strumenti della fonte SmartThings (comandi «st-») ---
ST_API = "https://api.smartthings.com/v1"
ST_BASE = "https://api.smartthings.com"
REDIRECT_URI = "https://httpbin.org/get"
TEMPLATE["smartthings"] = {
    "device_id": "",
    "pat": "",
    "oauth": {
        "client_id": "",
        "client_secret": "",
        "access_token": "",
        "refresh_token": "",
        "expires_at": 0,
    },
}


def st_store_tokens(cfg, js):
    oa = cfg["smartthings"]["oauth"]
    oa["access_token"] = js["access_token"]
    if js.get("refresh_token"):
        oa["refresh_token"] = js["refresh_token"]  # e' monouso: il nuovo sostituisce il vecchio
    oa["expires_at"] = int(time.time()) + int(js.get("expires_in", 86400))
    save_cfg(cfg)  # subito, prima di fare altro: se si perde il nuovo refresh token si ricomincia


def st_access_token(cfg):
    st = cfg["smartthings"]
    oa = st["oauth"]
    if oa.get("refresh_token") and oa.get("client_id"):
        if oa.get("access_token") and time.time() < oa.get("expires_at", 0) - 300:
            return oa["access_token"]
        code, js = http(
            "POST", f"{ST_BASE}/oauth/token",
            {"Authorization": basic(oa["client_id"], oa["client_secret"]),
             "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            {"grant_type": "refresh_token", "client_id": oa["client_id"], "refresh_token": oa["refresh_token"]},
        )
        if code != 200 or "access_token" not in js:
            die(f"SmartThings: rinnovo del token OAuth fallito (HTTP {code}): {js}\n"
                "Se il refresh token e' scaduto o gia' usato rilancia:  python pdc_strumenti.py st-oauth")
        st_store_tokens(cfg, js)
        return js["access_token"]
    if st.get("pat"):
        return st["pat"]
    die("SmartThings: nessun token. Metti il PAT in config.json (smartthings -> pat) "
        "oppure lancia:  python pdc_strumenti.py st-oauth")


def st_get(cfg, path):
    token = st_access_token(cfg)
    code, js = http("GET", ST_API + path, {"Authorization": f"Bearer {token}", "Accept": "application/json"})
    if code == 401:
        die("SmartThings: 401 non autorizzato. Il token e' scaduto o sbagliato "
            "(i token personali PAT durano solo 24 ore: generane uno nuovo).")
    if code == 403:
        die("SmartThings: 403 vietato. Al token mancano i permessi (devono esserci almeno 'Devices: List, See').")
    if code == 429:
        die("SmartThings: 429 troppe richieste. Aspetta un minuto e riprova.")
    if code >= 400:
        die(f"SmartThings: errore HTTP {code}: {js}")
    return js


def find_ehs(cfg):
    items = st_get(cfg, "/devices").get("items", [])
    ehs = []
    for d in items:
        caps = {c.get("id", "") for comp in d.get("components", []) for c in comp.get("capabilities", [])}
        if any(c.startswith("samsungce.ehs") for c in caps):
            ehs.append(d)
    return items, ehs


def _device_id(cfg, args):
    """Il dispositivo su cui lavorare: --device, oppure quello in config.json, oppure l'unica pdc trovata sull'account."""
    device_id = args.device or cfg["smartthings"].get("device_id")
    if not device_id:
        _, ehs = find_ehs(cfg)
        if len(ehs) != 1:
            die("Non riesco a capire quale sia la pdc: lancia 'st-devices' oppure usa --device <id>.")
        device_id = ehs[0]["deviceId"]
    return device_id


def cmd_st_devices(cfg, args):
    items, ehs = find_ehs(cfg)
    say(f"\nDispositivi trovati: {len(items)}")
    for d in items:
        mark = "  <-- pompa di calore Samsung EHS" if d in ehs else ""
        say(f"  {d.get('deviceId')}   {d.get('label') or d.get('name')}{mark}")
    if len(ehs) == 1 and not cfg["smartthings"].get("device_id"):
        cfg["smartthings"]["device_id"] = ehs[0]["deviceId"]
        save_cfg(cfg)
        say(f"\nHo salvato il device_id della pdc in {CONFIG_PATH.name}.")
    elif not ehs:
        say("\nNessuna pdc riconosciuta automaticamente: copia a mano il deviceId giusto in config.json.")


def cmd_st_dump(cfg, args):
    device_id = _device_id(cfg, args)
    say(f"\nLeggo lo stato completo del dispositivo {device_id} ...")
    status = st_get(cfg, f"/devices/{device_id}/status")
    device = st_get(cfg, f"/devices/{device_id}")
    say("")
    write_dump("dump_smartthings_status.json", status)
    write_dump("dump_smartthings_device.json", device)
    comps = status.get("components", {})
    say("\nRiepilogo di quello che espone la tua pdc:")
    for comp, caps in comps.items():
        n = sum(len(a) for a in caps.values())
        say(f"  componente '{comp}': {len(caps)} capability, {n} valori")
    say("\nFatto. Allega a Claude questi due file (NON config.json):")
    say("  dump_smartthings_status.json\n  dump_smartthings_device.json")


def cmd_st_capacita(cfg, args):
    """Chiede a SmartThings la definizione di ogni funzione della pdc (comandi e argomenti): serve a capire COME si
    comandano cose come i programmi dell'acqua calda, il boost o gli FSV. Non cambia niente sulla pompa."""
    device_id = _device_id(cfg, args)
    say(f"\nLeggo l'elenco delle funzioni del dispositivo {device_id} ...")
    device = st_get(cfg, f"/devices/{device_id}")
    trovate = {}
    for comp in device.get("components", []):
        for c in comp.get("capabilities", []):
            trovate.setdefault((c.get("id"), c.get("version", 1)), []).append(comp.get("id"))
    out = {}
    for (cid, ver), comps in sorted(trovate.items()):
        try:
            d = st_get(cfg, f"/capabilities/{cid}/{ver}")
        except SystemExit:
            raise
        except Exception as e:  # una funzione che non si lascia leggere non ferma le altre
            out[cid] = {"componenti": comps, "errore": str(e)[:200]}
            continue
        out[cid] = {"versione": ver, "componenti": comps,
                    "attributi": sorted((d.get("attributes") or {}).keys()),
                    "comandi": {n: [{"nome": a.get("name"), "schema": a.get("schema")} for a in (c.get("arguments") or [])]
                                for n, c in (d.get("commands") or {}).items()}}
        say(f"  {cid}: {len(out[cid]['comandi'])} comandi")
    say("")
    write_dump("dump_smartthings_capacita.json", out)
    say("\nFatto. Allega a Claude questo file (NON config.json):\n  dump_smartthings_capacita.json")


def cmd_st_osserva(cfg, args):
    """Guarda lo stato della pdc ogni pochi secondi e annota ogni attributo che CAMBIA, con l'ora: serve a scoprire
    cosa succede quando da Dwellsee / app Samsung si preme Boost o si crea un programma. Legge soltanto."""
    device_id = _device_id(cfg, args)
    rumore = () if args.tutto else ("samsungce.ehsCycleData", "powerConsumptionReport", "temperatureMeasurement")
    fine = time.time() + args.minuti * 60
    say(f"\nOsservo la pdc per {args.minuti} minuti (una lettura ogni {args.ogni} s). Ctrl+C per fermarmi prima.")
    say("Adesso fai le prove (Boost, programma...) e SEGNATI l'ora di ogni cosa che premi.\n")
    prima, cambi, errori, iniziale = None, [], 0, {}
    try:
        while time.time() < fine:
            try:
                st = st_get(cfg, f"/devices/{device_id}/status")
                errori = 0
            except SystemExit:
                errori += 1
                if errori >= 5:
                    say("Troppi errori di fila, mi fermo e salvo quello che ho.")
                    break
                time.sleep(args.ogni)
                continue
            ora = _appiattisci(st)
            adesso = datetime.now().strftime("%H:%M:%S")
            if prima is None:
                say(f"{adesso}  prima lettura: {len(ora)} attributi")
                iniziale = {k: v[0] for k, v in ora.items()}
            else:
                for k, (val, ts) in ora.items():
                    if any(r in k for r in rumore):
                        continue
                    vecchio = prima.get(k)
                    if vecchio is None or vecchio[0] != val:
                        cambi.append({"letto_alle": adesso, "attributo": k, "prima": vecchio[0] if vecchio else None,
                                      "dopo": val, "ts_pompa": ts})
                        say(f"{adesso}  {k}\n           {(vecchio[0] if vecchio else '-')[:120]}  ->  {val[:300]}")
            prima = ora
            time.sleep(args.ogni)
    except KeyboardInterrupt:
        say("\nFermato.")
    say(f"\n{len(cambi)} cambi annotati.")
    write_dump("dump_smartthings_osserva.json", {"device": device_id, "iniziale": iniziale, "cambi": cambi})
    say("\nFatto. Allega a Claude questo file (NON config.json):\n  dump_smartthings_osserva.json")


def _appiattisci(status):
    """{percorso: (valore_testo, timestamp_iso)} per ogni attributo dello stato SmartThings."""
    out = {}
    for comp, caps in (status.get("components") or {}).items():
        for cap, attrs in caps.items():
            for att, info in attrs.items():
                if isinstance(info, dict) and "value" in info:
                    out[f"{comp}/{cap}/{att}"] = (json.dumps(info.get("value"), ensure_ascii=False, sort_keys=True),
                                                  info.get("timestamp") or "")
    return out


def _campioni_ciclo(piatto):
    """Timestamp dei campioni del ciclo (indoor/outdoor) presenti adesso."""
    out = {}
    for tipo in ("indoor", "outdoor"):
        v = piatto.get(f"main/samsungce.ehsCycleData/{tipo}")
        try:
            out[tipo] = sorted(x["timestamp"] for x in json.loads(v[0]))
        except Exception:
            out[tipo] = []
    return out


def cmd_st_prova_refresh(cfg, args):
    """Esperimento: il comando 'refresh' fa arrivare prima i dati del ciclo? Da lanciare col pannello FERMO.
    Fa tanti giri in ordine casuale: alcuni con il refresh, altri SENZA (controllo). Se i dati nuovi arrivano
    quasi sempre e subito solo nei giri col refresh, e' il refresh; se arrivano uguale anche senza, e' il caso."""
    import random
    device_id = _device_id(cfg, args)
    giri = max(2, args.giri + args.giri % 2)           # numero pari: meta' con refresh, meta' senza
    tipi = ["refresh"] * (giri // 2) + ["controllo"] * (giri // 2)
    random.shuffle(tipi)
    say("\nATTENZIONE: il pannello deve essere FERMO (usa lo stesso token).")
    say(f"Faro' {giri} giri da {args.finestra} s ciascuno (circa {giri * (args.finestra + args.pausa) // 60} minuti in tutto, pause comprese), "
        f"in ordine casuale: meta' con il refresh, meta' senza.")
    say("L'ordine e' mescolato a caso apposta, cosi' non si confonde il refresh con un arrivo casuale.\n")

    def campioni(stato):
        out = set()
        for tipo, lista in _campioni_ciclo(_appiattisci(stato)).items():
            out.update((tipo, t) for t in lista)
        return out

    visti = campioni(st_get(cfg, f"/devices/{device_id}/status"))
    risultati, log = [], {"avvio": datetime.now().isoformat(timespec="seconds"), "giri": []}
    for n, tipo in enumerate(tipi, 1):
        codice = ""
        t_inizio = time.time()
        if tipo == "refresh":
            token = st_access_token(cfg)
            cod, js = http("POST", f"{ST_API}/devices/{device_id}/commands",
                           {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                            "Accept": "application/json"},
                           json.dumps({"commands": [{"component": "main", "capability": "refresh",
                                                     "command": "refresh"}]}).encode())
            codice = f"HTTP {cod}"
        arrivo, ritardo = None, None
        while time.time() - t_inizio < args.finestra:
            time.sleep(args.ogni)
            try:
                nuovi = campioni(st_get(cfg, f"/devices/{device_id}/status")) - visti
            except SystemExit:
                continue
            if nuovi and arrivo is None:
                arrivo = int(time.time() - t_inizio)
                ritardo = max((time.time() - datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()) / 60
                              for _, t in nuovi)
            visti |= nuovi
        # pausa "di decantazione": i dati in ritardo di questo giro non devono finire nel giro dopo
        t_pausa = time.time()
        tardivi = 0
        while time.time() - t_pausa < args.pausa and n < giri:
            time.sleep(args.ogni)
            try:
                nuovi = campioni(st_get(cfg, f"/devices/{device_id}/status")) - visti
            except SystemExit:
                continue
            tardivi += len(nuovi)
            visti |= nuovi
        r = {"giro": n, "tipo": tipo, "comando": codice, "dati_nuovi_dopo_s": arrivo, "arrivati_in_pausa": tardivi,
             "ritardo_campione_min": round(ritardo, 1) if ritardo is not None else None}
        log["giri"].append(r)
        risultati.append(r)
        esito = f"dati nuovi dopo {arrivo} s (campione vecchio di {ritardo:.1f} min)" if arrivo is not None else "nessun dato nuovo"
        extra = f"  (+{tardivi} arrivati dopo, nella pausa)" if tardivi else ""
        say(f"  giro {n:>2}/{giri}  [{'REFRESH  ' if tipo == 'refresh' else 'controllo'}] {codice:9} -> {esito}{extra}")

    say("\n--- Riepilogo ---")
    for tipo, nome in (("refresh", "con refresh"), ("controllo", "senza (controllo)")):
        gruppo = [r for r in risultati if r["tipo"] == tipo]
        ok = [r for r in gruppo if r["dati_nuovi_dopo_s"] is not None]
        tempi = sorted(r["dati_nuovi_dopo_s"] for r in ok)
        med = f", mediana {tempi[len(tempi) // 2]} s dopo l'inizio del giro" if tempi else ""
        say(f"  {nome:18}: dati nuovi in {len(ok)} giri su {len(gruppo)}{med}")
    rf = [r for r in risultati if r["tipo"] == "refresh"]
    ct = [r for r in risultati if r["tipo"] == "controllo"]
    pf = sum(r["dati_nuovi_dopo_s"] is not None for r in rf) / max(1, len(rf))
    pc = sum(r["dati_nuovi_dopo_s"] is not None for r in ct) / max(1, len(ct))
    log["riepilogo"] = {"con_refresh": pf, "controllo": pc}
    say("")
    if pf >= pc + 0.4 and pf >= 0.7:
        say("Sembra che il refresh FUNZIONI: i dati nuovi arrivano molto piu' spesso quando lo mando.")
    elif pf <= pc + 0.15:
        say("Il refresh NON sembra servire: i dati arrivano allo stesso modo anche senza.")
    else:
        say("Risultato dubbio: la differenza e' piccola. Rilancia con piu' giri (--giri 16) prima di decidere.")
    say("(Con pochi giri il caso conta ancora: fidati di una differenza netta, non di una piccola.)")
    write_dump("prova_refresh.json", log)


def extract_code(text):
    text = text.strip()
    # pagina httpbin incollata per intero:  "code": "XXXX"
    m = re.search(r'"code"\s*:\s*"([^"]+)"', text)
    if m:
        return m.group(1)
    # indirizzo di ritorno:  ...?code=XXXX&...
    m = re.search(r"[?&]code=([^&\s\"']+)", text)
    if m:
        return m.group(1)
    return text.strip('"\' ')


def _chiedi_segreto(nome):
    """Chiede un segreto senza mostrarlo sullo schermo (se il terminale non lo permette, lo chiede in chiaro)."""
    try:
        say(f"({nome}: mentre incolli non si vede nulla, e' normale. Poi premi Invio.)")
        return getpass.getpass(f"{nome}: ").strip()
    except (EOFError, KeyboardInterrupt):
        raise
    except Exception:                                            # noqa: BLE001
        return input(f"{nome}: ").strip()


def cmd_st_oauth(cfg, args):
    oa = cfg["smartthings"]["oauth"]
    say("\n=== Autorizzazione OAuth SmartThings ===")
    say("Prima devi aver creato l'app OAuth con la SmartThings CLI (vedi la guida, punto 2).")
    cid = oa.get("client_id") or input("Client ID: ").strip()
    secret = oa.get("client_secret") or _chiedi_segreto("Client Secret")
    if not cid or not secret:
        die("Servono Client ID e Client Secret.")
    url = f"{ST_BASE}/oauth/authorize?" + urlencode({
        "client_id": cid, "response_type": "code",
        "redirect_uri": REDIRECT_URI, "scope": "r:devices:* x:devices:*"})
    say("\n1) Apri questo indirizzo nel browser (meglio Chrome), accedi con l'account Samsung e consenti:\n")
    say(url)
    say("\n2) Ti ritrovi su una pagina bianca con del testo (httpbin.org). Cerca la riga  \"code\": \"XXXXXX\".")
    say("   Chiedo lettura (r:devices:*) e comando (x:devices:*, serve per accendere/spegnere dal pannello).")
    say("   Se compare un errore sui permessi, l'app OAuth non ha ancora lo scope di comando: vedi la guida del pannello,")
    say("   paragrafo 'Accendere e spegnere dal pannello'. Per la sola lettura puoi togliere ' x:devices:*' dall'indirizzo.")
    raw = input("\n3) Incolla qui il codice (o tutto il testo/indirizzo della pagina): ")
    code_value = extract_code(raw)
    if not code_value:
        die("Non ho trovato nessun codice.")
    code, js = http(
        "POST", f"{ST_BASE}/oauth/token",
        {"Authorization": basic(cid, secret), "Content-Type": "application/x-www-form-urlencoded",
         "Accept": "application/json"},
        {"grant_type": "authorization_code", "code": code_value,
         "redirect_uri": REDIRECT_URI, "client_id": cid},
    )
    if code != 200 or "access_token" not in js:
        die(f"Scambio del codice fallito (HTTP {code}): {js}\n"
            "Il codice dura pochissimo e si usa una volta sola: rifai il passo 1 e incolla subito.")
    oa["client_id"], oa["client_secret"] = cid, secret
    st_store_tokens(cfg, js)
    say("\nFatto! Token OAuth salvati in config.json.")
    say(f"  scadenza access token: tra circa {int(js.get('expires_in', 0)) // 3600} ore (si rinnova da solo)")
    say("  Il refresh token e' monouso: non lanciare due programmi con lo stesso config.json contemporaneamente.")


def _comandi_st(sub):
    sub.add_parser("st-devices", help="elenca i dispositivi SmartThings e trova la pdc")
    sub.add_parser("st-oauth", help="procedura guidata per il token OAuth")
    d = sub.add_parser("st-capacita", help="salva i comandi che SmartThings espone per la pdc (non cambia nulla)")
    d.add_argument("--device", help="id del dispositivo (se non e' in config.json)")
    d = sub.add_parser("st-osserva", help="osserva i cambi di stato mentre premi Boost/programmi (solo lettura)")
    d.add_argument("--device", help="id del dispositivo (se non e' in config.json)")
    d.add_argument("--minuti", type=int, default=15, help="durata (default 15)")
    d.add_argument("--ogni", type=int, default=10, help="secondi tra una lettura e l'altra (default 10)")
    d.add_argument("--tutto", action="store_true", help="annota anche i dati che cambiano di continuo (ciclo, consumi, temperature)")
    d = sub.add_parser("st-dump", help="salva lo stato completo della pdc")
    d.add_argument("--device", help="device id (altrimenti da config.json o auto)")
    r = sub.add_parser("st-prova-refresh", help="esperimento: il comando refresh anticipa i dati del ciclo? (pannello FERMO)")
    r.add_argument("--device", help="device id (altrimenti da config.json o auto)")
    r.add_argument("--giri", type=int, default=8, help="numero di giri (pari; meta' con refresh, meta' senza). Default 8")
    r.add_argument("--finestra", type=int, default=120, help="secondi per ogni giro (default 120)")
    r.add_argument("--pausa", type=int, default=45, help="pausa tra un giro e l'altro, non conteggiata (default 45)")
    r.add_argument("--ogni", type=int, default=10, help="secondi tra una lettura e l'altra (default 10)")
    return {"st-devices": cmd_st_devices, "st-oauth": cmd_st_oauth, "st-dump": cmd_st_dump, "st-capacita": cmd_st_capacita,
            "st-osserva": cmd_st_osserva, "st-prova-refresh": cmd_st_prova_refresh}


COMANDI_FONTI.append(_comandi_st)
