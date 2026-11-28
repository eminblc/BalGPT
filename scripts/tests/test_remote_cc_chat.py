"""RCC-5 — `POST /remote-cc/chat` testleri.

Kapsam: `_ChatRequest` doğrulama (message trim/boş, conversation_id pattern,
wait_seconds sınırı), `_build_session_id`, `_extract_needs_owner`
(`backlog_executor/runner.py::_extract_status` ile aynı tolere-edici desen),
`_bridge_error_message`, `_require_chat_scope` scope guard'ı, `_query_bridge`
(mock httpx.AsyncClient), `_notify_owner_needs_owner`, `_run_chat_job` arka
plan görevi (`test_remote_cc_tools.py::_run_backlog_job` testleriyle aynı
mock-repo deseni) ve `chat()` route handler'ının uçtan uca job/wait_seconds
akışı (`test_remote_cc_jobs.py` ile aynı fake-service deseni).
"""
from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError


@pytest.fixture(autouse=True)
def _gate_open():
    """SEC-SKILL-P16A-017: iş başlatma yolu kapıyı yeniden denetler; bu dosyadaki
    testler kapı AÇIKKEN çalışan job davranışını sınar (kapalı kapı: test_remote_cc_gate_jobs.py)."""
    from backend.guards.runtime_state import set_remote_cc_gate_open

    set_remote_cc_gate_open(True)
    yield
    set_remote_cc_gate_open(False)


# AUDIT-007: `queued → running` geçişi artık koşullu atomik bir UPDATE
# (`remote_cc_job_mark_running`). Arka plan görevlerini çağıran her test için
# varsayılan olarak "yarışı kazandım" (True) döndürülür — yarış senaryosu
# testleri bunu kendi `with patch(...)` bloğunda False'a çevirir.
@pytest.fixture(autouse=True)
def mark_running_mock():
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_mark_running",
        AsyncMock(return_value=True),
    ) as m:
        yield m



def _claims(scope=()):
    from backend.guards.remote_cc_auth import RemoteCcTokenClaims
    return RemoteCcTokenClaims(sub="dev-machine", scope=tuple(scope), jti="jti-1", iat=0, exp=0)


@pytest.fixture(autouse=True)
def _no_real_side_effects():
    """RCC-6 güvenlik ağı: bu dosyadaki HİÇBİR test gerçek Telegram mesajı
    göndermemeli ya da gerçek `messages` tablosuna yazmamalı — `chat()`/
    `_run_chat_job` artık bunları unconditionally çağırıyor (RCC-6). Testler
    kendi davranışını doğrulamak isterse bu patch'lerin ÜZERİNE kendi
    `patch()`'ini açabilir (nested patch, en içteki kazanır) — bkz.
    `test_notify_owner_*` ve aşağıdaki RCC-6 testleri."""
    with patch("backend.store.message_logger.log_inbound"), \
         patch("backend.store.message_logger.log_outbound"), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(return_value=MagicMock(send_text=AsyncMock())),
         ):
        yield


@pytest.fixture(autouse=True)
def _fresh_chat_limiter():
    """RCC-CAP-1 güvenlik ağı: limiter modül-düzeyi singleton'dır ve her
    `chat()` çağrısı `admit()` ile sayacı artırır. Testlerde `create_task`
    edilen `_run_chat_job`'lar test loop'u kapanınca `discard()` çalıştıramadan
    öldüğü için sayaç dosya boyunca birikir; kapasite (2+8=10) dolunca sonraki
    testler 429 chat_capacity_full alırdı. Her test taze limiter ile başlar."""
    from backend.features.remote_cc.concurrency import reset_remote_cc_chat_limiter

    reset_remote_cc_chat_limiter()
    yield
    reset_remote_cc_chat_limiter()


# ══════════════════════════════════════════════════════════════════
# _ChatRequest — doğrulama
# ══════════════════════════════════════════════════════════════════

def test_chat_request_strips_message():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="  merhaba  ")
    assert req.message == "merhaba"


def test_chat_request_rejects_blank_message():
    from backend.routers.remote_cc._chat import _ChatRequest
    with pytest.raises(ValidationError):
        _ChatRequest(message="    ")


def test_chat_request_rejects_oversized_message():
    """AUDIT-012: 1 M karakter üstü mesaj açıklayıcı 422 ile reddedilir."""
    from backend.routers.remote_cc._chat_validation import _MAX_MESSAGE_CHARS, _ChatRequest
    with pytest.raises(ValidationError) as exc:
        _ChatRequest(message="x" * (_MAX_MESSAGE_CHARS + 1))
    assert "message çok uzun" in str(exc.value)


def test_chat_request_accepts_message_at_size_limit():
    """AUDIT-012: tam sınırdaki mesaj kabul edilir (off-by-one koruması)."""
    from backend.routers.remote_cc._chat_validation import _MAX_MESSAGE_CHARS, _ChatRequest
    req = _ChatRequest(message="x" * _MAX_MESSAGE_CHARS)
    assert len(req.message) == _MAX_MESSAGE_CHARS


def test_chat_request_rejects_invalid_conversation_id():
    from backend.routers.remote_cc._chat import _ChatRequest
    with pytest.raises(ValidationError):
        _ChatRequest(message="hi", conversation_id="bad id!")


def test_chat_request_accepts_valid_conversation_id():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi", conversation_id="conv-1_ABC")
    assert req.conversation_id == "conv-1_ABC"


def test_chat_request_conversation_id_defaults_to_none():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi")
    assert req.conversation_id is None


def test_chat_request_wait_seconds_rejects_out_of_range():
    from backend.routers.remote_cc._chat import _ChatRequest
    with pytest.raises(ValidationError):
        _ChatRequest(message="hi", wait_seconds=121)
    with pytest.raises(ValidationError):
        _ChatRequest(message="hi", wait_seconds=-1)


def test_chat_request_wait_seconds_accepts_boundary():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi", wait_seconds=120)
    assert req.wait_seconds == 120


def test_chat_request_wait_seconds_defaults_to_zero():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi")
    assert req.wait_seconds == 0.0


def test_chat_request_callback_url_defaults_to_none():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi")
    assert req.callback_url is None


def test_chat_request_rejects_non_https_callback_url():
    from backend.routers.remote_cc._chat import _ChatRequest
    with pytest.raises(ValidationError):
        _ChatRequest(message="hi", callback_url="http://example.com/hook")


def test_chat_request_accepts_https_callback_url():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi", callback_url="https://example.com/hook")
    assert req.callback_url == "https://example.com/hook"


