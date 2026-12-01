"""Server web per il Raspberry Pi: API + web app per l'iPhone."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import uuid
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .engine import CookEngine, EngineError
from .grill import GrillBase, PitBossGrill, SimulatedGrill
from .models import Program, Recipe
from .caller import Caller, CallError
from .notify import PushNotifier
from .recipe_ai import RecipeAIError, fetch_recipe_text, parse_recipe

_LOGGER = logging.getLogger("pitpilot")
STATIC = Path(__file__).parent / "static"


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


DATA_DIR = Path(env("PITPILOT_DATA", str(Path.home() / ".pitpilot")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
TOKEN = env("PITPILOT_TOKEN")
SETTINGS_FILE = DATA_DIR / "settings.json"
SETTING_KEYS = {
    "transport": "GRILL_TRANSPORT",
    "model": "GRILL_MODEL",
    "grill_id": "GRILL_ID",
    "host": "GRILL_HOST",
    "ble_address": "GRILL_BLE",
    "grill_password": "GRILL_PASSWORD",
    "anthropic_key": "ANTHROPIC_API_KEY",
}
SECRET_KEYS = {"grill_password", "anthropic_key"}
DEFAULTS = {"transport": "sim", "model": "PB1150G/GW"}


def load_settings() -> dict:
    """Impostazioni: quelle salvate dall'app hanno la precedenza sull'ambiente."""
    out = {k: env(v, DEFAULTS.get(k, "")) for k, v in SETTING_KEYS.items()}
    with contextlib.suppress(OSError, ValueError):
        out.update({k: v for k, v in json.loads(SETTINGS_FILE.read_text()).items() if k in SETTING_KEYS})
    return out


def save_settings(values: dict) -> None:
    SETTINGS_FILE.write_text(json.dumps(values))
    SETTINGS_FILE.chmod(0o600)


def check_pin_policy(settings: dict) -> None:
    if not TOKEN and settings["transport"] != "sim" and env("ALLOW_NO_PIN") != "1":
        # Online chiunque trovi l'indirizzo potrebbe comandare il grill.
        raise SystemExit("Imposta PITPILOT_TOKEN (il PIN dell'app) prima di collegare un grill vero")


def make_grill(settings: dict) -> GrillBase:
    if settings["transport"] == "sim":
        return SimulatedGrill(speed=float(env("SIM_SPEED", "1")))
    return PitBossGrill(
        settings["transport"],
        model=settings["model"] or "PB1150G/GW",
        grill_id=settings["grill_id"],
        host=settings["host"],
        ble_address=settings["ble_address"],
        password=settings["grill_password"],
    )


class Store:
    """Programmi e ricette salvati come file JSON."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)

    def list(self) -> list[dict]:
        out = []
        for f in sorted(self.folder.glob("*.json")):
            with contextlib.suppress(OSError, ValueError):
                out.append({"id": f.stem, **json.loads(f.read_text())})
        return out

    def save(self, data: dict, item_id: str | None = None) -> str:
        item_id = item_id or uuid.uuid4().hex[:10]
        if not re.fullmatch(r"[a-f0-9]{1,32}", item_id):
            raise HTTPException(400, "id non valido")
        (self.folder / f"{item_id}.json").write_text(json.dumps(data, ensure_ascii=False))
        return item_id

    def delete(self, item_id: str) -> None:
        if not re.fullmatch(r"[a-f0-9]{1,32}", item_id):
            raise HTTPException(400, "id non valido")
        (self.folder / f"{item_id}.json").unlink(missing_ok=True)


app = FastAPI(title="PitPilot")
settings = load_settings()
check_pin_policy(settings)
grill = make_grill(settings)
push = PushNotifier(DATA_DIR)
caller = Caller(DATA_DIR)
engine = CookEngine(
    grill,
    DATA_DIR,
    notify=push,
    caller=caller.call,
    poll_s=float(env("POLL_SECONDS", "10")),
)
programs = Store(DATA_DIR / "programs")
recipes = Store(DATA_DIR / "recipes")


def auth(x_token: str = Header(default="")) -> None:
    if TOKEN and not secrets.compare_digest(x_token, TOKEN):
        raise HTTPException(401, "PIN errato")


async def _connect_loop(grill: GrillBase) -> None:
    delay = 5
    while True:
        try:
            await grill.connect()
            _LOGGER.info("Collegato al grill")
            return
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Collegamento al grill fallito (%s), riprovo tra %ss", exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)


