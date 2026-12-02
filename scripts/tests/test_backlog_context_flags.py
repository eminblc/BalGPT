"""EXEC-MINIMAL-CONTEXT-1 — executor madde / birleştirme oturumları minimal bağlamla.

Politika (ayar < proje metadata'sı), `/query` gövdesi, ölçüm etiketi, Claude dışı motorun
etkilenmemesi, not analizi oturumunun tam bağlamda kalması ve worktree koşusunun gövdesi.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.backlog_executor.engines.context_flags import ContextFlags, ContextFlagsPolicy
from backend.features.backlog_executor.engines.transport import CliBridgeEngine, ClaudeQueryEngine
from tests.test_backlog_engines import FakeBridge, _settings
from tests.test_backlog_executor_worktree import (  # noqa: F401 — fixture'lar da içe aktarılır
    FakeBridge as WorktreeBridge,
    _make_repo,
    _reset_runtime_state,
    _run,
    edit_agent,
    env,
)


class TestPolicy:

    def test_default_on_from_settings(self):
        assert ContextFlagsPolicy.for_run(SimpleNamespace(), {}).minimal is True
        assert ContextFlagsPolicy.for_run(SimpleNamespace(backlog_minimal_context=False), {}).minimal is False

    @pytest.mark.parametrize("meta, expected", [
        ({"executor_context": {"minimal": False}}, False),
        (json.dumps({"executor_context": {"minimal": False}}), False),
        ({"executor_context": {"minimal": "hayır"}}, True),   # bool değil → yok sayılır
        ("{bozuk", True),
    ])
    def test_project_metadata_overrides(self, meta, expected):
        policy = ContextFlagsPolicy.for_run(SimpleNamespace(backlog_minimal_context=True), {"metadata": meta})
        assert policy.minimal is expected

    def test_disabled_sends_nothing(self):
        flags = ContextFlagsPolicy.disabled().flags_for("/x/w1")
        assert flags.body() == {} and flags.label() == ""

    def test_flags_body_and_label(self):
        assert ContextFlags(minimal=True).body() == {"minimal_context": True}
        assert ContextFlags(minimal=True).label() == "minimal"


class TestTransport:

    async def _call(self, engine, bridge, path):
        with patch("httpx.AsyncClient", side_effect=bridge.client):
            return await engine.call("SEC-1", "GÖREV", session_id="executor_SEC-1", project_path=path)

    async def test_claude_body_carries_minimal_and_payload_label(self, tmp_path):
        bridge = FakeBridge()
        engine = ClaudeQueryEngine(_settings(str(tmp_path)), lambda: 60, ContextFlagsPolicy(minimal=True))
        outcome = await self._call(engine, bridge, str(tmp_path))
        assert bridge.calls[0][1]["minimal_context"] is True
        assert outcome.payload["context_flags"] == "minimal"

    async def test_failed_call_payload_is_labelled_too(self, tmp_path):
        bridge = FakeBridge(lambda url, body: (500, {"error": "CLI çıkış kodu 1", "usage": {"input_tokens": 5}}))
        engine = ClaudeQueryEngine(_settings(str(tmp_path)), lambda: 60, ContextFlagsPolicy(minimal=True))
        outcome = await self._call(engine, bridge, str(tmp_path))
        assert not outcome.ok
        assert outcome.payload["usage"] == {"input_tokens": 5}      # EXEC-TOKEN-RECORD-1
        assert outcome.payload["context_flags"] == "minimal"

    async def test_default_engine_sends_no_flag(self, tmp_path):
        bridge = FakeBridge()
        await self._call(ClaudeQueryEngine(_settings(str(tmp_path)), lambda: 60), bridge, str(tmp_path))
        assert "minimal_context" not in bridge.calls[0][1]

    async def test_cli_engine_unaffected(self, tmp_path):
        bridge = FakeBridge()
        await self._call(CliBridgeEngine("codex", _settings(str(tmp_path)), lambda: 60), bridge, str(tmp_path))
        assert "minimal_context" not in bridge.calls[0][1]


async def test_notes_analysis_dispatcher_keeps_full_context(tmp_path):
    from backend.features.backlog_executor._notes_analysis import NotesState
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    analyst = MagicMock()
    analyst.return_value.run = AsyncMock(return_value=SimpleNamespace(to_dict=lambda: {}, state=NotesState.NO_NOTES))
    settings = SimpleNamespace(resolved_projects_dir=tmp_path, backlog_notes_model="opus", backlog_notes_effort="high",
                               backlog_minimal_context=True)
    result = {"run_id": "abcd1234ef", "total": 1, "completed": 1, "failed": 0, "skipped": 0}
    create = MagicMock(return_value=MagicMock())
    with patch("backend.features.backlog_executor._notes_analysis.NotesAnalyst", analyst), \
         patch("backend.features.backlog_executor._notes_analysis.NotesMessenger") as messenger, \
         patch("backend.features.backlog_executor.runner.get_settings", return_value=settings), \
         patch("backend.features.backlog_executor.runner.project_get", new=AsyncMock(return_value={"path": str(tmp_path), "name": "p"})), \
         patch.object(BacklogExecutorAgent, "_create_dispatcher", create):
        messenger.return_value.report = AsyncMock()
        await BacklogExecutorAgent()._analyze_notes("p", result, dry_run=False, cancel_requested=False)
    policy = create.call_args.args[1]
    assert policy.flags_for(str(tmp_path)).body() == {}


class TestWorktreeRun:

    async def test_item_sessions_get_minimal_context(self, env):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-1] ikinci\n")
        bridge = WorktreeBridge(edit_agent({"A-1": {"a.txt": "A\n"}, "B-1": {"b.txt": "B\n"}}))
        await _run(env, repo, bridge, parallel=2)
        assert bridge.calls and all(call.get("minimal_context") is True for call in bridge.calls)

    async def test_project_can_turn_it_off(self, env):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n")
        bridge = WorktreeBridge(edit_agent({"A-1": {"a.txt": "A\n"}}))
        project = {"path": str(repo), "id": "proj", "name": "proj",
                   "metadata": json.dumps({"executor_context": {"minimal": False}})}
        with patch("backend.features.backlog_executor.runner.project_get", new=AsyncMock(return_value=project)):
            from backend.features.backlog_executor.runner import BacklogExecutorAgent
            with patch("backend.features.backlog_executor.runner.AgentLifecycleManager", return_value=env.lifecycle), \
                 patch("backend.features.backlog_executor.runner.get_settings", return_value=env.settings), \
                 patch("backend.features.backlog_executor.runner._progress_file_path", return_value=env.progress_file), \
                 patch("backend.features.backlog_executor.runner.httpx.AsyncClient", side_effect=bridge.client):
                await BacklogExecutorAgent().run("proj", parallel=2)
        assert bridge.calls and all("minimal_context" not in call for call in bridge.calls)


class TestExcludeDynamic:
    """EXEC-EXCLUDE-DYNAMIC-1 — yuva bazlı `--exclude-dynamic-system-prompt-sections` (A/B)."""

    def test_default_off_everywhere(self):
        policy = ContextFlagsPolicy.for_run(SimpleNamespace(), {})
        for path in ("/p/.exec-worktrees/x/abcd1234/w1", "/p/.exec-worktrees/x/abcd1234/merge", "/p/x"):
            assert policy.flags_for(path).exclude_dynamic is False

    def test_settings_slots(self):
        policy = ContextFlagsPolicy.for_run(SimpleNamespace(backlog_exclude_dynamic_slots="w1, W2,merge,"), {})
        assert policy.exclude_dynamic_slots == frozenset({"w1", "w2"})   # "merge" yuva değil → yok sayılır
        flags = policy.flags_for("/p/.exec-worktrees/x/abcd1234/w2")
        assert flags.body() == {"minimal_context": True, "exclude_dynamic": True}
        assert flags.label() == "minimal,exclude_dynamic"
        assert policy.flags_for("/p/.exec-worktrees/x/abcd1234/w5").body() == {"minimal_context": True}

    def test_project_metadata_overrides_slots(self):
        settings = SimpleNamespace(backlog_exclude_dynamic_slots="w1,w2,w3,w4")
        off = ContextFlagsPolicy.for_run(settings, {"metadata": {"executor_context": {"exclude_dynamic_slots": []}}})
        assert off.exclude_dynamic_slots == frozenset()
        bad = ContextFlagsPolicy.for_run(settings, {"metadata": {"executor_context": {"exclude_dynamic_slots": "w1"}}})
        assert bad.exclude_dynamic_slots == frozenset()

    async def test_worktree_slots_get_flag_only_where_configured(self, env):
        repo = _make_repo(env.projects, "- [ ] [A-1] birinci\n- [ ] [B-1] ikinci\n")
        bridge = WorktreeBridge(edit_agent({"A-1": {"a.txt": "A\n"}, "B-1": {"b.txt": "B\n"}}))
        env.settings.backlog_exclude_dynamic_slots = "w1"
        await _run(env, repo, bridge, parallel=2)
        by_slot = {call["project_path"].rsplit("/", 1)[-1]: call for call in bridge.calls}
        assert by_slot["w1"].get("exclude_dynamic") is True
        assert "exclude_dynamic" not in by_slot["w2"]
