"""EXEC-ENGINE-PLUGGABLE-001 — backlog executor'ın seçilebilir kodlama motoru.

Kapsam: motor kataloğu (Bridge kaydıyla eşitlik dahil), seçim kuralları, Bridge
taşımaları ve hata eşlemesi, dispatcher + kural önsözü, AGENTS.md denetimi ve
runner entegrasyonu (eski yol + worktree modu). Gerçek motor çalışmaz: Bridge
`httpx.AsyncClient` yerine sahte bir istemciyle taklit edilir.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.backlog_executor._failures import FailureCause, FailureKind
from backend.features.backlog_executor.engines import (
    DEFAULT_ENGINE_ID,
    EngineDispatcher,
    EngineSelection,
    EngineSelectionResolver,
    ProjectEngineConfig,
    RulesFileAudit,
    RulesPreamble,
    RulesWarning,
    UnknownEngineError,
    get_engine_catalog,
    normalize_engine_id,
    offered_engines,
)
from backend.features.backlog_executor.engines.transport import (
    TRANSPORT_BRIDGE_CLI,
    AnswerValidator,
    ClaudeQueryEngine,
    CliBridgeEngine,
    EngineFactory,
)

_RUNNER = "backend.features.backlog_executor.runner"
_BRIDGE_ENGINES_DIR = Path(__file__).resolve().parents[1] / "claude-code-bridge" / "engines"
_OK = "Madde uygulandı: a.py güncellendi, testler geçti.\nSTATUS: ok"


# ─────────────────────────────────────────────────────────────────────────────
# Sahte Bridge
# ─────────────────────────────────────────────────────────────────────────────

class FakeBridge:
    """`httpx.AsyncClient` yerine: URL'ye göre yanıt veren sahte Bridge."""

    def __init__(self, handler=None):
        self.handler = handler or (lambda url, body: (200, {"answer": _OK, "session_id": body["session_id"]}))
        self.calls: list[tuple[str, dict]] = []

    def client(self, *_a, **_kw):
        bridge = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url, json=None, headers=None):
                bridge.calls.append((url, json))
                status, payload = bridge.handler(url, json)
                resp = MagicMock()
                resp.status_code = status
                resp.json.return_value = payload
                return resp

        return _Client()

    def urls(self) -> list[str]:
        return [u.rsplit("8013", 1)[-1] if "8013" in u else u for u, _ in self.calls]


