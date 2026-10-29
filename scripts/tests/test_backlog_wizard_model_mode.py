"""EXEC-ITEM-MODEL-1 — Telegram backlog sihirbazının model kipi adımı (menu_backlog_mode.py).

Akış: paralel → kip (🤖 Otomatik ★ / 📌 Hepsini zorla) → (motor) → model → effort →
(Otomatik: thinking) → otomatik devam → iç uca POST. Otomatik kipte model/effort koşunun
yedeğidir (`model`/`effort`); Zorla kipinde `force_model`/`force_effort` olarak gider.
Ayrıca: komut belirteci (`force=…`) zorlamışsa kip/model adımları atlanır, zamanlayıcı
force parametrelerini taşır, sözlük tam model kimliğini kabul eder.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _skip_notes_question(monkeypatch):
    """EXEC-POSTRUN-NOTES-1'in son sorusu bu dosyanın konusu değil: doğrudan başlatır
    (sorunun kendi testleri `test_backlog_notes_analysis.py`)."""
    from backend.features import menu

    async def _direct(sender, session):
        await menu._trigger_backlog_executor(sender, session)

    monkeypatch.setattr(menu, "ask_notes_analysis", _direct)



def _messenger():
    m = MagicMock()
    m.send_list = AsyncMock()
    m.send_buttons = AsyncMock()
    m.send_text = AsyncMock()
    return m


def _session(**params):
    base = {"project_id": "demo", "prefix": "", "max_items": 0, "dry_run": False}
    base.update(params)
    return {"lang": "tr", "_pending_parallel": {"cmd": "backlog", "params": base}}


class _Posts:
    def __init__(self):
        self.bodies = []

    def client(self, *_a, **_kw):
        posts = self

        class _C:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_e):
                return False

            async def post(self, url, json=None):
                posts.bodies.append(json)
                return MagicMock(status_code=200, text="")

        return _C()


@pytest.fixture
def wiz():
    from backend.features import menu, menu_backlog_mode, menu_engine

    m = _messenger()
    posts = _Posts()
    settings = SimpleNamespace(backlog_engines="claude-code", backlog_auto_continue_max=0)
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu_engine, "_get_messenger", return_value=m), \
         patch.object(menu_backlog_mode, "_get_messenger", return_value=m), \
         patch.object(menu, "_send_model_picker", AsyncMock()) as picker, \
         patch.object(menu_engine, "_project_engine_id", AsyncMock(return_value="claude-code")), \
         patch("backend.config.get_settings", return_value=settings), \
         patch("httpx.AsyncClient", side_effect=posts.client):
        yield SimpleNamespace(menu=menu, m=m, picker=picker, posts=posts)


async def _reply(wiz, session, *replies):
    for reply in replies:
        await wiz.menu.handle_menu_reply("u1", reply, session)


def _launched(wiz) -> str:
    return wiz.m.send_text.await_args.args[1]


class TestModeStep:

    async def test_parallel_asks_mode_with_auto_first(self, wiz):
        session = _session()
        await _reply(wiz, session, "parallel_2")
        wiz.picker.assert_not_awaited()
        text, buttons = wiz.m.send_buttons.await_args.args[1:3]
        assert [b["id"] for b in buttons] == ["backlogmode_auto", "backlogmode_force"]
        assert "★" in buttons[0]["title"]
        assert all(len(b["title"]) <= 20 for b in buttons)
        assert "yedek" in text and "etiket" in text

    async def test_auto_mode_choice_is_fallback_run_model(self, wiz):
        session = _session()
        await _reply(wiz, session, "parallel_2", "backlogmode_auto")
        assert "yedek" in wiz.picker.await_args.kwargs["note"]
        await _reply(wiz, session, "backlogmodel_opus55", "backlogeffort_high")
        assert wiz.m.send_buttons.await_args.args[2][0]["id"] == "backlogthinking_on"   # thinking sorulur
        await _reply(wiz, session, "backlogthinking_on")

        body = wiz.posts.bodies[0]
        assert (body["model"], body["effort"], body["thinking"]) == ("opus55", "high", True)
        assert "force_model" not in body and "force_effort" not in body
        assert "_model_mode" not in body
        launched = _launched(wiz)
        assert "Otomatik" in launched and "yedek: opus55 / high" in launched

    async def test_force_mode_sends_force_flags_and_skips_thinking(self, wiz):
        session = _session()
        await _reply(wiz, session, "parallel_2", "backlogmode_force")
        assert "bütün" in wiz.picker.await_args.kwargs["note"]
        await _reply(wiz, session, "backlogmodel_opus55", "backlogeffort_max")

        body = wiz.posts.bodies[0]
        assert (body["force_model"], body["force_effort"], body["thinking"]) == ("opus55", "max", False)
        assert "model" not in body and "effort" not in body
        from backend.routers.internal_router import BacklogExecuteRequest

        request = BacklogExecuteRequest(**body)
        assert (request.force_model, request.force_effort) == ("opus55", "max")
        assert "Hepsi zorla — opus55 / max" in _launched(wiz)

    async def test_force_mode_keeps_listed_model_for_family_named_alias(self, wiz):
        """Listedeki "sonnet" Sonnet 4.6'dır; zorlamada aile (güncel Sonnet) sanılmasın."""
        session = _session()
        await _reply(wiz, session, "parallel_2", "backlogmode_force", "backlogmodel_sonnet", "backlogeffort_low")
        assert wiz.posts.bodies[0]["force_model"] == "claude-sonnet-4-6"

    async def test_force_mode_model_without_effort_launches_directly(self, wiz):
        session = _session()
        await _reply(wiz, session, "parallel_2", "backlogmode_force", "backlogmodel_haiku")
        body = wiz.posts.bodies[0]
        assert body["force_model"] == "haiku" and "force_effort" not in body

    async def test_token_force_skips_mode_and_model_steps(self, wiz):
        session = _session(force_model="opus", force_effort="high")
        await _reply(wiz, session, "parallel_2")
        wiz.picker.assert_not_awaited()
        body = wiz.posts.bodies[0]
        assert (body["force_model"], body["force_effort"]) == ("opus", "high")
        assert "Hepsi zorla — opus / high" in _launched(wiz)

    async def test_high_parallel_confirm_also_goes_to_mode(self, wiz):
        session = _session()
        await _reply(wiz, session, "parallelhi_ok_5")
        assert [b["id"] for b in wiz.m.send_buttons.await_args.args[2]] == ["backlogmode_auto", "backlogmode_force"]

    @pytest.mark.parametrize("reply", ["backlogmode_auto", "backlogmode_nope"])
    async def test_stale_or_unknown_mode_rejected(self, wiz, reply):
        session = {"lang": "tr"} if reply == "backlogmode_auto" else _session()
        await _reply(wiz, session, reply)
        wiz.m.send_text.assert_awaited_once()
        wiz.picker.assert_not_awaited()

    def test_prefix_routed_locally(self):
        from backend.features import menu

        assert menu.is_handled_locally("backlogmode_auto")


