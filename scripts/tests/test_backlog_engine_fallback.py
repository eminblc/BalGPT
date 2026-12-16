"""EXEC-ENGINE-FALLBACK-001 — ana motor kotaya / kimlik hatasına takılınca yedek motor.

Sahte Bridge iki motoru taklit eder: `/engine/query` (ana motor codex) ve `/query`
(yedek claude-code). Gerçek motor çalışmaz.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from backend.features.backlog_executor._failures import (
    BridgeOutcome,
    FailureCause,
    FailureKind,
    FailureVerdict,
    RunAbort,
)
from backend.features.backlog_executor.engines import (
    EngineDispatcher,
    EngineSelection,
    EngineSelectionResolver,
    FallbackGate,
    ProjectEngineConfig,
    get_engine_catalog,
)
from tests.test_backlog_engines import (  # noqa: F401 — fixture'lar da içe aktarılır
    _OK,
    FakeBridge,
    _git,
    _reset_runtime_state,
    _run,
    env,
)

_FALLBACK_META = {"executor_engine": {"engine": "codex", "fallbackEngine": "claude-code", "fallbackModel": "opus5"}}


def _sel(engine_id: str, model: str = "") -> EngineSelection:
    return EngineSelection(get_engine_catalog().require(engine_id), model)


def _verdict(cause: FailureCause) -> FailureVerdict:
    return FailureVerdict(FailureKind.RUN, f"x {cause.value}", cause)


# ─────────────────────────────────────────────────────────────────────────────
# Plan
# ─────────────────────────────────────────────────────────────────────────────

class TestPlan:

    def _plan(self, cfg: ProjectEngineConfig, **kw):
        return EngineSelectionResolver(get_engine_catalog()).plan(
            cfg, kw.get("engine"), kw.get("model"), kw.get("effort"), kw.get("thinking", False),
        )

    def test_off_by_default(self):
        assert self._plan(ProjectEngineConfig()).fallback is None
        assert self._plan(ProjectEngineConfig(engine="codex")).fallback is None

    def test_fallback_selection_resolves_its_own_model_and_effort(self):
        plan = self._plan(
            ProjectEngineConfig(engine="cursor-agent", fallback_engine="antigravity", fallback_model="flash38high"),
            effort="max", thinking=True,
        )
        assert plan.primary.engine_id == "cursor-agent" and plan.primary.effort == ""   # cursor max'ı tanımıyor
        assert (plan.fallback.engine_id, plan.fallback.model, plan.fallback.effort) == (
            "antigravity", "gemini-3.8-flash-high", "max",
        )

    def test_unknown_or_same_fallback_is_ignored_not_fatal(self):
        assert self._plan(ProjectEngineConfig(engine="codex", fallback_engine="nope")).fallback is None
        assert self._plan(ProjectEngineConfig(engine="codex", fallback_engine="codex")).fallback is None
        # Koşu parametresi ana motoru yedekle aynı yaparsa yedek kapanır.
        assert self._plan(ProjectEngineConfig(fallback_engine="codex"), engine="codex").fallback is None


# ─────────────────────────────────────────────────────────────────────────────
# FallbackGate (birim)
# ─────────────────────────────────────────────────────────────────────────────

class _Inner:
    def __init__(self, retry: bool = False):
        self.retry = retry
        self.calls = []

    async def wait_until_open(self):
        self.calls.append("wait")

    async def should_retry(self, verdict, subject):
        self.calls.append(("should_retry", verdict.cause if verdict else None, subject))
        return self.retry

    async def guard(self, subject, attempt, before_retry=None):  # pragma: no cover — kullanılmaz
        raise AssertionError("FallbackGate kendi guard döngüsünü kullanmalı")


def _gate(inner=None, listeners=(), abort=None):
    dispatcher = EngineDispatcher(_sel("codex", "gpt-5"), lambda *_: None)
    gate = FallbackGate(
        inner=inner or _Inner(), dispatcher=dispatcher, fallback=_sel("claude-code", "claude-opus-5"),
        abort=abort or RunAbort(), listeners=listeners,
    )
    return gate, dispatcher


class TestFallbackGate:

    @pytest.mark.parametrize("cause", [FailureCause.QUOTA, FailureCause.AUTH])
    async def test_quota_or_auth_from_primary_switches_once_and_retries(self, cause):
        events = []

        async def listener(switch):
            events.append(switch)

        inner = _Inner()
        gate, dispatcher = _gate(inner, (listener,))
        dispatcher._served_by.update({"A-1": "codex", "B-2": "codex"})

        assert await gate.should_retry(_verdict(cause), "A-1") is True
        assert dispatcher.current.engine_id == "claude-code"
        # Eşzamanlı ikinci işçi de ana motordan hata aldı: yeniden dener, ikinci bildirim yok.
        assert await gate.should_retry(_verdict(cause), "B-2") is True
        assert len(events) == 1 and len(gate.switches) == 1
        assert (events[0].from_engine, events[0].to.engine_id, events[0].cause, events[0].subject) == (
            "codex", "claude-code", cause, "A-1",
        )
        assert inner.calls == []   # bugünkü kapıya (kota beklemesi / iptal) hiç gitmedi

    async def test_failure_from_fallback_goes_to_todays_gate(self):
        inner = _Inner(retry=False)
        gate, dispatcher = _gate(inner)
        dispatcher.switch_to(_sel("claude-code"))
        dispatcher._served_by["A-1"] = "claude-code"
        assert await gate.should_retry(_verdict(FailureCause.QUOTA), "A-1") is False
        assert inner.calls == [("should_retry", FailureCause.QUOTA, "A-1")]

    @pytest.mark.parametrize("cause", [
        FailureCause.BRIDGE_ERROR, FailureCause.TIMEOUT, FailureCause.ENGINE_UNAVAILABLE, FailureCause.UNREACHABLE,
    ])
    async def test_other_causes_are_not_fallback_triggers(self, cause):
        inner = _Inner(retry=True)
        gate, dispatcher = _gate(inner)
        dispatcher._served_by["A-1"] = "codex"
        assert await gate.should_retry(_verdict(cause), "A-1") is True   # içteki kapının kararı
        assert dispatcher.current.engine_id == "codex"
        assert inner.calls == [("should_retry", cause, "A-1")]

    async def test_item_failures_and_aborted_runs_do_not_switch(self):
        abort = RunAbort()
        abort.trigger("başka işçi kimlik hatası")
        gate, dispatcher = _gate(_Inner(), abort=abort)
        dispatcher._served_by["A-1"] = "codex"
        assert await gate.should_retry(_verdict(FailureCause.QUOTA), "A-1") is False
        gate2, d2 = _gate(_Inner())
        assert await gate2.should_retry(FailureVerdict(FailureKind.ITEM, "STATUS: failed"), "A-1") is False
        assert d2.current.engine_id == "codex"

    async def test_guard_retries_on_fallback(self):
        gate, dispatcher = _gate()
        outcomes = [
            BridgeOutcome.failed(_verdict(FailureCause.QUOTA)),
            BridgeOutcome(payload={}, answer=_OK, status_ok=True),
        ]
        seen = []

        async def attempt():
            seen.append(dispatcher.current.engine_id)
            dispatcher._served_by["M-1"] = dispatcher.current.engine_id
            return outcomes[len(seen) - 1]

        settled = AsyncMock()
        outcome = await gate.guard("M-1", attempt, before_retry=settled)
        assert outcome.ok and seen == ["codex", "claude-code"]
        settled.assert_awaited_once()

    async def test_listener_failure_does_not_break_switch(self):
        async def broken(_switch):
            raise RuntimeError("telegram yok")

        gate, dispatcher = _gate(listeners=(broken,))
        dispatcher._served_by["A-1"] = "codex"
        assert await gate.should_retry(_verdict(FailureCause.AUTH), "A-1") is True
        assert dispatcher.current.engine_id == "claude-code"


# ─────────────────────────────────────────────────────────────────────────────
# Runner entegrasyonu
# ─────────────────────────────────────────────────────────────────────────────

def _quota_on_primary(status: int = 503, kind: str = "quota"):
    def handler(url, body):
        if url.endswith("/engine/query"):
            return status, {"error": f"engine_{kind}: x", "engine": body["engine"], "engine_error": kind,
                            "cli_tail": "You've hit your usage limit"}
        return 200, {"answer": _OK, "session_id": body["session_id"]}
    return handler


def _two_items(env) -> None:
    (env.root / "BACKLOG.md").write_text(
        "## 🟠 Yüksek\n- [ ] [A-1] bir\n- [ ] [B-2] iki\n", encoding="utf-8",
    )


class TestRunnerFallback:

    @pytest.mark.parametrize(("status", "kind"), [(503, "quota"), (401, "auth")])
    async def test_switches_to_fallback_and_finishes(self, env, _no_real_messenger_sends, status, kind):
        _two_items(env)
        bridge = FakeBridge(_quota_on_primary(status, kind))
        result = await _run(env, bridge, metadata=_FALLBACK_META, parallel=1, effort="high", thinking=True)

        assert (result["completed"], result["failed"], result["skipped"]) == (2, 0, 0)
        assert not result["fault"]
        backlog = (env.root / "BACKLOG.md").read_text(encoding="utf-8")
        assert "[x] [A-1]" in backlog and "[x] [B-2]" in backlog and "başarısız)" not in backlog
        urls = [u.rsplit("/", 1)[-1] if not u.endswith("/engine/query") else "engine/query" for u, _ in bridge.calls]
        # A-1 ana motorda (codex) takıldı → yedekte baştan; B-2 doğrudan yedekte.
        assert urls == ["engine/query", "query", "query"]
        a1_retry = bridge.calls[1][1]
        assert a1_retry["session_id"] == "executor_A-1"
        assert a1_retry["model"] == "claude-opus-5"                       # fallbackModel: opus5
        assert a1_retry["effort"] == "high" and a1_retry["thinking"] is True
        assert not a1_retry["message"].startswith("İŞE BAŞLAMADAN")      # Claude: önsöz yok

        progress = json.loads(env.progress.read_text())
        assert progress["engine"] == "claude-code"
        assert progress["fallback_engine"] == "claude-code"
        [switch] = progress["engine_switches"]
        assert (switch["from"], switch["to"], switch["cause"], switch["item"]) == ("codex", "claude-code", kind, "A-1")

        texts = [c.args[1] for c in _no_real_messenger_sends.send_text.await_args_list]
        assert any("yedek motorla sürüyor" in t and "codex" in t for t in texts)
        assert "🔁 Motor geçişi: codex → claude-code" in texts[-1]

    async def test_codex_model_denial_aborts_without_fallback(self, env):
        (env.root / "BACKLOG.md").write_text(
            "## 🟠 Yüksek\n- [ ] [A-1] [@sonnet/medium] **Ödeme API’sinde yetki kontrolü ekle**\n"
            "- [ ] [B-2] iki\n", encoding="utf-8",
        )
        bridge = FakeBridge(lambda *_: (503, {
            "engine": "codex", "engine_error": "model_unavailable", "error": "model_not_found",
            "cli_tail": "You do not have access to model gpt-6.3-astra",
        }))
        result = await _run(env, bridge, metadata=_FALLBACK_META, parallel=1)
        assert "model veya efor" in result["fault"]
        assert result["failed"] == result["completed"] == 0
        [(url, call)] = bridge.calls
        assert url.endswith("/engine/query")
        assert (call["model"], call["effort"]) == ("gpt-6.3-astra", "high")
        assert "engine_switches" not in json.loads(env.progress.read_text())

    async def test_disabled_fallback_keeps_old_abort(self, env):
        _two_items(env)
        bridge = FakeBridge(_quota_on_primary())
        result = await _run(env, bridge, metadata={"executor_engine": {"engine": "codex"}}, parallel=1)
        assert (result["completed"], result["failed"], result["skipped"]) == (0, 0, 2)
        assert result["fault"]
        assert all(u.endswith("/engine/query") for u, _ in bridge.calls) and len(bridge.calls) == 1
        progress = json.loads(env.progress.read_text())
        assert "engine_switches" not in progress and "fallback_engine" not in progress

    async def test_fallback_also_failing_aborts_like_today(self, env):
        _two_items(env)

        def both_fail(url, body):
            if url.endswith("/engine/query"):
                return 503, {"error": "x", "engine_error": "quota", "cli_tail": "limit"}
            return 401, {"error": "Not logged in"}

        bridge = FakeBridge(both_fail)
        result = await _run(env, bridge, metadata=_FALLBACK_META, parallel=1)
        assert (result["completed"], result["failed"], result["skipped"]) == (0, 0, 2)
        assert result["fault"]
        assert len(bridge.calls) == 2   # ana motor + yedek; ikinci yedek yok, B-2 denenmedi


class TestWorktreeFallback:

    async def test_half_done_branch_is_not_inherited(self, env):
        """Worktree: ana motorun yarım commit'i atılır, madde yedekte taban daldan baştan başlar."""
        root = env.root
        _git(root, "init", "-q", "-b", "develop")
        _git(root, "config", "user.email", "e@t")
        _git(root, "config", "user.name", "t")
        _git(root, "config", "commit.gpgsign", "false")
        (root / "BACKLOG.md").write_text(
            "## 🟠 Yüksek\n- [ ] [A-1] bir\n- [ ] [B-2] iki\n\n## ✅ Tamamlandı\n", encoding="utf-8",
        )
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "init")
        env.settings.backlog_worktree_enabled = True
        seen_half = []

        def handler(url, body):
            wt = Path(body["project_path"])
            item = body["session_id"].removeprefix("executor_")
            if url.endswith("/engine/query"):
                (wt / "half.txt").write_text("yarım iş", encoding="utf-8")
                _git(wt, "add", "-A")
                _git(wt, "commit", "-q", "-m", f"wip: {item}")
                return 503, {"error": "x", "engine_error": "quota", "cli_tail": "limit"}
            seen_half.append((wt / "half.txt").exists())
            (wt / f"{item}.txt").write_text(item, encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-q", "-m", f"feat: {item}")
            return 200, {"answer": _OK, "session_id": body["session_id"]}

        bridge = FakeBridge(handler)
        result = await _run(env, bridge, metadata=_FALLBACK_META, parallel=2)

        assert (result["completed"], result["unmerged_branches"]) == (2, [])
        assert seen_half and not any(seen_half), "yedek motor yarım işi devraldı"
        assert not (root / "half.txt").exists()
        assert (root / "A-1.txt").exists() and (root / "B-2.txt").exists()
        assert "wip:" not in _git(root, "log", "--format=%s")
        assert json.loads(env.progress.read_text())["engine"] == "claude-code"
