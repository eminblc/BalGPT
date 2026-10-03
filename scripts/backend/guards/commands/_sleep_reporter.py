"""`/sleep` akış olaylarını mesajlaştırır — `SleepReporter` uygulaması (SLEEP-1, SRP).

Orkestrasyon (`features/system_sleep/service.py`) yalnızca i18n anahtarı ve
sayı üretir; metni burada `t()` + `_fmt` yardımcıları kurar.

Teslimat kuralları:
  planned → tek deneme; başarısızlık YUKARI fırlar (servis uyutmaz, alarmı siler).
  failed  → tek deneme.
  woke    → yeniden denemeli: askıdan dönüşte Wi-Fi ve havuzdaki HTTP
            bağlantıları birkaç saniye–dakika kopuk olabilir; ilk gönderim
            neredeyse her zaman düşer. Toplam bekleme ~9 dk.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable, Sequence

from ...i18n import t
from ._fmt import fmt_duration, fmt_utc_offset, fmt_when

logger = logging.getLogger(__name__)

SendText = Callable[[str, str], Awaitable[None]]

_DEFAULT_RETRY_DELAYS: tuple[float, ...] = (5, 10, 20, 30, 60, 120, 300)
# Plandan bu kadar erken uyanıldıysa (manuel/olay ile) mesajda belirtilir.
_EARLY_WAKE_MARGIN_SECONDS = 120


def format_wake_time(epoch: float) -> str:
    """'03.10 12:08 (+03)' — mesajlarda tek biçim."""
    return f"{fmt_when(epoch)} ({fmt_utc_offset(epoch)})"


class MessengerSleepReporter:
    def __init__(
        self,
        sender: str,
        lang: str,
        send_text: SendText,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        retry_delays: Sequence[float] = _DEFAULT_RETRY_DELAYS,
    ) -> None:
        self._sender = sender
        self._lang = lang
        self._send_text = send_text
        self._sleep = sleep
        self._retry_delays = tuple(retry_delays)

    async def planned(self, *, minutes: int, wake_at_epoch: int) -> None:
        await self._send_text(
            self._sender,
            t("sleep.planned", self._lang, minutes=minutes, wake_time=format_wake_time(wake_at_epoch)),
        )

    async def failed(self, *, key: str, params: dict) -> None:
        reason = t(key, self._lang, **params)
        await self._send_text(self._sender, t("sleep.failed", self._lang, reason=reason))

    async def woke(self, *, slept_seconds: float, planned_minutes: int) -> None:
        text = t(
            "sleep.woke",
            self._lang,
            slept=fmt_duration(slept_seconds, self._lang),
            planned=planned_minutes,
            now=format_wake_time(time.time()),
        )
        if slept_seconds < planned_minutes * 60 - _EARLY_WAKE_MARGIN_SECONDS:
            text += "\n" + t("sleep.woke_early", self._lang)
        await self._send_with_retry(text)

    async def _send_with_retry(self, text: str) -> None:
        delays = (0.0, *self._retry_delays)
        last_exc: Exception | None = None
        for attempt, delay in enumerate(delays, start=1):
            if delay:
                await self._sleep(delay)
            try:
                await self._send_text(self._sender, text)
                return
            except Exception as exc:  # noqa: BLE001 — ağ henüz gelmemiş olabilir
                last_exc = exc
                logger.info("system_sleep: 'uyandım' gönderilemedi (deneme %d/%d): %s", attempt, len(delays), exc)
        if last_exc is not None:
            raise last_exc


__all__ = ["MessengerSleepReporter", "format_wake_time"]