class TestModeHelpers:

    def test_apply_and_summary(self):
        from backend.features.menu_backlog_mode import apply_model_mode, summary_line

        auto = {"cmd": "backlog", "_model_mode": "auto", "params": {"model": "opus5", "effort": "high", "thinking": False}}
        assert apply_model_mode(auto) == auto["params"]
        assert summary_line(auto["params"], "tr").endswith("yedek: opus5 / —")     # thinking kapalı → effort gitmez
        assert "CLI" in summary_line({}, "tr")
        force = {"cmd": "backlog", "_model_mode": "force", "params": {"model": "gpt5codex", "effort": "high", "engine": "codex"}}
        params = apply_model_mode(force)
        assert (params["force_model"], params["force_effort"], params["thinking"]) == ("gpt5codex", "high", False)
        assert summary_line(params, "en").startswith("📌 Model: Forced for all — gpt5codex / high")

    def test_router_accepts_full_model_id_for_force(self):
        from backend.features.backlog_executor.engines import EngineSelection, get_engine_catalog
        from backend.features.backlog_executor.parser import BacklogItem
        from backend.features.backlog_executor.routing import ItemModelRouter, ModelRuleTable, RunModelRequest

        base = EngineSelection(get_engine_catalog().require("claude-code"))
        router = ItemModelRouter(base, ModelRuleTable.default(), RunModelRequest(force_model="claude-sonnet-4-6"))
        route = router.route(BacklogItem(item_id="FEAT-1", text="- [ ] [FEAT-1] iş", line_no=0, prefix="FEAT"))
        assert (route.selection.model, route.model_source) == ("claude-sonnet-4-6", "force")


class TestScheduler:

    async def test_action_passes_force_and_engine_only_when_present(self):
        from backend.features import scheduler_actions

        run = AsyncMock(return_value={})
        with patch("backend.features.backlog_executor.runner.BacklogExecutorAgent.run", run):
            await scheduler_actions.dispatch_action("run_backlog_executor", "", {
                "project_id": "p", "force_model": "opus", "force_effort": "high",
            })
            assert run.await_args.kwargs == {"force_model": "opus", "force_effort": "high"}
            await scheduler_actions.dispatch_action("run_backlog_executor", "", {"project_id": "p"})
            assert run.await_args.kwargs == {}

    async def test_schedule_backlog_command_stores_force(self):
        from backend.guards.commands.schedule_cmd import ScheduleCommand

        task_create = AsyncMock(return_value={"id": "abcdef123"})
        add_job = AsyncMock()
        send = AsyncMock()
        with patch("backend.store.sqlite_store.task_create", task_create), \
             patch("backend.features.scheduler.add_cron_job", add_job):
            await ScheduleCommand._add_backlog("u1", "0 8 * * * demo SEC 3 force=opus/high", "tr", send)
        payload = task_create.await_args.kwargs["action_payload"]
        assert payload == {
            "project_id": "demo", "prefix": "SEC", "max_items": 3, "parallel": 2,
            "force_model": "opus", "force_effort": "high",
        }
        assert "force=opus/high" in task_create.await_args.kwargs["description"]

    async def test_schedule_backlog_command_rejects_bad_force(self):
        from backend.guards.commands.schedule_cmd import ScheduleCommand

        task_create = AsyncMock()
        send = AsyncMock()
        with patch("backend.store.sqlite_store.task_create", task_create):
            await ScheduleCommand._add_backlog("u1", "0 8 * * * demo force=opus/ultra", "tr", send)
        task_create.assert_not_awaited()
        assert "force=" in send.await_args.args[1]
