"""POLICY-FALLBACK-1 testleri — Usage Policy reddi sonrası tek seferlik Opus aktarımı.

Kapsam:
  1. PolicyRefusalFallback.is_policy_refusal — gövde bazlı tespit
  2. PolicyRefusalFallback.fallback_model_for — fallback model seçimi
  3. _attempt_policy_fallback — bilgi mesajı + model override ile retry
"""
from __future__ import annotations

import httpx
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from backend.routers._policy_fallback import (
    FALLBACK_MODEL_ID,
    PolicyRefusalFallback,
)


def _http_error_with_body(body: str) -> httpx.HTTPStatusError:
    resp = MagicMock(spec=httpx.Response)
    resp.text = body
    return httpx.HTTPStatusError("500", request=MagicMock(), response=resp)


# ---------------------------------------------------------------------------
# 1. is_policy_refusal
# ---------------------------------------------------------------------------

def test_is_policy_refusal_detects_usage_policy_body():
    fb = PolicyRefusalFallback()
    exc = _http_error_with_body(
        '{"error":"API Error: ... blocked under Anthropic\'s Usage Policy ..."}'
    )
    assert fb.is_policy_refusal(exc) is True


def test_is_policy_refusal_detects_aup_link():
    fb = PolicyRefusalFallback()
    exc = _http_error_with_body('{"error":"see https://www.anthropic.com/legal/aup"}')
    assert fb.is_policy_refusal(exc) is True


def test_is_policy_refusal_false_without_response():
    fb = PolicyRefusalFallback()
    assert fb.is_policy_refusal(httpx.ConnectError("refused")) is False


def test_is_policy_refusal_false_for_other_500():
    fb = PolicyRefusalFallback()
    exc = _http_error_with_body('{"error":"empty_cli_response"}')
    assert fb.is_policy_refusal(exc) is False


# ---------------------------------------------------------------------------
# 2. fallback_model_for
# ---------------------------------------------------------------------------

def test_fallback_model_for_fable_returns_opus():
    fb = PolicyRefusalFallback()
    assert fb.fallback_model_for("claude-fable-5") == FALLBACK_MODEL_ID


def test_fallback_model_for_opus5_returns_opus48():
    """Opus 5 de FALLBACK_MODEL_ID (Opus 4.8) değil — reddedince tek seferlik oraya düşer."""
    fb = PolicyRefusalFallback()
    assert fb.fallback_model_for("claude-opus-5") == FALLBACK_MODEL_ID


def test_fallback_model_for_opus_returns_none():
    """Aktif model zaten fallback ise tekrar deneme yapılmaz."""
    fb = PolicyRefusalFallback()
    assert fb.fallback_model_for(FALLBACK_MODEL_ID) is None


def test_fallback_model_for_none_returns_opus():
    fb = PolicyRefusalFallback()
    assert fb.fallback_model_for(None) == FALLBACK_MODEL_ID


# ---------------------------------------------------------------------------
# 3. _attempt_policy_fallback — retry akışı
# ---------------------------------------------------------------------------

async def test_attempt_policy_fallback_success_returns_answer():
    """Retry başarılı → bilgi mesajı gönderilir, model override ile yanıt döner."""
    from backend.routers import _bridge_client as bc

    ok_resp = MagicMock(spec=httpx.Response)
    ok_resp.raise_for_status = MagicMock()
    ok_resp.json.return_value = {"answer": "opus yanıtı"}

    mock_messenger = AsyncMock()
    mock_forward = AsyncMock(return_value=ok_resp)

    with (
        patch.object(bc, "get_messenger", return_value=mock_messenger),
        patch.object(bc, "_forward_to_main_bridge", mock_forward),
        patch("backend.guards.runtime_state.get_active_model", return_value="claude-fable-5"),
        patch.object(bc, "log_bridge_call", MagicMock()),
    ):
        answer = await bc._attempt_policy_fallback("4000000004", "soru", "main", "tr")

    assert answer == "opus yanıtı"
    mock_messenger.send_text.assert_awaited_once()  # bilgi mesajı
    assert mock_forward.await_args.kwargs.get("model_override") == FALLBACK_MODEL_ID


async def test_attempt_policy_fallback_retry_failure_returns_empty():
    """Retry de reddedilir/patlarsa boş string döner (çağıran standart hataya düşer)."""
    from backend.routers import _bridge_client as bc

    mock_messenger = AsyncMock()
    mock_forward = AsyncMock(side_effect=_http_error_with_body("usage policy again"))

    with (
        patch.object(bc, "get_messenger", return_value=mock_messenger),
        patch.object(bc, "_forward_to_main_bridge", mock_forward),
        patch("backend.guards.runtime_state.get_active_model", return_value="claude-fable-5"),
    ):
        answer = await bc._attempt_policy_fallback("4000000004", "soru", "main", "tr")

    assert answer == ""


async def test_attempt_policy_fallback_skips_when_already_on_opus():
    """Aktif model zaten Opus ise bilgi mesajı da retry de yapılmaz."""
    from backend.routers import _bridge_client as bc

    mock_messenger = AsyncMock()
    mock_forward = AsyncMock()

    with (
        patch.object(bc, "get_messenger", return_value=mock_messenger),
        patch.object(bc, "_forward_to_main_bridge", mock_forward),
        patch("backend.guards.runtime_state.get_active_model", return_value=FALLBACK_MODEL_ID),
    ):
        answer = await bc._attempt_policy_fallback("4000000004", "soru", "main", "tr")

    assert answer == ""
    mock_messenger.send_text.assert_not_awaited()
    mock_forward.assert_not_awaited()
