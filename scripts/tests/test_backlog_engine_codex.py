"""EXEC-ENGINE-CODEX-1 — Codex motorunun executor'da kullanılabilir olması.

Kapsam: güncel Codex kataloğu, madde etiketinin (`[@opus/high]`, `[@sonnet/medium]`) Codex model +
effort'una eşlenmesi (`engines/codex_policy.py`), zorlamanın (`force_model=opus`) Codex'te
kabulü, koşu sonu not analizinin koşunun motoruyla koşması — ve Claude yolunun bunlardan hiç
etkilenmediği (varsayılan motor `claude-code`, Claude'un aile eşlemesi ve kural tablosu aynı).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.backlog_executor.engines import EngineSelection, get_engine_catalog
from backend.features.backlog_executor.engines.builtin import CODEX_FAMILY_MODELS
from backend.features.backlog_executor.engines.catalog import DEFAULT_ENGINE_ID
from backend.features.backlog_executor.engines.selection import EngineSelectionResolver, ProjectEngineConfig
from backend.features.backlog_executor.parser import BacklogItem
from backend.features.backlog_executor.routing import ItemModelRouter, ModelRuleTable, RunModelRequest


def _item(item_id: str, **extra) -> BacklogItem:
    item = BacklogItem(item_id=item_id, text=f"- [ ] [{item_id}] görev", line_no=0, prefix=item_id.split("-")[0])
    item.update(extra)
    return item


def _codex_router(**request) -> ItemModelRouter:
    codex = get_engine_catalog().require("codex")
    return ItemModelRouter(EngineSelection(codex, "", "", False), ModelRuleTable.default(), RunModelRequest(**request))


class TestCodexCatalog:

    def test_current_models_listed_first_old_names_kept(self):
        codex = get_engine_catalog().require("codex")
        aliases = [m.alias for m in codex.models]
        assert aliases[0] == "gpt6luna"
        assert {"gpt56luna", "gpt63astra", "gpt5codex", "gpt5"} <= set(aliases)
        assert codex.resolve_model("gpt6luna") == "gpt-6-luna"
        assert codex.resolve_model("gpt63astra") == "gpt-6.3-astra"

    def test_effort_levels_match_codex(self):
        assert get_engine_catalog().require("codex").effort_levels == {"low", "medium", "high", "xhigh", "max"}

    def test_family_map_single_place(self):
        codex = get_engine_catalog().require("codex")
        assert codex.family_aliases() == dict(CODEX_FAMILY_MODELS)
        assert {"opus", "sonnet"} <= set(codex.family_aliases())
        # Claude katmanları Codex çalışanlarını etkilemez.
        assert codex.tiers == ()


class TestCodexTagRouting:

    @pytest.mark.parametrize(("family", "level", "model", "effort"), [
        ("haiku", "low", "gpt-6-luna", "low"),
        ("sonnet", "medium", "gpt-6-luna", "medium"),
        ("sonnet", "high", "gpt-6.2-sol", "high"),
        ("sonnet", "", "gpt-6.2-sol", "high"),
        ("opus", "medium", "gpt-6.3-astra", "high"),
        ("opus", "xhigh", "gpt-6.3-astra", "xhigh"),
        ("fable", "high", "gpt-6.3-astra", "xhigh"),
        ("fable", "max", "gpt-6.3-astra", "max"),
    ])
    def test_family_and_effort(self, family, level, model, effort):
        route = _codex_router().route(_item("FEAT-1", model_tag=family, effort_tag=level))
        assert route.model_source == "tag"
        assert route.selection.engine_id == "codex"
        assert route.selection.model == model
        assert (route.selection.effort, route.selection.thinking) == (effort, True)
        assert route.warnings == ()

    @pytest.mark.parametrize(("title", "model"), [
        ("Ekran görüntüsünü incele", "gpt-6.1-terra"),
        ("Ekran görüntüsünü incele ve bileşeni kodla", "gpt-6.2-sol"),
        ("İade sonucu kartını onaylı kareden kopyala", "gpt-6.2-sol"),
        ("İade kartını kopyala ve iade API’sini değiştir", "gpt-6.3-astra"),
        ("Komisyon hesaplamasını düzelt", "gpt-6.3-astra"),
        ("Yetki API’sini değiştir", "gpt-6.3-astra"),
        ("Ödeme API’sini düzelt", "gpt-6.3-astra"),
    ])
    def test_context_not_item_id(self, title, model):
        item = _item("PAYMENT-1", model_tag="sonnet", effort_tag="high",
                     text=f"- [ ] [PAYMENT-1] **{title}** — açıklama")
        route = _codex_router().route(item)
        assert (route.selection.model, route.selection.effort) == (model, "high")
        assert item["model_tag"] == "sonnet"

    def test_explicit_codex_id_preserved(self):
        item = _item("TASK-3", text="İade API’si", model_tag="gpt-6.2-sol", effort_tag="high")
        assert _codex_router().route(item).selection.model == "gpt-6.2-sol"

    def test_untagged_critical_item_overrides_run_default(self):
        item = _item("TASK-1", text="- [ ] [TASK-1] Ödeme yetkisini değiştir")
        route = _codex_router(model="gpt6luna").route(item)
        assert (route.selection.model, route.selection.effort) == ("gpt-6.3-astra", "high")

    def test_forced_model_and_effort_take_precedence(self):
        route = _codex_router(force_model="gpt6luna", force_effort="low").route(
            _item("TASK-2", text="Ödeme API’si", model_tag="opus", effort_tag="high"))
        assert (route.selection.model, route.selection.effort) == ("gpt-6-luna", "low")

    def test_pinned_claude_version_falls_back_to_family(self):
        route = _codex_router().route(_item("FEAT-2", model_tag="opus55", effort_tag="high"))
        assert route.selection.model == "gpt-6.3-astra"
        assert route.warnings and "opus55" in route.warnings[0]

    def test_force_family_accepted_on_codex(self):
        route = _codex_router(force_model="opus", force_effort="high").route(_item("FEAT-3"))
        assert (route.model_source, route.selection.model, route.selection.effort) == ("force", "gpt-6.3-astra", "high")

    def test_untagged_item_uses_run_model(self):
        route = _codex_router(model="gpt56luna").route(_item("STRUCT-1"))
        assert route.model_source == "run"


class TestClaudePathUnchanged:
    """Codex eklenirken Claude yolu: varsayılan motor, aile eşlemesi, katmanlar aynı kalır."""

    def test_default_engine_still_claude(self):
        assert DEFAULT_ENGINE_ID == "claude-code"
        selection = EngineSelectionResolver(get_engine_catalog()).primary(ProjectEngineConfig(), None, "", "", False)
        assert selection.engine_id == "claude-code"

    def test_claude_family_tags_unchanged(self):
        claude = get_engine_catalog().require("claude-code")
        router = ItemModelRouter(EngineSelection(claude, "", "", False), ModelRuleTable.default(), RunModelRequest())
        route = router.route(_item("FEAT-1", model_tag="opus", effort_tag="high"))
        assert route.selection.model.startswith("claude-opus-")
        assert [t.name for t in claude.tiers] == ["light", "heavy"]
        assert claude.family_aliases()["opus"].startswith("opus")


class TestNotesAnalysisEngine:

    def test_notes_model_on_codex_project_resolves_family(self):
        from backend.features.backlog_executor.runner import BacklogExecutorAgent

        settings = SimpleNamespace(backlog_notes_model="opus")
        project = {"path": "/x", "metadata": '{"executor_engine": {"engine": "codex"}}'}
        alias = BacklogExecutorAgent._notes_model(settings, project)
        plan = BacklogExecutorAgent._resolve_engine(project, None, alias, "high", True)
        assert (plan.primary.engine_id, plan.primary.model, plan.primary.effort) == ("codex", "gpt-6.3-astra", "high")

    def test_notes_follow_run_engine_over_project_default(self):
        from backend.features.backlog_executor.runner import BacklogExecutorAgent

        settings = SimpleNamespace(backlog_notes_model="opus")
        project = {"path": "/x"}  # proje varsayılanı yok → claude-code; koşu codex istedi
        alias = BacklogExecutorAgent._notes_model(settings, project, "codex")
        plan = BacklogExecutorAgent._resolve_engine(project, "codex", alias, "high", True)
        assert (plan.primary.engine_id, plan.primary.model) == ("codex", "gpt-6.3-astra")
        # Motor verilmezse bugünkü Claude yolu.
        claude_alias = BacklogExecutorAgent._notes_model(settings, project)
        assert BacklogExecutorAgent._resolve_engine(project, None, claude_alias, "high", True).primary.engine_id == "claude-code"

    @pytest.mark.asyncio
    async def test_analyze_notes_uses_run_engine(self, tmp_path):
        from backend.features.backlog_executor._notes_analysis import NotesState
        from backend.features.backlog_executor.runner import BacklogExecutorAgent

        analyst = MagicMock()
        analyst.return_value.run = AsyncMock(return_value=SimpleNamespace(to_dict=lambda: {}, state=NotesState.NO_NOTES))
        settings = SimpleNamespace(resolved_projects_dir=tmp_path, backlog_notes_model="opus", backlog_notes_effort="high")
        result = {"run_id": "abcd1234ef", "total": 1, "completed": 1, "failed": 0, "skipped": 0}
        created: list[EngineSelection] = []

        def create(selection, _policy):
            created.append(selection)
            return MagicMock()

        with patch("backend.features.backlog_executor._notes_analysis.NotesAnalyst", analyst), \
             patch("backend.features.backlog_executor._notes_analysis.NotesMessenger") as messenger, \
             patch("backend.features.backlog_executor.runner.get_settings", return_value=settings), \
             patch("backend.features.backlog_executor.runner.project_get",
                   new=AsyncMock(return_value={"path": str(tmp_path), "name": "p"})), \
             patch.object(BacklogExecutorAgent, "_create_dispatcher", side_effect=create):
            messenger.return_value.report = AsyncMock()
            await BacklogExecutorAgent()._analyze_notes("p", result, dry_run=False, cancel_requested=False, engine="codex")
        assert [(s.engine_id, s.model, s.effort) for s in created] == [("codex", "gpt-6.3-astra", "high")]
