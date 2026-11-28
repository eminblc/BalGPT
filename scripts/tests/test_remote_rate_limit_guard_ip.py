"""SEC-SKILL-P16A-015 — `routers/_remote_rate_limit_guard.py` ban anahtarı testleri.

`CF-Connecting-IP` yalnız ham TCP peer loopback iken (yerel cloudflared) dikkate
alınır; origin'e doğrudan gelen istemci sahte başlıkla başka IP'yi banlatamaz.
"""
from __future__ import annotations

from types import SimpleNamespace

from starlette.datastructures import Headers


def _fake_request(headers: dict | None = None, client_host: str | None = "9.9.9.9",
                  raw_peer: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        headers=Headers(headers or {}),
        client=SimpleNamespace(host=client_host) if client_host else None,
        scope={"raw_client": (raw_peer, 12345)} if raw_peer else {},
    )


def test_direct_client_with_spoofed_header_is_keyed_by_own_peer():
    from backend.routers._remote_rate_limit_guard import _client_ip
    req = _fake_request({"cf-connecting-ip": "203.0.113.7"}, client_host="192.0.2.10",
                        raw_peer="192.0.2.10")
    assert _client_ip(req) == "192.0.2.10"


def test_header_ignored_without_raw_peer_when_client_not_loopback():
    from backend.routers._remote_rate_limit_guard import _client_ip
    req = _fake_request({"cf-connecting-ip": "203.0.113.7"}, client_host="192.0.2.10")
    assert _client_ip(req) == "192.0.2.10"


def test_loopback_peer_trusts_cf_header():
    from backend.routers._remote_rate_limit_guard import _client_ip
    # ProxyHeadersMiddleware client'ı mutasyona uğratsa da karar ham peer'a dayanır.
    req = _fake_request({"cf-connecting-ip": "203.0.113.7"}, client_host="203.0.113.7",
                        raw_peer="127.0.0.1")
    assert _client_ip(req) == "203.0.113.7"


def test_loopback_peer_ipv6_trusts_cf_header():
    from backend.routers._remote_rate_limit_guard import _client_ip
    req = _fake_request({"cf-connecting-ip": "203.0.113.7"}, raw_peer="::1")
    assert _client_ip(req) == "203.0.113.7"


def test_loopback_peer_without_header_falls_back_to_peer():
    from backend.routers._remote_rate_limit_guard import _client_ip
    assert _client_ip(_fake_request(raw_peer="127.0.0.1")) == "127.0.0.1"


def test_missing_client_returns_placeholder():
    from backend.routers._remote_rate_limit_guard import _client_ip
    assert _client_ip(_fake_request(client_host=None)) == "?"


def test_ws_spoofed_header_ignored_for_non_loopback_peer():
    from backend.routers._remote_rate_limit_guard import _client_ip_ws
    headers = Headers({"cf-connecting-ip": "203.0.113.7"})
    assert _client_ip_ws(headers, "192.0.2.10", ("192.0.2.10", 1)) == "192.0.2.10"
    assert _client_ip_ws(headers, "192.0.2.10") == "192.0.2.10"


def test_ws_loopback_peer_trusts_cf_header():
    from backend.routers._remote_rate_limit_guard import _client_ip_ws
    headers = Headers({"cf-connecting-ip": "203.0.113.7"})
    assert _client_ip_ws(headers, "203.0.113.7", ("127.0.0.1", 1)) == "203.0.113.7"
