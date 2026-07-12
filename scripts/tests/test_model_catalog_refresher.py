"""ModelCatalogRefresher testleri — yeni model/CLI sürümü bildirimi (sert kural: değişiklik yoksa sessiz)."""
import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from backend.services.model_catalog_refresher import ModelCatalogRefresher


def _refresher(notify: AsyncMock | None = None) -> tuple[ModelCatalogRefresher, AsyncMock]:
    notify = notify or AsyncMock()
    return ModelCatalogRefresher(notify, check_interval_seconds=3600), notify


def _mock_catalog(models: list[dict]) -> MagicMock:
    catalog = MagicMock()
    catalog.refresh = AsyncMock(return_value=models)
    return catalog


# ── _check_models ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_first_run_saves_baseline_without_notifying():
    refresher, notify = _refresher()
    models = [{"id": "claude-opus-4-8", "display_name": "Claude Opus 4.8"}]
    catalog = _mock_catalog(models)

    mock_settings = MagicMock()
    mock_settings.owner_id = "owner-1"

    with patch("backend.services.model_catalog_refresher.settings", mock_settings), \
         patch("backend.adapters.llm.model_catalog.get_model_catalog", return_value=catalog), \
         patch("backend.store.repositories.settings_repo.user_setting_get", AsyncMock(return_value=None)) as get_mock, \
         patch("backend.store.repositories.settings_repo.user_setting_set", AsyncMock()) as set_mock:
        await refresher._check_models()

    notify.assert_not_called()
    set_mock.assert_awaited_once()
    saved_key, saved_value = set_mock.await_args.args[1], set_mock.await_args.args[2]
    assert saved_key == "known_model_ids"
    assert json.loads(saved_value) == ["claude-opus-4-8"]


@pytest.mark.asyncio
async def test_new_model_triggers_single_notification_and_updates_baseline():
    refresher, notify = _refresher()
    models = [
        {"id": "claude-opus-4-8", "display_name": "Claude Opus 4.8"},
        {"id": "claude-sonnet-6", "display_name": "Claude Sonnet 6"},
    ]
    catalog = _mock_catalog(models)

    mock_settings = MagicMock()
    mock_settings.owner_id = "owner-1"

    stored = json.dumps(["claude-opus-4-8"])

    with patch("backend.services.model_catalog_refresher.settings", mock_settings), \
         patch("backend.adapters.llm.model_catalog.get_model_catalog", return_value=catalog), \
         patch("backend.store.repositories.settings_repo.user_setting_get", AsyncMock(return_value=stored)), \
         patch("backend.store.repositories.settings_repo.user_setting_set", AsyncMock()) as set_mock:
        await refresher._check_models()

    notify.assert_awaited_once()
    notified_text = notify.await_args.args[0]
    assert "claude-sonnet-6" in notified_text
    assert "sonnet6" in notified_text
    # Baseline artık her iki model ID'sini de içermeli
    saved_value = set_mock.await_args.args[2]
    assert set(json.loads(saved_value)) == {"claude-opus-4-8", "claude-sonnet-6"}


@pytest.mark.asyncio
async def test_no_new_models_sends_no_notification():
    refresher, notify = _refresher()
    models = [{"id": "claude-opus-4-8", "display_name": "Claude Opus 4.8"}]
    catalog = _mock_catalog(models)

    mock_settings = MagicMock()
    mock_settings.owner_id = "owner-1"
    stored = json.dumps(["claude-opus-4-8"])

    with patch("backend.services.model_catalog_refresher.settings", mock_settings), \
         patch("backend.adapters.llm.model_catalog.get_model_catalog", return_value=catalog), \
         patch("backend.store.repositories.settings_repo.user_setting_get", AsyncMock(return_value=stored)), \
         patch("backend.store.repositories.settings_repo.user_setting_set", AsyncMock()) as set_mock:
        await refresher._check_models()

    notify.assert_not_called()
    set_mock.assert_not_called()  # değişiklik yok — baseline'a bile dokunma


@pytest.mark.asyncio
async def test_no_owner_id_skips_check_entirely():
    refresher, notify = _refresher()
    mock_settings = MagicMock()
    mock_settings.owner_id = ""

    with patch("backend.services.model_catalog_refresher.settings", mock_settings):
        await refresher._check_models()

    notify.assert_not_called()


@pytest.mark.asyncio
async def test_live_api_unreachable_does_not_touch_baseline():
    refresher, notify = _refresher()
    catalog = _mock_catalog([])  # refresh() boş liste döndü — API'ye erişilemedi

    mock_settings = MagicMock()
    mock_settings.owner_id = "owner-1"

    with patch("backend.services.model_catalog_refresher.settings", mock_settings), \
         patch("backend.adapters.llm.model_catalog.get_model_catalog", return_value=catalog), \
         patch("backend.store.repositories.settings_repo.user_setting_get", AsyncMock()) as get_mock, \
         patch("backend.store.repositories.settings_repo.user_setting_set", AsyncMock()) as set_mock:
        await refresher._check_models()

    notify.assert_not_called()
    get_mock.assert_not_called()
    set_mock.assert_not_called()


# ── _check_cli_version ────────────────────────────────────────────

def _http_response(version: str):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"version": version}
    return resp


@pytest.mark.asyncio
async def test_cli_same_version_sends_no_notification(tmp_path):
    pkg = tmp_path / "package.json"
    pkg.write_text(json.dumps({"version": "2.1.101"}))

    refresher, notify = _refresher()
    mock_settings = MagicMock()
    mock_settings.owner_id = "owner-1"

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(return_value=_http_response("2.1.101"))

    with patch("backend.services.model_catalog_refresher.settings", mock_settings), \
         patch("backend.services.model_catalog_refresher._CLI_PACKAGE_JSON", pkg), \
         patch("backend.services.model_catalog_refresher.httpx.AsyncClient", return_value=mock_client):
        await refresher._check_cli_version()

    notify.assert_not_called()


@pytest.mark.asyncio
async def test_cli_newer_version_notifies_once_then_stays_silent(tmp_path):
    pkg = tmp_path / "package.json"
    pkg.write_text(json.dumps({"version": "2.1.101"}))

    refresher, notify = _refresher()
    mock_settings = MagicMock()
    mock_settings.owner_id = "owner-1"

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(return_value=_http_response("2.1.102"))

    # 1. çalıştırma — henüz bildirilmemiş sürüm → bildirim gider
    with patch("backend.services.model_catalog_refresher.settings", mock_settings), \
         patch("backend.services.model_catalog_refresher._CLI_PACKAGE_JSON", pkg), \
         patch("backend.services.model_catalog_refresher.httpx.AsyncClient", return_value=mock_client), \
         patch("backend.store.repositories.settings_repo.user_setting_get", AsyncMock(return_value=None)), \
         patch("backend.store.repositories.settings_repo.user_setting_set", AsyncMock()) as set_mock:
        await refresher._check_cli_version()
    notify.assert_awaited_once()
    assert set_mock.await_args.args[2] == "2.1.102"

    # 2. çalıştırma — aynı sürüm zaten bildirilmiş → tekrar bildirim GİTMEMELİ (spam yok)
    notify.reset_mock()
    with patch("backend.services.model_catalog_refresher.settings", mock_settings), \
         patch("backend.services.model_catalog_refresher._CLI_PACKAGE_JSON", pkg), \
         patch("backend.services.model_catalog_refresher.httpx.AsyncClient", return_value=mock_client), \
         patch("backend.store.repositories.settings_repo.user_setting_get", AsyncMock(return_value="2.1.102")):
        await refresher._check_cli_version()
    notify.assert_not_called()
