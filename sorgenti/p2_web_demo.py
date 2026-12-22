# ==========================================================================
# WEB, modo demo: dati finti per provare l'interfaccia
# ==========================================================================

# --------------------------------------------------------------------------
# Modo DEMO: dati finti ma realistici, per provare l'interfaccia senza la pdc
# --------------------------------------------------------------------------

import math
import threading
import time

from p1_nucleo import DATO, Rec, SQL_MISURA, SQL_STATO
from p2_web_calcoli import mandata_calcolata

FSV_DEMO = DATO("testi.fsv_demo")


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
                          "info.pdc.versioni": '[["Software","DB91-02102A 2026-03-20","Version"],["Firmware","DB91-02100A 2020-07-10","Version"],["Firmware","DB91-02103B '
            '2022-06-14",""],["Firmware","DB91-02450A 2022-07-06","EHS MONO LOWTEMP"]]',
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
    with db.scrivi() as c:
        c.executemany(SQL_MISURA, righe)
        c.executemany(SQL_STATO, stati)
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

