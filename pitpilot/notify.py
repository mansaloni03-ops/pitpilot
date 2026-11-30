"""Notifiche push sull'iPhone (Web Push), funzionano con l'app aggiunta alla Home.

Su iPhone servono iOS 16.4 o successivo e l'app aperta da un indirizzo HTTPS
(per esempio quello che dà Tailscale con `tailscale serve`).
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


class PushNotifier:
    def __init__(self, data_dir: Path, contact: str = "mailto:pitpilot@users.noreply.github.com") -> None:
        self.data_dir = Path(data_dir)
        self.key_file = self.data_dir / "vapid_private.pem"
        self.subs_file = self.data_dir / "push_subscriptions.json"
        self.contact = contact
        self._public_key = ""
        self._ensure_keys()

    def _ensure_keys(self) -> None:
        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid01
        from py_vapid.utils import b64urlencode

        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.key_file.exists():
            vapid = Vapid01.from_file(str(self.key_file))
        else:
            vapid = Vapid01()
            vapid.generate_keys()
            vapid.save_key(str(self.key_file))
            self.key_file.chmod(0o600)
        raw = vapid.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        self._public_key = b64urlencode(raw)

    @property
    def public_key(self) -> str:
        return self._public_key

    def _subs(self) -> list[dict]:
        try:
            return json.loads(self.subs_file.read_text())
        except (OSError, ValueError):
            return []

    def _save_subs(self, subs: list[dict]) -> None:
        self.subs_file.write_text(json.dumps(subs))

    def add(self, sub: dict) -> None:
        subs = [s for s in self._subs() if s.get("endpoint") != sub.get("endpoint")]
        subs.append(sub)
        self._save_subs(subs)

    def _send_all(self, payload: str) -> list[str]:
        """Invia a tutti gli iscritti; restituisce gli errori (vuota se tutto ok)."""
        from pywebpush import WebPushException, webpush

        keep = []
        errors: list[str] = []
        for sub in self._subs():
            try:
                webpush(
                    sub,
                    data=payload,
                    vapid_private_key=str(self.key_file),
                    vapid_claims={"sub": self.contact},
                    ttl=3600,
                    timeout=10,
                )
                keep.append(sub)
            except WebPushException as exc:
                status = getattr(exc.response, "status_code", None)
                if status in (404, 410):
                    _LOGGER.info("Iscrizione push scaduta, la rimuovo")
                    continue
                _LOGGER.warning("Push fallita: %s", exc)
                body = getattr(exc.response, "text", "") or ""
                errors.append(f"{status}: {body[:200] or exc}")
                keep.append(sub)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Push fallita: %s", exc)
                errors.append(str(exc)[:200])
                keep.append(sub)
        self._save_subs(keep)
        return errors

    async def send(self, title: str, body: str, level: str) -> tuple[int, list[str]]:
        """Invia sempre (anche le info); restituisce (iscritti, errori)."""
        payload = json.dumps({"title": title, "body": body, "level": level})
        n = len(self._subs())
        return n, await asyncio.to_thread(self._send_all, payload)

    async def __call__(self, title: str, body: str, level: str) -> None:
        # Le info normali restano nel registro dell'app; il telefono suona
        # solo per allarmi, azioni da fare e cambi di fase.
        if level == "info" and not title.startswith(("Fase ", "Cottura")):
            return
        payload = json.dumps({"title": title, "body": body, "level": level})
        await asyncio.to_thread(self._send_all, payload)
