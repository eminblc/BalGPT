"""EXEC-ENGINE-FALLBACK-001 — motor geçişinin bildirimi (SRP: geçiş kararı fallback.py'de).

Geçiş, mevcut bildirim kanalı soyutlamasıyla (`get_messenger()` — Telegram / WhatsApp)
sahibine gider ve ilerleme dosyasına yazılır: `engine` (şu anki motor) +
`engine_switches` (her geçiş: önceki → yeni motor, neden, tetikleyen madde, zaman).
"""
from __future__ import annotations

import logging
import time

from .._progress import ProgressStore
from .fallback import EngineSwitch

logger = logging.getLogger(__name__)


class EngineSwitchMessenger:
    def __init__(self, *, progress: ProgressStore, project: str, lang: str = "tr") -> None:
        self._progress = progress
        self._project = project
        self._lang = lang

    async def __call__(self, switch: EngineSwitch) -> None:
        record = {
            "from": switch.from_engine,
            "to": switch.to.engine_id,
            "model": switch.to.model,
            "cause": switch.cause.value,
            "item": switch.subject,
            "at": time.time(),
        }

        def _apply(data: dict) -> None:
            data["engine"] = switch.to.engine_id
            data.setdefault("engine_switches", []).append(record)

        await self._progress.mutate(_apply)
        from ....adapters.messenger import get_messenger
        from ....config import settings
        from ....i18n import t

        await get_messenger().send_text(settings.owner_id, t(
            f"backlog.engine_fallback_{switch.cause.value}", self._lang,
            project=self._project, from_engine=switch.from_engine, to_engine=switch.to.label,
            item=switch.subject,
        ))
