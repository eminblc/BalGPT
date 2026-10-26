"""EXEC-PARALLEL-CAP-1 — backlog paralel üst sınırı (6) ve 4'ün üstü onay.

Tasarım notu: paralel 1–6 seçilebilir; 5 ve 6 "owner misin?" onayı
ister. Kapsam: saf politika, menü seçim listesi + onay akışı, rcc `backlog_run`
aracının üst sınırı + onay bayrağı, runner'ın güvenlik tavanı ve i18n metinleri.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from backend.features.backlog_executor.parallel_policy import (
    BACKLOG_CONFIRM_ABOVE,
    BACKLOG_MAX_PARALLEL,
    BACKLOG_PARALLEL_OPTIONS,
    BACKLOG_RECOMMENDED_PARALLEL,
    clamp_backlog_parallel,
    needs_high_parallel_confirm,
)

LOCALES = Path(__file__).resolve().parents[1] / "backend" / "locales"


# ══════════════════════════════════════════════════════════════════
# Saf politika
# ══════════════════════════════════════════════════════════════════

def test_options_are_one_to_max():
    assert BACKLOG_PARALLEL_OPTIONS == tuple(range(1, BACKLOG_MAX_PARALLEL + 1))
    assert BACKLOG_MAX_PARALLEL == 6
    assert BACKLOG_CONFIRM_ABOVE == 4
    assert BACKLOG_RECOMMENDED_PARALLEL in BACKLOG_PARALLEL_OPTIONS
    assert not needs_high_parallel_confirm(BACKLOG_RECOMMENDED_PARALLEL)


@pytest.mark.parametrize(("raw", "expected"), [(-3, 1), (0, 1), (1, 1), (4, 4), (6, 6), (7, 6), (64, 6)])
def test_clamp(raw, expected):
    assert clamp_backlog_parallel(raw) == expected


@pytest.mark.parametrize(("n", "expected"), [(1, False), (3, False), (4, False), (5, True), (6, True)])
def test_needs_confirm_only_above_four(n, expected):
    assert needs_high_parallel_confirm(n) is expected


def test_worktree_slot_cap_matches_max_parallel():
    """Slot tavanı seçilebilir üst sınırdan küçükse 5/6 seçimi sessizce 4'e düşer."""
    from backend.config import Settings
    from backend.features.backlog_executor._worktrees import DEFAULT_MAX_SLOTS

    assert DEFAULT_MAX_SLOTS == BACKLOG_MAX_PARALLEL
    assert Settings.model_fields["backlog_worktree_max_slots"].default == BACKLOG_MAX_PARALLEL


# ══════════════════════════════════════════════════════════════════
# Menü — seçim listesi ve onay akışı
# ══════════════════════════════════════════════════════════════════

def _messenger():
    m = MagicMock()
    m.send_list = AsyncMock()
    m.send_buttons = AsyncMock()
    m.send_text = AsyncMock()
    return m


def _backlog_session():
    return {"lang": "tr", "_pending_parallel": {"cmd": "backlog", "params": {"project_id": "demo"}}}


@pytest.mark.asyncio
async def test_picker_lists_one_to_six_with_star_and_warnings():
    from backend.features import menu

    m = _messenger()
    with patch.object(menu, "_get_messenger", return_value=m):
        await menu.send_backlog_parallel_picker("u1", "tr", "Kaç agent?")

    m.send_buttons.assert_not_called()  # WhatsApp butonu en çok 3 — liste şart
    sections = m.send_list.await_args.args[2]
    rows = sections[0]["rows"]
    assert [r["id"] for r in rows] == [f"parallel_{n}" for n in range(1, 7)]
    titles = {r["id"]: r["title"] for r in rows}
    assert "★" in titles["parallel_3"]
    assert all("★" not in titles[f"parallel_{n}"] for n in (1, 2, 4, 5, 6))
    assert all("⚠️" in titles[f"parallel_{n}"] for n in (5, 6))
    assert all("⚠️" not in titles[f"parallel_{n}"] for n in (1, 2, 3, 4))


@pytest.mark.asyncio
@pytest.mark.parametrize("n", [1, 3, 4])
async def test_select_up_to_four_goes_straight_to_model(n):
    from backend.features import menu

    m = _messenger()
    session = _backlog_session()
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu, "_send_model_picker", AsyncMock()) as model_picker:
        await menu.handle_menu_reply("u1", f"parallel_{n}", session)
        model_picker.assert_not_awaited()          # EXEC-ITEM-MODEL-1: önce model kipi sorulur
        await menu.handle_menu_reply("u1", "backlogmode_auto", session)

    assert session["_pending_parallel"]["params"]["parallel"] == n
    model_picker.assert_awaited_once()
    m.send_buttons.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("n", [5, 6])
async def test_select_above_four_asks_confirmation(n):
    from backend.features import menu

    m = _messenger()
    session = _backlog_session()
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu, "_send_model_picker", AsyncMock()) as model_picker:
        await menu.handle_menu_reply("u1", f"parallel_{n}", session)

    assert "parallel" not in session["_pending_parallel"]["params"]
    model_picker.assert_not_awaited()
    buttons = m.send_buttons.await_args.args[2]
    assert [b["id"] for b in buttons] == [f"parallelhi_ok_{n}", "parallel_4", "parallelhi_no"]
    assert all(len(b["title"]) <= 20 for b in buttons)  # WhatsApp buton başlığı sınırı


@pytest.mark.asyncio
async def test_select_above_max_is_clamped_then_confirmed():
    from backend.features import menu

    m = _messenger()
    session = _backlog_session()
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu, "_send_model_picker", AsyncMock()):
        await menu.handle_menu_reply("u1", "parallel_9", session)

    assert m.send_buttons.await_args.args[2][0]["id"] == "parallelhi_ok_6"


