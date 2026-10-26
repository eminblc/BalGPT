"""EXEC-ITEM-MODEL-1 — "engelli" madde sonucu (başarısızlık değil).

Ajan maddenin ön koşulunun / tetikleyicisinin sağlanmadığını görürse işi yapmaz ve son
satıra `STATUS: blocked — <neden>` yazar (istem bunu söyler — `runner._build_prompt`).
Executor bu sonucu başarısızlıktan ayırır:

  * madde `[~]` → `[ ]` döner, deneme sayacı (`N/3 başarısız`) ARTMAZ (`revert_to_pending`),
  * neden projenin `EXECUTORS_COMMENTS.md`'sine `- [<ID>] ENGELLİ: <neden>` olarak eklenir
    (ajanın notlarıyla aynı yazım yolu: `_queue.append_comments`),
  * ilerleme dosyasına `blocked` sayacı + `blocked_items` kaydı yazılır; madde koşu sonunda
    `skipped` sayısına dahildir,
  * koşu durmaz; otomatik devam zinciri maddeyi "denenip bitmeyen" sayar ve aynı zincirde
    yeniden seçmez (`_auto_continue.py`, dağıtılıp açık kalan madde dışlanır).
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from ._formats import BacklogItem
from ._progress import ProgressStore
from ._queue import append_comments
from .parser import BacklogParser

logger = logging.getLogger(__name__)

BLOCKED_COMMENT_LABEL = "ENGELLİ"


def blocked_comment(item_id: str, reason: str) -> str:
    one_line = " ".join((reason or "").split()) or "neden belirtilmedi"
    return f"- [{item_id}] {BLOCKED_COMMENT_LABEL}: {one_line}"


class BlockedItemRecorder:
    """Engelli maddeyi kaydet: sayaçsız `[ ]`, not, ilerleme."""

    async def record(
        self,
        item: BacklogItem,
        reason: str,
        *,
        backlog_path: Path,
        parser: BacklogParser,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
        comments_path: Path | None,
    ) -> None:
        item_id = item["item_id"]
        async with file_lock:
            parser.revert_to_pending(backlog_path, item_id)
            if comments_path is not None:
                try:
                    append_comments(comments_path, blocked_comment(item_id, reason))
                except OSError as exc:
                    logger.warning("Engelli madde notu yazılamadı (%s): %s", comments_path, exc)

        def _apply(data: dict) -> None:
            data["blocked"] = data.get("blocked", 0) + 1
            data.setdefault("blocked_items", []).append({"item": item_id, "reason": reason})
            data["in_progress"] = [i for i in data.get("in_progress", []) if i != item_id]

        await progress.mutate(_apply)
        logger.warning("Backlog: %s engelli (sayaç artmadı, bu zincirde yeniden seçilmez) — %s", item_id, reason)