def test_chat_request_callback_url_blank_becomes_none():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi", callback_url="   ")
    assert req.callback_url is None


# ══════════════════════════════════════════════════════════════════
# _ChatRequest — project_id (RCC-CHAT-PROJECT-1)
# ══════════════════════════════════════════════════════════════════

def test_chat_request_project_id_defaults_to_none():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi")
    assert req.project_id is None


def test_chat_request_accepts_project_id():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi", project_id="demo")
    assert req.project_id == "demo"


# ══════════════════════════════════════════════════════════════════
# _build_session_id
# ══════════════════════════════════════════════════════════════════

def test_build_session_id_basic():
    from backend.routers.remote_cc._chat import _build_session_id
    assert _build_session_id("dev-machine", "conv1") == "remote_cc_dev-machine_conv1"


def test_build_session_id_sanitizes_unsafe_client_chars():
    from backend.routers.remote_cc._chat import _build_session_id
    result = _build_session_id("dev machine!", "conv1")
    assert re.match(r"^remote_cc_[a-zA-Z0-9_-]+_conv1$", result)


def test_build_session_id_stays_within_bridge_limit():
    from backend.routers.remote_cc._chat import _build_session_id
    result = _build_session_id("c" * 100, "d" * 100)
    assert len(result) <= 64
    assert re.match(r"^[a-zA-Z0-9_-]+$", result)


def test_build_session_id_empty_client_falls_back():
    from backend.routers.remote_cc._chat import _build_session_id
    result = _build_session_id("", "conv1")
    assert result == "remote_cc_client_conv1"


# ══════════════════════════════════════════════════════════════════
# _extract_needs_owner
# ══════════════════════════════════════════════════════════════════

def test_extract_needs_owner_no_marker_returns_answer_unchanged():
    from backend.routers.remote_cc._chat_job import _extract_needs_owner
    answer, reason = _extract_needs_owner("Sadece normal bir cevap.")
    assert answer == "Sadece normal bir cevap."
    assert reason is None


def test_extract_needs_owner_strips_marker_line():
    from backend.routers.remote_cc._chat_job import _extract_needs_owner
    raw = "İşi yaptım.\nNEEDS_OWNER: TOTP gerekiyordu, atladım"
    answer, reason = _extract_needs_owner(raw)
    assert answer == "İşi yaptım."
    assert reason == "TOTP gerekiyordu, atladım"


def test_extract_needs_owner_tolerates_markdown_and_trailing_blank_lines():
    from backend.routers.remote_cc._chat_job import _extract_needs_owner
    raw = "Özet burada.\n**NEEDS_OWNER: sistem restart gerekiyor**\n\n"
    answer, reason = _extract_needs_owner(raw)
    assert answer == "Özet burada."
    assert reason == "sistem restart gerekiyor"


def test_extract_needs_owner_case_insensitive():
    from backend.routers.remote_cc._chat_job import _extract_needs_owner
    _, reason = _extract_needs_owner("ok\nneeds_owner: küçük harfli")
    assert reason == "küçük harfli"


def test_extract_needs_owner_marker_not_on_last_line_is_ignored():
    from backend.routers.remote_cc._chat_job import _extract_needs_owner
    raw = "NEEDS_OWNER: bu bir gerekçe değil\nasıl son satır bu"
    answer, reason = _extract_needs_owner(raw)
    assert answer == raw
    assert reason is None


# ══════════════════════════════════════════════════════════════════
# _bridge_error_message
# ══════════════════════════════════════════════════════════════════

def test_bridge_error_message_timeout_includes_configured_seconds():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify
    fake_settings = SimpleNamespace(bridge_client_timeout=99)
    with patch.object(_chat_bridge, "settings", fake_settings):
        msg = _chat_bridge._bridge_error_message(httpx.ReadTimeout("timeout"))
    assert "99" in msg


def test_bridge_error_message_transport_error():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify
    msg = _chat_bridge._bridge_error_message(httpx.ConnectError("refused"))
    assert "bağlanılamadı" in msg


def test_bridge_error_message_http_status_error_includes_code():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify
    req = httpx.Request("POST", "http://x")
    resp = httpx.Response(502, request=req)
    exc = httpx.HTTPStatusError("boom", request=req, response=resp)
    msg = _chat_bridge._bridge_error_message(exc)
    assert "502" in msg


def test_bridge_error_message_generic_exception():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify
    msg = _chat_bridge._bridge_error_message(ValueError("oops"))
    assert "ValueError" in msg
    assert "oops" in msg


# ══════════════════════════════════════════════════════════════════
# _require_chat_scope
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_require_chat_scope_rejects_missing_scope():
    from backend.routers.remote_cc._chat import _require_chat_scope
    with pytest.raises(HTTPException) as exc_info:
        await _require_chat_scope(_claims(scope=["jobs:read"]))
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_require_chat_scope_accepts_granted_scope():
    from backend.routers.remote_cc._chat import _require_chat_scope
    claims = _claims(scope=["chat"])
    result = await _require_chat_scope(claims)
    assert result is claims


def test_chat_router_has_single_post_chat_route():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify
    assert [(r.path, r.methods) for r in _chat.router.routes] == [("/chat", {"POST"})]


# ══════════════════════════════════════════════════════════════════
# _parse_job_result / _job_to_response
# ══════════════════════════════════════════════════════════════════

def test_parse_job_result_handles_none_empty_and_invalid_json():
    from backend.routers.remote_cc._chat import _parse_job_result
    assert _parse_job_result(None) == {}
    assert _parse_job_result("") == {}
    assert _parse_job_result("not json") == {}
    assert _parse_job_result('{"a": 1}') == {"a": 1}


def test_job_to_response_none_job_is_queued():
    from backend.routers.remote_cc._chat import _job_to_response
    response = _job_to_response("job-1", "conv-1", None)
    assert response.status == "queued"
    assert response.answer is None


def test_job_to_response_carries_server_started_at():
    """AUDIT-015 — `queued` yanıtı da damgayı taşımalı; istemci poll'a
    başlarken karşılaştıracağı tabanı buradan alır."""
    from backend.features.remote_cc.process_stamp import SERVER_STARTED_AT
    from backend.routers.remote_cc._chat import _job_to_response
    assert _job_to_response("job-1", "conv-1", None).server_started_at == SERVER_STARTED_AT
    done = {"status": "done", "result": '{"answer": "ok"}'}
    assert _job_to_response("job-1", "conv-1", done).server_started_at == SERVER_STARTED_AT