@app.on_event("startup")
async def _startup() -> None:
    app.state.connect_task = asyncio.create_task(_connect_loop(engine.grill))
    app.state.engine_task = asyncio.create_task(engine.run_forever())


# ---------- stato ----------

@app.get("/api/status", dependencies=[Depends(auth)])
async def status():
    return engine.snapshot()


@app.get("/api/history", dependencies=[Depends(auth)])
async def history():
    return list(engine.history)


@app.get("/api/events", dependencies=[Depends(auth)])
async def events():
    return list(engine.events)[::-1]


# ---------- cottura ----------

class StopBody(BaseModel):
    turn_off: bool = False


class TempBody(BaseModel):
    temp_c: float


@app.post("/api/cook/start", dependencies=[Depends(auth)])
async def cook_start(program: Program):
    try:
        await engine.start(program)
    except EngineError as exc:
        raise HTTPException(409, str(exc)) from exc
    return engine.snapshot()


@app.post("/api/cook/stop", dependencies=[Depends(auth)])
async def cook_stop(body: StopBody):
    await engine.stop(turn_off=body.turn_off)
    return engine.snapshot()


@app.post("/api/cook/confirm", dependencies=[Depends(auth)])
async def cook_confirm():
    await engine.confirm()
    return engine.snapshot()


@app.post("/api/cook/skip", dependencies=[Depends(auth)])
async def cook_skip():
    await engine.skip_phase()
    return engine.snapshot()


@app.post("/api/grill/temp", dependencies=[Depends(auth)])
async def grill_temp(body: TempBody):
    try:
        actual = await engine.set_manual_temp(body.temp_c)
    except EngineError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Il grill non ha accettato il comando: {exc}") from exc
    return {"set_c": actual}


class ProbeAlarmBody(BaseModel):
    probe: Literal[1, 2]
    target_c: float | None = Field(default=None, ge=20, le=120)


@app.post("/api/probe-alarm", dependencies=[Depends(auth)])
async def probe_alarm(body: ProbeAlarmBody):
    await engine.set_probe_alarm(body.probe, body.target_c)
    return {"probe_alarms": engine.snapshot()["probe_alarms"]}


class LowAlarmBody(BaseModel):
    target_c: float | None = Field(default=None, ge=50, le=260)


@app.post("/api/low-alarm", dependencies=[Depends(auth)])
async def low_alarm(body: LowAlarmBody):
    await engine.set_low_alarm(body.target_c)
    return engine.snapshot()["low_alarm"]


@app.post("/api/low-alarm/ack", dependencies=[Depends(auth)])
async def low_alarm_ack():
    await engine.ack_low_alarm()
    return engine.snapshot()["low_alarm"]


class CallSettingsBody(BaseModel):
    telegram_user: str = Field(default="", max_length=64)


@app.get("/api/call/settings", dependencies=[Depends(auth)])
async def call_settings_get():
    return {"telegram_user": caller.telegram_user}


@app.post("/api/call/settings", dependencies=[Depends(auth)])
async def call_settings_post(body: CallSettingsBody):
    user = body.telegram_user.strip()
    if user and not re.fullmatch(r"@?[A-Za-z0-9_]{4,32}|\+[0-9]{8,15}", user):
        raise HTTPException(400, "Nome utente Telegram non valido (es. @mario_rossi)")
    caller.set_telegram_user(user)
    return {"telegram_user": caller.telegram_user}


@app.post("/api/call/test", dependencies=[Depends(auth)])
async def call_test():
    try:
        await caller.call("Prova di PitPilot. Se senti questo messaggio, le chiamate di allarme funzionano.")
    except CallError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"ok": True}


# ---------- programmi e ricette salvati ----------

@app.get("/api/programs", dependencies=[Depends(auth)])
async def list_programs():
    return programs.list()


@app.post("/api/programs", dependencies=[Depends(auth)])
async def save_program(program: Program, id: str | None = None):
    return {"id": programs.save(program.model_dump(), id)}


@app.delete("/api/programs/{item_id}", dependencies=[Depends(auth)])
async def delete_program(item_id: str):
    programs.delete(item_id)
    return {"ok": True}


class RecipeIn(BaseModel):
    text: str = ""
    url: str = ""


