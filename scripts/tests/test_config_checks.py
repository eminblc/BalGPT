"""BRIDGE-TIMEOUT-INVARIANT-1: Python Bridge okuma süresi >= Bridge CLI süresi denetimi."""
from __future__ import annotations

import logging
from types import SimpleNamespace

from backend.config import Settings
from backend.config_checks import BridgeTimeoutOrderCheck, run_config_checks


def _settings(client_s: int, cli_ms: int) -> SimpleNamespace:
    return SimpleNamespace(bridge_client_timeout=client_s, claude_code_timeout_ms=cli_ms)


def test_settings_mirrors_claude_code_timeout_ms(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_TIMEOUT_MS", "9000000")
    assert Settings().claude_code_timeout_ms == 9_000_000


def test_settings_default_claude_code_timeout_matches_bridge_default():
    assert Settings.model_fields["claude_code_timeout_ms"].default == 7_200_000


def test_warns_when_cli_timeout_exceeds_client_timeout(caplog):
    with caplog.at_level(logging.WARNING):
        warnings = run_config_checks(_settings(client_s=3600, cli_ms=7_200_000))
    assert len(warnings) == 1
    assert "CLAUDE_CODE_TIMEOUT_MS" in warnings[0]
    assert "BRIDGE_CLIENT_TIMEOUT" in warnings[0]
    assert any("CLAUDE_CODE_TIMEOUT_MS" in r.getMessage() for r in caplog.records)


def test_no_warning_when_equal(caplog):
    with caplog.at_level(logging.WARNING):
        assert run_config_checks(_settings(client_s=7200, cli_ms=7_200_000)) == []
    assert not caplog.records


def test_no_warning_when_client_timeout_larger():
    assert run_config_checks(_settings(client_s=7300, cli_ms=7_200_000)) == []


def test_check_is_individually_usable():
    assert BridgeTimeoutOrderCheck().check(_settings(1, 2000)) is not None
    assert BridgeTimeoutOrderCheck().check(_settings(2, 2000)) is None