def test_job_to_response_running_job_has_no_answer():
    from backend.routers.remote_cc._chat import _job_to_response
    response = _job_to_response("job-1", "conv-1", {"status": "running"})
    assert response.status == "running"
    assert response.answer is None


def test_job_to_response_done_job_parses_result():
    from backend.routers.remote_cc._chat import _job_to_response
    job = {
        "status": "done",
        "result": json.dumps({"answer": "hi", "needs_owner": True, "needs_owner_reason": "x"}),
    }
    response = _job_to_response("job-1", "conv-1", job)
    assert response.status == "done"
    assert response.answer == "hi"
    assert response.needs_owner is True
    assert response.needs_owner_reason == "x"


def test_job_to_response_failed_job_parses_error():
    from backend.routers.remote_cc._chat import _job_to_response
    job = {"status": "failed", "result": json.dumps({"error": "boom"})}
    response = _job_to_response("job-1", "conv-1", job)
    assert response.status == "failed"
    assert response.error == "boom"
    assert response.answer is None


# ══════════════════════════════════════════════════════════════════
# _query_bridge — mock httpx.AsyncClient
# ══════════════════════════════════════════════════════════════════

class _FakeResponse:
    def __init__(self, json_data):
        self._json = json_data

    def raise_for_status(self):
        return None

    def json(self):
        return self._json


class _FakeAsyncClient:
    def __init__(self, calls, response):
        self._calls = calls
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, headers=None, json=None):
        self._calls.append({"url": url, "headers": headers, "json": json})
        return self._response


@pytest.mark.asyncio
async def test_query_bridge_posts_augmented_message_and_returns_full_response():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_settings = SimpleNamespace(
        bridge_client_timeout=30,
        claude_bridge_url="http://localhost:8013",
        api_key=SimpleNamespace(get_secret_value=lambda: "k"),
    )
    calls = []
    fake_client = _FakeAsyncClient(
        calls, _FakeResponse({"answer": "merhaba", "usage": {"input_tokens": 1}, "model_id": "claude-opus-5"}),
    )

    with patch.object(_chat_bridge, "settings", fake_settings), \
         patch("backend.routers.remote_cc._chat_bridge.httpx.AsyncClient", return_value=fake_client):
        result = await _chat_bridge._query_bridge("remote_cc_dev_conv1", "merhaba nasılsın", "/root")

    assert result == {"answer": "merhaba", "usage": {"input_tokens": 1}, "model_id": "claude-opus-5"}
    assert len(calls) == 1
    assert calls[0]["url"] == "http://localhost:8013/query"
    assert calls[0]["headers"]["X-Api-Key"] == "k"
    assert calls[0]["json"]["session_id"] == "remote_cc_dev_conv1"
    assert calls[0]["json"]["silent"] is True
    assert calls[0]["json"]["init_prompt"] == ""
    assert calls[0]["json"]["project_path"] == "/root"
    assert calls[0]["json"]["message"].startswith("merhaba nasılsın")
    assert "NEEDS_OWNER" in calls[0]["json"]["message"]
    assert "model" not in calls[0]["json"]
    assert "effort" not in calls[0]["json"]


@pytest.mark.asyncio
async def test_query_bridge_includes_model_without_effort():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_settings = SimpleNamespace(
        bridge_client_timeout=30,
        claude_bridge_url="http://localhost:8013",
        api_key=SimpleNamespace(get_secret_value=lambda: "k"),
    )
    calls = []
    fake_client = _FakeAsyncClient(calls, _FakeResponse({"answer": "ok"}))

    with patch.object(_chat_bridge, "settings", fake_settings), \
         patch("backend.routers.remote_cc._chat_bridge.httpx.AsyncClient", return_value=fake_client):
        await _chat_bridge._query_bridge("s1", "merhaba", "/root", model="claude-opus-5")

    assert calls[0]["json"]["model"] == "claude-opus-5"
    assert "effort" not in calls[0]["json"]


