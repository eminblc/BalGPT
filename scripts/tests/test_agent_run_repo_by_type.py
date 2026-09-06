"""agent_run_repo — tip bazlı listeleme/sayım (DASH-2, /backlog-history kaynağı)."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest


@pytest.fixture
def tmp_db(tmp_path):
    db_file = tmp_path / "test_by_type.db"
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        from backend.store import sqlite_store
        sqlite_store.init_db()
        yield db_file


def _with_db(tmp_db, coro):
    with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
        return asyncio.run(coro)


def _seed(tmp_db):
    from backend.store.repositories.agent_run_repo import agent_run_create, agent_run_update_status
    from backend.store.repositories.project_repo import project_create

    async def go():
        # agent_runs.project_id → projects(id) FK: önce projeler var olmalı
        for name in ("proj-a", "rcc"):
            await project_create(name=name, path=f"/tmp/{name}")
        ids = []
        for i, (atype, pid) in enumerate([
            ("backlog_executor", "proj-a"),
            ("scheduler_cron", None),
            ("backlog_executor", "rcc"),
            ("backlog_executor", "proj-a"),
        ]):
            rid = await agent_run_create(atype, f"s{i}", project_id=pid, metadata={"i": i})
            if i != 3:  # sonuncusu kuyrukta kalsın (started_at yok)
                await agent_run_update_status(rid, "running")
                await asyncio.sleep(0.01)
            ids.append(rid)
        return ids
    return _with_db(tmp_db, go())


def test_list_by_type_filters_and_orders_newest_first(tmp_db):
    from backend.store.repositories.agent_run_repo import agent_run_list_by_type

    ids = _seed(tmp_db)
    rows = _with_db(tmp_db, agent_run_list_by_type("backlog_executor"))
    assert [r["id"] for r in rows] == [ids[3], ids[2], ids[0]]
    assert all(r["agent_type"] == "backlog_executor" for r in rows)
    assert rows[0]["metadata"] == '{"i": 3}'


def test_list_by_type_project_filter_limit_offset(tmp_db):
    from backend.store.repositories.agent_run_repo import agent_run_list_by_type

    ids = _seed(tmp_db)
    rows = _with_db(tmp_db, agent_run_list_by_type("backlog_executor", project_id="proj-a", limit=1))
    assert [r["id"] for r in rows] == [ids[3]]
    rows = _with_db(tmp_db, agent_run_list_by_type("backlog_executor", project_id="proj-a", limit=1, offset=1))
    assert [r["id"] for r in rows] == [ids[0]]


def test_count_by_type(tmp_db):
    from backend.store.repositories.agent_run_repo import agent_run_count_by_type

    _seed(tmp_db)
    assert _with_db(tmp_db, agent_run_count_by_type("backlog_executor")) == 3
    assert _with_db(tmp_db, agent_run_count_by_type("backlog_executor", project_id="rcc")) == 1
    assert _with_db(tmp_db, agent_run_count_by_type("nope")) == 0


def test_token_totals_by_run_ids(tmp_db):
    from backend.store.repositories.token_stat_repo import get_totals_by_run_ids, record_task_usage

    async def go():
        for item, run, inp, out in [("A-1", "run-x", 100, 10), ("A-2", "run-x", 200, 20), ("B-1", "run-y", 5, 5)]:
            await record_task_usage(item, "backlog_item", "m", "m", "anthropic", inp, out, run_id=run)
        return await get_totals_by_run_ids(["run-x", "run-y", "run-x", "yok"])

    totals = _with_db(tmp_db, go())
    assert totals["run-x"]["input_tokens"] == 300 and totals["run-x"]["output_tokens"] == 30
    assert totals["run-x"]["calls"] == 2 and totals["run-y"]["input_tokens"] == 5
    assert "yok" not in totals
    assert _with_db(tmp_db, get_totals_by_run_ids([])) == {}
