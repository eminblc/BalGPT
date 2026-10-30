"""EXEC-POSTRUN-STATE-1 — koşu sonrası adımlar sürerken ilerleme dosyası "running" kalır (SRP).

Zincir bittiğinde ilerleme dosyası `completed`/`cancelled`/`failed` yazılır; ama ardından not analizi
(EXEC-POSTRUN-NOTES-1, dakikalar sürebilir) ve kapanış (EXEC-CLOSING-1) ana klonda çalışır. O arada dosya
"bitti" dediği için dışarıdaki okuyucular (`/internal/backlog/status`, status panel executor kartı ve kilidi,
`scripts/ops/executor-state.sh`) executor'ı boşta sanıyor ve ana klona dokunabiliyordu (2026-10-30'da
analiz sürerken eşitleme koştu). Bu modül koşu sonrası penceresinde dosyayı `status: running` +
`post_run: <adım>` yapar, bitince asıl sonucu geri yazar.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

PREV_KEY = "post_run_prev_status"
PHASE_KEY = "post_run"


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        return None


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def enter_post_run(path: Path, phase: str) -> None:
    """Dosyayı koşu sonrası adımına al; asıl sonucu sakla. Hiçbir hata koşuyu düşürmez."""
    data = _read(path)
    if data is None:
        return
    try:
        if PREV_KEY not in data:
            data[PREV_KEY] = data.get("status")
        data["status"] = "running"
        data[PHASE_KEY] = phase
        _write(path, data)
    except OSError:
        logger.warning("EXEC-POSTRUN-STATE: ilerleme dosyası yazılamadı (%s)", path)


def leave_post_run(path: Path) -> None:
    """Asıl sonucu geri yaz, koşu sonrası alanlarını kaldır."""
    data = _read(path)
    if data is None or PREV_KEY not in data:
        return
    try:
        data["status"] = data.pop(PREV_KEY) or "completed"
        data.pop(PHASE_KEY, None)
        _write(path, data)
    except OSError:
        logger.warning("EXEC-POSTRUN-STATE: ilerleme dosyası geri yazılamadı (%s)", path)
