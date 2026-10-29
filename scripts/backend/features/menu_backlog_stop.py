"""EXEC-STOP-CONFIRM-1 — backlog executor'ı durdurmadan önce "owner misin?" sorar (SRP).

Pano ve `/backlog durum` mesajındaki "Durdur" düğmesi (`backlog_cancel_<pid>`) eskiden
executor'ı tek dokunuşta durduruyordu; yanlış dokunuş koşuyu kesiyordu. Artık düğme önce
onay ister:

  * `backlogstop_ok_<pid>` → durdurma isteği `/internal/backlog/cancel`'a gider.
  * `backlogstop_no`       → hiçbir şey olmaz, koşu sürer.

Onay oturuma bağlıdır ve `CONFIRM_TTL_S` saniye geçerlidir: eski bir mesajdaki "Evet"
düğmesine sonradan basmak (ya da başka projenin onayını kullanmak) koşuyu durdurmaz,
"onay süresi doldu" der. Yalnız mesajlaşma düğmesi değişti; `rcc cancel` ve iç uç
bilinçli kanallardır, onay sormaz.

Prefix kaydı `PREFIX_HANDLERS`'tadır (menu.py `_PREFIX`'e eklenir, OCP).
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from ..adapters.messenger import get_messenger as _get_messenger
from ..i18n import t

logger = logging.getLogger(__name__)

PENDING_KEY = "_pending_backlog_stop"
CONFIRM_TTL_S = 120
_CANCEL_URL = "http://localhost:8010/internal/backlog/cancel"


async def ask_stop_confirm(sender: str, project_id: str, session: dict) -> None:
    """"Durdur"a basıldı: koşuyu durdurmadan önce onay sor."""
    lang = session.get("lang", "tr")
    session[PENDING_KEY] = {"project_id": project_id, "at": time.time()}
    await _get_messenger().send_buttons(
        sender,
        t("backlog_stop.confirm_ask", lang, project=project_id),
        [
            {"id": f"backlogstop_ok_{project_id}", "title": t("backlog_stop.yes", lang)},
            {"id": "backlogstop_no", "title": t("backlog_stop.no", lang)},
        ],
    )


def _is_valid_confirm(pending: object, project_id: str) -> bool:
    if not isinstance(pending, dict) or pending.get("project_id") != project_id:
        return False
    return time.time() - float(pending.get("at", 0)) <= CONFIRM_TTL_S


async def _request_stop(sender: str, project_id: str, lang: str) -> None:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(_CANCEL_URL, json={"project_id": project_id})
    except Exception as exc:  # noqa: BLE001 — servis erişilemezse kullanıcıya söylenir
        logger.warning("backlog_stop: istek başarısız — %s", exc)
        await _get_messenger().send_text(sender, t("backlog_stop.request_failed", lang, project=project_id))
        return
    await _get_messenger().send_text(sender, t("backlog.cancel_ok", lang, project=project_id))


async def _hp_backlog_stop_confirm(sender: str, suffix: str, session: dict) -> None:
    """backlogstop_ok_<pid> | backlogstop_no — durdurma onayının cevabı."""
    lang = session.get("lang", "tr")
    pending = session.pop(PENDING_KEY, None)
    if not suffix.startswith("ok_"):
        await _get_messenger().send_text(sender, t("backlog_stop.kept", lang))
        return
    project_id = suffix[len("ok_"):]
    if not _is_valid_confirm(pending, project_id):
        await _get_messenger().send_text(sender, t("backlog_stop.expired", lang, project=project_id))
        return
    await _request_stop(sender, project_id, lang)


PREFIX_HANDLERS: list[tuple[str, Callable]] = [
    ("backlogstop_", _hp_backlog_stop_confirm),
]