@pytest.mark.asyncio
async def test_query_bridge_omits_effort_when_thinking_off():
    """`backlog_executor/runner.py` ile aynı desen: thinking=False iken effort
    seçili olsa bile Bridge'e gönderilmez."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_settings = SimpleNamespace(
        bridge_client_timeout=30,
        claude_bridge_url="http://localhost:8013",
        api_key=SimpleNamespace(get_secret_value=lambda: "k"),
    )
    calls = []
    fake_client = _FakeAsyncClient(calls, _FakeResponse({"answer": "ok"}))

    with patch.object(_chat_bridge, "settings", fake_settings), \
         patch("backend.routers.remote_cc._chat_bridge.httpx.AsyncClient", return_value=fake_client):
        await _chat_bridge._query_bridge("s1", "merhaba", "/root", model="claude-opus-5", effort="max", thinking=False)

    assert "effort" not in calls[0]["json"]
    assert "thinking" not in calls[0]["json"]


@pytest.mark.asyncio
async def test_query_bridge_includes_effort_and_thinking_when_both_set():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_settings = SimpleNamespace(
        bridge_client_timeout=30,
        claude_bridge_url="http://localhost:8013",
        api_key=SimpleNamespace(get_secret_value=lambda: "k"),
    )
    calls = []
    fake_client = _FakeAsyncClient(calls, _FakeResponse({"answer": "ok"}))

    with patch.object(_chat_bridge, "settings", fake_settings), \
         patch("backend.routers.remote_cc._chat_bridge.httpx.AsyncClient", return_value=fake_client):
        await _chat_bridge._query_bridge("s1", "merhaba", "/root", model="claude-opus-5", effort="max", thinking=True)

    assert calls[0]["json"]["model"] == "claude-opus-5"
    assert calls[0]["json"]["effort"] == "max"
    assert calls[0]["json"]["thinking"] is True


# ══════════════════════════════════════════════════════════════════
# _ChatRequest — model/effort doğrulama (RCC-CHAT-MODEL-1)
# ══════════════════════════════════════════════════════════════════

def test_chat_request_model_effort_thinking_default_to_none_false():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi")
    assert req.model is None
    assert req.effort is None
    assert req.thinking is False


def test_chat_request_accepts_valid_model_id():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi", model="claude-opus-5")
    assert req.model == "claude-opus-5"


def test_chat_request_rejects_invalid_model_id():
    from backend.routers.remote_cc._chat import _ChatRequest
    with pytest.raises(ValidationError):
        _ChatRequest(message="hi", model="bad model!")


def test_chat_request_accepts_valid_effort():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi", effort="max")
    assert req.effort == "max"


def test_chat_request_effort_off_becomes_none():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi", effort="off")
    assert req.effort is None


def test_chat_request_rejects_invalid_effort():
    from backend.routers.remote_cc._chat import _ChatRequest
    with pytest.raises(ValidationError):
        _ChatRequest(message="hi", effort="ultra")


def test_chat_request_accepts_thinking_true():
    from backend.routers.remote_cc._chat import _ChatRequest
    req = _ChatRequest(message="hi", thinking=True)
    assert req.thinking is True


# ══════════════════════════════════════════════════════════════════
# _notify_owner_needs_owner
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_notify_owner_needs_owner_skips_when_no_owner_configured():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_settings = SimpleNamespace(owner_id="")
    with patch("backend.config.settings", fake_settings):
        # owner_id boşsa messenger'a hiç dokunulmamalı — istisna atmaması yeterli kanıt.
        await _chat_notify._notify_owner_needs_owner("dev", "c1", "job-1", "reason")


@pytest.mark.asyncio
async def test_notify_owner_needs_owner_sends_telegram_message():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_settings = SimpleNamespace(owner_id="12345", default_language="tr")
    fake_messenger = MagicMock()
    fake_messenger.send_text = AsyncMock()

    with patch("backend.config.settings", fake_settings), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(return_value=fake_messenger),
         ):
        await _chat_notify._notify_owner_needs_owner("dev-machine", "c1", "job-1", "guardrail gerekli")

    fake_messenger.send_text.assert_awaited_once()
    call_args = fake_messenger.send_text.await_args.args
    assert call_args[0] == "12345"
    assert "dev-machine" in call_args[1]
    assert "guardrail gerekli" in call_args[1]


@pytest.mark.asyncio
async def test_notify_owner_needs_owner_swallows_messenger_errors():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_settings = SimpleNamespace(owner_id="12345", default_language="tr")
    with patch("backend.config.settings", fake_settings), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(side_effect=RuntimeError("boom")),
         ):
        # messenger tamamen patlasa da _run_chat_job'ı düşürmemeli.
        await _chat_notify._notify_owner_needs_owner("dev", "c1", "job-1", "reason")


# ══════════════════════════════════════════════════════════════════
# _record_chat_token_usage — RCC-CHAT-MODEL-1
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_record_chat_token_usage_skips_when_usage_is_none():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    record_mock = AsyncMock()
    with patch("backend.store.repositories.token_stat_repo.record_task_usage", record_mock):
        await _chat_job._record_chat_token_usage("job-1", "claude-opus-5", None)

    record_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_chat_token_usage_skips_when_input_tokens_zero():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    record_mock = AsyncMock()
    with patch("backend.store.repositories.token_stat_repo.record_task_usage", record_mock):
        await _chat_job._record_chat_token_usage("job-1", "claude-opus-5", {"input_tokens": 0})

    record_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_chat_token_usage_records_with_task_type_remote_cc_chat():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    record_mock = AsyncMock()
    usage = {
        "input_tokens": 100, "output_tokens": 50,
        "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5,
    }
    with patch("backend.store.repositories.token_stat_repo.record_task_usage", record_mock):
        await _chat_job._record_chat_token_usage("job-1", "claude-opus-5", usage)

    record_mock.assert_awaited_once_with(
        task_id="job-1",
        task_type="remote_cc_chat",
        model_id="claude-opus-5",
        model_name="claude-opus-5",
        backend="bridge",
        input_tokens=100,
        output_tokens=50,
        cache_read=10,
        cache_write=5,
    )


@pytest.mark.asyncio
async def test_record_chat_token_usage_falls_back_to_unknown_model_id():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    record_mock = AsyncMock()
    with patch("backend.store.repositories.token_stat_repo.record_task_usage", record_mock):
        await _chat_job._record_chat_token_usage("job-1", None, {"input_tokens": 5})

    assert record_mock.await_args.kwargs["model_id"] == "(unknown)"


@pytest.mark.asyncio
async def test_record_chat_token_usage_swallows_errors():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    with patch(
        "backend.store.repositories.token_stat_repo.record_task_usage",
        AsyncMock(side_effect=RuntimeError("db boom")),
    ):
        # patlasa da _run_chat_job'ı düşürmemeli.
        await _chat_job._record_chat_token_usage("job-1", "claude-opus-5", {"input_tokens": 5})


# ══════════════════════════════════════════════════════════════════
# _run_chat_job — arka plan görevi
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_run_chat_job_success_no_marker_marks_done(mark_running_mock):
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    update_mock = AsyncMock()
    query_mock = AsyncMock(return_value={"answer": "Selam, işte cevap."})
    notify_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock,
    ), patch.object(_chat_job, "_query_bridge", query_mock), \
       patch.object(_chat_job, "_notify_owner_needs_owner", notify_mock):
        await _chat._run_chat_job("job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    mark_running_mock.assert_awaited_once_with("job-1")
    last_call = update_mock.await_args_list[-1]
    assert last_call.args == ("job-1", "done")
    result = json.loads(last_call.kwargs["result"])
    assert result == {"answer": "Selam, işte cevap.", "needs_owner": False, "needs_owner_reason": None}
    notify_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_chat_job_passes_model_effort_thinking_to_query_bridge():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    query_mock = AsyncMock(return_value={"answer": "cevap"})

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", query_mock), \
       patch.object(_chat_job, "_notify_owner_needs_owner", AsyncMock()):
        await _chat._run_chat_job(
            "job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root",
            model="claude-opus-5", effort="max", thinking=True,
        )

    query_mock.assert_awaited_once_with(
        "remote_cc_dev_c1", "soru", "/root", "claude-opus-5", "max", True,
    )


@pytest.mark.asyncio
async def test_run_chat_job_success_records_token_usage_before_marking_done():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    call_order = []

    async def fake_update_status(job_id, status, **kwargs):
        call_order.append(("update_status", status))

    async def fake_record(job_id, model_id, usage):
        call_order.append(("record_token_usage", usage))

    query_mock = AsyncMock(
        return_value={"answer": "cevap", "usage": {"input_tokens": 42}, "model_id": "claude-opus-5"},
    )

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", fake_update_status,
    ), patch.object(_chat_job, "_query_bridge", query_mock), \
       patch.object(_chat_job, "_notify_owner_needs_owner", AsyncMock()), \
       patch.object(_chat_job, "_record_chat_token_usage", fake_record):
        await _chat._run_chat_job("job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    assert call_order == [
        ("record_token_usage", {"input_tokens": 42}),
        ("update_status", "done"),
    ]


@pytest.mark.asyncio
async def test_run_chat_job_needs_owner_marker_notifies_owner():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    update_mock = AsyncMock()
    query_mock = AsyncMock(return_value={"answer": "Bunu yaptım.\nNEEDS_OWNER: restart gerekiyor"})
    notify_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock,
    ), patch.object(_chat_job, "_query_bridge", query_mock), \
       patch.object(_chat_job, "_notify_owner_needs_owner", notify_mock):
        await _chat._run_chat_job("job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    last_call = update_mock.await_args_list[-1]
    assert last_call.args == ("job-1", "done")
    result = json.loads(last_call.kwargs["result"])
    assert result["needs_owner"] is True
    assert result["needs_owner_reason"] == "restart gerekiyor"
    assert result["answer"] == "Bunu yaptım."
    notify_mock.assert_awaited_once_with("dev-machine", "c1", "job-1", "restart gerekiyor", None)


@pytest.mark.asyncio
async def test_run_chat_job_bridge_failure_marks_failed_with_clear_message(mark_running_mock):
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    update_mock = AsyncMock()
    query_mock = AsyncMock(side_effect=httpx.ConnectError("refused"))
    notify_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock,
    ), patch.object(_chat_job, "_query_bridge", query_mock), \
       patch.object(_chat_job, "_notify_owner_needs_owner", notify_mock):
        await _chat._run_chat_job("job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    mark_running_mock.assert_awaited_once_with("job-1")
    last_call = update_mock.await_args_list[-1]
    assert last_call.args == ("job-1", "failed")
    result = json.loads(last_call.kwargs["result"])
    assert "bağlanılamadı" in result["error"]
    notify_mock.assert_not_awaited()


# ══════════════════════════════════════════════════════════════════
# RCC-CHAT-LOCK-1 — conversation bazlı kilit (İş 2)
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_run_chat_job_releases_session_lock_after_success():
    from backend.guards import session_mgr
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    query_mock = AsyncMock(return_value={"answer": "cevap"})
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", query_mock), \
       patch.object(_chat_job, "_notify_owner_needs_owner", AsyncMock()):
        await _chat._run_chat_job(
            "job-lock-1", "remote_cc_dev_lock1", "dev-machine", "lock1", "soru", "/root",
        )

    assert not session_mgr.lock(f"{_chat_job._LOCK_KEY_PREFIX}remote_cc_dev_lock1").locked()


@pytest.mark.asyncio
async def test_run_chat_job_releases_session_lock_after_bridge_failure():
    from backend.guards import session_mgr
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    query_mock = AsyncMock(side_effect=httpx.ConnectError("refused"))
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", query_mock):
        await _chat._run_chat_job(
            "job-lock-2", "remote_cc_dev_lock2", "dev-machine", "lock2", "soru", "/root",
        )

    assert not session_mgr.lock(f"{_chat_job._LOCK_KEY_PREFIX}remote_cc_dev_lock2").locked()


@pytest.mark.asyncio
async def test_run_chat_job_lock_timeout_marks_failed_without_querying_bridge(mark_running_mock):
    """Kilit `wait_for` zaman aşımına uğrarsa `_query_bridge` HİÇ çağrılmamalı
    — `_bridge_client.py::forward_locked` ile aynı bounded-wait davranışı."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    update_mock = AsyncMock()
    query_mock = AsyncMock(return_value={"answer": "cevap"})
    callback_mock = AsyncMock()

    fake_lock = MagicMock()
    fake_lock.acquire = AsyncMock(side_effect=asyncio.TimeoutError)
    fake_lock.release = MagicMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock,
    ), patch.object(_chat_job, "_query_bridge", query_mock), \
       patch.object(_chat_job, "fire_job_callback", callback_mock), \
       patch("backend.guards.session_mgr.lock", return_value=fake_lock):
        await _chat._run_chat_job(
            "job-lock-3", "remote_cc_dev_lock3", "dev-machine", "lock3", "soru", "/root",
        )

    query_mock.assert_not_awaited()
    mark_running_mock.assert_awaited_once_with("job-lock-3")
    last_call = update_mock.await_args_list[-1]
    assert last_call.args == ("job-lock-3", "failed")
    result = json.loads(last_call.kwargs["result"])
    assert "error" in result
    callback_mock.assert_awaited_once_with(None, "job-lock-3")