@pytest.mark.asyncio
async def test_confirm_yes_saves_parallel_and_moves_to_model():
    from backend.features import menu

    m = _messenger()
    session = _backlog_session()
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu, "_send_model_picker", AsyncMock()) as model_picker:
        await menu.handle_menu_reply("u1", "parallelhi_ok_6", session)
        await menu.handle_menu_reply("u1", "backlogmode_auto", session)

    assert session["_pending_parallel"]["params"]["parallel"] == 6
    model_picker.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirm_safe_option_runs_with_four():
    from backend.features import menu

    m = _messenger()
    session = _backlog_session()
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu, "_send_model_picker", AsyncMock()) as model_picker:
        await menu.handle_menu_reply("u1", "parallel_4", session)
        await menu.handle_menu_reply("u1", "backlogmode_auto", session)

    assert session["_pending_parallel"]["params"]["parallel"] == 4
    model_picker.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirm_no_cancels_pending():
    from backend.features import menu

    m = _messenger()
    session = _backlog_session()
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu, "_send_model_picker", AsyncMock()) as model_picker:
        await menu.handle_menu_reply("u1", "parallelhi_no", session)

    assert "_pending_parallel" not in session
    model_picker.assert_not_awaited()
    m.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirm_without_pending_backlog_is_rejected():
    from backend.features import menu

    m = _messenger()
    session = {"lang": "tr"}
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu, "_send_model_picker", AsyncMock()) as model_picker:
        await menu.handle_menu_reply("u1", "parallelhi_ok_5", session)

    model_picker.assert_not_awaited()
    m.send_text.assert_awaited_once()


# ══════════════════════════════════════════════════════════════════
# rcc backlog_run aracı
# ══════════════════════════════════════════════════════════════════

def test_rcc_rejects_parallel_above_max():
    from backend.routers.remote_cc import _tools

    with pytest.raises(ValidationError):
        _tools.BacklogRunParams(project_id="demo", parallel=7)


@pytest.mark.asyncio
@pytest.mark.parametrize("n", [5, 6])
async def test_rcc_high_parallel_needs_confirm_flag(n):
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo", parallel=n)
    with patch("backend.store.repositories.project_repo.project_get", AsyncMock()) as project_get:
        with pytest.raises(_tools.RemoteCcToolError) as exc_info:
            await _tools.BacklogRunTool().execute(params)
    assert exc_info.value.code == "high_parallel_needs_confirm"
    assert "confirm_high_parallel" in exc_info.value.message
    project_get.assert_not_awaited()  # onaysız istek hiçbir şeye dokunmaz


@pytest.mark.asyncio
async def test_rcc_high_parallel_with_confirm_passes_gate():
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="ghost", parallel=6, confirm_high_parallel=True)
    with patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=None)):
        with pytest.raises(_tools.RemoteCcToolError) as exc_info:
            await _tools.BacklogRunTool().execute(params)
    # Kapıyı geçti, sıradaki kontrolde (proje) durdu.
    assert exc_info.value.code == "project_not_found"


@pytest.mark.asyncio
async def test_rcc_four_needs_no_confirm():
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="ghost", parallel=4)
    with patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=None)):
        with pytest.raises(_tools.RemoteCcToolError) as exc_info:
            await _tools.BacklogRunTool().execute(params)
    assert exc_info.value.code == "project_not_found"


def test_internal_endpoint_rejects_parallel_above_max():
    from backend.routers.internal_router import BacklogExecuteRequest

    BacklogExecuteRequest(project_id="demo", parallel=6)
    with pytest.raises(ValidationError):
        BacklogExecuteRequest(project_id="demo", parallel=7)


# ══════════════════════════════════════════════════════════════════
# Runner güvenlik tavanı
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize(("requested", "effective"), [(12, 6), (6, 6), (2, 2), (0, 1)])
async def test_runner_clamps_parallel(requested, effective):
    from backend.features.backlog_executor.runner import BacklogExecutorAgent

    agent = BacklogExecutorAgent()
    # EXEC-AUTO-CONTINUE-1: `_run_locked` sahte (sonuç sözlüğü dönmüyor) — otomatik
    # devam 0 iken tek koşu, eski yoldan; burada sınanan yalnız paralel tavanı.
    with patch.object(BacklogExecutorAgent, "_run_locked", AsyncMock(return_value="ok")) as locked:
        await agent.run("clamp-demo", parallel=requested, auto_continue=0)
    assert locked.await_args.args[3] == effective


# ══════════════════════════════════════════════════════════════════
# i18n
# ══════════════════════════════════════════════════════════════════

NEW_KEYS = ("btn_high", "high_confirm", "high_yes", "high_safe", "high_no", "high_cancelled")


@pytest.mark.parametrize("lang", ["tr", "en"])
def test_i18n_keys_present_and_titles_fit(lang):
    data = json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))["parallel"]
    for key in NEW_KEYS:
        assert data.get(key), f"{lang}: parallel.{key} eksik"
    # WhatsApp: liste satırı başlığı ≤ 24, buton başlığı ≤ 20 karakter.
    for key in ("btn", "btn_rec", "btn_high"):
        assert len(data[key].format(n=6)) <= 24
    for key in ("high_yes", "high_safe"):
        assert len(data[key].format(n=6)) <= 20
    assert len(data["high_no"]) <= 20
    assert "{n}" in data["high_confirm"] and "{safe}" in data["high_confirm"]
