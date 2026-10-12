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


def test_mutate_applies_function_and_flushes(tmp_path):
    """EXEC-WT-1: worktree listeleri (merged / pending_merge / merge_failed) mutate ile taşınır."""
    path = tmp_path / "p.json"
    store = ProgressStore(path, {"pending_merge": ["A-1"], "merged": []})

    def _move(data: dict) -> None:
        data["pending_merge"].remove("A-1")
        data["merged"].append("A-1")

    async def go():
        await store.mutate(_move)
        assert _read(path) == {"pending_merge": [], "merged": ["A-1"]}
        assert store.snapshot()["merged"] == ["A-1"]

    asyncio.run(go())


async def test_reopen_keeps_existing_content_and_adds_fields(tmp_path):
    """EXEC-AUTO-CONTINUE-1: kapanmış koşunun kaydına alan eklenir, içerik korunur."""
    path = tmp_path / "progress.json"
    await ProgressStore(path, {"run_id": "r1", "completed": 2, "status": "completed"}).update()

    store = ProgressStore.reopen(path)
    assert store is not None
    await store.update(chain={"stop": "no_items"})

    assert json.loads(path.read_text(encoding="utf-8")) == {
        "run_id": "r1", "completed": 2, "status": "completed", "chain": {"stop": "no_items"},
    }


def test_reopen_returns_none_for_missing_or_broken_file(tmp_path):
    assert ProgressStore.reopen(tmp_path / "yok.json") is None
    broken = tmp_path / "bozuk.json"
    broken.write_text("{yarım", encoding="utf-8")
    assert ProgressStore.reopen(broken) is None
    not_a_dict = tmp_path / "liste.json"
    not_a_dict.write_text("[1, 2]", encoding="utf-8")
    assert ProgressStore.reopen(not_a_dict) is None
