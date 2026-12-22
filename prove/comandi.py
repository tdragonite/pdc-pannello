#!/usr/bin/env python3
"""Prova dei due modi di cambiare un valore sulla pompa (FSV e regolazioni), con una pompa finta.

    python prove/comandi.py
"""
import tempfile
from pathlib import Path

from confronto import costruisci

with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp).resolve()
    pp = costruisci(base)
    pp.log.disabled = True
    pp.Config(base / "config.json").crea_modello()
    app = pp.App(base)
    rec = pp.Rec()
    rec.stati.update({"fsv.1051": "55", "pdc.modo": "heat", "acs.modo": "eco"})
    app.db.salva(rec, int(pp.time.time()))

    mandati, riletture, rifiuta = [], [], []

    class Pompa:
        def fsv(self, codice, n):
            return self.regola(codice, n)

        def regola(self, cosa, v):
            if rifiuta:
                raise pp.ErroreAPI("rete", 0, "rete giù")
            mandati.append((cosa, v))
            return "ok"

        def rileggi(self, *attese):
            riletture.append(attese)
    pp._pompa = lambda app: Pompa()

    def registro():
        return [v for (v,) in app.db.tutti("SELECT valore FROM stati WHERE serie LIKE '%mod.%' OR serie LIKE 'cmd.%'")]

    for fai, cosa, buono, attese in ((pp.modifica_fsv, "1051", 54.0, (4, 20, 60, 180, 600)),
                                     (pp.modifica_regolazione, "acs_modo", next(k for k, _, _ in pp.REG_MODI["acs_modo"] if k != "eco"), (4, 20, 60, 180))):
        pp._ultime_azioni.clear()
        mandati.clear(), riletture.clear()
        r = fai(app, cosa, buono, "ip")
        assert r["ok"] and mandati == [(cosa, buono)] and riletture == [attese] and "inviato (ok)" in ' '.join(registro()), (r, mandati, registro())
        assert fai(app, cosa, buono, "ip") == {"ok": False, "errore": pp.TROPPO_PRESTO} and len(mandati) == 1
        pp._ultime_azioni.clear()
        rifiuta.append(1)
        assert fai(app, cosa, buono, "ip") == {"ok": False, "errore": str(pp.ErroreAPI("rete", 0, "rete giù"))}
        assert any("non riuscito" in v for v in registro()) and len(riletture) == 1
        rifiuta.clear()

print("OK: comandi")
