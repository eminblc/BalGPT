"""RCC-DETECT-1 — tespit katmanı testleri (kaynak IP, tool bildirimi, hata izi).

Kapsam:
  (a) `routers/remote_cc/_request_meta.py::client_ip` — CF-Connecting-IP /
      ham peer önceliği + peer uyuşmazlığının gösterimi, ve bildirimlere IP
      satırının eklenmesi. (AUDIT-019: X-Forwarded-For yedek yolu kaldırıldı.)
  (b) Önceden sessiz olan çağrılar: her tool çağrısı (backlog_run, logs,
      health, file_list, file_roots, ...) + `GET /remote-cc/jobs` listesi.
  (c) `features/remote_cc/notify.py` — bildirim hatası `logger.debug` değil
      `logger.warning` (messenger kesintisi "hiç aktivite yok"tan ayırt
      edilebilsin).
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.datastructures import Headers


def _request(headers: dict | None = None, raw_peer: str | None = None, client_host: str | None = None):
    scope = {"raw_client": (raw_peer, 12345)} if raw_peer else {}
    client = SimpleNamespace(host=client_host) if client_host else None
    return SimpleNamespace(headers=Headers(headers or {}), scope=scope, client=client)


def _notify_settings(**overrides) -> SimpleNamespace:
    base = dict(remote_cc_notify_owner=True, owner_id="12345", default_language="tr")
    base.update(overrides)
    return SimpleNamespace(**base)


# ══════════════════════════════════════════════════════════════════
# (a) client_ip
# ══════════════════════════════════════════════════════════════════

def test_client_ip_prefers_cf_connecting_ip():
    from backend.routers.remote_cc._request_meta import client_ip

    req = _request({"cf-connecting-ip": "203.0.113.7"}, raw_peer="127.0.0.1")
    assert client_ip(req) == "203.0.113.7"


def test_client_ip_ignores_x_forwarded_for():
    """AUDIT-019: doğrulanmamış `X-Forwarded-For` bildirime kaynak IP olarak yazılmaz."""
    from backend.routers.remote_cc._request_meta import client_ip

    req = _request({"x-forwarded-for": "203.0.113.7, 10.0.0.1"}, raw_peer="127.0.0.1")
    assert client_ip(req) == "127.0.0.1"


def test_client_ip_falls_back_to_raw_peer_without_headers():
    from backend.routers.remote_cc._request_meta import client_ip

    assert client_ip(_request(raw_peer="198.51.100.4")) == "198.51.100.4"


def test_client_ip_uses_request_client_when_raw_peer_missing():
    from backend.routers.remote_cc._request_meta import client_ip

    assert client_ip(_request(client_host="198.51.100.9")) == "198.51.100.9"


def test_client_ip_shows_peer_when_origin_reached_directly():
    """Ham peer loopback DEĞİLSE başlık iddiası tek başına gösterilmez."""
    from backend.routers.remote_cc._request_meta import client_ip

    req = _request({"cf-connecting-ip": "1.2.3.4"}, raw_peer="198.51.100.200")
    assert client_ip(req) == "1.2.3.4 (peer 198.51.100.200)"


def test_client_ip_unknown_without_request():
    from backend.routers.remote_cc._request_meta import client_ip

    assert client_ip(None) == "?"


# ══════════════════════════════════════════════════════════════════
# (a) Bildirime IP satırı ekleniyor mu?
# ══════════════════════════════════════════════════════════════════

def _messenger_capture():
    messenger = MagicMock()
    messenger.send_text = AsyncMock()
    return messenger, MagicMock(return_value=messenger)


def test_notifier_appends_source_ip_line():
    from backend.features.remote_cc.notify import RemoteCcOwnerNotifier

    messenger, factory = _messenger_capture()
    with patch("backend.config.settings", _notify_settings()), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        asyncio.run(
            RemoteCcOwnerNotifier().routine(
                "remote_cc.gate_idle_closed", source_ip="203.0.113.7",
            )
        )

    text = messenger.send_text.await_args.args[1]
    assert "203.0.113.7" in text
    assert text.count("\n") >= 1


def test_notifier_omits_ip_line_when_unknown():
    from backend.features.remote_cc.notify import RemoteCcOwnerNotifier

    messenger, factory = _messenger_capture()
    with patch("backend.config.settings", _notify_settings()), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        asyncio.run(RemoteCcOwnerNotifier().routine("remote_cc.gate_idle_closed"))

    assert "Kaynak IP" not in messenger.send_text.await_args.args[1]


def test_notifier_routine_is_muted_by_setting():
    from backend.features.remote_cc.notify import RemoteCcOwnerNotifier

    messenger, factory = _messenger_capture()
    with patch("backend.config.settings", _notify_settings(remote_cc_notify_owner=False)), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        asyncio.run(RemoteCcOwnerNotifier().routine("remote_cc.gate_idle_closed"))

    messenger.send_text.assert_not_awaited()


def test_notifier_security_ignores_mute_setting():
    """needs_owner/lockout gibi uyarılar `remote_cc_notify_owner=false` iken de gider."""
    from backend.features.remote_cc.notify import RemoteCcOwnerNotifier

    messenger, factory = _messenger_capture()
    with patch("backend.config.settings", _notify_settings(remote_cc_notify_owner=False)), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        asyncio.run(RemoteCcOwnerNotifier().security("remote_cc.gate_idle_closed"))

    messenger.send_text.assert_awaited_once()


def test_notifier_skips_when_no_owner():
    from backend.features.remote_cc.notify import RemoteCcOwnerNotifier

    messenger, factory = _messenger_capture()
    with patch("backend.config.settings", _notify_settings(owner_id="")), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        asyncio.run(RemoteCcOwnerNotifier().security("remote_cc.gate_idle_closed"))

    messenger.send_text.assert_not_awaited()


# ══════════════════════════════════════════════════════════════════
# (c) Bildirim hatası warning seviyesinde iz bırakır
# ══════════════════════════════════════════════════════════════════

def test_notifier_logs_warning_when_messenger_fails(caplog):
    from backend.features.remote_cc.notify import RemoteCcOwnerNotifier

    with patch("backend.config.settings", _notify_settings()), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(side_effect=RuntimeError("messenger down")),
         ), caplog.at_level(logging.DEBUG):
        asyncio.run(RemoteCcOwnerNotifier().routine("remote_cc.gate_idle_closed"))

    records = [r for r in caplog.records if "bildirimi gönderilemedi" in r.getMessage()]
    assert records, "bildirim hatası hiç loglanmadı"
    assert all(r.levelno == logging.WARNING for r in records)


def test_notifier_failure_does_not_propagate():
    """Bildirim hatası çağıran akışı (job, tool) asla düşürmez."""
    from backend.features.remote_cc.notify import RemoteCcOwnerNotifier

    with patch("backend.config.settings", _notify_settings()), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(side_effect=RuntimeError("boom")),
         ):
        asyncio.run(RemoteCcOwnerNotifier().security("remote_cc.gate_idle_closed"))


# ══════════════════════════════════════════════════════════════════
# (b) Her tool çağrısı bildirim üretir
# ══════════════════════════════════════════════════════════════════

class _Params(SimpleNamespace):
    pass


def _probe_tool(tool_id: str):
    from pydantic import BaseModel

    class _P(BaseModel):
        file: str = "app.log"

    class _Tool:
        param_model = _P
        required_scope = "logs:read"

        def __init__(self) -> None:
            self.tool_id = tool_id

        async def execute(self, params) -> dict:
            return {"ok": True}

    return _Tool()


@pytest.mark.parametrize("tool_id", ["backlog_run", "logs", "health", "file_list", "file_roots"])
def test_every_tool_call_notifies_owner(tool_id):
    """Önceden yalnızca git_push/file_put/file_get bildirim gönderiyordu."""
    from backend.routers.remote_cc._tools import RemoteCcToolRegistry

    messenger, factory = _messenger_capture()
    reg = RemoteCcToolRegistry()
    reg.register(_probe_tool(tool_id))

    with patch("backend.config.settings", _notify_settings()), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        asyncio.run(
            reg.dispatch(
                tool_id, {"file": "app.log"}, caller_client_id="mcp", caller_ip="203.0.113.7",
            )
        )

    messenger.send_text.assert_awaited_once()
    text = messenger.send_text.await_args.args[1]
    assert tool_id in text
    assert "mcp" in text
    assert "203.0.113.7" in text


def test_self_notifying_tools_do_not_get_generic_notification():
    """git_push/file_put/file_get kendi zengin bildirimini gönderir — çift bildirim olmaz."""
    from backend.routers.remote_cc._tools import RemoteCcToolRegistry

    messenger, factory = _messenger_capture()
    reg = RemoteCcToolRegistry()
    reg.register(_probe_tool("file_put"))

    with patch("backend.config.settings", _notify_settings()), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        asyncio.run(reg.dispatch("file_put", {"file": "x"}, caller_client_id="mcp"))

    messenger.send_text.assert_not_awaited()


def test_invalid_params_do_not_notify():
    """Şema hatasıyla reddedilen çağrı tool'u çalıştırmaz — bildirim de üretmez."""
    from backend.routers.remote_cc._tools import RemoteCcToolError, RemoteCcToolRegistry

    messenger, factory = _messenger_capture()
    reg = RemoteCcToolRegistry()
    reg.register(_probe_tool("logs"))

    with patch("backend.config.settings", _notify_settings()), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        with pytest.raises(RemoteCcToolError):
            asyncio.run(reg.dispatch("logs", {"file": {"nested": "wrong-type"}}, caller_client_id="mcp"))

    messenger.send_text.assert_not_awaited()


