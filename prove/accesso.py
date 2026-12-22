#!/usr/bin/env python3
"""Prova di chi entra e di cosa si può fare da fuori casa: server vero in locale, dati vuoti.

    python prove/accesso.py
"""
import json
import tempfile
import time
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from confronto import costruisci

PASSWORD = "password-di-prova"
CHIAVE = "k" * 32
FUORI = {"X-Forwarded-For": "203.0.113.7"}
SOLO_DA_CASA = ("/api/fsv", "/api/regolazioni", "/api/boost")


def chiama(porta, metodo, percorso, corpo=None, intestazioni=None):
    c = HTTPConnection("127.0.0.1", porta, timeout=10)
    c.request(metodo, percorso, corpo, intestazioni or {})
    r = c.getresponse()
    dati = r.read().decode("utf-8", "replace")
    c.close()
    return r.status, dati, r.getheader("Set-Cookie") or ""


def richiesta(ip, intestazioni=None):
    return SimpleNamespace(client_address=(ip, 1), headers=intestazioni or {})


with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp).resolve()
    pp = costruisci(base)
    pp.log.disabled = True      # gli accessi falliti sono voluti
    pp.Config(base / "config.json").crea_modello()
    app = pp.App(base)

    def accesso(raw):
        raw["accesso"].update(utente="prova", password=PASSWORD, chiave_proxy=CHIAVE)
    app.cfg.aggiorna(accesso)

    for ip, intestazioni, casa in (("127.0.0.1", {}, True), ("192.168.1.5", {}, True), ("::ffff:192.168.1.5", {}, True),
                                   ("8.8.8.8", {}, False), ("::ffff:8.8.8.8", {}, False), ("boh", {}, False),
                                   ("127.0.0.1", FUORI, False), ("127.0.0.1", {"CF-Connecting-IP": ""}, False),
                                   ("127.0.0.1", {pp.INTESTAZIONE_PROXY: CHIAVE}, False)):
        assert pp.da_casa(richiesta(ip, intestazioni)) is casa, (ip, intestazioni)

    srv, _ = pp.avvia_web(app, "127.0.0.1", 0)
    porta = srv.server_address[1]
    try:
        def login(password):
            return chiama(porta, "POST", "/login", urlencode({"utente": "prova", "password": password}))

        def post(percorso, extra):
            stato, dati, _ = chiama(porta, "POST", percorso, "{}", extra)
            return stato, (json.loads(dati).get("errore") if stato == 200 else None)

        assert chiama(porta, "GET", "/api/dashboard")[0] == 401
        assert chiama(porta, "GET", "/")[0] == 303
        for p in SOLO_DA_CASA:
            assert post(p, {"X-Pdc": "1"})[0] == 401, p

        pp.time = SimpleNamespace(**{**vars(time), "sleep": lambda s: None})     # niente pausa dopo la password sbagliata
        assert login("sbagliata")[0] == 401
        stato, _, cookie = login(PASSWORD)
        assert stato == 303 and "HttpOnly" in cookie, (stato, cookie)
        dentro = {"Cookie": cookie.split(";")[0], "X-Pdc": "1"}
        assert chiama(porta, "GET", "/api/dashboard", intestazioni=dentro)[0] == 200

        assert post("/api/fsv", {"Cookie": dentro["Cookie"]})[0] == 403          # manca l'intestazione anti-CSRF
        assert post("/api/fsv", {**dentro, "Origin": "http://altro.example"})[0] == 403
        for p in SOLO_DA_CASA:
            assert post(p, {**dentro, **FUORI}) == (200, pp.SOLO_CASA), p
            stato, errore = post(p, dentro)
            assert stato == 200 and errore != pp.SOLO_CASA, (p, stato, errore)

        proxy = {**FUORI, "X-Pdc": "1", pp.INTESTAZIONE_PROXY: CHIAVE}           # login fatto dal proxy: si entra, ma da fuori
        assert post("/api/fsv", proxy) == (200, pp.SOLO_CASA)
        assert post("/api/fsv", {**proxy, pp.INTESTAZIONE_PROXY: "x" * 32})[0] == 401

        for _ in range(5):
            login("sbagliata")
        assert login(PASSWORD)[0] == 429                                         # 5 errori: bloccato anche con la password giusta
        assert chiama(porta, "POST", "/logout", "", dentro)[0] == 303
        assert chiama(porta, "GET", "/api/dashboard", intestazioni=dentro)[0] == 401
    finally:
        srv.shutdown()
        srv.server_close()
    print("accesso: OK")
