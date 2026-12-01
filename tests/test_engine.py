import pytest

from pitpilot.engine import CookEngine, EngineError
from pitpilot.grill import SimulatedGrill
from pitpilot.models import Phase, Program


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


async def run(engine, grill, clock, minutes, until=None):
    for _ in range(int(minutes)):
        clock.t += 60
        grill.step(1)
        await engine.tick()
        if until and until():
            return


@pytest.fixture
def setup(tmp_path):
    clock = Clock()
    grill = SimulatedGrill(speed=0)
    notes = []
    engine = CookEngine(grill, tmp_path, notify=lambda t, b, l: notes.append((t, b, l)), clock=clock)
    return engine, grill, clock, notes


async def test_probe_phases_then_off(setup):
    engine, grill, clock, notes = setup
    prog = Program(
        name="Pulled pork",
        phases=[
            Phase(name="Fumo", grill_temp_c=100, probe_target_c=70),
            Phase(name="Finale", grill_temp_c=120, probe_target_c=92),
        ],
        end_action="off",
    )
    await engine.start(prog)
    # 100 °C non è accettato dal Navigator: diventa 93 o 107.
    assert engine.setpoint_c in (93, 107)
    await run(engine, grill, clock, 24 * 60, until=lambda: engine.phase_idx == 1)
    assert engine.phase_idx == 1
    assert grill.set_c == 121
    await run(engine, grill, clock, 24 * 60, until=lambda: engine.status == "done")
    assert engine.status == "done"
    assert grill.on is False
    titles = [n[0] for n in notes]
    assert "Cottura finita" in titles
    assert any(t.startswith("Quasi pronto") for t in titles)


async def test_time_phases(setup):
    engine, grill, clock, _ = setup
    prog = Program(
        phases=[
            Phase(grill_temp_c=107, duration_min=180),
            Phase(grill_temp_c=121, duration_min=120),
        ],
        end_action="keep_warm",
    )
    await engine.start(prog)
    await run(engine, grill, clock, 179)
    assert engine.phase_idx == 0
    await run(engine, grill, clock, 2)
    assert engine.phase_idx == 1
    await run(engine, grill, clock, 121)
    assert engine.status == "done"
    assert grill.on and grill.set_c == 82


async def test_count_from_reached(setup):
    engine, grill, clock, _ = setup
    prog = Program(phases=[Phase(grill_temp_c=121, duration_min=30, count_from_reached=True)])
    await engine.start(prog)
    await run(engine, grill, clock, 30)
    assert engine.status == "running"  # il grill ci mette un po' a scaldare
    await run(engine, grill, clock, 60)
    assert engine.status == "done"


async def test_manual_confirm(setup):
    engine, grill, clock, notes = setup
    prog = Program(
        phases=[
            Phase(grill_temp_c=107, duration_min=10),
            Phase(name="Avvolgi", grill_temp_c=107, wait_confirm=True, note="Avvolgi nella carta"),
            Phase(grill_temp_c=121, duration_min=10),
        ],
        end_action="hold",
    )
    await engine.start(prog)
    await run(engine, grill, clock, 15)
    assert engine.status == "waiting_confirm"
    await run(engine, grill, clock, 60)
    assert engine.status == "waiting_confirm"  # aspetta te
    await engine.confirm()
    assert engine.phase_idx == 2 and engine.status == "running"


async def test_whichever_first(setup):
    engine, grill, clock, _ = setup
    prog = Program(phases=[Phase(grill_temp_c=107, probe_target_c=95, duration_min=60)])
    await engine.start(prog)
    await run(engine, grill, clock, 61)
    assert engine.status == "done"


async def test_refuses_when_grill_off(setup):
    engine, grill, _, _ = setup
    grill.on = False
    with pytest.raises(EngineError):
        await engine.start(Program(phases=[Phase(grill_temp_c=107, duration_min=5)]))


async def test_offline_alarm_and_resume_after_restart(setup, tmp_path):
    engine, grill, clock, notes = setup
    await engine.start(Program(phases=[Phase(grill_temp_c=107, duration_min=600)]))
    grill.offline = True
    await run(engine, grill, clock, 5)
    assert any(n[0] == "Grill non raggiungibile" for n in notes)
    grill.offline = False
    await run(engine, grill, clock, 1)
    # Riavvio del Pi: un nuovo engine riprende dallo stato salvato.
    engine2 = CookEngine(grill, tmp_path, clock=clock)
    assert engine2.status == "running" and engine2.phase_idx == 0
    assert engine2.phase_started_at == engine.phase_started_at


