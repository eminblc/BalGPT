"""Zamanlanmış görev `action_type` → handler kaydı (SRP + OCP).

Sorumluluk: Bir görevin `action_type` alanını çalıştırılacak işleme eşlemek.
Job yaşam döngüsü (APScheduler kaydı, durum güncelleme, agent run tracking):
`scheduler.py`.

IMP-1: Dispatch if/elif zinciri daha önce `scheduler.py` içinde
`_execute_task` (cron) ve `_execute_one_shot_task` (tek seferlik) fonksiyonlarında
birebir kopyalanmıştı; yeni bir action_type eklemek iki yeri birden değiştirmeyi
gerektiriyordu (OCP ihlali). Artık tek kaynak burasıdır.

OCP: Yeni action_type = yeni handler fonksiyonu + `_ACTION_REGISTRY`'ye bir satır.
Ne executor'lara ne de mevcut handler'lara dokunulur.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any

from ..i18n import t
from .owner_lang import owner_lang
from .scan_feature_gate import skip_when_suspended

logger = logging.getLogger(__name__)

# IMP-FEAT-5: _send_notification network'te takılırsa job'ı sonsuz bloke etmesin.
_NOTIFY_TIMEOUT_SECONDS = 30.0


def _int_or(value: Any, default: int) -> int:
    """Payload'daki sayısal alanı int'e çevirir; bozuksa varsayılana düşer."""
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def _scheduler():
    """`scheduler` modülünü çağrı anında çözer (bildirim/Bridge yardımcıları için).

    Geç çözüm iki nedenle şart: scheduler.py bu modülü import ettiğinden modül
    seviyesinde import döngü yaratır, ve modül niteliği çalışma anında okunduğu
    için testlerdeki `patch("backend.features.scheduler._send_notification")`
    görülmeye devam eder.

    `from . import scheduler` yerine `import_module`: birincisi paket niteliğini
    okur, ikincisi sys.modules'ı — tests/test_imports.py scheduler'ı sys.modules'dan
    silip yeniden import ettiğinde paket niteliği ikinci bir modül nesnesine kalıcı
    olarak sapar ve patch'in hedefiyle aynı nesne olmaz.
    """
    import importlib

    return importlib.import_module(f"{__package__}.scheduler")


async def _handle_send_message(message: str, payload: dict) -> None:
    await asyncio.wait_for(
        _scheduler()._send_notification(t("scheduler.task_reminder", await owner_lang(), message=message)),
        timeout=_NOTIFY_TIMEOUT_SECONDS,
    )


async def _handle_run_bridge(message: str, payload: dict) -> None:
    await _scheduler()._run_bridge_query(message, silent=True)


async def _handle_run_scan(message: str, payload: dict) -> None:
    # Agent run tracking ScanRunner.run() içinde yapılır — burada duplicate etme
    from .scan_pipeline.runner import ScanRunner

    await ScanRunner().run(
        payload.get("scan_type", "security"),
        payload.get("project_id", ""),
        payload.get("dry_run", False),
    )


async def _handle_run_scanner(message: str, payload: dict) -> None:
    from .scan_pipeline.scanner_agent import ScannerAgent

    await ScannerAgent().run(
        payload.get("scan_type", "security"),
        payload.get("project_id", ""),
        payload.get("auto_review", True),
        payload.get("dry_run", False),
    )


async def _handle_run_backlog_executor(message: str, payload: dict) -> None:
    from .backlog_executor.runner import BacklogExecutorAgent

    await BacklogExecutorAgent().run(
        payload.get("project_id", ""),
        payload.get("prefix", ""),
        _int_or(payload.get("max_items", 3), 3),
        _int_or(payload.get("parallel", 2), 2),
        payload.get("dry_run", False),
        payload.get("model"),
        payload.get("backlog_path"),
        payload.get("effort"),
        bool(payload.get("thinking", False)),
        # EXEC-AUTO-CONTINUE-1: payload'da yoksa None → BACKLOG_AUTO_CONTINUE_MAX ayarı.
        payload.get("auto_continue"),
        # EXEC-ENGINE-PLUGGABLE-001 / EXEC-ITEM-MODEL-1: yalnız payload taşıyorsa geçer
        # (eski görevlerin çağrısı bugünküyle aynı kalır).
        **{key: payload[key] for key in ("engine", "force_model", "force_effort", "analyze_comments") if payload.get(key)},
    )


# OCP: Yeni action_type = yeni handler + bu dict'e kayıt. Executor'lara dokunma.
_ActionHandler = Callable[[str, dict], Coroutine[Any, Any, None]]

_ACTION_REGISTRY: dict[str, _ActionHandler] = {
    "send_message":         _handle_send_message,
    "run_bridge":           _handle_run_bridge,
    "run_scan":             skip_when_suspended(_handle_run_scan),     # SCAN-SUSPEND-1
    "run_scanner":          skip_when_suspended(_handle_run_scanner),
    "run_backlog_executor": _handle_run_backlog_executor,
}


async def dispatch_action(action_type: str, message: str, payload: dict) -> None:
    """`action_type`'a kayıtlı handler'ı çalıştırır.

    Bilinmeyen action_type yalnızca loglanır ve görev başarılı sayılır — eski
    if/elif zincirinin davranışı da buydu (hiçbir dal eşleşmezse sessizce geçilir).
    """
    handler = _ACTION_REGISTRY.get(action_type)
    if handler is None:
        logger.warning("Bilinmeyen action_type, atlanıyor: %s", action_type)
        return
    await handler(message, payload)