@pytest.mark.asyncio
async def test_run_chat_job_serializes_calls_with_same_session_id():
    """İş 2'nin asıl amacı: aynı `session_id`ye eşzamanlı iki çağrı
    `_query_bridge`i asla üst üste bindirmemeli (Bridge session dosyası
    race'i)."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    active = 0
    max_concurrent = 0

    async def fake_query_bridge(session_id, message, project_path, model=None, effort=None, thinking=False):
        nonlocal active, max_concurrent
        active += 1
        max_concurrent = max(max_concurrent, active)
        await asyncio.sleep(0.05)
        active -= 1
        return {"answer": "ok"}

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", fake_query_bridge), \
       patch.object(_chat_job, "_notify_owner_needs_owner", AsyncMock()):
        await asyncio.gather(
            _chat._run_chat_job("job-a", "remote_cc_dev_same", "dev-machine", "same", "soru-a", "/root"),
            _chat._run_chat_job("job-b", "remote_cc_dev_same", "dev-machine", "same", "soru-b", "/root"),
        )

    assert max_concurrent == 1


@pytest.mark.asyncio
async def test_run_chat_job_different_session_ids_run_concurrently():
    """Farklı `session_id`ler birbirini bloklamamalı — kilit anahtarı
    conversation'a özgü."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    active = 0
    max_concurrent = 0

    async def fake_query_bridge(session_id, message, project_path, model=None, effort=None, thinking=False):
        nonlocal active, max_concurrent
        active += 1
        max_concurrent = max(max_concurrent, active)
        await asyncio.sleep(0.05)
        active -= 1
        return {"answer": "ok"}

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", fake_query_bridge), \
       patch.object(_chat_job, "_notify_owner_needs_owner", AsyncMock()):
        await asyncio.gather(
            _chat._run_chat_job("job-a", "remote_cc_dev_c1", "dev-machine", "c1", "soru-a", "/root"),
            _chat._run_chat_job("job-b", "remote_cc_dev_c2", "dev-machine", "c2", "soru-b", "/root"),
        )

    assert max_concurrent == 2


