"""Collegamento al grill: reale (pytboss) o simulato per i test."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from dataclasses import dataclass, field
from math import floor

_LOGGER = logging.getLogger(__name__)

ERROR_LABELS = {
    "err1": "Errore sonda 1",
    "err2": "Errore sonda 2",
    "highTempErr": "Temperatura troppo alta",
    "fanErr": "Errore ventola",
    "hotErr": "Errore accensione (candeletta)",
    "motorErr": "Errore coclea",
    "noPellets": "Pellet finito",
    "erL": "Errore di avvio (ErL)",
}


def f_to_c(v: float | None) -> float | None:
    return None if v is None else round((v - 32) / 1.8, 1)


@dataclass
class GrillState:
    connected: bool = False
    on: bool = False
    grill_c: float | None = None
    set_c: float | None = None
    probes_c: dict[int, float | None] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    fan: bool | None = None
    auger: bool | None = None
    igniter: bool | None = None
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "connected": self.connected,
            "on": self.on,
            "grill_c": self.grill_c,
            "set_c": self.set_c,
            "probes_c": {str(k): v for k, v in self.probes_c.items()},
            "errors": self.errors,
            "fan": self.fan,
            "auger": self.auger,
            "igniter": self.igniter,
            "ts": self.ts,
        }


class GrillBase:
    """Interfaccia comune. Tutte le temperature sono in gradi Celsius."""

    setpoints_c: list[int] = []

    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def get_state(self) -> GrillState: raise NotImplementedError
    async def set_temp(self, temp_c: float) -> int: raise NotImplementedError
    async def turn_off(self) -> None: raise NotImplementedError

    def snap(self, temp_c: float) -> int:
        """Temperatura che il controller accetta davvero (valori a scatti)."""
        if not self.setpoints_c:
            return round(temp_c)
        return min(self.setpoints_c, key=lambda v: abs(v - temp_c))


# Setpoint del PB1150G/GW (Navigator 1150) in °F, dal catalogo di pytboss.
NAV1150_SETPOINTS_F = [180, 200, 225, 250, 300, 350, 400, 450, 475, 500]


class SimulatedGrill(GrillBase):
    """Grill finto con una fisica semplice, per provare l'app senza fuoco.

    `speed` accelera il tempo: con speed=60 un minuto simulato dura un secondo.
    """

    def __init__(self, speed: float = 1.0, probes: int = 2) -> None:
        self.setpoints_c = [floor((v - 32) / 1.8) for v in NAV1150_SETPOINTS_F]
        self.speed = speed
        self._t_last = time.monotonic()
        self.on = True
        self.set_c = 82.0
        self.grill_c = 20.0
        self.probes_c: dict[int, float | None] = {i: 8.0 for i in range(1, probes + 1)}
        self.errors: list[str] = []
        self.offline = False

    def _advance(self) -> None:
        now = time.monotonic()
        dt_min = (now - self._t_last) * self.speed / 60
        self._t_last = now
        self.step(dt_min)

    def step(self, dt_min: float) -> None:
        """Avanza la simulazione di dt_min minuti."""
        target = self.set_c if self.on else 20.0
        k = 0.15 if self.on else 0.05
        self.grill_c += (target - self.grill_c) * (1 - math.exp(-k * dt_min))
        for p, t in self.probes_c.items():
            if t is None:
                continue
            # La carne sale lentamente; stallo simulato tra 65 e 72 °C.
            rate = 0.004 if 65 <= t <= 72 else 0.012
            t += (self.grill_c - t) * (1 - math.exp(-rate * dt_min))
            self.probes_c[p] = t

    async def get_state(self) -> GrillState:
        self._advance()
        if self.offline:
            return GrillState(connected=False)
        return GrillState(
            connected=True,
            on=self.on,
            grill_c=round(self.grill_c + random.uniform(-0.5, 0.5), 1),
            set_c=self.set_c,
            probes_c={k: (None if v is None else round(v, 1)) for k, v in self.probes_c.items()},
            errors=list(self.errors),
            fan=self.on,
            auger=self.on and self.grill_c < self.set_c,
            igniter=False,
        )

    async def set_temp(self, temp_c: float) -> int:
        self._advance()
        snapped = self.snap(temp_c)
        self.set_c = float(snapped)
        return snapped

    async def turn_off(self) -> None:
        self._advance()
        self.on = False


class PitBossGrill(GrillBase):
    """Grill reale tramite la libreria open source pytboss.

    transport: "wss" (cloud Pit Boss, serve grill_id), "http" (rete locale,
    serve host) oppure "ble" (Bluetooth, serve l'indirizzo).
    """

    def __init__(
        self,
        transport: str,
        model: str = "PB1150G/GW",
        grill_id: str = "",
        host: str = "",
        ble_address: str = "",
        password: str = "",
    ) -> None:
        self.transport = transport
        self.model = model
        self.grill_id = grill_id
        self.host = host
        self.ble_address = ble_address
        self.password = password
        self._api = None
        self._fahrenheit = True
        self._setpoints_f: list[int] = []

    async def connect(self) -> None:
        import pytboss

        if self.transport == "wss":
            conn = pytboss.WebSocketConnection(self.grill_id)
        elif self.transport == "http":
            conn = pytboss.HttpConnection(self.host)
        elif self.transport == "ble":
            from bleak import BleakScanner

            dev = await BleakScanner.find_device_by_address(self.ble_address, timeout=20)
            if dev is None:
                raise ConnectionError(f"Grill Bluetooth {self.ble_address} non trovato")
            conn = pytboss.BleConnection(dev)
        else:
            raise ValueError(f"Trasporto sconosciuto: {self.transport}")
        self._api = pytboss.PitBoss(conn, self.model, password=self.password)
        await self._api.start()
        await self._refresh_setpoints()

    async def _refresh_setpoints(self) -> None:
        # Stesso ordine nelle due liste: serve per mandare al grill il valore
        # esatto in °F (convertire 93 °C darebbe 199 °F, che il grill ignora).
        self.setpoints_c = self._api.accepted_setpoints(fahrenheit=False)
        self._setpoints_f = self._api.accepted_setpoints(fahrenheit=True)

    async def close(self) -> None:
        if self._api:
            await self._api.stop()

    def _c(self, v: float | None) -> float | None:
        if v is None:
            return None
        return f_to_c(v) if self._fahrenheit else float(v)

    async def get_state(self) -> GrillState:
        if self._api is None:
            return GrillState(connected=False)
        try:
            s = await asyncio.wait_for(self._api.get_state(), timeout=15)
        except Exception as exc:  # noqa: BLE001 - qualsiasi errore = grill non raggiungibile
            _LOGGER.warning("Lettura stato fallita: %s", exc)
            return GrillState(connected=False)
        if not s:
            return GrillState(connected=False)
        self._fahrenheit = s.get("isFahrenheit", True) is not False
        probes = {}
        for i in (1, 2):
            if f"p{i}Temp" in s:
                probes[i] = self._c(s.get(f"p{i}Temp"))
        return GrillState(
            connected=True,
            on=bool(s.get("moduleIsOn", False)),
            grill_c=self._c(s.get("grillTemp")),
            set_c=self._c(s.get("grillSetTemp")),
            probes_c=probes,
            errors=[label for key, label in ERROR_LABELS.items() if s.get(key)],
            fan=s.get("fanState"),
            auger=s.get("motorState"),
            igniter=s.get("hotState"),
        )

    async def set_temp(self, temp_c: float) -> int:
        snapped = self.snap(temp_c)
        if self._fahrenheit:
            if self._setpoints_f and len(self._setpoints_f) == len(self.setpoints_c):
                temp_f = self._setpoints_f[self.setpoints_c.index(snapped)]
            else:
                temp_f = round(snapped * 1.8 + 32)
            await self._api.set_grill_temperature(temp_f)
        else:
            await self._api.set_grill_temperature(snapped)
        return snapped

    async def turn_off(self) -> None:
        await self._api.turn_grill_off()
