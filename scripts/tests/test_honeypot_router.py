"""Honeypot router testleri — HONEY-1..4 sertleştirmeleri.

Kapsam:
- HONEY-1: loopback (tünel) peer banlanmaz, loopback dışı peer banlanır;
  ban anahtarı HER ZAMAN ham peer'dır (`cf-connecting-ip` spoof'u ban
  kararını etkileyemez — ban-poisoning regresyonu).
- HONEY-2: bildirime doğrulanmamış `cf-connecting-ip` + Host dahil edilir.
- HONEY-3: `HoneypotNotifyThrottle` — (peer, cf-ip) dedup + global tavan +
  pencere başına tek mute bildirimi.
- HONEY-4: yeni tuzak yolları route tablosunda; HEAD metodu da yakalanır.
"""
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

from backend.routers import honeypot_router
from backend.routers._honeypot_throttle import HoneypotNotifyThrottle


def _make_request(
    path: str = "/.env",
    peer: tuple[str, int] = ("127.0.0.1", 55555),
    headers: dict[str, str] | None = None,
) -> Request:
    raw_headers = [
        (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": raw_headers,
        "client": peer,
        "server": ("testserver", 8010),
        "raw_client": peer,
    }
    return Request(scope)


@pytest.fixture(autouse=True)
def _fresh_throttle():
    """Her test modül-seviyesi throttle singleton'ını sıfırdan alır."""
    original = honeypot_router._throttle
    honeypot_router._throttle = HoneypotNotifyThrottle()
    yield
    honeypot_router._throttle = original


def _patches(ban: AsyncMock, notify: AsyncMock, muted: AsyncMock | None = None):
    return (
        patch("backend.store.sqlite_store.remote_ban_force", ban),
        patch(
            "backend.routers._remote_ban_notify_guard.is_ip_already_banned",
            AsyncMock(return_value=False),
        ),
        patch.object(honeypot_router, "_notify_honeypot", notify),
        patch.object(honeypot_router, "_notify_muted", muted or AsyncMock()),
    )


# ── HONEY-1: loopback ban atlaması ─────────────────────────────────

@pytest.mark.asyncio
async def test_loopback_peer_not_banned_but_still_notified():
    req = _make_request(
        peer=("127.0.0.1", 1),
        headers={
            "cf-connecting-ip": "94.154.43.183",
            "host": "example.invalid",
            "user-agent": "Mozilla/5.0",
        },
    )
    ban, notify = AsyncMock(return_value=0.0), AsyncMock()
    p1, p2, p3, p4 = _patches(ban, notify)
    with p1, p2, p3, p4:
        resp = await honeypot_router._handle_honeypot_hit(req)
    ban.assert_not_awaited()
    assert resp.status_code == 404
    notify.assert_awaited_once()
    args = notify.await_args
    assert args.args[0] == "/.env"
    assert args.args[1] == "example.invalid"          # host
    assert args.args[2] == "127.0.0.1"              # ham peer
    assert args.args[3] == "94.154.43.183"          # doğrulanmamış cf ip
    assert args.kwargs["ban_applied"] is False


@pytest.mark.asyncio
async def test_external_peer_banned_with_raw_peer_key():
    """Ban-poisoning regresyonu: cf-connecting-ip farklı bir IP taşısa bile
    ban anahtarı ham TCP peer olmalı."""
    req = _make_request(
        peer=("10.0.0.9", 2), headers={"cf-connecting-ip": "8.8.8.8"},
    )
    ban, notify = AsyncMock(return_value=0.0), AsyncMock()
    p1, p2, p3, p4 = _patches(ban, notify)
    with p1, p2, p3, p4:
        resp = await honeypot_router._handle_honeypot_hit(req)
    ban.assert_awaited_once()
    assert ban.await_args.args[0] == "10.0.0.9"
    assert resp.status_code == 404
    assert notify.await_args.kwargs["ban_applied"] is True


# ── HONEY-3: bildirim dedup + global tavan ─────────────────────────

@pytest.mark.asyncio
async def test_same_peer_cf_pair_notifies_only_once():
    ban, notify = AsyncMock(return_value=0.0), AsyncMock()
    p1, p2, p3, p4 = _patches(ban, notify)
    with p1, p2, p3, p4:
        for path in ("/.env", "/admin"):
            req = _make_request(
                path=path,
                headers={"cf-connecting-ip": "94.154.43.183"},
            )
            await honeypot_router._handle_honeypot_hit(req)
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_different_cf_ip_notifies_separately():
    ban, notify = AsyncMock(return_value=0.0), AsyncMock()
    p1, p2, p3, p4 = _patches(ban, notify)
    with p1, p2, p3, p4:
        for cf_ip in ("94.154.43.183", "203.0.113.7"):
            req = _make_request(headers={"cf-connecting-ip": cf_ip})
            await honeypot_router._handle_honeypot_hit(req)
    assert notify.await_count == 2


@pytest.mark.asyncio
async def test_cap_exceeded_sends_single_mute_notice():
    honeypot_router._throttle = HoneypotNotifyThrottle(cap_max_notifications=0)
    ban, notify, muted = AsyncMock(return_value=0.0), AsyncMock(), AsyncMock()
    p1, p2, p3, p4 = _patches(ban, notify, muted)
    with p1, p2, p3, p4:
        for cf_ip in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
            req = _make_request(headers={"cf-connecting-ip": cf_ip})
            await honeypot_router._handle_honeypot_hit(req)
    notify.assert_not_awaited()
    muted.assert_awaited_once()


def test_throttle_dedup_and_window_slide():
    t = HoneypotNotifyThrottle()
    assert t.decide("a", now=0) == t.NOTIFY
    assert t.decide("a", now=10) == t.SILENT
    # 24 saatlik dedup penceresi kayınca aynı anahtar yeniden bildirilir
    assert t.decide("a", now=24 * 3600 + 1) == t.NOTIFY


def test_throttle_global_cap_flow():
    t = HoneypotNotifyThrottle(cap_max_notifications=2)
    assert t.decide("k1", now=0) == t.NOTIFY
    assert t.decide("k2", now=1) == t.NOTIFY
    assert t.decide("k3", now=2) == t.NOTIFY_MUTED   # tavan doldu → tek uyarı
    assert t.decide("k4", now=3) == t.SILENT          # uyarı tekrarlanmaz
    # tavan penceresi kayınca bildirim yeniden açılır
    assert t.decide("k5", now=3700) == t.NOTIFY


# ── HONEY-MD-1: bildirim Markdown güvenliği ────────────────────────

def test_md_safe_sanitizes_backtick_empty_and_length():
    assert honeypot_router._md_safe("") == "-"
    assert honeypot_router._md_safe("a`b") == "a'b"
    truncated = honeypot_router._md_safe("x" * 500)
    assert len(truncated) == 160 and truncated.endswith("…")


@pytest.mark.asyncio
async def test_notify_honeypot_wraps_client_fields_in_code_spans():
    """UA'daki `_` Telegram Markdown v1 parse'ını bozup 400 fallback'ine
    düşürüyordu — dinamik alanlar artık code-span içinde, span'i kapatacak
    backtick'ler temizleniyor."""
    messenger = AsyncMock()
    fake_settings = SimpleNamespace(owner_id="1", default_language="tr", honeypot_notify_owner=True)
    ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5_1 like Mac OS X) `probe`"
    with (
        patch.object(honeypot_router, "settings", fake_settings),
        patch(
            "backend.adapters.messenger.messenger_factory.get_messenger",
            return_value=messenger,
        ),
    ):
        await honeypot_router._notify_honeypot(
            "/.env", "example.invalid", "127.0.0.1", "94.154.43.183", ua,
            ban_applied=False,
        )
    messenger.send_text.assert_awaited_once()
    text = messenger.send_text.await_args.args[1]
    assert "`/.env`" in text
    assert "17_5_1" in text                             # span içinde escape gerekmez
    assert "'probe'" in text and "`probe`" not in text  # değer içi backtick sanitize
    assert text.count("`") % 2 == 0                     # tüm span'ler kapalı → 400 riski yok


# ── HONEY-4: yol listesi + HEAD ────────────────────────────────────

def test_new_paths_and_head_method_registered():
    paths = {route.path for route in honeypot_router.router.routes}
    expected = {
        "/admin", "/wp-admin", "/login", "/.env",
        "/wp-login.php", "/xmlrpc.php", "/phpmyadmin",
        "/.git/config", "/.aws/credentials", "/actuator/env",
    }
    assert expected <= paths
    for route in honeypot_router.router.routes:
        assert {"GET", "POST", "HEAD"} <= set(route.methods)
