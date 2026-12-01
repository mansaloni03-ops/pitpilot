"""Il "regista": esegue un programma a fasi sul grill.

Gira sul Raspberry Pi, indipendente dal telefono. Ogni `poll_s` secondi legge
il grill, controlla allarmi e condizioni di fine fase e cambia temperatura.
Lo stato viene salvato su disco, quindi dopo un riavvio la cottura riprende.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import Awaitable, Callable

from .grill import GrillBase, GrillState
from .models import Phase, Program

_LOGGER = logging.getLogger(__name__)

NotifyFn = Callable[[str, str, str], Awaitable[None] | None]

OFFLINE_ALERT_S = 120
STALL_WINDOW_S = 45 * 60
STALL_MIN_RISE_C = 1.0
REACHED_MARGIN_C = 3.0
NEAR_TARGET_C = 5.0
CALL_REPEAT_S = 60
HISTORY_EVERY_S = 30
HISTORY_MAX = 24 * 3600 // HISTORY_EVERY_S


class EngineError(Exception):
    pass


class CookEngine:
    def __init__(
        self,
        grill: GrillBase,
        data_dir: Path,
        notify: NotifyFn | None = None,
        poll_s: float = 10,
        clock: Callable[[], float] = time.time,
        require_grill_on: bool = True,
        caller: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.grill = grill
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._notify_fn = notify
        self.poll_s = poll_s
        self.clock = clock
        self.require_grill_on = require_grill_on
        self.last_state = GrillState()
        self.history: deque[dict] = deque(maxlen=HISTORY_MAX)
        self.events: deque[dict] = deque(maxlen=300)
        self._last_history_t = 0.0
        self._last_seen_online = clock()
        self._alerts: set[str] = set()
        # Avvisi sonda indipendenti dai programmi: {sonda: temperatura °C}.
        self.probe_alarms: dict[int, float] = {}
        # Allarme "grill freddo": chiama finché non lo spegni.
        self._caller = caller
        self.low_alarm_c: float | None = None
        self.low_armed = False  # si arma quando il grill arriva sopra la soglia
        self.low_ringing = False
        self.low_acked = False
        self.last_call_error = ""
        self._last_call_t = 0.0
        self._call_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._reset_run()
        self._load()

    # ---------- stato della cottura ----------

    def _reset_run(self) -> None:
        self.status = "idle"  # idle | running | waiting_confirm | done | stopped
        self.program: Program | None = None
        self.phase_idx = 0
        self.phase_started_at: float | None = None
        self.reached_at: float | None = None
        self.started_at: float | None = None
        self.setpoint_c: int | None = None
        self.setpoint_ok = True
        self.confirmed = False
        # Temperatura scelta a mano durante la fase (vale fino alla fase dopo).
        self.override_c: int | None = None

    @property
    def phase(self) -> Phase | None:
        if self.program and 0 <= self.phase_idx < len(self.program.phases):
            return self.program.phases[self.phase_idx]
        return None

    def snapshot(self) -> dict:
        now = self.clock()
        phase = self.phase
        info: dict = {
            "status": self.status,
            "program": self.program.model_dump() if self.program else None,
            "phase_idx": self.phase_idx,
            "phase_started_at": self.phase_started_at,
            "reached_at": self.reached_at,
            "started_at": self.started_at,
            "setpoint_c": self.setpoint_c,
            "setpoint_ok": self.setpoint_ok,
            "override_c": self.override_c,
            "grill": self.last_state.to_dict(),
            "setpoints_c": self.grill.setpoints_c,
            "probe_alarms": {str(k): v for k, v in self.probe_alarms.items()},
            "low_alarm": {
                "target_c": self.low_alarm_c,
                "armed": self.low_armed,
                "ringing": self.low_ringing and not self.low_acked,
                "acked": self.low_acked,
                "call_error": self.last_call_error,
            },
            "now": now,
        }
        if phase and self.status in ("running", "waiting_confirm"):
            info["phase_remaining_min"] = self._remaining_min(phase, now)
        return info

    def _remaining_min(self, phase: Phase, now: float) -> float | None:
        if phase.duration_min is None:
            return None
        base = self.reached_at if phase.count_from_reached else self.phase_started_at
        if base is None:
            return phase.duration_min
        return max(0.0, phase.duration_min - (now - base) / 60)

    # ---------- persistenza ----------

    @property
    def _state_file(self) -> Path:
        return self.data_dir / "run.json"

    def _save(self) -> None:
        data = {
            "status": self.status,
            "program": self.program.model_dump() if self.program else None,
            "phase_idx": self.phase_idx,
            "phase_started_at": self.phase_started_at,
            "reached_at": self.reached_at,
            "started_at": self.started_at,
            "setpoint_c": self.setpoint_c,
            "confirmed": self.confirmed,
            "override_c": self.override_c,
            "history": list(self.history)[-HISTORY_MAX:],
            "events": list(self.events),
            "probe_alarms": {str(k): v for k, v in self.probe_alarms.items()},
            "low_alarm_c": self.low_alarm_c,
        }
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(self._state_file)

    def _load(self) -> None:
        if not self._state_file.exists():
            return
        try:
            data = json.loads(self._state_file.read_text())
        except (OSError, ValueError):
            _LOGGER.exception("Stato salvato illeggibile, riparto da zero")
            return
        self.status = data.get("status", "idle")
        if data.get("program"):
            self.program = Program.model_validate(data["program"])
        self.phase_idx = data.get("phase_idx", 0)
        self.phase_started_at = data.get("phase_started_at")
        self.reached_at = data.get("reached_at")
        self.started_at = data.get("started_at")
        self.setpoint_c = data.get("setpoint_c")
        self.confirmed = data.get("confirmed", False)
        self.override_c = data.get("override_c")
        self.history.extend(data.get("history", []))
        self.events.extend(data.get("events", []))
        self.probe_alarms = {int(k): float(v) for k, v in (data.get("probe_alarms") or {}).items()}
        self.low_alarm_c = data.get("low_alarm_c")
        if self.status in ("running", "waiting_confirm"):
            # Dopo un riavvio rimandiamo la temperatura della fase corrente.
            self.setpoint_ok = False

    # ---------- notifiche ----------

    async def _event(self, title: str, body: str = "", level: str = "info") -> None:
        ev = {"t": self.clock(), "title": title, "body": body, "level": level}
        self.events.append(ev)
        _LOGGER.info("%s: %s", title, body)
        if self._notify_fn:
            try:
                res = self._notify_fn(title, body, level)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:  # noqa: BLE001 - una notifica fallita non ferma la cottura
                _LOGGER.exception("Invio notifica fallito")

    async def _alert_once(self, key: str, active: bool, title: str, body: str = "") -> None:
        if active and key not in self._alerts:
            self._alerts.add(key)
            await self._event(title, body, "alarm")
        elif not active:
            self._alerts.discard(key)

    # ---------- comandi ----------

    async def set_probe_alarm(self, probe: int, target_c: float | None) -> None:
        """Avvisa quando la sonda arriva a target_c (None toglie l'avviso)."""
        async with self._lock:
            self._alerts.discard(f"pa_near:{probe}")
            if target_c is None:
                self.probe_alarms.pop(probe, None)
            else:
                self.probe_alarms[probe] = float(target_c)
            self._save()

    async def set_low_alarm(self, target_c: float | None) -> None:
        """Chiama se il grill scende sotto target_c (None toglie l'allarme)."""
        async with self._lock:
            self.low_alarm_c = None if target_c is None else float(target_c)
            g = self.last_state.grill_c
            self.low_armed = bool(
                self.low_alarm_c is not None and g is not None and self.last_state.on and g >= self.low_alarm_c
            )
            self.low_ringing = False
            self.low_acked = False
            self._save()

    async def ack_low_alarm(self) -> None:
        async with self._lock:
            if self.low_ringing:
                self.low_acked = True
                await self._event("Allarme spento", "Non ti chiamo più finché il grill non torna sopra la soglia")

    async def _start_call(self, text: str, now: float) -> None:
        self._last_call_t = now
        if not self._caller or (self._call_task and not self._call_task.done()):
            return

        async def _go() -> None:
            try:
                await self._caller(text)
                self.last_call_error = ""
            except Exception as exc:  # noqa: BLE001 - una chiamata fallita non ferma il regista
                self.last_call_error = str(exc)
                _LOGGER.warning("Chiamata d'allarme fallita: %s", exc)

        self._call_task = asyncio.create_task(_go())

    async def _check_low_alarm(self, state: GrillState, now: float) -> None:
        low = self.low_alarm_c
        g = state.grill_c
        if low is None or g is None:
            return
        if not state.on:
            # Spento da te: niente allarme finché non si riaccende e scalda.
            self.low_armed = self.low_ringing = self.low_acked = False
            return
        if g >= low:
            if self.low_ringing:
                await self._event("Grill di nuovo in temperatura", f"{g:.0f} °C")
            self.low_armed = True
            self.low_ringing = self.low_acked = False
            return
        if not self.low_armed:
            return  # sta ancora scaldando
        text = f"Attenzione: il grill è sceso a {g:.0f} gradi, sotto i {low:.0f} che hai impostato."
        if not self.low_ringing:
            self.low_ringing = True
            self.low_acked = False
            await self._event(f"Grill sceso a {g:.0f} °C", f"Sotto la soglia di {low:.0f} °C. Ti chiamo finché non premi «Ho visto».", "alarm")
            await self._start_call(text, now)
        elif not self.low_acked and now - self._last_call_t >= CALL_REPEAT_S:
            await self._start_call(text, now)

    async def _check_probe_alarms(self, state: GrillState) -> None:
        for probe, target in list(self.probe_alarms.items()):
            probe_c = state.probes_c.get(probe)
            if probe_c is None:
                continue
            if probe_c >= target:
                self.probe_alarms.pop(probe, None)
                self._alerts.discard(f"pa_near:{probe}")
                await self._event(
                    f"Sonda {probe} a {probe_c:.0f} °C",
                    f"Ha raggiunto i {target:.0f} °C che avevi impostato",
                    "alarm",
                )
            else:
                await self._alert_once(
                    f"pa_near:{probe}",
                    probe_c >= target - NEAR_TARGET_C,
                    f"Sonda {probe} quasi pronta: {probe_c:.0f} °C",
                    f"Avviso impostato a {target:.0f} °C",
                )

    async def start(self, program: Program) -> None:
        async with self._lock:
            if self.status in ("running", "waiting_confirm"):
                raise EngineError("C'è già una cottura in corso")
            state = await self.grill.get_state()
            self.last_state = state
            if not state.connected:
                raise EngineError("Il grill non risponde")
            if self.require_grill_on and not state.on:
                raise EngineError(
                    "Il grill è spento: accendilo dal pannello, poi avvia il programma"
                )
            self._reset_run()
            self.program = program
            self.started_at = self.clock()
            self.status = "running"
            self.history.clear()
            await self._event("Cottura avviata", program.name)
            await self._enter_phase(0)
            self._save()

    async def stop(self, turn_off: bool = False) -> None:
        async with self._lock:
            if self.status not in ("running", "waiting_confirm"):
                return
            self.status = "stopped"
            if turn_off:
                await self._safe(self.grill.turn_off())
            await self._event("Cottura interrotta", "Spento il grill" if turn_off else "Il grill resta acceso")
            self._save()

    async def confirm(self) -> None:
        async with self._lock:
            if self.status == "waiting_confirm" or (self.phase and self.phase.wait_confirm):
                self.confirmed = True
                await self._check_phase_end(self.clock())
                self._save()

    async def set_manual_temp(self, temp_c: float) -> int:
        """Cambia a mano la temperatura del grill.

        Durante un programma vale fino all'inizio della fase successiva, poi il
        programma riprende con le sue temperature.
        """
        async with self._lock:
            if self.status not in ("running", "waiting_confirm"):
                return await self.grill.set_temp(temp_c)
            await self._apply_setpoint(temp_c)
            if not self.setpoint_ok:
                self._save()
                raise EngineError("Il grill non ha accettato il comando, riprovo da solo tra poco")
            self.override_c = self.setpoint_c
            self.reached_at = self.reached_at if self.phase and self.phase.count_from_reached else None
            await self._event("Temperatura cambiata a mano", f"Grill a {self.setpoint_c} °C fino alla prossima fase")
            self._save()
            return self.setpoint_c

    async def skip_phase(self) -> None:
        async with self._lock:
            if self.status in ("running", "waiting_confirm"):
                await self._event("Fase saltata", self.phase.name if self.phase else "")
                await self._next_phase()
                self._save()

    # ---------- logica ----------

    async def _safe(self, coro) -> bool:
        try:
            await coro
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Comando al grill fallito: %s", exc)
            return False

    async def _apply_setpoint(self, temp_c: float) -> None:
        try:
            self.setpoint_c = await self.grill.set_temp(temp_c)
            self.setpoint_ok = True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Impostazione temperatura fallita: %s", exc)
            self.setpoint_c = self.grill.snap(temp_c)
            self.setpoint_ok = False

    async def _enter_phase(self, idx: int) -> None:
        assert self.program
        self.phase_idx = idx
        phase = self.program.phases[idx]
        self.phase_started_at = self.clock()
        self.reached_at = None
        self.confirmed = False
        self.override_c = None
        await self._apply_setpoint(phase.grill_temp_c)
        body = f"Grill a {self.setpoint_c} °C"
        if self.setpoint_c != phase.grill_temp_c:
            body += f" (chiesti {phase.grill_temp_c} °C: il grill accetta solo alcuni valori)"
        if phase.note:
            body += f". {phase.note}"
        await self._event(f"Fase {idx + 1}: {phase.name}", body)
        if phase.wait_confirm and phase.probe_target_c is None and phase.duration_min is None:
            self.status = "waiting_confirm"
            await self._event("Serve la tua conferma", phase.note or phase.name, "action")

    async def _next_phase(self) -> None:
        assert self.program
        if self.phase_idx + 1 < len(self.program.phases):
            self.status = "running"
            await self._enter_phase(self.phase_idx + 1)
            return
        # Programma finito.
        self.status = "done"
        action = self.program.end_action
        if action == "off":
            await self._safe(self.grill.turn_off())
            await self._event("Cottura finita", "Grill in spegnimento", "action")
        elif action == "keep_warm":
            await self._apply_setpoint(self.program.keep_warm_c)
            await self._event("Cottura finita", f"Mantengo caldo a {self.setpoint_c} °C", "action")
        else:
            await self._event("Cottura finita", "Il grill resta alla temperatura attuale", "action")

    async def _check_phase_end(self, now: float) -> None:
        phase = self.phase
        if phase is None:
            return
        reasons = []
        probe_c = self.last_state.probes_c.get(phase.probe)
        if phase.probe_target_c is not None and probe_c is not None and probe_c >= phase.probe_target_c:
            reasons.append(f"sonda {phase.probe} a {probe_c:.0f} °C")
        rem = self._remaining_min(phase, now)
        if phase.duration_min is not None and rem is not None and rem <= 0:
            if not (phase.count_from_reached and self.reached_at is None):
                reasons.append(f"passati {phase.duration_min:g} minuti")
        if phase.wait_confirm and self.confirmed:
            reasons.append("confermato da te")
        no_condition = (
            phase.probe_target_c is None and phase.duration_min is None and not phase.wait_confirm
        )
        if reasons or no_condition:
            await self._event(f"Fase {self.phase_idx + 1} completata", ", ".join(reasons))
            await self._next_phase()

    async def tick(self) -> None:
        async with self._lock:
            now = self.clock()
            state = await self.grill.get_state()
            self.last_state = state
            if state.connected:
                self._last_seen_online = now
            active = self.status in ("running", "waiting_confirm")

            if now - self._last_history_t >= HISTORY_EVERY_S and state.connected:
                self._last_history_t = now
                self.history.append(
                    {
                        "t": now,
                        "grill": state.grill_c,
                        "set": state.set_c,
                        **{f"p{k}": v for k, v in state.probes_c.items()},
                    }
                )

            await self._alert_once(
                "offline",
                now - self._last_seen_online > OFFLINE_ALERT_S,
                "Grill non raggiungibile",
                "Il grill mantiene l'ultima temperatura impostata. Controlla WiFi e corrente.",
            )
            for err in state.errors:
                await self._alert_once(f"err:{err}", True, err, "Controlla il grill")
            for key in [a for a in self._alerts if a.startswith("err:")]:
                if key[4:] not in state.errors:
                    self._alerts.discard(key)

            if state.connected and self.probe_alarms:
                await self._check_probe_alarms(state)
            if state.connected:
                await self._check_low_alarm(state, now)

            if active and state.connected:
                phase = self.phase
                assert phase
                if not self.setpoint_ok:
                    await self._apply_setpoint(self.override_c or phase.grill_temp_c)
                if (
                    self.reached_at is None
                    and state.grill_c is not None
                    and self.setpoint_c is not None
                    and state.grill_c >= self.setpoint_c - REACHED_MARGIN_C
                ):
                    self.reached_at = now
                    await self._event("Temperatura raggiunta", f"Grill a {state.grill_c:.0f} °C")
                if active and self.status == "running" and not state.on and self.started_at:
                    await self._alert_once("grill_off", True, "Il grill risulta spento", "La cottura è in pausa")
                else:
                    self._alerts.discard("grill_off")
                if phase.probe_target_c is not None:
                    probe_c = state.probes_c.get(phase.probe)
                    await self._alert_once(
                        f"probe_missing:{self.phase_idx}",
                        probe_c is None,
                        f"Sonda {phase.probe} non collegata",
                        "La fase aspetta la temperatura al cuore",
                    )
                    if probe_c is not None:
                        await self._alert_once(
                            f"near:{self.phase_idx}",
                            probe_c >= phase.probe_target_c - NEAR_TARGET_C,
                            f"Quasi pronto: {probe_c:.0f} °C al cuore",
                            f"Obiettivo {phase.probe_target_c:.0f} °C",
                        )
                        await self._check_stall(phase, probe_c, now)
                await self._check_phase_end(now)
            self._save()

    async def _check_stall(self, phase: Phase, probe_c: float, now: float) -> None:
        if probe_c < 60 or self.phase_started_at is None or now - self.phase_started_at < STALL_WINDOW_S:
            return
        key = f"p{phase.probe}"
        past = [h for h in self.history if h.get(key) is not None and now - h["t"] >= STALL_WINDOW_S]
        if not past:
            return
        rise = probe_c - past[-1][key]
        await self._alert_once(
            f"stall:{self.phase_idx}",
            rise < STALL_MIN_RISE_C,
            "Stallo",
            f"La carne è ferma a {probe_c:.0f} °C da 45 minuti. È normale: puoi aspettare o avvolgerla.",
        )

    async def run_forever(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - il regista non deve mai morire
                _LOGGER.exception("Errore nel ciclo di controllo")
            await asyncio.sleep(self.poll_s)
