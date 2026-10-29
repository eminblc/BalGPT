"""SCAN-SUSPEND-1 — kod tarama (scan pipeline) özelliğinin aç/kapa kapısı (SRP).

Tarama özelliği askıya alındı: `SCAN_ENABLED` (config `scan_enabled`, varsayılan False)
kapalıyken kullanıcıya açık hiçbir yoldan tarama başlamaz, kod silinmez.

Kapının uygulandığı yerler (bayrak açılınca hepsi eski davranışa döner):

  * `/scan` komutu — `hidden` olur (yardım ve Telegram komut menüsünde yok), yazılırsa
    ya da eski bir düğmeye basılırsa "askıya alındı" der (`scan_cmd.ScanCommand`).
  * Menü — taramayı başlatan tek nokta `menu._trigger_scan_or_all_scans`.
  * Yardım listesi ve metinleri, pano bölümü (`ScannerSection`).
  * Zamanlayıcı — `/schedule scan`, kayıtlı `run_scan` / `run_scanner` görevleri (atlanır),
    doğal dil zamanlama (`run_scanner` geçersiz sayılır).
  * İç uçlar — tarama/inceleme başlatan `/internal/...trigger` uçları 503 döner.

Durum okuma, durdurma ve `get_scan_llm` gibi ortak yardımcılar kapıdan bağımsızdır.
"""
from __future__ import annotations

import functools
import logging
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)


def scan_enabled() -> bool:
    from ..config import settings

    return bool(getattr(settings, "scan_enabled", False))


async def notify_suspended(sender: str, lang: str) -> None:
    from ..adapters.messenger import get_messenger
    from ..i18n import t

    await get_messenger().send_text(sender, t("scan_suspended.notice", lang))


def skip_when_suspended(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Zamanlanmış görev işleyicisi: tarama kapalıysa görevi koşmadan atlar."""

    @functools.wraps(handler)
    async def _wrapped(*args: Any, **kwargs: Any) -> Any:
        if not scan_enabled():
            log.info("scan askıda — zamanlanmış %s atlandı", handler.__name__)
            return None
        return await handler(*args, **kwargs)

    return _wrapped