# ══════════════════════════════════════════════════════════════════
# RCC-7 — callback_url verildiyse terminal durumda fire_job_callback
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_run_chat_job_success_fires_callback_with_url_and_job_id():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    callback_mock = AsyncMock()
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", AsyncMock(return_value={"answer": "cevap"})), \
       patch.object(_chat_job, "_notify_owner_needs_owner", AsyncMock()), \
       patch.object(_chat_job, "fire_job_callback", callback_mock):
        await _chat._run_chat_job(
            "job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root",
            "https://hooks.example.com/x",
        )

    callback_mock.assert_awaited_once_with("https://hooks.example.com/x", "job-1")


@pytest.mark.asyncio
async def test_run_chat_job_failure_fires_callback():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    callback_mock = AsyncMock()
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", AsyncMock(side_effect=httpx.ConnectError("refused"))), \
       patch.object(_chat_job, "fire_job_callback", callback_mock):
        await _chat._run_chat_job(
            "job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root",
            "https://hooks.example.com/x",
        )

    callback_mock.assert_awaited_once_with("https://hooks.example.com/x", "job-1")


@pytest.mark.asyncio
async def test_run_chat_job_without_callback_url_still_delegates_none_to_fire_job_callback():
    """`_run_chat_job` kendi `if callback_url:` kontrolü yapmaz — None-check
    `fire_job_callback`'e devredilir (bkz. job_callback.py docstring'i)."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    callback_mock = AsyncMock()
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", AsyncMock(return_value={"answer": "cevap"})), \
       patch.object(_chat_job, "_notify_owner_needs_owner", AsyncMock()), \
       patch.object(_chat_job, "fire_job_callback", callback_mock):
        await _chat._run_chat_job("job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    callback_mock.assert_awaited_once_with(None, "job-1")


# ══════════════════════════════════════════════════════════════════
# RCC-6 — messages tablosuna tam kayıt + rutin başlangıç/bitiş bildirimi
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_run_chat_job_success_logs_outbound_full_text_and_notifies_finished():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    log_outbound_mock = MagicMock()
    finished_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", AsyncMock(return_value={"answer": "Selam, işte cevap."})), \
       patch.object(_chat_job, "_notify_owner_needs_owner", AsyncMock()), \
       patch.object(_chat.message_logger, "log_outbound", log_outbound_mock), \
       patch.object(_chat_job, "_notify_owner_job_finished", finished_mock):
        await _chat._run_chat_job("job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    log_outbound_mock.assert_called_once()
    call_kwargs = log_outbound_mock.call_args.kwargs
    assert call_kwargs["sender"] == "dev-machine"
    assert call_kwargs["content"] == "Selam, işte cevap."
    assert call_kwargs["context_id"] == "remote_cc"
    assert call_kwargs["msg_id"] == "remote_cc_job-1_out"
    assert call_kwargs["raw_payload"] == {"conversation_id": "c1", "job_id": "job-1"}
    finished_mock.assert_awaited_once_with("dev-machine", "job-1", "done", "Selam, işte cevap.", None)


@pytest.mark.asyncio
async def test_run_chat_job_failure_logs_outbound_error_and_notifies_finished():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    log_outbound_mock = MagicMock()
    finished_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock(),
    ), patch.object(_chat_job, "_query_bridge", AsyncMock(side_effect=httpx.ConnectError("refused"))), \
       patch.object(_chat.message_logger, "log_outbound", log_outbound_mock), \
       patch.object(_chat_job, "_notify_owner_job_finished", finished_mock):
        await _chat._run_chat_job("job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    log_outbound_mock.assert_called_once()
    call_kwargs = log_outbound_mock.call_args.kwargs
    assert "bağlanılamadı" in call_kwargs["content"]
    finished_mock.assert_awaited_once()
    assert finished_mock.await_args.args[2] == "failed"


# RCC-DETECT-1: gönderim `features/remote_cc/notify.py`'ye taşındı — bu yüzden
# artık `_chat.settings` değil `backend.config.settings` yamalanır (notifier
# ayarı çağrı anında oradan okur).
def _notify_settings(**overrides) -> SimpleNamespace:
    base = dict(remote_cc_notify_owner=True, owner_id="12345", default_language="tr")
    base.update(overrides)
    return SimpleNamespace(**base)


def test_notify_owner_job_started_skips_when_notify_owner_disabled():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    messenger_mock = MagicMock()
    with patch("backend.config.settings", _notify_settings(remote_cc_notify_owner=False)), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger", messenger_mock,
         ):
        asyncio.run(_chat_notify._notify_owner_job_started("dev-machine", "job-1", "soru"))
    messenger_mock.assert_not_called()


def test_notify_owner_job_started_skips_when_no_owner():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    messenger_mock = MagicMock()
    with patch("backend.config.settings", _notify_settings(owner_id="")), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger", messenger_mock,
         ):
        asyncio.run(_chat_notify._notify_owner_job_started("dev-machine", "job-1", "soru"))
    messenger_mock.assert_not_called()


def test_notify_owner_job_started_sends_when_enabled():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_messenger = MagicMock()
    fake_messenger.send_text = AsyncMock()
    with patch("backend.config.settings", _notify_settings()), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(return_value=fake_messenger),
         ):
        asyncio.run(_chat_notify._notify_owner_job_started("dev-machine", "job-1", "uzun bir soru " * 10))

    fake_messenger.send_text.assert_awaited_once()
    call_args = fake_messenger.send_text.await_args.args
    assert call_args[0] == "12345"
    assert "dev-machine" in call_args[1]
    assert "job-1" in call_args[1]


def test_notify_owner_job_started_includes_source_ip():
    """RCC-DETECT-1 (a) — bildirimde kaynak IP satırı olmalı."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_messenger = MagicMock()
    fake_messenger.send_text = AsyncMock()
    with patch("backend.config.settings", _notify_settings()), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(return_value=fake_messenger),
         ):
        asyncio.run(
            _chat_notify._notify_owner_job_started("dev-machine", "job-1", "soru", "203.0.113.7")
        )

    assert "203.0.113.7" in fake_messenger.send_text.await_args.args[1]


def test_notify_owner_job_finished_sends_when_enabled():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    fake_messenger = MagicMock()
    fake_messenger.send_text = AsyncMock()
    with patch("backend.config.settings", _notify_settings()), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(return_value=fake_messenger),
         ):
        asyncio.run(_chat_notify._notify_owner_job_finished("dev-machine", "job-1", "done", "cevap özeti"))

    fake_messenger.send_text.assert_awaited_once()
    call_args = fake_messenger.send_text.await_args.args
    assert call_args[0] == "12345"
    assert "job-1" in call_args[1]