def _settings(projects_dir: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        claude_bridge_url="http://localhost:8013",
        api_key=MagicMock(get_secret_value=MagicMock(return_value="k")),
        projects_dir=projects_dir,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Katalog
# ─────────────────────────────────────────────────────────────────────────────

class TestCatalog:

    def test_default_engine_is_claude_code_and_reads_claude_md(self):
        catalog = get_engine_catalog()
        assert DEFAULT_ENGINE_ID == "claude-code"
        assert catalog.ids()[0] == DEFAULT_ENGINE_ID
        assert catalog.require(DEFAULT_ENGINE_ID).reads_claude_md is True
        assert all(not d.reads_claude_md for d in catalog.descriptors() if d.engine_id != DEFAULT_ENGINE_ID)

    def test_ids_match_bridge_registry(self):
        """Python kataloğu ile Bridge `engines/` kaydı aynı motorları tanır (claude-code yalnız /query)."""
        bridge_ids = set()
        for path in _BRIDGE_ENGINES_DIR.glob("*.js"):
            text = path.read_text(encoding="utf-8")
            if "extends CliEngine" in text:
                bridge_ids |= set(re.findall(r'\bid:\s*"([a-z0-9-]+)"', text))
        assert bridge_ids == set(get_engine_catalog().ids()) - {DEFAULT_ENGINE_ID}
        registry = (_BRIDGE_ENGINES_DIR / "registry.js").read_text(encoding="utf-8")
        for path in _BRIDGE_ENGINES_DIR.glob("*.js"):
            for cls in re.findall(r"export class (\w+) extends CliEngine", path.read_text(encoding="utf-8")):
                assert re.search(rf"^\s+{cls},$", registry, re.M), f"{cls} registry.js'te kayıtlı değil"

    def test_local_engines_are_experimental_only(self):
        experimental = {d.engine_id for d in get_engine_catalog().descriptors() if d.experimental}
        assert experimental == {"aider-ollama", "opencode-ollama"}

    def test_unknown_engine_is_value_error(self):
        with pytest.raises(UnknownEngineError, match="geçerli: claude-code"):
            get_engine_catalog().require("nope")
        assert issubclass(UnknownEngineError, ValueError)

    @pytest.mark.parametrize(("raw", "expected"), [(None, None), ("", None), ("  ", None), ("Codex", "codex"), ("cursor-agent", "cursor-agent")])
    def test_normalize_engine_id(self, raw, expected):
        assert normalize_engine_id(raw) == expected

    def test_normalize_rejects_unknown(self):
        with pytest.raises(ValueError):
            normalize_engine_id("gpt-engine")

    def test_model_resolution_alias_passthrough_and_unsafe(self):
        codex = get_engine_catalog().require("codex")
        assert codex.resolve_model("gpt5codex") == "gpt-5-codex"
        assert codex.resolve_model("o4-mini") == "o4-mini"
        assert codex.resolve_model("--yolo") == ""
        assert codex.resolve_model("a b") == ""
        assert codex.resolve_model(None) == ""

    def test_claude_model_resolution_uses_live_alias_catalog(self):
        with patch("backend.adapters.llm.llm_factory.resolve_model_alias", return_value="claude-opus-5") as resolve:
            assert get_engine_catalog().require("claude-code").resolve_model("opus5") == "claude-opus-5"
        resolve.assert_called_once_with("opus5")

    @pytest.mark.parametrize(("engine", "effort", "thinking", "expected"), [
        ("claude-code", "xhigh", True, "xhigh"),
        ("claude-code", "high", False, ""),       # düşünme kapalı → effort gönderilmez (bugünkü kural)
        ("claude-code", "turbo", True, ""),
        ("gemini", "high", True, ""),             # motor effort tanımıyor
        ("cursor-agent", "max", True, ""),        # cursor yalnız low/medium/high
        ("cursor-agent", "medium", True, "medium"),
    ])
    def test_effective_effort(self, engine, effort, thinking, expected):
        assert get_engine_catalog().require(engine).effective_effort(effort, thinking) == expected


# ─────────────────────────────────────────────────────────────────────────────
# Seçim
# ─────────────────────────────────────────────────────────────────────────────

def _project(meta: dict | str | None) -> dict:
    return {"id": "p", "path": "/p", "metadata": json.dumps(meta) if isinstance(meta, dict) else meta}


class TestSelection:

    def test_project_config_parsing_is_tolerant(self):
        cfg = ProjectEngineConfig.from_project(_project({"executor_engine": {
            "engine": "codex", "model": "gpt5", "fallbackEngine": "claude-code", "fallbackModel": "opus5",
        }}))
        assert cfg == ProjectEngineConfig("codex", "gpt5", "claude-code", "opus5")
        for broken in (None, "", "{bozuk", _project({"executor_engine": "codex"})["metadata"]):
            assert ProjectEngineConfig.from_project(_project(broken)) == ProjectEngineConfig()
        assert ProjectEngineConfig.from_project(None) == ProjectEngineConfig()

    def test_run_parameter_beats_project_default_beats_claude(self):
        resolver = EngineSelectionResolver(get_engine_catalog())
        cfg = ProjectEngineConfig(engine="codex", model="gpt5")
        assert resolver.primary(ProjectEngineConfig(), None, None, None, False).engine_id == "claude-code"
        from_project = resolver.primary(cfg, None, None, None, False)
        assert (from_project.engine_id, from_project.model) == ("codex", "gpt-5")
        overridden = resolver.primary(cfg, "gemini", None, None, False)
        assert (overridden.engine_id, overridden.model) == ("gemini", "")   # projenin modeli başka motora taşınmaz
        explicit = resolver.primary(cfg, None, "gpt5codex", "high", True)
        assert (explicit.model, explicit.effort, explicit.thinking) == ("gpt-5-codex", "high", True)

    def test_unknown_engine_from_project_or_run_raises(self):
        resolver = EngineSelectionResolver(get_engine_catalog())
        with pytest.raises(UnknownEngineError):
            resolver.primary(ProjectEngineConfig(engine="eski-motor"), None, None, None, False)
        with pytest.raises(UnknownEngineError):
            resolver.primary(ProjectEngineConfig(), "eski-motor", None, None, False)

    @pytest.mark.parametrize(("raw", "expected"), [
        ("claude-code", ["claude-code"]),
        ("claude-code, codex,bilinmeyen,codex", ["claude-code", "codex"]),
        ("", ["claude-code"]),
        (None, ["claude-code"]),
        (MagicMock(), ["claude-code"]),
        ("bilinmeyen", ["claude-code"]),
    ])
    def test_offered_engines(self, raw, expected):
        settings = SimpleNamespace(backlog_engines=raw)
        assert [d.engine_id for d in offered_engines(settings, get_engine_catalog())] == expected


# ─────────────────────────────────────────────────────────────────────────────
# Taşımalar
# ─────────────────────────────────────────────────────────────────────────────

class TestTransports:

    async def _call(self, engine, bridge, project_path, **kw):
        with patch("httpx.AsyncClient", side_effect=bridge.client):
            return await engine.call("SEC-1", "GÖREV", session_id="executor_SEC-1", project_path=project_path, **kw)

    async def test_claude_query_body_is_unchanged(self, tmp_path):
        """Varsayılan motor: `/query` gövdesi eski `_call_bridge`'inkiyle aynı alanlar."""
        bridge = FakeBridge()
        engine = ClaudeQueryEngine(_settings(str(tmp_path)), lambda: 600)
        outcome = await self._call(engine, bridge, str(tmp_path), model="claude-opus-5", effort="max", thinking=True)
        assert outcome.ok and outcome.status_ok
        url, body = bridge.calls[0]
        assert url == "http://localhost:8013/query"
        assert body == {
            "session_id": "executor_SEC-1", "message": "GÖREV", "init_prompt": "", "silent": True,
            "bare": True, "timeout_ms": 600_000, "model": "claude-opus-5", "effort": "max", "thinking": True,
            "project_path": os.path.realpath(tmp_path),
            # EXEC-BRIDGE-ROOTS-1: Bridge aktif proje yedeğine düşmesin.
            "require_project_path": True,
        }

    async def test_cli_engine_posts_engine_query(self, tmp_path):
        bridge = FakeBridge()
        engine = CliBridgeEngine("codex", _settings(str(tmp_path)), lambda: 60)
        outcome = await self._call(engine, bridge, str(tmp_path), model="gpt-5", effort="high", thinking=True, timeout_s=30)
        assert outcome.ok
        url, body = bridge.calls[0]
        assert url == "http://localhost:8013/engine/query"
        assert body == {
            "engine": "codex", "session_id": "executor_SEC-1", "message": "GÖREV", "timeout_ms": 30_000,
            "model": "gpt-5", "effort": "high", "project_path": os.path.realpath(tmp_path),
        }

    async def test_cli_engine_without_allowed_path_is_run_error_without_http(self, tmp_path):
        bridge = FakeBridge()
        engine = CliBridgeEngine("codex", _settings(""), lambda: 60)
        outcome = await self._call(engine, bridge, str(tmp_path))
        assert bridge.calls == []
        assert outcome.verdict.kind is FailureKind.RUN
        assert outcome.verdict.cause is FailureCause.ENGINE_UNAVAILABLE
        assert not outcome.verdict.transient

    @pytest.mark.parametrize("engine_cls", ["claude", "cli"])
    @pytest.mark.parametrize("suffix", ["nope", "app/../app", "note.txt"])
    async def test_path_bridge_would_refuse_is_item_error_without_http(self, tmp_path, engine_cls, suffix):
        """EXEC-ENGINE-PATH-PARITY-1: kök içinde ama Bridge'in reddedeceği yol (yok / `..` /
        dizin değil — EXEC-ENGINE-PATH-ISDIR-1) gönderilmez ve aktif projeye de kaymaz —
        eskiden 400'le gelen madde hatası, HTTP'siz."""
        (tmp_path / "app").mkdir()
        (tmp_path / "note.txt").write_text("", encoding="utf-8")
        bridge = FakeBridge()
        settings = _settings(str(tmp_path))
        engine = ClaudeQueryEngine(settings, lambda: 60) if engine_cls == "claude" else CliBridgeEngine("codex", settings, lambda: 60)
        outcome = await self._call(engine, bridge, f"{tmp_path}/{suffix}")
        assert bridge.calls == []
        assert outcome.verdict.kind is FailureKind.ITEM

    @pytest.mark.parametrize("engine_cls", ["claude", "cli"])
    @pytest.mark.parametrize("target", ["existing", "missing", "empty"])
    async def test_path_outside_roots_is_run_error_without_http(self, tmp_path, engine_cls, target):
        """EXEC-BRIDGE-ROOTS-1: kök dışı / boş yol eskiden Claude yolunda gönderilmez, Bridge
        aktif projeye (BAŞKA projenin klonu) düşerdi. Artık iki motorda da HTTP'siz koşu hatası;
        mesaj kökleri adıyla söyler."""
        path = {"existing": str(tmp_path), "missing": str(tmp_path / "nope"), "empty": ""}[target]
        bridge = FakeBridge()
        settings = _settings("")
        engine = ClaudeQueryEngine(settings, lambda: 60) if engine_cls == "claude" else CliBridgeEngine("codex", settings, lambda: 60)
        outcome = await self._call(engine, bridge, path)
        assert bridge.calls == []
        assert outcome.verdict.kind is FailureKind.RUN
        assert outcome.verdict.cause is FailureCause.ENGINE_UNAVAILABLE
        assert not outcome.verdict.transient
        assert "izinli köklerinin dışında" in outcome.verdict.reason
        assert "kökler:" in outcome.verdict.reason

    async def test_projects_dirs_list_extends_roots(self, tmp_path):
        """EXEC-BRIDGE-ROOTS-1: PROJECTS_DIRS'teki ikinci kökün altındaki proje gönderilir."""
        first, second = tmp_path / "a", tmp_path / "b"
        (second / "proje").mkdir(parents=True)
        first.mkdir()
        settings = _settings("")
        settings.projects_dirs = f"{first}:{second}"
        bridge = FakeBridge()
        outcome = await self._call(ClaudeQueryEngine(settings, lambda: 60), bridge, str(second / "proje"))
        assert outcome.ok
        assert bridge.calls[0][1]["project_path"] == os.path.realpath(second / "proje")

    @pytest.mark.parametrize(("status", "kind", "cause", "transient"), [
        (503, "quota", FailureCause.QUOTA, False),
        (401, "auth", FailureCause.AUTH, False),
        (503, "network", FailureCause.BRIDGE_ERROR, True),
        (503, "not_installed", FailureCause.ENGINE_UNAVAILABLE, False),
        (504, "timeout", FailureCause.TIMEOUT, False),
        (500, "cli_error", FailureCause.BRIDGE_ERROR, True),   # ayırt edilemeyen → bugünkü 5xx semantiği
        (502, "empty", FailureCause.BRIDGE_ERROR, True),
    ])
    async def test_engine_error_mapping(self, tmp_path, status, kind, cause, transient):
        """AUDIT-004: motor hataları koşu düzeyindedir — hiçbiri madde sayacına yazılmaz."""
        bridge = FakeBridge(lambda url, body: (status, {
            "error": f"engine_{kind}: x", "engine": "codex", "engine_error": kind, "cli_tail": "resets 3am",
        }))
        outcome = await self._call(CliBridgeEngine("codex", _settings(str(tmp_path)), lambda: 60), bridge, str(tmp_path))
        assert outcome.verdict.kind is FailureKind.RUN
        assert outcome.verdict.cause is cause
        assert outcome.verdict.transient is transient
        assert "resets 3am" in outcome.verdict.detail

    async def test_old_bridge_404_is_run_error(self, tmp_path):
        bridge = FakeBridge(lambda url, body: (404, {}))
        outcome = await self._call(CliBridgeEngine("codex", _settings(str(tmp_path)), lambda: 60), bridge, str(tmp_path))
        assert outcome.verdict.kind is FailureKind.RUN
        assert outcome.verdict.cause is FailureCause.ENGINE_UNAVAILABLE

    async def test_bad_request_stays_item_error(self, tmp_path):
        bridge = FakeBridge(lambda url, body: (400, {"error": "Geçersiz session_id"}))
        outcome = await self._call(CliBridgeEngine("codex", _settings(str(tmp_path)), lambda: 60), bridge, str(tmp_path))
        assert outcome.verdict.kind is FailureKind.ITEM

    @pytest.mark.parametrize(("answer", "ok", "kind"), [
        ("kısa ama net.\nSTATUS: ok", True, None),
        ("Yapamadım: dosya yok, ayrıntı yorumda.\nSTATUS: failed", False, FailureKind.ITEM),
        ("tamam", False, FailureKind.ITEM),
        ("You've hit your usage limit · resets 3am", False, FailureKind.RUN),
    ])
    def test_answer_validator_is_shared(self, answer, ok, kind):
        outcome = AnswerValidator().validate("SEC-1", {"answer": answer})
        assert outcome.ok is ok
        if kind is not None:
            assert outcome.verdict.kind is kind

    def test_factory_rejects_unknown_transport(self):
        factory = EngineFactory(_settings(), lambda: 60)
        assert isinstance(factory.create("codex", TRANSPORT_BRIDGE_CLI), CliBridgeEngine)
        with pytest.raises(ValueError, match="taşıma"):
            factory.create("x", "carrier-pigeon")


# ─────────────────────────────────────────────────────────────────────────────
# Dispatcher + kural önsözü + AGENTS.md denetimi
# ─────────────────────────────────────────────────────────────────────────────

class _RecordingEngine:
    def __init__(self):
        self.calls = []

    async def call(self, item_id, prompt, **kw):
        self.calls.append((item_id, prompt, kw))
        from backend.features.backlog_executor._failures import BridgeOutcome
        return BridgeOutcome(payload={}, answer=_OK, status_ok=True)


def _selection(engine_id: str, model: str = "", effort: str = "", thinking: bool = False) -> EngineSelection:
    return EngineSelection(get_engine_catalog().require(engine_id), model, effort, thinking)


class TestDispatcher:

    async def test_routes_with_bound_model_and_adds_preamble_only_for_non_claude(self, tmp_path):
        (tmp_path / "CLAUDE.md").write_text("kurallar", encoding="utf-8")
        engines: dict[str, _RecordingEngine] = {}

        def create(engine_id, transport):
            return engines.setdefault(engine_id, _RecordingEngine())

        dispatcher = EngineDispatcher(_selection("claude-code", "claude-opus-5", "max", True), create)
        await dispatcher.call("A-1", "GÖREV", session_id="executor_A-1", project_path=str(tmp_path))
        _, prompt, kw = engines["claude-code"].calls[0]
        assert prompt == "GÖREV"
        assert kw["model"] == "claude-opus-5" and kw["effort"] == "max" and kw["thinking"] is True

        dispatcher.switch_to(_selection("codex", "gpt-5"))
        await dispatcher.call("B-2", "GÖREV", session_id="executor_B-2", project_path=str(tmp_path))
        _, prompt, kw = engines["codex"].calls[0]
        assert prompt.endswith("GÖREV") and "CLAUDE.md" in prompt.split("GÖREV")[0]
        assert kw["model"] == "gpt-5"
        assert dispatcher.served_by("A-1") == "claude-code"
        assert dispatcher.served_by("B-2") == "codex"
        assert dispatcher.current.engine_id == "codex"

    async def test_engine_instances_are_reused(self, tmp_path):
        created = []

        def create(engine_id, transport):
            created.append(engine_id)
            return _RecordingEngine()

        dispatcher = EngineDispatcher(_selection("codex"), create)
        for item in ("A-1", "B-2"):
            await dispatcher.call(item, "x", session_id=f"executor_{item}", project_path=str(tmp_path))
        assert created == ["codex"]


class TestRules:

    def test_preamble_prefers_agents_md_then_claude_md(self, tmp_path):
        preamble = RulesPreamble()
        assert "yok" in preamble.apply("G", str(tmp_path)).split("\n")[0]
        (tmp_path / "CLAUDE.md").write_text("c", encoding="utf-8")
        assert f"`{tmp_path / 'CLAUDE.md'}`" in preamble.apply("G", str(tmp_path))
        (tmp_path / "AGENTS.md").write_text("a", encoding="utf-8")
        text = preamble.apply("G", str(tmp_path))
        assert f"`{tmp_path / 'AGENTS.md'}`" in text and text.endswith("\nG")

    def test_audit(self, tmp_path):
        audit = RulesFileAudit()
        assert audit.check(tmp_path) is None                       # kural dosyası yok
        (tmp_path / "CLAUDE.md").write_text("x" * 1000, encoding="utf-8")
        assert audit.check(tmp_path) is RulesWarning.MISSING
        (tmp_path / "AGENTS.md").write_text("x" * 300, encoding="utf-8")
        assert audit.check(tmp_path) is RulesWarning.SHORT
        (tmp_path / "AGENTS.md").write_text("x" * 1000, encoding="utf-8")
        assert audit.check(tmp_path) is None


# ─────────────────────────────────────────────────────────────────────────────
# Runner entegrasyonu
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _reset_runtime_state():
    from backend.features.backlog_executor.runner import _RUN_LOCKS
    from backend.guards import runtime_state

    runtime_state._backlog_cancel_requested.clear()
    runtime_state._active_backlog_runs.clear()
    _RUN_LOCKS.clear()
    yield
    runtime_state._backlog_cancel_requested.clear()
    runtime_state._active_backlog_runs.clear()
    _RUN_LOCKS.clear()


@pytest.fixture
def env(tmp_path):
    projects = Path(os.path.realpath(tmp_path)) / "projects"
    project_root = projects / "proj"
    project_root.mkdir(parents=True)
    (project_root / "BACKLOG.md").write_text("## 🟠 Yüksek\n- [ ] [SEC-1] düzelt\n", encoding="utf-8")
    lifecycle = MagicMock()
    lifecycle.start_run = AsyncMock(return_value="agent-run-1")
    lifecycle.mark_running = AsyncMock()
    lifecycle.mark_completed = AsyncMock()
    lifecycle.mark_failed = AsyncMock()
    settings = _settings(str(projects))
    settings.backlog_fault_wait_seconds = 0
    settings.backlog_quota_wait_max_seconds = 0
    return SimpleNamespace(
        root=project_root, settings=settings, lifecycle=lifecycle, progress=tmp_path / "progress.json",
    )


async def _run(env, bridge: FakeBridge, metadata: dict | None = None, **kw):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    project = {"path": str(env.root), "id": "proj", "name": "proj", "metadata": json.dumps(metadata or {})}
    with patch(f"{_RUNNER}.project_get", new=AsyncMock(return_value=project)), \
         patch(f"{_RUNNER}.AgentLifecycleManager", return_value=env.lifecycle), \
         patch(f"{_RUNNER}.get_settings", return_value=env.settings), \
         patch(f"{_RUNNER}._progress_file_path", return_value=env.progress), \
         patch(f"{_RUNNER}.httpx.AsyncClient", side_effect=bridge.client):
        return await BacklogExecutorAgent().run("proj", auto_continue=0, **kw)


def _backlog(env) -> str:
    return (env.root / "BACKLOG.md").read_text(encoding="utf-8")


class TestRunnerIntegration:

    async def test_default_engine_keeps_query_path(self, env):
        bridge = FakeBridge()
        result = await _run(env, bridge, parallel=1)
        assert result["completed"] == 1
        assert [u for u, _ in bridge.calls] == ["http://localhost:8013/query"]
        assert bridge.calls[0][1]["message"].startswith("Proje: ")    # önsöz yok
        progress = json.loads(env.progress.read_text())
        assert progress["engine"] == "claude-code"
        assert env.lifecycle.start_run.call_args.kwargs["metadata"]["engine"] == "claude-code"

    async def test_run_engine_parameter_uses_engine_query_with_preamble(self, env, _no_real_messenger_sends):
        (env.root / "CLAUDE.md").write_text("k" * 100, encoding="utf-8")
        (env.root / "AGENTS.md").write_text("k" * 100, encoding="utf-8")
        bridge = FakeBridge()
        result = await _run(env, bridge, parallel=1, engine="codex", model="gpt5codex", effort="high", thinking=True)
        assert result["completed"] == 1
        url, body = bridge.calls[0]
        assert url.endswith("/engine/query")
        assert (body["engine"], body["model"], body["effort"]) == ("codex", "gpt-5-codex", "high")
        assert body["project_path"] == str(env.root)
        assert body["message"].startswith("İŞE BAŞLAMADAN ÖNCE") and "AGENTS.md" in body["message"].split("\n")[0]
        assert "[x] [SEC-1]" in _backlog(env)
        assert json.loads(env.progress.read_text())["engine"] == "codex"
        summary = _no_real_messenger_sends.send_text.await_args_list[-1].args[1]
        assert "codex · gpt-5-codex" in summary

    async def test_project_default_engine(self, env):
        bridge = FakeBridge()
        await _run(env, bridge, metadata={"executor_engine": {"engine": "antigravity", "model": "flash38high"}}, parallel=1)
        _, body = bridge.calls[0]
        assert (body["engine"], body["model"]) == ("antigravity", "gemini-3.8-flash-high")

    async def test_unknown_engine_refuses_before_touching_anything(self, env):
        bridge = FakeBridge()
        before = _backlog(env)
        with pytest.raises(ValueError, match="Bilinmeyen kodlama motoru"):
            await _run(env, bridge, parallel=1, engine="nope")
        assert bridge.calls == []
        assert _backlog(env) == before
        env.lifecycle.start_run.assert_not_called()

    @pytest.mark.parametrize("kind", ["quota", "auth", "not_installed"])
    async def test_engine_infra_error_skips_item_without_counter(self, env, kind):
        """AUDIT-004: kota / kimlik / kurulu değil → koşu iptal, madde [ ] kalır, sayaç yazılmaz."""
        bridge = FakeBridge(lambda url, body: (503, {"error": "x", "engine": "codex", "engine_error": kind}))
        result = await _run(env, bridge, parallel=1, engine="codex")
        assert (result["completed"], result["failed"], result["skipped"]) == (0, 0, 1)
        assert "- [ ] [SEC-1]" in _backlog(env)
        assert "başarısız)" not in _backlog(env)
        assert result["fault"]

    async def test_missing_agents_md_warns_but_runs(self, env, _no_real_messenger_sends):
        (env.root / "CLAUDE.md").write_text("kurallar\n" * 50, encoding="utf-8")
        bridge = FakeBridge()
        result = await _run(env, bridge, parallel=1, engine="gemini")
        assert result["completed"] == 1
        texts = [c.args[1] for c in _no_real_messenger_sends.send_text.await_args_list]
        assert any("AGENTS.md yok" in t for t in texts)
        assert json.loads(env.progress.read_text())["engine_warning"] == "missing"
        assert "CLAUDE.md" in bridge.calls[0][1]["message"].split("\n")[0]

    async def test_claude_engine_never_audits_rules(self, env, _no_real_messenger_sends):
        (env.root / "CLAUDE.md").write_text("kurallar\n" * 50, encoding="utf-8")
        await _run(env, FakeBridge(), parallel=1)
        texts = [c.args[1] for c in _no_real_messenger_sends.send_text.await_args_list]
        assert not any("AGENTS.md" in t for t in texts)


def _git(path: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True)
    return res.stdout


class TestWorktreeMode:

    async def test_cli_engine_runs_in_item_worktree(self, env):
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

        def handler(url, body):
            wt = Path(body["project_path"])
            item = body["session_id"].removeprefix("executor_")
            (wt / f"{item}.txt").write_text(item, encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-q", "-m", f"feat: {item}")
            return 200, {"answer": _OK, "session_id": body["session_id"]}

        bridge = FakeBridge(handler)
        result = await _run(env, bridge, parallel=2, engine="cursor-agent")
        assert (result["completed"], result["unmerged_branches"]) == (2, [])
        assert {u for u, _ in bridge.calls} == {"http://localhost:8013/engine/query"}
        assert all("/.exec-worktrees/" in b["project_path"] for _, b in bridge.calls)
        assert (root / "A-1.txt").exists() and (root / "B-2.txt").exists()
