"""Chiamate d'allarme: una chiamata vocale su Telegram tramite CallMeBot.

CallMeBot e' un servizio gratuito e non ufficiale: per usarlo bisogna, una
volta sola, aprire @CallMeBot_txtbot su Telegram e premere Avvia.
Doc: https://www.callmebot.com/telegram-call-api/
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx

_LOGGER = logging.getLogger(__name__)

CALLMEBOT_URL = "https://api.callmebot.com/start.php"
VOICE = "it-IT-Standard-A"
MAX_TEXT = 250  # CallMeBot taglia a 256 caratteri


class CallError(Exception):
    pass


class Caller:
    def __init__(self, data_dir: Path) -> None:
        self.file = Path(data_dir) / "call.json"

    @property
    def telegram_user(self) -> str:
        try:
            return json.loads(self.file.read_text()).get("telegram_user", "")
        except (OSError, ValueError):
            return ""

    def set_telegram_user(self, user: str) -> None:
        user = user.strip()
        if user and not user.startswith(("@", "+")):
            user = "@" + user
        self.file.write_text(json.dumps({"telegram_user": user}))
        self.file.chmod(0o600)

    @property
    def configured(self) -> bool:
        return bool(self.telegram_user)

    async def call(self, text: str) -> None:
        """Fa partire una chiamata. Solleva CallError se il servizio la rifiuta."""
        user = self.telegram_user
        if not user:
            raise CallError("Manca il nome utente Telegram nelle Impostazioni")
        params = {"user": user, "text": text[:MAX_TEXT], "lang": VOICE, "rpt": "3", "cc": "missed"}
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                res = await client.get(CALLMEBOT_URL, params=params)
        except httpx.HTTPError as exc:
            raise CallError(f"Servizio di chiamata non raggiungibile: {exc}") from exc
        body = res.text.lower()
        if res.status_code != 200 or any(w in body for w in ("not authorized", "not allowed", "unauthorized", "authorize the bot")):
            snippet = " ".join(res.text.split())[:200]
            raise CallError(
                "CallMeBot ha rifiutato la chiamata. Hai aperto @CallMeBot_txtbot su Telegram e premuto Avvia? "
                f"({res.status_code}: {snippet})"
            )
        _LOGGER.info("Chiamata d'allarme partita")
