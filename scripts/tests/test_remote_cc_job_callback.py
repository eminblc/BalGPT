"""RCC-7 — `features/remote_cc/job_callback.py` testleri.

Kapsam: `RemoteCcJobCallbackNotifier._is_allowed` (https + host allowlist),
`_sign` (bilinen HMAC-SHA256 vektörü), `notify()` (secret boşsa/URL
reddedilmişse atlama, başarı, HTTP hata/istisna sonrası retry+backoff, tüm
denemeler tükenince sessizce vazgeçme — hiçbir İstisna fırlatmaz), singleton
erişimci ve `fire_job_callback` (None callback_url / job bulunamadı / normal
akış). `test_remote_cc_chat.py::_query_bridge` testindeki `_FakeAsyncClient`
deseniyle aynı httpx mock yaklaşımı.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest


# ══════════════════════════════════════════════════════════════════
# Fake httpx.AsyncClient — test_remote_cc_chat.py::_FakeAsyncClient ile aynı desen
# ══════════════════════════════════════════════════════════════════

class _FakeAsyncClient:
    """`responses` sırayla tüketilir: int → sahte status_code, Exception → post() bunu fırlatır."""

    def __init__(self, calls, responses):
        self._calls = calls
        self._responses = list(responses)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, content=None, headers=None):
        self._calls.append({"url": url, "content": content, "headers": headers})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(status_code=item)


def _fake_settings(secret="testsecret", allowed_hosts=frozenset({"hooks.example.com"})):
    return SimpleNamespace(
        remote_cc_callback_secret=SimpleNamespace(get_secret_value=lambda: secret),
        remote_cc_callback_allowed_hosts_set=set(allowed_hosts),
    )


# ══════════════════════════════════════════════════════════════════
# _is_allowed — https + host allowlist
# ══════════════════════════════════════════════════════════════════

def test_is_allowed_accepts_https_and_allowlisted_host():
    from backend.features.remote_cc import job_callback

    notifier = job_callback.RemoteCcJobCallbackNotifier()
    with patch.object(job_callback, "settings", _fake_settings()):
        assert notifier._is_allowed("https://hooks.example.com/hook") is True


def test_is_allowed_rejects_http_scheme():
    from backend.features.remote_cc import job_callback

    notifier = job_callback.RemoteCcJobCallbackNotifier()
    with patch.object(job_callback, "settings", _fake_settings()):
        assert notifier._is_allowed("http://hooks.example.com/hook") is False


def test_is_allowed_rejects_host_not_in_allowlist():
    from backend.features.remote_cc import job_callback

    notifier = job_callback.RemoteCcJobCallbackNotifier()
    with patch.object(job_callback, "settings", _fake_settings(allowed_hosts={"other.example.com"})):
        assert notifier._is_allowed("https://hooks.example.com/hook") is False


def test_is_allowed_rejects_empty_allowlist():
    from backend.features.remote_cc import job_callback

    notifier = job_callback.RemoteCcJobCallbackNotifier()
    with patch.object(job_callback, "settings", _fake_settings(allowed_hosts=set())):
        assert notifier._is_allowed("https://hooks.example.com/hook") is False


def test_is_allowed_rejects_url_without_hostname():
    from backend.features.remote_cc import job_callback

    notifier = job_callback.RemoteCcJobCallbackNotifier()
    with patch.object(job_callback, "settings", _fake_settings()):
        assert notifier._is_allowed("https:///no-host") is False


# ══════════════════════════════════════════════════════════════════
# _sign — bilinen HMAC-SHA256 vektörü (python3 -c ile bağımsız hesaplandı)
# ══════════════════════════════════════════════════════════════════

def test_sign_produces_known_hmac_vector():
    from backend.features.remote_cc.job_callback import RemoteCcJobCallbackNotifier

    notifier = RemoteCcJobCallbackNotifier()
    digest = notifier._sign("testsecret", "1700000000", b'{"a": 1}')
    assert digest == "12772ba59f78e088a20a9874b02d2415e96f8af206136277ae6b5500ecbd3de5"


# ══════════════════════════════════════════════════════════════════
# notify() — güvenlik kısa devreleri
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_notify_skips_when_secret_empty():
    from backend.features.remote_cc import job_callback

    fake_client = _FakeAsyncClient([], [])
    with patch.object(job_callback, "settings", _fake_settings(secret="")), \
         patch.object(job_callback.httpx, "AsyncClient", return_value=fake_client):
        await job_callback.RemoteCcJobCallbackNotifier().notify(
            "https://hooks.example.com/hook", {"id": "j1"},
        )
    assert fake_client._calls == []


@pytest.mark.asyncio
async def test_notify_skips_when_url_not_allowed():
    from backend.features.remote_cc import job_callback

    fake_client = _FakeAsyncClient([], [])
    with patch.object(job_callback, "settings", _fake_settings()), \
         patch.object(job_callback.httpx, "AsyncClient", return_value=fake_client):
        await job_callback.RemoteCcJobCallbackNotifier().notify(
            "http://hooks.example.com/hook", {"id": "j1"},
        )
    assert fake_client._calls == []


# ══════════════════════════════════════════════════════════════════
# notify() — gönderim, imza, retry/backoff
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_notify_success_first_attempt_sends_signed_headers_and_body():
    from backend.features.remote_cc import job_callback

    calls = []
    fake_client = _FakeAsyncClient(calls, [200])
    job = {"id": "j1", "status": "done", "result": "ok"}

    with patch.object(job_callback, "settings", _fake_settings()), \
         patch.object(job_callback.time, "time", return_value=1700000000.0), \
         patch.object(job_callback.httpx, "AsyncClient", return_value=fake_client):
        await job_callback.RemoteCcJobCallbackNotifier().notify(
            "https://hooks.example.com/hook", job,
        )

    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == "https://hooks.example.com/hook"
    expected_body = json.dumps(job, ensure_ascii=False).encode("utf-8")
    assert call["content"] == expected_body
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["headers"]["X-RCC-Timestamp"] == "1700000000"
    expected_sig = hmac.new(
        b"testsecret", b"1700000000." + expected_body, hashlib.sha256,
    ).hexdigest()
    assert call["headers"]["X-RCC-Signature"] == f"sha256={expected_sig}"


@pytest.mark.asyncio
async def test_notify_retries_on_non_2xx_then_succeeds():
    from backend.features.remote_cc import job_callback

    calls = []
    fake_client = _FakeAsyncClient(calls, [500, 503, 200])

    with patch.object(job_callback, "settings", _fake_settings()), \
         patch.object(job_callback, "_BACKOFF_BASE_SECONDS", 0.001), \
         patch.object(job_callback.httpx, "AsyncClient", return_value=fake_client):
        await job_callback.RemoteCcJobCallbackNotifier().notify(
            "https://hooks.example.com/hook", {"id": "j1"},
        )

    assert len(calls) == 3


@pytest.mark.asyncio
async def test_notify_retries_on_http_error_then_succeeds():
    from backend.features.remote_cc import job_callback

    calls = []
    fake_client = _FakeAsyncClient(calls, [httpx.ConnectError("refused"), 200])

    with patch.object(job_callback, "settings", _fake_settings()), \
         patch.object(job_callback, "_BACKOFF_BASE_SECONDS", 0.001), \
         patch.object(job_callback.httpx, "AsyncClient", return_value=fake_client):
        await job_callback.RemoteCcJobCallbackNotifier().notify(
            "https://hooks.example.com/hook", {"id": "j1"},
        )

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_notify_swallows_unexpected_exception_and_retries():
    from backend.features.remote_cc import job_callback

    calls = []
    fake_client = _FakeAsyncClient(calls, [RuntimeError("boom"), 200])

    with patch.object(job_callback, "settings", _fake_settings()), \
         patch.object(job_callback, "_BACKOFF_BASE_SECONDS", 0.001), \
         patch.object(job_callback.httpx, "AsyncClient", return_value=fake_client):
        # RuntimeError job runner'a asla sızmamalı.
        await job_callback.RemoteCcJobCallbackNotifier().notify(
            "https://hooks.example.com/hook", {"id": "j1"},
        )

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_notify_gives_up_after_max_attempts_without_raising():
    from backend.features.remote_cc import job_callback

    calls = []
    fake_client = _FakeAsyncClient(calls, [500, 500, 500])

    with patch.object(job_callback, "settings", _fake_settings()), \
         patch.object(job_callback, "_BACKOFF_BASE_SECONDS", 0.001), \
         patch.object(job_callback.httpx, "AsyncClient", return_value=fake_client):
        await job_callback.RemoteCcJobCallbackNotifier().notify(
            "https://hooks.example.com/hook", {"id": "j1"},
        )

    assert len(calls) == job_callback._MAX_ATTEMPTS == 3


# ══════════════════════════════════════════════════════════════════
# get_remote_cc_job_callback_notifier — singleton
# ══════════════════════════════════════════════════════════════════

def test_get_remote_cc_job_callback_notifier_returns_singleton():
    from backend.features.remote_cc import job_callback

    job_callback._notifier = None
    try:
        first = job_callback.get_remote_cc_job_callback_notifier()
        second = job_callback.get_remote_cc_job_callback_notifier()
        assert first is second
    finally:
        job_callback._notifier = None


# ══════════════════════════════════════════════════════════════════
# fire_job_callback — _chat.py/_tools.py'nin paylaştığı giriş noktası
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_fire_job_callback_noop_when_no_url():
    from backend.features.remote_cc import job_callback

    get_mock = AsyncMock()
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_get", get_mock,
    ):
        await job_callback.fire_job_callback(None, "job-1")
    get_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_fire_job_callback_noop_when_job_not_found():
    from backend.features.remote_cc import job_callback

    notify_mock = AsyncMock()
    fake_notifier = SimpleNamespace(notify=notify_mock)
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_get",
        AsyncMock(return_value=None),
    ), patch.object(job_callback, "get_remote_cc_job_callback_notifier", return_value=fake_notifier):
        await job_callback.fire_job_callback("https://hooks.example.com/hook", "missing-job")
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_fire_job_callback_fetches_job_and_notifies():
    from backend.features.remote_cc import job_callback

    fake_job = {"id": "job-1", "status": "done"}
    notify_mock = AsyncMock()
    fake_notifier = SimpleNamespace(notify=notify_mock)
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_get",
        AsyncMock(return_value=fake_job),
    ) as get_mock, patch.object(
        job_callback, "get_remote_cc_job_callback_notifier", return_value=fake_notifier,
    ):
        await job_callback.fire_job_callback("https://hooks.example.com/hook", "job-1")

    get_mock.assert_awaited_once_with("job-1")
    notify_mock.assert_awaited_once_with("https://hooks.example.com/hook", fake_job)
