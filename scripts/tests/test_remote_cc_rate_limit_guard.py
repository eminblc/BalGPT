"""RCC-6 — `guards/remote_cc_rate_limiter.py` + `routers/remote_cc/_rate_limit_guard.py` testleri.

Kapsam: IP çözümleme (`Cf-Connecting-IP` önceliği), genel/token limitlerinin
bağımsız sayaçlar olması, limit aşımında 429.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers


def _fake_request(
    headers: dict | None = None,
    client_host: str | None = "9.9.9.9",
    raw_peer: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        headers=Headers(headers or {}),
        client=SimpleNamespace(host=client_host) if client_host else None,
        scope={"raw_client": (raw_peer, 12345)} if raw_peer else {},
        url=SimpleNamespace(path="/remote-cc/auth/token"),
    )


# ══════════════════════════════════════════════════════════════════
# _client_ip
# ══════════════════════════════════════════════════════════════════

def test_client_ip_prefers_cf_connecting_ip_header_via_loopback_tunnel():
    """cloudflared yolu: ham peer loopback → başlıktaki ziyaretçi IP'si (SEC-CLIENT-IP-HELPER-1)."""
    from backend.routers.remote_cc._rate_limit_guard import _client_ip
    req = _fake_request(headers={"cf-connecting-ip": "1.2.3.4"}, client_host="9.9.9.9",
                        raw_peer="127.0.0.1")
    assert _client_ip(req) == "1.2.3.4"


def test_client_ip_ignores_cf_header_from_non_loopback_peer():
    from backend.routers.remote_cc._rate_limit_guard import _client_ip
    req = _fake_request(headers={"cf-connecting-ip": "1.2.3.4"}, client_host="9.9.9.9")
    assert _client_ip(req) == "9.9.9.9"


def test_client_ip_falls_back_to_request_client_host():
    from backend.routers.remote_cc._rate_limit_guard import _client_ip
    req = _fake_request(headers={}, client_host="5.6.7.8")
    assert _client_ip(req) == "5.6.7.8"


def test_client_ip_falls_back_to_question_mark_when_no_client():
    from backend.routers.remote_cc._rate_limit_guard import _client_ip
    req = _fake_request(headers={}, client_host=None)
    assert _client_ip(req) == "?"


def test_client_ip_uses_raw_peer_when_cf_check_bypassed(monkeypatch):
    """AUDIT-019: `remote_bypass_check` açıkken cf_guard doğrulama yapmaz →
    `Cf-Connecting-IP` sahtelenebilir, limit anahtarı ham TCP peer olmalı."""
    from backend.routers.remote_cc import _rate_limit_guard

    monkeypatch.setattr(_rate_limit_guard.settings, "remote_bypass_check", True)
    req = _fake_request(headers={"cf-connecting-ip": "1.2.3.4"}, raw_peer="198.51.100.5")
    assert _rate_limit_guard._client_ip(req) == "198.51.100.5"


# ══════════════════════════════════════════════════════════════════
# remote_cc_rate_limit_guard / remote_cc_token_rate_limit_guard
# ══════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _fresh_limiters():
    """Her testten önce paylaşılan modül-seviyesi limiter'ları sıfırla (test izolasyonu)."""
    from backend.guards.remote_cc_rate_limiter import general_rate_limiter, token_rate_limiter
    general_rate_limiter._windows.clear()
    token_rate_limiter._windows.clear()
    yield
    general_rate_limiter._windows.clear()
    token_rate_limiter._windows.clear()


@pytest.mark.asyncio
async def test_general_guard_allows_within_limit():
    from backend.routers.remote_cc._rate_limit_guard import remote_cc_rate_limit_guard
    req = _fake_request(headers={"cf-connecting-ip": "1.1.1.1"})
    for _ in range(10):
        await remote_cc_rate_limit_guard(req)  # 60/dk limitine göre serbest


@pytest.mark.asyncio
async def test_general_guard_raises_429_when_limit_exceeded():
    from backend.guards.remote_cc_rate_limiter import general_rate_limiter
    from backend.routers.remote_cc._rate_limit_guard import remote_cc_rate_limit_guard
    req = _fake_request(headers={"cf-connecting-ip": "2.2.2.2"})
    for _ in range(general_rate_limiter._max):
        await remote_cc_rate_limit_guard(req)
    with pytest.raises(HTTPException) as exc_info:
        await remote_cc_rate_limit_guard(req)
    assert exc_info.value.status_code == 429


@pytest.mark.asyncio
async def test_token_guard_stricter_than_general():
    from backend.guards.remote_cc_rate_limiter import token_rate_limiter
    from backend.routers.remote_cc._rate_limit_guard import remote_cc_token_rate_limit_guard
    req = _fake_request(headers={"cf-connecting-ip": "3.3.3.3"})
    for _ in range(token_rate_limiter._max):
        await remote_cc_token_rate_limit_guard(req)
    with pytest.raises(HTTPException) as exc_info:
        await remote_cc_token_rate_limit_guard(req)
    assert exc_info.value.status_code == 429


@pytest.mark.asyncio
async def test_general_and_token_limiters_are_independent_counters():
    """Aynı IP token limitini doldursa bile genel limit ayrı sayaçtır — etkilenmez."""
    from backend.guards.remote_cc_rate_limiter import token_rate_limiter
    from backend.routers.remote_cc._rate_limit_guard import (
        remote_cc_rate_limit_guard, remote_cc_token_rate_limit_guard,
    )
    req = _fake_request(headers={"cf-connecting-ip": "4.4.4.4"})
    for _ in range(token_rate_limiter._max):
        await remote_cc_token_rate_limit_guard(req)
    with pytest.raises(HTTPException):
        await remote_cc_token_rate_limit_guard(req)
    # Genel limit hâlâ serbest (60/dk >> 5/dk)
    await remote_cc_rate_limit_guard(req)


@pytest.mark.asyncio
async def test_different_ips_have_independent_windows():
    from backend.guards.remote_cc_rate_limiter import token_rate_limiter
    from backend.routers.remote_cc._rate_limit_guard import remote_cc_token_rate_limit_guard
    req_a = _fake_request(headers={"cf-connecting-ip": "5.5.5.5"}, raw_peer="127.0.0.1")
    req_b = _fake_request(headers={"cf-connecting-ip": "6.6.6.6"}, raw_peer="127.0.0.1")
    for _ in range(token_rate_limiter._max):
        await remote_cc_token_rate_limit_guard(req_a)
    with pytest.raises(HTTPException):
        await remote_cc_token_rate_limit_guard(req_a)
    # Farklı IP hâlâ serbest
    await remote_cc_token_rate_limit_guard(req_b)