@app.post("/api/recipes/parse", dependencies=[Depends(auth)])
async def recipe_parse(body: RecipeIn):
    text = body.text.strip()
    if body.url.strip():
        if not body.url.startswith(("http://", "https://")):
            raise HTTPException(400, "Il link deve iniziare con http:// o https://")
        try:
            text = await fetch_recipe_text(body.url.strip())
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"Non riesco ad aprire la pagina: {exc}") from exc
    if len(text) < 30:
        raise HTTPException(400, "Incolla il testo della ricetta o un link")
    key = settings["anthropic_key"]
    if not key:
        raise HTTPException(503, "Manca la chiave API Anthropic: inseriscila in Impostazioni")
    try:
        recipe = await asyncio.to_thread(
            parse_recipe, text, engine.grill.setpoints_c or SimulatedGrill().setpoints_c, key
        )
    except RecipeAIError as exc:
        raise HTTPException(502, str(exc)) from exc
    recipe.source = body.url.strip()
    return recipe


@app.get("/api/recipes", dependencies=[Depends(auth)])
async def list_recipes():
    return recipes.list()


@app.post("/api/recipes", dependencies=[Depends(auth)])
async def save_recipe(recipe: Recipe, id: str | None = None):
    return {"id": recipes.save(recipe.model_dump(), id)}


@app.delete("/api/recipes/{item_id}", dependencies=[Depends(auth)])
async def delete_recipe(item_id: str):
    recipes.delete(item_id)
    return {"ok": True}


# ---------- impostazioni ----------

@app.get("/api/settings", dependencies=[Depends(auth)])
async def get_settings():
    return {
        **{k: ("" if k in SECRET_KEYS else v) for k, v in settings.items()},
        **{f"has_{k}": bool(settings[k]) for k in SECRET_KEYS},
        "pin_set": bool(TOKEN),
    }


class SettingsIn(BaseModel):
    transport: str
    model: str = "PB1150G/GW"
    grill_id: str = ""
    host: str = ""
    ble_address: str = ""
    grill_password: str | None = None
    """None = lascia com'e' (i segreti non tornano mai all'app)."""
    anthropic_key: str | None = None


@app.post("/api/settings", dependencies=[Depends(auth)])
async def post_settings(body: SettingsIn):
    global settings
    if body.transport not in ("sim", "wss", "http", "ble"):
        raise HTTPException(400, "Collegamento non valido")
    if body.transport != "sim" and not TOKEN and env("ALLOW_NO_PIN") != "1":
        raise HTTPException(400, "Prima di collegare il grill vero serve un PIN sul server")
    if body.transport == "wss" and not body.grill_id.strip():
        raise HTTPException(400, "Inserisci l'ID del grill")
    if engine.status in ("running", "waiting_confirm"):
        raise HTTPException(409, "C'è una cottura in corso: cambia le impostazioni dopo")
    new = dict(settings)
    new.update({k: v.strip() for k, v in body.model_dump().items() if v is not None})
    grill_changed = any(new[k] != settings[k] for k in SETTING_KEYS if k != "anthropic_key")
    save_settings(new)
    settings = new
    if grill_changed:
        old = engine.grill
        app.state.connect_task.cancel()
        with contextlib.suppress(Exception):
            await old.close()
        engine.grill = make_grill(settings)
        app.state.connect_task = asyncio.create_task(_connect_loop(engine.grill))
    return {"ok": True}


# ---------- notifiche ----------

@app.get("/api/push/key")
async def push_key():
    return {"key": push.public_key}


@app.post("/api/push/subscribe", dependencies=[Depends(auth)])
async def push_subscribe(sub: dict):
    if "endpoint" not in sub:
        raise HTTPException(400, "Iscrizione non valida")
    push.add(sub)
    return {"ok": True}


@app.post("/api/push/test", dependencies=[Depends(auth)])
async def push_test():
    n, errors = await push.send("PitPilot: notifica di prova", "Se la vedi, le notifiche funzionano", "action")
    if n == 0:
        raise HTTPException(400, "Nessun dispositivo iscritto: premi prima «Attiva notifiche» dall'app sulla Home")
    if errors:
        raise HTTPException(502, "Il servizio di notifiche ha rifiutato l'invio: " + errors[0])
    return {"ok": True, "devices": n}


# ---------- web app ----------

@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/wifi")
async def wifi_setup():
    """Pagina per mettere il grill sul WiFi via Bluetooth (Chrome su PC)."""
    return FileResponse(STATIC / "wifi.html")


@app.get("/sw.js")
async def service_worker():
    return FileResponse(STATIC / "sw.js", media_type="application/javascript")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
