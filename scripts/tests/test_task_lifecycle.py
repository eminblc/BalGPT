"""`cancel_and_wait` ve onu kullanan arka plan servislerinin durdurma sözleşmesi (Sonar S7497).

Durdurma sırasında bekleyen görevin kendisi iptal edilirse (uygulama kapanırken lifespan iptali)
bu iptal yutulmamalı; alt görevin kendi iptali ise sessizce tamamlanmalı.
"""
from __future__ import annotations

import asyncio

import pytest

from backend.task_lifecycle import cancel_and_wait


async def _stubborn() -> None:
    """İptali bir süre geciktiren alt görev — durdurucunun bekleme anını genişletir."""
    try:
        await asyncio.sleep(10)
    except asyncio.CancelledError:
        await asyncio.sleep(0.2)
        raise


async def _ignores_cancel_then_fails() -> None:
    try:
        await asyncio.sleep(10)
    except asyncio.CancelledError:
        raise RuntimeError("temizlikte hata")


async def test_child_cancellation_is_absorbed():
    child = asyncio.create_task(asyncio.sleep(10))
    await asyncio.sleep(0)
    await cancel_and_wait(child)
    assert child.cancelled()


async def test_none_and_done_tasks_are_noops():
    await cancel_and_wait(None)
    done = asyncio.create_task(asyncio.sleep(0))
    await done
    await cancel_and_wait(done)


async def test_child_error_reaches_caller():
    child = asyncio.create_task(_ignores_cancel_then_fails())
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="temizlikte hata"):
        await cancel_and_wait(child)


def _services():
    from backend.features.remote_cc.service import RemoteCcGateService
    from backend.services.bridge_monitor import BridgeMonitor
    from backend.services.db_retention import DbRetentionService
    from backend.services.model_catalog_refresher import ModelCatalogRefresher

    async def _notify(_text: str) -> None:
        return None

    return [
        (BridgeMonitor("http://127.0.0.1:1", _notify), "_task", "stop"),
        (DbRetentionService(30, 24), "_task", "stop"),
        (ModelCatalogRefresher(_notify, 3600), "_task", "stop"),
        (RemoteCcGateService(), "_idle_task", "stop_idle_watcher"),
    ]


@pytest.mark.parametrize("index", range(4))
async def test_stopper_own_cancellation_is_not_swallowed(index):
    service, attr, stop_name = _services()[index]
    child = asyncio.create_task(_stubborn())
    await asyncio.sleep(0)
    setattr(service, attr, child)

    stopper = asyncio.create_task(getattr(service, stop_name)())
    await asyncio.sleep(0.05)  # durdurucu alt görevi bekliyor
    stopper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopper
    await asyncio.wait({child})


# ── Ateşle-unut görevler (Sonar S7502) ──────────────────────────────────

async def test_background_task_is_held_until_done():
    from backend.task_lifecycle import BackgroundTaskSet

    tasks = BackgroundTaskSet()
    gate = asyncio.Event()

    async def job() -> str:
        await gate.wait()
        return "bitti"

    task = tasks.spawn(job())
    assert task in tasks and len(tasks) == 1
    gate.set()
    assert await task == "bitti"
    await asyncio.sleep(0)
    assert task not in tasks and len(tasks) == 0


def test_backend_has_no_unreferenced_create_task():
    """`asyncio.create_task(...)` dönüşü atılan ifade deyimi kalmamalı."""
    import ast
    from pathlib import Path

    from tests._backend_sources import tracked_backend_sources

    backend = Path(__file__).resolve().parent.parent / "backend"
    hits = []
    for path in tracked_backend_sources(backend=backend):
        rel = path.relative_to(backend).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                fn = node.value.func
                if isinstance(fn, ast.Attribute) and fn.attr in {"create_task", "ensure_future"}:
                    hits.append(f"{rel}:{node.lineno}")
    assert hits == []
