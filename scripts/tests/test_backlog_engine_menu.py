"""EXEC-ENGINE-PLUGGABLE-001 — backlog sihirbazının motor adımları (menu_engine.py)."""
from __future__ import annotations

import json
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


def _settings(engines: str = "claude-code", auto_continue_max: int = 0):
    return patch("backend.config.get_settings", return_value=SimpleNamespace(
        backlog_engines=engines, backlog_auto_continue_max=auto_continue_max,
    ))


def _rows(m) -> list[str]:
    return [r["id"] for r in m.send_list.await_args.args[2][0]["rows"]]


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
def patched():
    from backend.features import menu, menu_engine

    m = _messenger()
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu_engine, "_get_messenger", return_value=m), \
         patch.object(menu, "_send_model_picker", AsyncMock()) as claude_picker, \
         patch.object(menu_engine, "_project_engine_id", AsyncMock(return_value="claude-code")) as project_engine:
        yield SimpleNamespace(menu=menu, m=m, claude_picker=claude_picker, project_engine=project_engine)


async def test_single_offered_engine_keeps_todays_flow(patched):
    """Varsayılan ayar (yalnız claude-code): motor sorulmaz, Claude model listesi gelir."""
    session = _session()
    with _settings("claude-code"):
        await patched.menu.handle_menu_reply("u1", "parallel_2", session)
        await patched.menu.handle_menu_reply("u1", "backlogmode_auto", session)   # EXEC-ITEM-MODEL-1
    patched.claude_picker.assert_awaited_once()
    patched.m.send_list.assert_not_awaited()
    assert "engine" not in session["_pending_parallel"]["params"]


async def test_project_default_engine_shows_its_models(patched):
    patched.project_engine.return_value = "codex"
    session = _session()
    with _settings("claude-code"):
        await patched.menu.handle_menu_reply("u1", "parallel_2", session)
        await patched.menu.handle_menu_reply("u1", "backlogmode_auto", session)   # EXEC-ITEM-MODEL-1
    patched.claude_picker.assert_not_awaited()
    # EXEC-ENGINE-CODEX-1: Codex kataloğu güncellendi (gpt-6-luna başta; eski adlar sonda kalır).
    assert _rows(patched.m) == [
        "backlogemodel_default", "backlogemodel_gpt6luna", "backlogemodel_gpt62sol",
        "backlogemodel_gpt61terra", "backlogemodel_gpt56luna",
        "backlogemodel_gpt63astra", "backlogemodel_gpt5codex", "backlogemodel_gpt5",
    ]
    assert "engine" not in session["_pending_parallel"]["params"]   # runner projenin varsayılanını kullanır


async def test_engine_picker_then_codex_model_effort_and_launch(patched):
    session = _session()
    with _settings("claude-code,codex,aider-ollama"):
        await patched.menu.handle_menu_reply("u1", "parallel_2", session)
        await patched.menu.handle_menu_reply("u1", "backlogmode_auto", session)   # EXEC-ITEM-MODEL-1
        assert _rows(patched.m) == ["backlogengine_claude-code", "backlogengine_codex", "backlogengine_aider-ollama"]
        titles = [r["title"] for r in patched.m.send_list.await_args.args[2][0]["rows"]]
        assert titles[2].startswith("🧪")
        assert all(len(t) <= 24 for t in titles)

        await patched.menu.handle_menu_reply("u1", "backlogengine_codex", session)
        assert session["_pending_parallel"]["params"]["engine"] == "codex"
        assert "backlogemodel_gpt5codex" in _rows(patched.m)

        await patched.menu.handle_menu_reply("u1", "backlogemodel_gpt5codex", session)
        assert _rows(patched.m) == [
            "backlogeeffort_low", "backlogeeffort_medium", "backlogeeffort_high",
            "backlogeeffort_xhigh", "backlogeeffort_max", "backlogeeffort_none",
        ]

        posts = _Posts()
        with patch("httpx.AsyncClient", side_effect=posts.client):
            await patched.menu.handle_menu_reply("u1", "backlogeeffort_high", session)

    body = posts.bodies[0]
    assert (body["engine"], body["model"], body["effort"], body["thinking"]) == ("codex", "gpt5codex", "high", True)
    from backend.routers.internal_router import BacklogExecuteRequest
    assert BacklogExecuteRequest(**body).engine == "codex"


async def test_engine_without_effort_skips_effort_step(patched):
    session = _session()
    with _settings("claude-code,gemini"):
        await patched.menu.handle_menu_reply("u1", "backlogengine_gemini", session)
        posts = _Posts()
        with patch("httpx.AsyncClient", side_effect=posts.client):
            await patched.menu.handle_menu_reply("u1", "backlogemodel_default", session)
    body = posts.bodies[0]
    assert (body["engine"], body["model"], body["effort"], body["thinking"]) == ("gemini", None, None, False)


async def test_choosing_claude_in_picker_returns_to_claude_models(patched):
    session = _session()
    await patched.menu.handle_menu_reply("u1", "backlogengine_claude-code", session)
    patched.claude_picker.assert_awaited_once()
    assert session["_pending_parallel"]["params"]["engine"] == "claude-code"


@pytest.mark.parametrize("reply", ["backlogengine_nope", "backlogemodel_gpt5codex", "backlogeeffort_high"])
async def test_stale_or_unknown_replies_are_rejected(patched, reply):
    session = {"lang": "tr"}
    await patched.menu.handle_menu_reply("u1", reply, session)
    patched.m.send_text.assert_awaited_once()


async def test_unknown_model_alias_is_rejected(patched):
    session = _session()
    await patched.menu.handle_menu_reply("u1", "backlogengine_codex", session)
    await patched.menu.handle_menu_reply("u1", "backlogemodel_opus5", session)
    patched.m.send_text.assert_awaited_once()
    assert "model" not in session["_pending_parallel"]["params"]


async def test_project_engine_lookup_falls_back_to_claude(monkeypatch):
    from backend.features import menu_engine

    async def boom(_pid):
        raise RuntimeError("db yok")

    with patch("backend.store.repositories.project_repo.project_get", new=boom):
        assert await menu_engine._project_engine_id("demo") == "claude-code"
    project = {"metadata": json.dumps({"executor_engine": {"engine": "codex"}})}
    with patch("backend.store.repositories.project_repo.project_get", new=AsyncMock(return_value=project)):
        assert await menu_engine._project_engine_id("demo") == "codex"
    project = {"metadata": json.dumps({"executor_engine": {"engine": "silinmis-motor"}})}
    with patch("backend.store.repositories.project_repo.project_get", new=AsyncMock(return_value=project)):
        assert await menu_engine._project_engine_id("demo") == "claude-code"


def test_prefixes_are_routed_locally():
    from backend.features import menu

    for reply in ("backlogengine_codex", "backlogemodel_default", "backlogeeffort_low"):
        assert menu.is_handled_locally(reply)


@pytest.mark.parametrize(("engine", "expected"), [("codex", "🔧 Kodlama motoru: codex"), ("claude-code", ""), (None, "")])
def test_backlog_status_shows_non_default_engine(engine, expected):
    from backend.guards.commands.backlog_cmd import BacklogCommand

    entry = {"project_id": "demo", "total_items": 2, "completed": 1, "started_at": None}
    if engine:
        entry["engine"] = engine
    lines = BacklogCommand._render_running_block("tr", entry)
    assert (expected in lines) if expected else not any("Kodlama motoru" in line for line in lines)
