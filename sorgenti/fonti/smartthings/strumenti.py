
# --- strumenti della fonte SmartThings (comandi «st-») ---
REDIRECT_URI = "https://httpbin.org/get"
def _st_token():
    return pp.TokenST(pp.Config(CONFIG_PATH), None)


def st_get(path):
    try:
        code, js = _st_token().chiama("GET", path)
    except (pp.ErroreAPI, pp.ErroreConfig) as e:
        die(f"{e}\nPer OAuth lancia:  python pdc_strumenti.py st-oauth")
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
    items = st_get("/devices").get("items", [])
    return items, [d for d in items if pp.e_pompa(d)]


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
        save_cfg(("smartthings",), {"device_id": cfg["smartthings"]["device_id"]})
        say(f"\nHo salvato il device_id della pdc in {CONFIG_PATH.name}.")
    elif not ehs:
        say("\nNessuna pdc riconosciuta automaticamente: copia a mano il deviceId giusto in config.json.")


def cmd_st_dump(cfg, args):
    device_id = _device_id(cfg, args)
    say(f"\nLeggo lo stato completo del dispositivo {device_id} ...")
    status = st_get(f"/devices/{device_id}/status")
    device = st_get(f"/devices/{device_id}")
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
    device = st_get(f"/devices/{device_id}")
    trovate = {}
    for comp in device.get("components", []):
        for c in comp.get("capabilities", []):
            trovate.setdefault((c.get("id"), c.get("version", 1)), []).append(comp.get("id"))
    out = {}
    for (cid, ver), comps in sorted(trovate.items()):
        try:
            d = st_get(f"/capabilities/{cid}/{ver}")
        except (Exception, SystemExit) as e:  # st_get chiude con die(): una funzione che non si lascia leggere non ferma le altre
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
    except Exception:
        return input(f"{nome}: ").strip()


def cmd_st_oauth(cfg, args):
    oa = cfg["smartthings"]["oauth"]
    say("\n=== Autorizzazione OAuth SmartThings ===")
    say("Prima devi aver creato l'app OAuth con la SmartThings CLI (vedi la guida, punto 2).")
    cid = oa.get("client_id") or input("Client ID: ").strip()
    secret = oa.get("client_secret") or _chiedi_segreto("Client Secret")
    if not cid or not secret:
        die("Servono Client ID e Client Secret.")
    url = f"{pp.ST_BASE}/oauth/authorize?" + urlencode({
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
        "POST", f"{pp.ST_BASE}/oauth/token",
        {"Authorization": pp._basic(cid, secret), "Content-Type": "application/x-www-form-urlencoded",
         "Accept": "application/json"},
        {"grant_type": "authorization_code", "code": code_value,
         "redirect_uri": REDIRECT_URI, "client_id": cid},
    )
    if code != 200 or "access_token" not in js:
        die(f"Scambio del codice fallito (HTTP {code}): {js}\n"
            "Il codice dura pochissimo e si usa una volta sola: rifai il passo 1 e incolla subito.")
    save_cfg(("smartthings", "oauth"), {"client_id": cid, "client_secret": secret})
    _st_token().salva_token(js, 86400, ("smartthings", "oauth"))     # subito: il refresh token e' monouso
    say("\nFatto! Token OAuth salvati in config.json.")
    say(f"  scadenza access token: tra circa {int(js.get('expires_in', 0)) // 3600} ore (si rinnova da solo)")
    say("  Il refresh token e' monouso: non lanciare due programmi con lo stesso config.json contemporaneamente.")


def _comandi_st(sub):
    sub.add_parser("st-devices", help="elenca i dispositivi SmartThings e trova la pdc")
    sub.add_parser("st-oauth", help="procedura guidata per il token OAuth")
    d = sub.add_parser("st-capacita", help="salva i comandi che SmartThings espone per la pdc (non cambia nulla)")
    d.add_argument("--device", help="id del dispositivo (se non e' in config.json)")
    d = sub.add_parser("st-dump", help="salva lo stato completo della pdc")
    d.add_argument("--device", help="device id (altrimenti da config.json o auto)")
    return {"st-devices": cmd_st_devices, "st-oauth": cmd_st_oauth, "st-dump": cmd_st_dump, "st-capacita": cmd_st_capacita}


COMANDI_FONTI.append(_comandi_st)
