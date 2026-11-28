"""Credential köken bağlama testleri (SEC-SKILL-P16A-029)."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features.credential_origin import CredentialOriginPolicy, normalize_origin


def _policy(origins: list[str]) -> CredentialOriginPolicy:
    return CredentialOriginPolicy(lambda slug: origins)


@pytest.mark.parametrize("raw,expected", [
    ("github.com", "https://github.com"),
    ("https://GitHub.com:443/login", "https://github.com"),
    ("http://localhost:8080/x", "http://localhost:8080"),
    ("ftp://x.com", None),
    ("", None),
    ("about:blank", None),
])
def test_normalize_origin(raw, expected):
    assert normalize_origin(raw) == expected


def test_allowed_origin_passes():
    ok, _ = _policy(["github.com"]).check("github", "https://github.com/login?x=1")
    assert ok is True


def test_foreign_origin_rejected():
    ok, msg = _policy(["github.com"]).check("github", "https://evil.example/github.com")
    assert ok is False and "köken" in msg


def test_lookalike_host_and_scheme_downgrade_rejected():
    policy = _policy(["https://github.com"])
    assert policy.check("github", "https://github.com.evil.example/")[0] is False
    assert policy.check("github", "http://github.com/")[0] is False


def test_no_configured_origins_rejected():
    ok, msg = _policy([]).check("github", "https://github.com/")
    assert ok is False and "CREDENTIAL_GITHUB_ORIGINS" in msg


def test_blank_page_rejected():
    assert _policy(["github.com"]).check("github", "about:blank")[0] is False
    assert _policy(["github.com"]).check("github", None)[0] is False


# ── Router: get_credential / fill_credential ──────────────────────

def _body(**kw):
    from backend.routers.browser_router import BrowserRequest
    return BrowserRequest(**kw)


async def test_get_credential_foreign_origin_returns_no_value():
    from backend.routers import browser_router

    with patch("backend.features.browser.browser_get_url",
               AsyncMock(return_value=(True, "ok", "https://evil.example/"))), \
         patch("backend.features.credential_origin.settings") as st, \
         patch("backend.features.credential_store.settings") as store:
        st.get_site_credential_origins.return_value = ["github.com"]
        store.get_site_credential.return_value = "s3cret"
        res = await browser_router._handle_get_credential(
            _body(action="get_credential", site_slug="github", field="pass"))

    assert res["ok"] is False and "value" not in res
    store.get_site_credential.assert_not_called()


async def test_get_credential_allowed_origin_returns_value():
    from backend.routers import browser_router

    with patch("backend.features.browser.browser_get_url",
               AsyncMock(return_value=(True, "ok", "https://github.com/login"))), \
         patch("backend.features.credential_origin.settings") as st, \
         patch("backend.features.credential_store.settings") as store:
        st.get_site_credential_origins.return_value = ["github.com"]
        store.get_site_credential.return_value = "kullanici"
        res = await browser_router._handle_get_credential(
            _body(action="get_credential", site_slug="github", field="user"))

    assert res["ok"] is True and res["value"] == "kullanici"


async def _run_fill(page_url: str, origins: list[str]):
    from backend.features.browser import _credentials

    page = MagicMock()
    page.url = page_url
    locator = MagicMock()
    locator.fill = AsyncMock()
    with patch.object(_credentials, "_get_or_create_session",
                      AsyncMock(return_value={"page": page})), \
         patch.object(_credentials, "_make_locator", return_value=locator), \
         patch("backend.features.credential_origin.settings") as st, \
         patch("backend.features.credential_store.settings") as store:
        st.get_site_credential_origins.return_value = origins
        store.get_site_credential.return_value = "s3cret"
        res = await _credentials.browser_fill_credential("#pw", "github", "pass")
    return res, locator, store


async def test_fill_credential_rejected_on_foreign_origin():
    (ok, _msg), locator, store = await _run_fill("https://evil.example/", ["github.com"])
    assert ok is False
    locator.fill.assert_not_called()
    store.get_site_credential.assert_not_called()


async def test_fill_credential_fills_without_leaking_value():
    (ok, msg), locator, _ = await _run_fill("https://github.com/login", ["github.com"])
    assert ok is True and "s3cret" not in msg
    locator.fill.assert_awaited_once()
    assert locator.fill.await_args.args[0] == "s3cret"


async def test_fill_credential_requires_params():
    from backend.routers import browser_router
    res = await browser_router._handle_fill_credential(
        _body(action="fill_credential", site_slug="github", field="pass"))
    assert res["ok"] is False and "selector" in res["message"]