async def test_stall_alarm(setup):
    engine, grill, clock, notes = setup
    orig_step = grill.step

    def stuck_step(dt):  # carne ferma a 66 °C
        orig_step(dt)
        grill.probes_c[1] = 66.3

    grill.step = stuck_step
    await engine.start(Program(phases=[Phase(grill_temp_c=107, probe_target_c=92)]))
    await run(engine, grill, clock, 120, until=lambda: any(n[0] == "Stallo" for n in notes))
    assert any(n[0] == "Stallo" for n in notes)


async def test_probe_missing(setup):
    engine, grill, clock, notes = setup
    grill.probes_c[2] = None
    await engine.start(Program(phases=[Phase(grill_temp_c=107, probe=2, probe_target_c=70)]))
    await run(engine, grill, clock, 1)
    assert any("non collegata" in n[0] for n in notes)


async def test_probe_alarm_without_program(setup, tmp_path):
    engine, grill, clock, notes = setup
    await engine.set_probe_alarm(2, 60)
    for t in (40, 56, 58, 61, 63):
        grill.probes_c[2] = t
        clock.t += 60
        await engine.tick()
    titles = [n[0] for n in notes if n[2] == "alarm"]
    assert titles.count("Sonda 2 quasi pronta: 56 °C") == 1
    assert titles.count("Sonda 2 a 61 °C") == 1
    assert engine.probe_alarms == {}  # l'avviso scatta una volta sola
    # Persistenza: un nuovo regista ritrova gli avvisi salvati.
    await engine.set_probe_alarm(1, 72)
    again = CookEngine(grill, tmp_path, clock=clock)
    assert again.probe_alarms == {1: 72.0}
    await engine.set_probe_alarm(1, None)
    assert engine.probe_alarms == {}


async def test_manual_temp_during_program(setup, tmp_path):
    engine, grill, clock, notes = setup
    prog = Program(
        name="Due fasi",
        phases=[
            Phase(name="Uno", grill_temp_c=107, duration_min=60),
            Phase(name="Due", grill_temp_c=121, duration_min=60),
        ],
    )
    await engine.start(prog)
    got = await engine.set_manual_temp(150)
    assert got == 148 and grill.set_c == 148 and engine.override_c == 148
    # Dopo un riavvio il regista rimanda la temperatura scelta a mano, non quella della fase.
    again = CookEngine(grill, tmp_path, clock=clock)
    assert again.override_c == 148
    await run(engine, grill, clock, 61, until=lambda: engine.phase_idx == 1)
    assert engine.phase_idx == 1
    assert engine.override_c is None and grill.set_c == 121


async def test_low_alarm_calls_until_ack(tmp_path):
    clock = Clock()
    grill = SimulatedGrill(speed=0)
    notes, calls = [], []

    async def fake_call(text):
        calls.append(text)

    engine = CookEngine(grill, tmp_path, notify=lambda t, b, l: notes.append((t, b, l)), clock=clock, caller=fake_call)

    async def at(temp, minutes=1):
        for _ in range(minutes):
            grill.grill_c = temp
            clock.t += 60
            await engine.tick()
            if engine._call_task:
                await engine._call_task

    grill.grill_c = 20
    await engine.set_low_alarm(100)
    await at(60, 3)  # sta scaldando: nessuna chiamata
    assert calls == [] and not engine.low_armed
    await at(107)
    assert engine.low_armed
    await at(90, 3)  # sceso sotto: chiama ogni minuto
    assert len(calls) == 3 and engine.snapshot()["low_alarm"]["ringing"]
    await engine.ack_low_alarm()
    await at(88, 3)
    assert len(calls) == 3  # spento da te: basta chiamate
    await at(110)  # risale: si riarma
    assert not engine.low_ringing and engine.low_armed
    await at(80)
    assert len(calls) == 4
    grill.on = False
    await at(30, 2)  # spento dal pannello: nessuna chiamata
    assert len(calls) == 4
