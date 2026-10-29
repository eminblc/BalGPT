"""SCAN-SUSPEND-1 — tarama özelliği askıdayken kullanıcıya açık hiçbir yoldan başlamaz."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException


@pytest.fixture
def scan_off(monkeypatch):
    from backend.config import settings
    monkeypatch.setattr(settings, "scan_enabled", False, raising=False)


@pytest.fixture
def scan_on(monkeypatch):
    from backend.config import settings
    monkeypatch.setattr(settings, "scan_enabled", True, raising=False)


def _messenger():
    m = MagicMock()
    m.send_text = AsyncMock()
    m.send_buttons = AsyncMock()
    m.send_list = AsyncMock()
    return m


def test_default_is_suspended():
    from backend.config import Settings
    assert Settings.model_fields["scan_enabled"].default is False


def test_scan_command_hidden_only_when_suspended(scan_off, monkeypatch):
    from backend.config import settings
    from backend.guards.commands import registry
    assert "/scan" not in registry.visible_ids()
    monkeypatch.setattr(settings, "scan_enabled", True)
    assert "/scan" in registry.visible_ids()


def test_telegram_menu_skips_hidden_commands(scan_off):
    from backend.services.telegram_command_sync import TelegramCommandSyncer
    names = [c["command"] for c in TelegramCommandSyncer()._build_commands()]
    assert "scan" not in names and "help" in names


async def test_typed_scan_replies_suspended_and_starts_nothing(scan_off):
    from backend.guards.commands import registry
    m = _messenger()
    with patch("backend.adapters.messenger.get_messenger", return_value=m):
        await registry.get("/scan").execute("u1", "security", {"lang": "tr"})
    assert "askıya alındı" in m.send_text.await_args.args[1]
    m.send_buttons.assert_not_awaited()


async def test_stale_menu_flow_does_not_trigger(scan_off):
    from backend.features import menu
    m = _messenger()
    session = {"lang": "tr", "_pending_parallel": {"cmd": "scan", "params": {"project_id": "p"}}}
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch("backend.adapters.messenger.get_messenger", return_value=m), \
         patch("httpx.AsyncClient") as client:
        await menu._trigger_scan_or_all_scans("u1", session)
    client.assert_not_called()
    assert "askıya alındı" in m.send_text.await_args.args[1]


def test_help_rows_and_texts_follow_flag(scan_off, monkeypatch):
    from backend.config import settings
    from backend.guards.commands import help_cmd
    assert help_cmd._scan_rows("tr") == []
    assert "/scan" not in help_cmd._fallback_text("tr", "")
    monkeypatch.setattr(settings, "scan_enabled", True)
    assert [r["id"] for r in help_cmd._scan_rows("tr")] == ["cmd_scan", "scan_status", "scan_cancel"]
    assert "/scan" in help_cmd._fallback_text("tr", "")


def test_schedule_usage_follows_flag(scan_off, monkeypatch):
    from backend.config import settings
    from backend.guards.commands.schedule_cmd import _usage_text
    assert "/schedule scan" not in _usage_text("tr")
    monkeypatch.setattr(settings, "scan_enabled", True)
    assert "/schedule scan" in _usage_text("tr")


def test_dashboard_scanner_section_hidden(scan_off):
    from backend.guards.commands._dashboard_data import DashboardData
    from backend.guards.commands._dashboard_sections import ScannerSection
    assert ScannerSection().render(DashboardData(now=0.0), "tr") == ""


async def test_scheduled_scan_jobs_are_skipped(scan_off):
    from backend.features import scheduler_actions
    with patch("backend.features.scan_pipeline.scanner_agent.ScannerAgent") as agent:
        await scheduler_actions._ACTION_REGISTRY["run_scanner"]("", {"scan_type": "security", "project_id": "p"})
    agent.assert_not_called()


def test_nl_schedule_rejects_scanner_when_suspended(scan_off):
    from backend.features.nl_scheduler.parser import _valid_action_types
    assert "run_scanner" not in _valid_action_types()
    assert "run_backlog_executor" in _valid_action_types()


def test_start_endpoints_return_503(scan_off):
    from backend.routers import internal_router
    with pytest.raises(HTTPException) as exc:
        internal_router._require_scan_enabled()
    assert exc.value.status_code == 503
    gated = {
        route.path for route in internal_router.router.routes
        if any(d.call is internal_router._require_scan_enabled for d in route.dependant.dependencies)
    }
    assert {p.split("/internal")[-1] for p in gated} == {
        "/scan/trigger", "/scanner/trigger", "/scanner/trigger-all", "/reviewer/trigger",
    }


def test_endpoint_gate_open_when_enabled(scan_on):
    from backend.routers import internal_router
    assert internal_router._require_scan_enabled() is None
