"""RemoteCcConfigValidator testleri — AUDIT-018.

Kapsam: eksik zorunlu sırların tespiti, tam yapılandırmada sessizlik, boş
scope uyarısı ve doğrulamanın exception fırlatmaması (startup'ı düşürmemeli).
"""
from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

from pydantic import SecretStr

from backend import config as config_module
from backend.features.remote_cc.config_check import RemoteCcConfigValidator


def _mock_settings(
    *,
    client_id: str = "dev-machine",
    client_secret: str = "s3cr3t",
    jwt_secret: str = "test-jwt-secret-not-real-0123456789",
    allowed_scopes: str = "chat,jobs:read",
) -> MagicMock:
    s = MagicMock()
    s.remote_cc_client_id = client_id
    s.remote_cc_client_secret = SecretStr(client_secret)
    s.remote_cc_jwt_secret = SecretStr(jwt_secret)
    s.remote_cc_allowed_scopes_set = {p.strip() for p in allowed_scopes.split(",") if p.strip()}
    return s


def test_full_config_reports_nothing():
    with patch.object(config_module, "settings", _mock_settings()):
        validator = RemoteCcConfigValidator()
        assert validator.missing_required() == []
        assert validator.missing_optional() == []


def test_empty_jwt_secret_is_reported():
    with patch.object(config_module, "settings", _mock_settings(jwt_secret="")):
        names = [i.setting for i in RemoteCcConfigValidator().missing_required()]
        assert names == ["REMOTE_CC_JWT_SECRET"]


def test_empty_client_credentials_are_reported():
    with patch.object(config_module, "settings", _mock_settings(client_id="", client_secret="")):
        names = [i.setting for i in RemoteCcConfigValidator().missing_required()]
        assert names == ["REMOTE_CC_CLIENT_ID", "REMOTE_CC_CLIENT_SECRET"]


def test_empty_allowed_scopes_is_optional_warning():
    with patch.object(config_module, "settings", _mock_settings(allowed_scopes="")):
        validator = RemoteCcConfigValidator()
        assert validator.missing_required() == []
        assert [i.setting for i in validator.missing_optional()] == ["REMOTE_CC_ALLOWED_SCOPES"]


def test_log_report_emits_error_and_does_not_raise(caplog):
    with patch.object(config_module, "settings", _mock_settings(jwt_secret="", allowed_scopes="")):
        with caplog.at_level(logging.WARNING, logger="backend.features.remote_cc.config_check"):
            RemoteCcConfigValidator().log_report()
    levels = {r.levelno for r in caplog.records}
    assert logging.ERROR in levels
    assert logging.WARNING in levels
    assert any("REMOTE_CC_JWT_SECRET" in r.getMessage() for r in caplog.records)