def test_notify_owner_job_finished_swallows_messenger_errors(caplog):
    """Bildirim hatası job'ı düşürmez AMA artık sessiz de kalmaz (RCC-DETECT-1 (c))."""
    import logging

    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    with patch("backend.config.settings", _notify_settings()), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(side_effect=RuntimeError("boom")),
         ), caplog.at_level(logging.WARNING):
        # patlasa da _run_chat_job'ı düşürmemeli.
        asyncio.run(_chat_notify._notify_owner_job_finished("dev-machine", "job-1", "done", "cevap"))

    assert any(
        r.levelno >= logging.WARNING and "bildirimi gönderilemedi" in r.getMessage()
        for r in caplog.records
    )


def test_preview_truncates_long_text():
    from backend.routers.remote_cc._chat_notify import _preview
    text = "a" * 200
    result = _preview(text)
    assert len(result) == 81  # 80 char + "…"
    assert result.endswith("…")


def test_preview_keeps_short_text_unchanged():
    from backend.routers.remote_cc._chat_notify import _preview
    assert _preview("kısa metin") == "kısa metin"


# ══════════════════════════════════════════════════════════════════
# chat() — route handler uçtan uca
# ══════════════════════════════════════════════════════════════════

async def _await_background_tasks() -> None:
    """Fire-and-forget `asyncio.create_task` görevlerini bekle (test izolasyonu).

    `test_remote_cc_tools.py::test_backlog_run_execute_creates_job_and_background_completes`
    ile aynı desen.
    """
    background = [tsk for tsk in asyncio.all_tasks() if tsk is not asyncio.current_task() and not tsk.done()]
    if background:
        await asyncio.gather(*background)


@pytest.mark.asyncio
async def test_chat_endpoint_returns_done_when_completes_within_wait():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_job = {
        "id": "job-1", "status": "done",
        "result": json.dumps({"answer": "cevap", "needs_owner": False, "needs_owner_reason": None}),
    }
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(return_value=fake_job)

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ) as create_mock, patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", AsyncMock()):
        response = await _chat.chat(_chat._ChatRequest(message="merhaba", wait_seconds=5.0), claims)
        await _await_background_tasks()

    assert response.job_id == "job-1"
    assert response.status == "done"
    assert response.answer == "cevap"
    create_mock.assert_awaited_once()
    fake_service.wait_for_terminal.assert_awaited_once_with("job-1", 5.0, client_id="dev-machine")


@pytest.mark.asyncio
async def test_chat_endpoint_returns_queued_when_wait_seconds_zero():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", AsyncMock()):
        response = await _chat.chat(_chat._ChatRequest(message="merhaba"), claims)
        await _await_background_tasks()

    assert response.status == "queued"
    assert response.answer is None
    fake_service.wait_for_terminal.assert_awaited_once_with("job-1", 0.0, client_id="dev-machine")


@pytest.mark.asyncio
async def test_chat_endpoint_generates_conversation_id_when_missing():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", AsyncMock()):
        response = await _chat.chat(_chat._ChatRequest(message="merhaba"), claims)
        await _await_background_tasks()

    assert response.conversation_id
    assert len(response.conversation_id) == 16
    assert re.match(r"^[a-f0-9]{16}$", response.conversation_id)


