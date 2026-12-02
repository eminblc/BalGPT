"""EXEC-TOKEN-RECORD-1 — task_token_usage deneme ölçümü.

Kapsam: satır kurucu (ana satır + alt ajan artığı), sonuç etiketi, şema göçü (eski tablo
yeni kolonları alır), repo'nun ek kolonları yazması ve worktree koşusunda başarısız denemenin
de satır yazması.
"""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from backend.features.backlog_executor._failures import (
    BridgeOutcome,
    FailureCause,
    FailureKind,
    FailureVerdict,
)
from backend.features.backlog_executor._token_record import (
    TASK_TYPE_ITEM,
    TASK_TYPE_SUBAGENT,
    AttemptInfo,
    TokenRowBuilder,
    TokenUsageRecorder,
    outcome_label,
)
from tests.test_backlog_executor_worktree import (  # noqa: F401 — fixture'lar da içe aktarılır
    _make_repo,
    _ok,
    _reset_runtime_state,
    _run,
    env,
)

_USAGE = {"input_tokens": 10, "output_tokens": 200, "cache_read_input_tokens": 50_000, "cache_creation_input_tokens": 4_000}


def _payload(**extra) -> dict:
    data = {
        "answer": "tamam\nSTATUS: ok",
        "model_id": "claude-opus-5-5",
        "usage": dict(_USAGE),
        "usage_stats": {"cost_usd": 1.25, "num_turns": 14, "ctx_first": 30_000, "ctx_last": 61_000},
    }
    data.update(extra)
    return data


class TestRowBuilder:

    def test_main_row_carries_attempt_measurements(self):
        info = AttemptInfo("A-1", "run-1", attempt=2, outcome="ok", started_at=1.0, finished_at=9.0)
        rows = TokenRowBuilder().rows(info, _payload(context_flags="minimal"))
        assert len(rows) == 1
        row = rows[0]
        assert row["task_type"] == TASK_TYPE_ITEM and row["task_id"] == "A-1" and row["run_id"] == "run-1"
        assert (row["input_tokens"], row["output_tokens"], row["cache_read"], row["cache_write"]) == (10, 200, 50_000, 4_000)
        assert (row["attempt"], row["outcome"], row["num_turns"]) == (2, "ok", 14)
        assert (row["ctx_first"], row["ctx_last"], row["cost_usd"]) == (30_000, 61_000, 1.25)
        assert (row["started_at"], row["finished_at"], row["context_flags"]) == (1.0, 9.0, "minimal")

    def test_subagent_residual_goes_to_own_row(self):
        model_usage = {
            "claude-opus-5-5": {"inputTokens": 10, "outputTokens": 260, "cacheReadInputTokens": 50_000, "cacheCreationInputTokens": 4_000},
            "claude-sonnet-5-5": {"inputTokens": 7, "outputTokens": 900, "cacheReadInputTokens": 80_000, "cacheCreationInputTokens": 9_000},
        }
        stats = {**_payload()["usage_stats"], "model_usage": model_usage}
        rows = TokenRowBuilder().rows(AttemptInfo("A-1", "run-1"), _payload(usage_stats=stats))
        main, *subs = rows
        assert main["task_type"] == TASK_TYPE_ITEM
        by_model = {r["model_id"]: r for r in subs}
        assert set(by_model) == {"claude-opus-5-5", "claude-sonnet-5-5"}
        # Ana modelin kalanı: yalnız çıktı farkı (alt ajan aynı modelde 60 çıktı yazmış).
        opus = by_model["claude-opus-5-5"]
        assert (opus["input_tokens"], opus["output_tokens"], opus["cache_read"], opus["cache_write"]) == (0, 60, 0, 0)
        sonnet = by_model["claude-sonnet-5-5"]
        assert sonnet["task_type"] == TASK_TYPE_SUBAGENT and sonnet["cache_read"] == 80_000
        assert sonnet["cost_usd"] is None  # maliyet ana satırda (oturum toplamı)

    def test_no_residual_no_subagent_row(self):
        model_usage = {"claude-opus-5-5": {"inputTokens": 10, "outputTokens": 200, "cacheReadInputTokens": 50_000, "cacheCreationInputTokens": 4_000}}
        stats = {**_payload()["usage_stats"], "model_usage": model_usage}
        assert len(TokenRowBuilder().rows(AttemptInfo("A-1", "r"), _payload(usage_stats=stats))) == 1

    def test_failed_attempt_without_usage_still_writes_row(self):
        rows = TokenRowBuilder().rows(AttemptInfo("A-1", "r", outcome="failed:item"), {})
        assert len(rows) == 1 and rows[0]["outcome"] == "failed:item"
        assert rows[0]["input_tokens"] == 0 and rows[0]["model_id"] == "(unknown)"

    def test_ok_without_usage_writes_nothing(self):
        """Eski Bridge / kuru koşu: eski davranış — satır yok."""
        assert TokenRowBuilder().rows(AttemptInfo("A-1", "r"), {"answer": "x"}) == []