def test_tool_param_summary_skips_bulky_keys_and_truncates():
    from backend.routers.remote_cc._tools import _summarize_tool_params

    summary = _summarize_tool_params({"content_b64": "A" * 5000, "path": "notlar.md"})
    assert "A" * 100 not in summary
    assert "path=notlar.md" in summary

    long_summary = _summarize_tool_params({"grep": "x" * 500})
    assert len(long_summary) < 200


def test_tool_param_summary_empty_for_no_params():
    from backend.routers.remote_cc._tools import _summarize_tool_params

    assert _summarize_tool_params({}) == ""


# ══════════════════════════════════════════════════════════════════
# (b) GET /remote-cc/jobs listesi bildirilir, tekil poll bildirilmez
# ══════════════════════════════════════════════════════════════════

def _claims(scope=("jobs:read",)):
    from backend.guards.remote_cc_auth import RemoteCcTokenClaims

    return RemoteCcTokenClaims(sub="dev-machine", scope=tuple(scope), jti="jti-1", iat=0, exp=0)


@pytest.mark.asyncio
async def test_list_jobs_notifies_owner_with_source_ip():
    from backend.routers.remote_cc import _jobs

    messenger, factory = _messenger_capture()
    fake_service = MagicMock()
    fake_service.list_recent = AsyncMock(return_value=[{"id": "j1"}, {"id": "j2"}])

    with patch.object(_jobs, "get_remote_cc_job_service", return_value=fake_service), \
         patch("backend.config.settings", _notify_settings()), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        await _jobs.list_jobs(
            limit=20, claims=_claims(), request=_request({"cf-connecting-ip": "203.0.113.7"}),
        )

    messenger.send_text.assert_awaited_once()
    text = messenger.send_text.await_args.args[1]
    assert "dev-machine" in text
    assert "203.0.113.7" in text


@pytest.mark.asyncio
async def test_single_job_poll_does_not_notify():
    """Long-poll döngüsü Telegram'ı boğmasın — bilinçli karar (bkz. `_jobs.py`)."""
    from backend.routers.remote_cc import _jobs

    messenger, factory = _messenger_capture()
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(return_value={"id": "j1", "status": "running"})

    with patch.object(_jobs, "get_remote_cc_job_service", return_value=fake_service), \
         patch("backend.config.settings", _notify_settings()), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", factory):
        await _jobs.get_job("j1", wait=0.0, claims=_claims())

    messenger.send_text.assert_not_awaited()
