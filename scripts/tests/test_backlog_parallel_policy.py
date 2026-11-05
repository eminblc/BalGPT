"""EXEC-PARALLEL-CAP-1 / EXEC-PARALLEL-HW-1 — backlog paralel üst sınırı ve onay eşiği.

Tasarım notu: paralel 1–6 seçilebilir; 5 ve 6 "owner misin?" onayı
ister. Tasarım notu: sınır donanımdan hesaplanır, RAM değişince kendini uyarlar —
15 GB / 16 iş parçacığında sonuç yine 6 / 4 / 3. Kapsam: saf hesap, kaynak okuyucu,
`.env` sabitlemesi, menü seçim listesi + onay akışı, rcc `backlog_run` aracının üst
sınırı + onay bayrağı, iç uç, runner'ın güvenlik tavanı ve i18n metinleri.

conftest `_pinned_parallel_limits` sınırı 15 GB / 16'ya sabitler (makineden bağımsız).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from backend.features.backlog_executor import parallel_policy as pp
from backend.features.backlog_executor._parallel_limits_source import (
    HostResources,
    load_parallel_limits,
    read_host_resources,
    read_total_ram_gb,
)
from backend.features.backlog_executor.parallel_policy import (
    HARD_CAP,
    ParallelLimits,
    clamp_backlog_parallel,
    current_limits,
    needs_high_parallel_confirm,
)

LOCALES = Path(__file__).resolve().parents[1] / "backend" / "locales"


def _triple(lim: ParallelLimits) -> tuple[int, int, int]:
    return (lim.max, lim.confirm_above, lim.recommended)


# ══════════════════════════════════════════════════════════════════
# Saf hesap — donanımdan sınır
# ══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(("ram", "threads", "expected"), [
    (15.0, 16, (6, 4, 3)),     # 2026-10-08 sunucusu — eski sabitler aynen
    (15.3, 16, (6, 4, 3)),     # 16 GB takılı makinenin MemTotal'ı (~15,3 GiB)
    (38.5, 16, (8, 5, 4)),     # 2026-10-27: RAM eklendi — sınırı çekirdek koyar
    (64.0, 32, (10, 7, 5)),    # büyük makine — HARD_CAP
    (12.0, 16, (4, 3, 2)),     # RAM kıt — sınırı bellek koyar
    (7.0, 4, (1, 1, 1)),       # çok küçük — en az 1
    (4.0, 2, (1, 1, 1)),       # rezervden az RAM — yine 1
])
def test_from_resources(ram, threads, expected):
    assert _triple(ParallelLimits.from_resources(ram, threads)) == expected


def test_hard_cap_fits_whatsapp_list():
    assert HARD_CAP <= 10  # WhatsApp liste mesajı en çok 10 satır
    assert ParallelLimits.from_resources(512, 256).max == HARD_CAP


@pytest.mark.parametrize("ram", [8, 15, 16, 24, 38.5, 64, 128])
@pytest.mark.parametrize("threads", [2, 4, 8, 16, 32])
def test_limits_are_consistent(ram, threads):
    lim = ParallelLimits.from_resources(ram, threads)
    assert 1 <= lim.recommended <= lim.confirm_above <= lim.max <= HARD_CAP
    assert lim.options == tuple(range(1, lim.max + 1))
    assert not lim.needs_confirm(lim.recommended)


def test_bridge_gate_fits_full_executor_merge_agent_and_interactive():
    """EXEC-MERGE-WORKER-1: birleştirme ajanı slotlara EK; Bridge kapısı onu ve kullanıcıyı kuyruğa düşürmez."""
    from backend.config import Settings

    bridge = Path(__file__).resolve().parents[1] / "claude-code-bridge" / "_cli_gate.js"
    default = int(re.search(r"DEFAULT_MAX_CONCURRENT = (\d+);", bridge.read_text(encoding="utf-8")).group(1))
    example = Path(__file__).resolve().parents[1] / "backend" / ".env.example"
    documented = int(re.search(r"^BRIDGE_MAX_CONCURRENT_QUERIES=(\d+)$", example.read_text(encoding="utf-8"), re.M).group(1))
    merge_agent, main_session = 1, 1
    chat = Settings.model_fields["remote_cc_chat_max_concurrent"].default
    assert default == documented
    assert default >= HARD_CAP + merge_agent + chat + main_session


def test_overrides_max_only_derives_others():
    lim = ParallelLimits.from_resources(38.5, 16).with_overrides(max=6)
    assert _triple(lim) == (6, 4, 3)
    assert lim.overridden


def test_overrides_all_three_and_consistency():
    base = ParallelLimits.from_resources(15, 16)
    assert _triple(base.with_overrides(max=9, confirm_above=7, recommended=5)) == (9, 7, 5)
    # Tutarsız değerler sıraya çekilir: öneri ≤ onay ≤ max ≤ HARD_CAP.
    assert _triple(base.with_overrides(max=40, confirm_above=50, recommended=60)) == (HARD_CAP,) * 3
    assert _triple(base.with_overrides(confirm_above=2)) == (6, 2, 2)


def test_no_override_returns_same_object():
    base = ParallelLimits.from_resources(15, 16)
    assert base.with_overrides() is base


# ══════════════════════════════════════════════════════════════════
# Kaynak okuyucu (adaptör)
# ══════════════════════════════════════════════════════════════════

def test_read_total_ram_from_meminfo(tmp_path):
    f = tmp_path / "meminfo"
    f.write_text("MemTotal:       40405684 kB\nMemFree:  1 kB\n", encoding="ascii")
    assert read_total_ram_gb(f) == pytest.approx(38.53, abs=0.01)


@pytest.mark.parametrize("content", [None, "", "MemFree: 1 kB\n", "MemTotal: abc kB\n"])
def test_unreadable_meminfo_falls_back(tmp_path, content):
    f = tmp_path / "meminfo"
    if content is not None:
        f.write_text(content, encoding="ascii")
    assert read_total_ram_gb(f) is None
    res = read_host_resources(meminfo=f, cpu_count=lambda: None)
    assert res == HostResources(pp.FALLBACK_RAM_GB, pp.FALLBACK_CPU_THREADS)
    assert _triple(load_parallel_limits(res, SimpleNamespace())) == (6, 4, 3)


def test_load_applies_env_overrides():
    res = HostResources(38.5, 16)
    assert _triple(load_parallel_limits(res, SimpleNamespace(backlog_parallel_max=0))) == (8, 5, 4)
    env = SimpleNamespace(backlog_parallel_max=5, backlog_parallel_confirm_above=0,
                          backlog_parallel_recommended=2)
    assert _triple(load_parallel_limits(res, env)) == (5, 3, 2)


def test_settings_declare_override_fields():
    from backend.config import Settings

    for name in ("backlog_parallel_max", "backlog_parallel_confirm_above",
                 "backlog_parallel_recommended"):
        assert Settings.model_fields[name].default == 0


# ══════════════════════════════════════════════════════════════════
# Etkin sınır — tek kaynak ve geriye uyum
# ══════════════════════════════════════════════════════════════════

def test_pinned_limits_match_2026_10_08_values():
    assert _triple(current_limits()) == (6, 4, 3)
    assert pp.BACKLOG_MAX_PARALLEL == 6
    assert pp.BACKLOG_CONFIRM_ABOVE == 4
    assert pp.BACKLOG_RECOMMENDED_PARALLEL == 3
    assert pp.BACKLOG_PARALLEL_OPTIONS == (1, 2, 3, 4, 5, 6)


def test_legacy_names_follow_active_limits(monkeypatch):
    monkeypatch.setattr(pp, "_active", ParallelLimits.from_resources(38.5, 16))
    assert pp.BACKLOG_MAX_PARALLEL == 8
    assert pp.BACKLOG_PARALLEL_OPTIONS == tuple(range(1, 9))
    with pytest.raises(AttributeError):
        pp.NOT_A_LIMIT  # noqa: B018


@pytest.mark.parametrize(("raw", "expected"), [(-3, 1), (0, 1), (1, 1), (4, 4), (6, 6), (7, 6), (64, 6)])
def test_clamp(raw, expected):
    assert clamp_backlog_parallel(raw) == expected


@pytest.mark.parametrize(("n", "expected"), [(1, False), (3, False), (4, False), (5, True), (6, True)])
def test_needs_confirm_only_above_four(n, expected):
    assert needs_high_parallel_confirm(n) is expected


def test_worktree_slot_cap_follows_max_parallel(monkeypatch):
    """Slot tavanı seçilebilir üst sınırdan küçükse yüksek seçim sessizce düşer."""
    from backend.config import Settings
    from backend.features.backlog_executor._worktrees import default_max_slots, slot_count

    assert Settings.model_fields["backlog_worktree_max_slots"].default == 0  # 0 = max'ı izle
    assert default_max_slots() == 6
    monkeypatch.setattr(pp, "_active", ParallelLimits.from_resources(38.5, 16))
    assert default_max_slots() == 8
    assert slot_count(8, 20, 0) == 8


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


def test_rcc_and_internal_follow_hardware_limits(monkeypatch):
    from backend.routers.internal_router import BacklogExecuteRequest
    from backend.routers.remote_cc import _tools

    monkeypatch.setattr(pp, "_active", ParallelLimits.from_resources(38.5, 16))
    assert _tools.BacklogRunParams(project_id="demo", parallel=8).parallel == 8
    BacklogExecuteRequest(project_id="demo", parallel=8)
    with pytest.raises(ValidationError):
        _tools.BacklogRunParams(project_id="demo", parallel=9)
    with pytest.raises(ValidationError):
        BacklogExecuteRequest(project_id="demo", parallel=9)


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
    assert all(k in data["high_confirm"] for k in ("{n}", "{safe}", "{ram}"))
