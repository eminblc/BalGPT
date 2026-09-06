"""ProgressStore — DASH-2 `in_progress` takibi (item_started / bump finished_item)."""
from __future__ import annotations

import asyncio
import json

from backend.features.backlog_executor._progress import ProgressStore


def _read(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_item_started_and_bump_finished_item(tmp_path):
    path = tmp_path / "backlog_progress_x.json"
    store = ProgressStore(path, {"completed": 0, "failed": 0, "in_progress": []})

    async def go():
        await store.item_started("AUDIT-1")
        await store.item_started("AUDIT-2")
        await store.item_started("AUDIT-1")          # idempotent
        assert _read(path)["in_progress"] == ["AUDIT-1", "AUDIT-2"]
        await store.bump("completed", finished_item="AUDIT-1")
        data = _read(path)
        assert data["completed"] == 1 and data["in_progress"] == ["AUDIT-2"]
        await store.bump("failed", finished_item="AUDIT-2", error="x")
        data = _read(path)
        assert data["failed"] == 1 and data["in_progress"] == [] and data["error"] == "x"
        await store.bump("skipped")                   # finished_item olmadan eski davranış
        assert _read(path)["skipped"] == 1

    asyncio.run(go())


def test_bump_without_in_progress_key_is_safe(tmp_path):
    path = tmp_path / "p.json"
    store = ProgressStore(path, {"completed": 0})

    async def go():
        await store.bump("completed", finished_item="X")
        assert _read(path) == {"completed": 1, "in_progress": []}

    asyncio.run(go())