class TestOutcomeLabel:

    @pytest.mark.parametrize("outcome, label", [
        (BridgeOutcome(), "ok"),
        (BridgeOutcome.failed(FailureVerdict(FailureKind.BLOCKED, "ön koşul")), "blocked"),
        (BridgeOutcome.failed(FailureVerdict(FailureKind.ITEM, "x")), "failed:item"),
        (BridgeOutcome.failed(FailureVerdict(FailureKind.RUN, "x", FailureCause.QUOTA)), "failed:run:quota"),
    ])
    def test_labels(self, outcome, label):
        assert outcome_label(outcome) == label


class TestRecorder:

    async def test_writer_error_is_swallowed(self):
        async def boom(**_row):
            raise RuntimeError("db kilitli")
        await TokenUsageRecorder(writer=boom).record(AttemptInfo("A-1", "r"), _payload())  # istisna yok


@pytest.fixture
def tmp_db(tmp_path):
    db_file = tmp_path / "tokens.db"
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        yield db_file


def _with_db(db_file: Path, coro):
    with patch("backend.store._connection._resolve_db_path", return_value=db_file):
        return asyncio.run(coro)


class TestSchema:

    def test_old_table_gets_new_columns(self, tmp_db):
        con = sqlite3.connect(tmp_db)
        con.executescript(
            "CREATE TABLE task_token_usage (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, task_type TEXT NOT NULL,"
            " run_id TEXT, model_id TEXT NOT NULL DEFAULT '', model_name TEXT NOT NULL DEFAULT '',"
            " backend TEXT NOT NULL DEFAULT '', input_tokens INTEGER NOT NULL DEFAULT 0,"
            " output_tokens INTEGER NOT NULL DEFAULT 0, cache_read INTEGER NOT NULL DEFAULT 0,"
            " cache_write INTEGER NOT NULL DEFAULT 0, started_at REAL, finished_at REAL, created_at REAL NOT NULL);"
            "INSERT INTO task_token_usage (id, task_id, task_type, created_at) VALUES ('eski', 'X-1', 'backlog_item', 1);"
        )
        con.commit()
        con.close()
        with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
            from backend.store import sqlite_store
            sqlite_store.init_db()
            sqlite_store.init_db_migrations()
            sqlite_store.init_db_migrations()  # idempotent
        con = sqlite3.connect(tmp_db)
        cols = {r[1] for r in con.execute("PRAGMA table_info(task_token_usage)")}
        old = con.execute("SELECT attempt, outcome, cost_usd FROM task_token_usage WHERE id='eski'").fetchone()
        con.close()
        assert {"attempt", "outcome", "num_turns", "ctx_first", "ctx_last", "cost_usd", "context_flags"} <= cols
        assert old == (None, None, None)

    def test_repo_writes_extra_columns_and_rejects_unknown(self, tmp_db):
        from backend.store import sqlite_store
        from backend.store.repositories.token_stat_repo import record_task_usage

        with patch("backend.store._connection._resolve_db_path", return_value=tmp_db):
            sqlite_store.init_db()
        _with_db(tmp_db, record_task_usage(
            "A-1", "backlog_item", "m", "m", "bridge", 1, 2, run_id="r",
            attempt=3, outcome="failed:item", num_turns=7, ctx_first=10, ctx_last=20, cost_usd=0.5,
            context_flags="minimal",
        ))
        con = sqlite3.connect(tmp_db)
        row = con.execute(
            "SELECT attempt, outcome, num_turns, ctx_first, ctx_last, cost_usd, context_flags FROM task_token_usage"
        ).fetchone()
        con.close()
        assert row == (3, "failed:item", 7, 10, 20, 0.5, "minimal")
        with pytest.raises(ValueError):
            _with_db(tmp_db, record_task_usage("A-1", "backlog_item", "m", "m", "bridge", 1, 2, bogus=1))


class _UsageBridge:
    """Her çağrıya usage dönen sahte Bridge; `fail` kümesindeki madde STATUS: failed der."""

    def __init__(self, fail: set[str]):
        self.fail = fail

    def client(self, *_args, **_kwargs):
        bridge = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url, json=None, headers=None):
                item_id = json["session_id"].removeprefix("executor_")
                answer = "olmadı, test kırmızı kaldı burada\nSTATUS: failed" if item_id in bridge.fail else _ok(item_id)
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = {**_payload(), "answer": answer, "session_id": json["session_id"]}
                return resp

        return _Client()


class TestWorktreeAttempts:

    async def test_failed_attempt_writes_row(self, env):
        from backend.features.backlog_executor.runner import BacklogExecutorAgent

        rows: list[dict] = []

        async def writer(**row):
            rows.append(row)

        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-1] ikinci\n")
        with patch.object(BacklogExecutorAgent, "_token_recorder", TokenUsageRecorder(writer=writer)):
            await _run(env, repo, _UsageBridge(fail={"B-1"}), parallel=2)

        by_item = {r["task_id"]: r for r in rows if r["task_type"] == TASK_TYPE_ITEM}
        assert set(by_item) == {"A-1", "B-1"}
        assert by_item["A-1"]["outcome"] == "ok" and by_item["A-1"]["attempt"] == 1
        assert by_item["B-1"]["outcome"] == "failed:item"
        assert by_item["B-1"]["cache_read"] == 50_000 and by_item["B-1"]["num_turns"] == 14
        assert all(r["started_at"] and r["finished_at"] >= r["started_at"] for r in by_item.values())
