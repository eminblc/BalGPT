"""ModelCatalog testleri — canlı Anthropic Models API + statik fallback (BACKLOG: otomatik model kataloğu)."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from backend.adapters.llm.model_catalog import (
    ModelCatalog,
    derive_alias,
    is_valid_effort_level,
    supports_xhigh_effort,
)


def _mock_settings(api_key: str = "test-key", refresh_hours: int = 24) -> MagicMock:
    settings = MagicMock()
    settings.anthropic_api_key.get_secret_value.return_value = api_key
    settings.model_catalog_refresh_hours = refresh_hours
    return settings


def _http_response(status_ok: bool, payload: dict | None = None):
    resp = MagicMock()
    if status_ok:
        resp.raise_for_status = MagicMock()
        resp.json.return_value = payload
    else:
        resp.raise_for_status = MagicMock(side_effect=RuntimeError("boom"))
    return resp


# ── derive_alias ──────────────────────────────────────────────────

def test_derive_alias_strips_claude_prefix_and_normalizes():
    assert derive_alias("Claude Sonnet 6") == "sonnet6"
    assert derive_alias("Claude Opus 5") == "opus5"
    assert derive_alias("claude Haiku 6") == "haiku6"


def test_derive_alias_empty_input():
    assert derive_alias("") == ""
    assert derive_alias(None) == ""


# ── is_valid_effort_level ─────────────────────────────────────────

def test_is_valid_effort_level():
    assert is_valid_effort_level("low")
    assert is_valid_effort_level("max")
    # EXEC-EFFORT-XHIGH-1: CLI 2.1.258 seviye listesi
    # ["low","medium","high","xhigh","max"] (binary: var Sy=[...])
    assert is_valid_effort_level("xhigh")
    assert not is_valid_effort_level("ultra")
    assert not is_valid_effort_level(None)


@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        # EXEC-EFFORT-XHIGH-1 — CLI 2.1.258 binary kataloğundaki `xhigh_effort`
        # capability'si + canlı `--effort xhigh` testinde okunan $CLAUDE_EFFORT.
        ("claude-sonnet-5", True),
        ("claude-opus-4-7", True),
        ("claude-opus-4-8", True),
        ("claude-opus-5", True),
        ("claude-fable-5", True),
        ("claude-fable-5-1", True),
        # Bunlarda CLI xhigh'i sessizce 'high'a düşürüyor (canlı doğrulandı):
        ("claude-sonnet-4-6", False),
        ("claude-opus-4-6", False),
        # Haiku --effort'u hiç uygulamaz:
        ("claude-haiku-4-5-20251001", False),
        ("", False),
    ],
)
def test_supports_xhigh_effort_matches_cli_catalog(model_id, expected):
    assert supports_xhigh_effort(model_id) is expected
    assert ModelCatalog.supports_xhigh_effort(model_id) is expected


# ── refresh() ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_refresh_success_parses_and_caches():
    catalog = ModelCatalog()
    payload = {"data": [{"id": "claude-sonnet-6", "display_name": "Claude Sonnet 6"}]}
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(return_value=_http_response(True, payload))

    with patch("backend.adapters.llm.model_catalog.settings", _mock_settings()), \
         patch("backend.adapters.llm.model_catalog.httpx.AsyncClient", return_value=mock_client):
        models = await catalog.refresh(force=True)

    assert models == payload["data"]
    # İkinci çağrı (force=False, TTL dolmadı) yeniden fetch yapmamalı
    with patch("backend.adapters.llm.model_catalog.httpx.AsyncClient") as client_cls:
        models2 = await catalog.refresh()
    client_cls.assert_not_called()
    assert models2 == payload["data"]


@pytest.mark.asyncio
async def test_refresh_api_error_returns_empty_without_raising():
    catalog = ModelCatalog()
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(side_effect=RuntimeError("network down"))

    with patch("backend.adapters.llm.model_catalog.settings", _mock_settings()), \
         patch("backend.adapters.llm.model_catalog.httpx.AsyncClient", return_value=mock_client):
        models = await catalog.refresh(force=True)

    assert models == []  # patlamıyor, boş liste — statik alias'lar hâlâ çalışır


@pytest.mark.asyncio
async def test_refresh_no_api_key_skips_fetch():
    catalog = ModelCatalog()
    with patch("backend.adapters.llm.model_catalog.settings", _mock_settings(api_key="")), \
         patch("backend.adapters.llm.model_catalog.httpx.AsyncClient") as client_cls:
        models = await catalog.refresh(force=True)

    client_cls.assert_not_called()
    assert models == []


# ── list_all_aliases / resolve_alias — statik öncelik + otomatik türetme ──

@pytest.mark.asyncio
async def test_static_aliases_always_present_even_without_live_data():
    catalog = ModelCatalog()
    with patch("backend.adapters.llm.model_catalog.settings", _mock_settings(api_key="")):
        aliases = await catalog.list_all_aliases()

    assert aliases["sonnet"] == "claude-sonnet-4-6"
    assert aliases["opus"] == "claude-opus-4-8"
    assert aliases["opus5"] == "claude-opus-5"
    assert aliases["opus55"] == "claude-opus-5-5"   # 2026-09-23
    assert aliases["sonnet55"] == "claude-sonnet-5-5"   # 2026-10-13
    assert aliases["fable"] == "claude-fable-5"
    # EXEC-MODEL-FABLE51-1: CLI 2.1.258 kataloğunda beliren yeni model
    assert aliases["fable51"] == "claude-fable-5-1"


@pytest.mark.asyncio
async def test_new_live_model_gets_auto_derived_alias():
    catalog = ModelCatalog()
    payload = {"data": [{"id": "claude-sonnet-6", "display_name": "Claude Sonnet 6"}]}
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(return_value=_http_response(True, payload))

    with patch("backend.adapters.llm.model_catalog.settings", _mock_settings()), \
         patch("backend.adapters.llm.model_catalog.httpx.AsyncClient", return_value=mock_client):
        aliases = await catalog.list_all_aliases()
        resolved = await catalog.resolve_alias("sonnet6")

    assert aliases["sonnet6"] == "claude-sonnet-6"
    assert resolved == "claude-sonnet-6"
    # statik "sonnet" alias'ı hâlâ eski modele işaret etmeli (insan alias'ı önceliklidir)
    assert aliases["sonnet"] == "claude-sonnet-4-6"


@pytest.mark.asyncio
async def test_resolve_alias_full_model_id_passthrough():
    catalog = ModelCatalog()
    with patch("backend.adapters.llm.model_catalog.settings", _mock_settings(api_key="")):
        resolved = await catalog.resolve_alias("claude-opus-4-8")
    assert resolved == "claude-opus-4-8"


def test_resolve_alias_sync_uses_cache_only_no_network():
    catalog = ModelCatalog()
    with patch("backend.adapters.llm.model_catalog.httpx.AsyncClient") as client_cls:
        resolved = catalog.resolve_alias_sync("sonnet")
    client_cls.assert_not_called()
    assert resolved == "claude-sonnet-4-6"


# ── Thinking gating — bilinen modeller için REGRESYON (davranış değişmemeli) ──

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_id,expected_manual,expected_adaptive",
    [
        ("claude-sonnet-4-6", True, True),
        ("claude-opus-4-6", True, True),
        ("claude-opus-4-7", False, True),
        ("claude-opus-4-8", False, True),
        ("claude-opus-5", False, True),
        ("claude-sonnet-5", False, True),
        ("claude-fable-5", False, True),
        ("claude-fable-5-1", False, True),
        ("claude-haiku-4-5-20251001", False, True),
        ("claude-3-5-haiku-20241022", False, False),  # eski Haiku — hiç thinking yok
    ],
)
async def test_known_model_thinking_gating_matches_static_heuristic(
    model_id, expected_manual, expected_adaptive,
):
    catalog = ModelCatalog()
    with patch("backend.adapters.llm.model_catalog.settings", _mock_settings(api_key="")):
        manual = await catalog.supports_manual_thinking(model_id)
        adaptive = await catalog.supports_adaptive_thinking(model_id)
    assert manual is expected_manual
    assert adaptive is expected_adaptive


@pytest.mark.asyncio
async def test_unknown_model_uses_live_capability_data():
    catalog = ModelCatalog()
    payload = {
        "data": [{
            "id": "claude-super-6",
            "display_name": "Claude Super 6",
            "capabilities": {
                "thinking": {
                    "types": {
                        "adaptive": {"supported": True},
                        "enabled": {"supported": False},
                    }
                }
            },
        }]
    }
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(return_value=_http_response(True, payload))

    with patch("backend.adapters.llm.model_catalog.settings", _mock_settings()), \
         patch("backend.adapters.llm.model_catalog.httpx.AsyncClient", return_value=mock_client):
        manual = await catalog.supports_manual_thinking("claude-super-6")
        adaptive = await catalog.supports_adaptive_thinking("claude-super-6")

    assert manual is False
    assert adaptive is True


@pytest.mark.asyncio
async def test_unknown_model_without_live_data_falls_back_to_static_default():
    """Canlı API'de de yoksa (tamamen yeni/bilinmeyen), eski statik varsayılan davranış korunur."""
    catalog = ModelCatalog()
    with patch("backend.adapters.llm.model_catalog.settings", _mock_settings(api_key="")):
        manual = await catalog.supports_manual_thinking("claude-mystery-model")
        adaptive = await catalog.supports_adaptive_thinking("claude-mystery-model")

    # Statik fallback: haiku değil, adaptive-only desenine uymuyor → manual=True; adaptive desenine de uymuyor → False
    assert manual is True
    assert adaptive is False


def test_effort_budget_matches_known_levels():
    catalog = ModelCatalog()
    assert catalog.effort_budget("low") == 1024
    assert catalog.effort_budget("xhigh") == 24000
    assert catalog.effort_budget("max") == 32000
    # Budget'lar seviye sırasıyla monoton artmalı (xhigh, high ile max arasında)
    levels = ["low", "medium", "high", "xhigh", "max"]
    budgets = [catalog.effort_budget(lv) for lv in levels]
    assert budgets == sorted(budgets)