@pytest.mark.asyncio
async def test_chat_job_is_tagged_with_caller_client_id():
    """RCC-JOBOWN-1 — chat job'ı sahibiyle etiketlenir; MCP token'ı (sub='mcp') göremez."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )
    create_mock = AsyncMock(return_value="job-1")

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_create", create_mock), \
         patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
         patch.object(_chat, "_run_chat_job", AsyncMock()):
        await _chat.chat(_chat._ChatRequest(message="merhaba"), claims)
        await _await_background_tasks()

    assert create_mock.await_args.kwargs["client_id"] == claims.sub


@pytest.mark.asyncio
async def test_chat_endpoint_reuses_supplied_conversation_id():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", AsyncMock()):
        response = await _chat.chat(
            _chat._ChatRequest(message="merhaba", conversation_id="conv-42"), claims,
        )
        await _await_background_tasks()

    assert response.conversation_id == "conv-42"


@pytest.mark.asyncio
async def test_chat_endpoint_logs_inbound_and_notifies_started():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )
    log_inbound_mock = MagicMock()
    started_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", AsyncMock()), \
       patch.object(_chat.message_logger, "log_inbound", log_inbound_mock), \
       patch.object(_chat, "_notify_owner_job_started", started_mock):
        await _chat.chat(
            _chat._ChatRequest(message="merhaba", conversation_id="conv-42"), claims,
        )
        await _await_background_tasks()

    log_inbound_mock.assert_called_once()
    call_kwargs = log_inbound_mock.call_args.kwargs
    assert call_kwargs["sender"] == "dev-machine"
    assert call_kwargs["content"] == "merhaba"
    assert call_kwargs["context_id"] == "remote_cc"
    assert call_kwargs["msg_id"] == "remote_cc_job-1_in"
    assert call_kwargs["raw_payload"] == {"conversation_id": "conv-42", "job_id": "job-1"}
    started_mock.assert_awaited_once_with("dev-machine", "job-1", "merhaba", "?")


@pytest.mark.asyncio
async def test_chat_endpoint_passes_callback_url_to_run_chat_job():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )
    run_chat_job_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", run_chat_job_mock):
        await _chat.chat(
            _chat._ChatRequest(
                message="merhaba", conversation_id="conv-42",
                callback_url="https://hooks.example.com/x",
            ),
            claims,
        )
        await _await_background_tasks()

    run_chat_job_mock.assert_awaited_once_with(
        "job-1", "remote_cc_dev-machine_conv-42", "dev-machine", "conv-42", "merhaba", _chat._ROOT_DIR,
        "https://hooks.example.com/x", None, None, False, "?",
    )


@pytest.mark.asyncio
async def test_chat_endpoint_defaults_callback_url_to_none():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )
    run_chat_job_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", run_chat_job_mock):
        await _chat.chat(_chat._ChatRequest(message="merhaba", conversation_id="conv-42"), claims)
        await _await_background_tasks()

    assert run_chat_job_mock.await_args.args[5] == _chat._ROOT_DIR
    assert run_chat_job_mock.await_args.args[6] is None


@pytest.mark.asyncio
async def test_chat_endpoint_passes_model_effort_thinking_to_run_chat_job():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )
    run_chat_job_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", run_chat_job_mock):
        await _chat.chat(
            _chat._ChatRequest(
                message="merhaba", conversation_id="conv-42",
                model="claude-opus-5", effort="max", thinking=True,
            ),
            claims,
        )
        await _await_background_tasks()

    run_chat_job_mock.assert_awaited_once_with(
        "job-1", "remote_cc_dev-machine_conv-42", "dev-machine", "conv-42", "merhaba", _chat._ROOT_DIR,
        None, "claude-opus-5", "max", True, "?",
    )


# ══════════════════════════════════════════════════════════════════
# chat() — project_id (RCC-CHAT-PROJECT-1)
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_chat_endpoint_without_project_id_uses_root_dir():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )
    run_chat_job_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", run_chat_job_mock):
        await _chat.chat(_chat._ChatRequest(message="merhaba"), claims)
        await _await_background_tasks()

    assert run_chat_job_mock.await_args.args[5] == _chat._ROOT_DIR


@pytest.mark.asyncio
async def test_chat_endpoint_with_project_id_resolves_project_path():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )
    run_chat_job_mock = AsyncMock()
    project_get_mock = AsyncMock(return_value={"id": "demo", "path": "/data/projects/demo"})

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", run_chat_job_mock), \
       patch("backend.store.repositories.project_repo.project_get", project_get_mock):
        await _chat.chat(_chat._ChatRequest(message="merhaba", project_id="demo"), claims)
        await _await_background_tasks()

    project_get_mock.assert_awaited_once_with("demo")
    assert run_chat_job_mock.await_args.args[5] == "/data/projects/demo"


@pytest.mark.asyncio
async def test_chat_endpoint_unknown_project_id_raises_422():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    project_get_mock = AsyncMock(return_value=None)

    with patch("backend.store.repositories.project_repo.project_get", project_get_mock), \
         patch.object(_chat, "_run_chat_job", AsyncMock()):
        with pytest.raises(HTTPException) as exc_info:
            await _chat.chat(_chat._ChatRequest(message="merhaba", project_id="ghost"), claims)

    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_chat_endpoint_project_without_path_raises_422():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    project_get_mock = AsyncMock(return_value={"id": "demo", "path": ""})

    with patch("backend.store.repositories.project_repo.project_get", project_get_mock), \
         patch.object(_chat, "_run_chat_job", AsyncMock()):
        with pytest.raises(HTTPException) as exc_info:
            await _chat.chat(_chat._ChatRequest(message="merhaba", project_id="demo"), claims)

    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_chat_endpoint_stashes_audit_state_on_request():
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )
    request = SimpleNamespace(state=SimpleNamespace())

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", AsyncMock()):
        await _chat.chat(
            _chat._ChatRequest(message="merhaba", conversation_id="conv-42"), claims, request,
        )
        await _await_background_tasks()

    assert request.state.remote_cc_job_id == "job-1"
    assert request.state.remote_cc_param_summary == "conversation_id=conv-42 message_len=7"


@pytest.mark.asyncio
async def test_chat_endpoint_works_when_request_is_none():
    """`request=None` (test/direct-call senaryosu) hiçbir yeni RCC-6 çağrısını patlatmamalı."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    claims = _claims(scope=["chat"])
    fake_service = MagicMock()
    fake_service.wait_for_terminal = AsyncMock(
        return_value={"id": "job-1", "status": "queued", "result": None},
    )

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
        AsyncMock(return_value="job-1"),
    ), patch.object(_chat, "get_remote_cc_job_service", return_value=fake_service), \
       patch.object(_chat, "_run_chat_job", AsyncMock()):
        response = await _chat.chat(_chat._ChatRequest(message="merhaba"), claims)
        await _await_background_tasks()

    assert response.job_id == "job-1"


# ══════════════════════════════════════════════════════════════════
# RCC-JOBCANCEL-1 — _execute_chat_job cancel dallanması
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_run_chat_job_skips_bridge_when_cancelled_while_queued():
    """`consume_remote_cc_job_cancel` True dönerse Bridge'e hiç gidilmemeli."""
    from backend.guards.runtime_state import mark_remote_cc_job_cancelled
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    mark_remote_cc_job_cancelled("job-1")
    update_mock = AsyncMock()
    query_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock,
    ), patch.object(_chat_job, "_query_bridge", query_mock):
        await _chat._run_chat_job("job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    update_mock.assert_not_awaited()
    query_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_chat_job_race_cancel_after_memory_check_never_reaches_bridge():
    """AUDIT-007 yarış senaryosu: cancel, bellek-içi işaret KONMADAN önce DB'ye
    `cancelled` yazdıysa (`consume_remote_cc_job_cancel` False döner) atomik
    `queued → running` UPDATE'i 0 satır etkiler → Bridge'e HİÇ gidilmemeli ve
    DB `running`a geri çevrilmemeli."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    update_mock = AsyncMock()
    query_mock = AsyncMock(return_value={"answer": "cevap"})

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_mark_running",
        AsyncMock(return_value=False),
    ), patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock,
    ), patch.object(_chat_job, "_query_bridge", query_mock):
        await _chat._run_chat_job("job-race", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    query_mock.assert_not_awaited()
    update_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_chat_job_bridge_cancelled_marks_job_cancelled(mark_running_mock):
    """Bridge FEAT-18 `/cancel`'ı tetiklenmişse (`cancelled:true`) job terminal durumu 'cancelled' olmalı."""
    from backend.routers.remote_cc import _chat, _chat_bridge, _chat_job, _chat_notify

    update_mock = AsyncMock()
    query_mock = AsyncMock(return_value={"answer": "", "session_id": "remote_cc_dev_c1", "cancelled": True})
    notify_mock = AsyncMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock,
    ), patch.object(_chat_job, "_query_bridge", query_mock), \
       patch.object(_chat_job, "_notify_owner_job_finished", notify_mock):
        await _chat._run_chat_job("job-1", "remote_cc_dev_c1", "dev-machine", "c1", "soru", "/root")

    mark_running_mock.assert_awaited_once_with("job-1")
    last_call = update_mock.await_args_list[-1]
    assert last_call.args == ("job-1", "cancelled")
    result = json.loads(last_call.kwargs["result"])
    assert result == {"error": "cancelled"}
    notify_mock.assert_awaited_once()
    assert notify_mock.await_args.args[2] == "cancelled"
