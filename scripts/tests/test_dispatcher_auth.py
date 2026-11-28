"""_dispatcher.py — auth akışı handler'ları ve _AUTH_FLOW_REGISTRY testleri (OCP-3).

Dispatcher'ın tüm dış bağımlılıkları (messenger, session_mgr, _auth_flows) mock'lanır;
böylece routing mantığı izole edilmiş şekilde test edilir.
"""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch, call
from backend.app_types import SessionState, InboundMessage


# ── Yardımcılar ───────────────────────────────────────────────────

def _make_session(**kwargs) -> SessionState:
    defaults = dict(
        active_context="main",
        awaiting_totp=False,
        awaiting_math_challenge=False,
        awaiting_guardrail_confirm=False,
        pending_command="",
        menu_page=0,
    )
    defaults.update(kwargs)
    return SessionState(**defaults)


def _patch_messenger():
    """get_messenger() → AsyncMock; hem _dispatcher hem _auth_dispatcher'da yamalanır."""
    from contextlib import ExitStack
    mock = AsyncMock()

    class _CM:
        def __enter__(self):
            self._stack = ExitStack()
            self._stack.enter_context(
                patch("backend.routers._dispatcher.get_messenger", return_value=mock)
            )
            self._stack.enter_context(
                patch("backend.routers._auth_dispatcher.get_messenger", return_value=mock)
            )
            return self

        def __exit__(self, *args):
            return self._stack.__exit__(*args)

    return _CM(), mock


# ── _AUTH_FLOW_REGISTRY ───────────────────────────────────────────

def test_registry_contains_all_keys():
    from backend.routers._auth_dispatcher import _AUTH_FLOW_REGISTRY
    expected = {
        "awaiting_math_challenge",
        "awaiting_totp",
        "awaiting_guardrail_confirm",
        "awaiting_desktop_totp",     # DESK-TOTP-2
        "awaiting_confirm_command",  # PUBGATE-CONFIRM-1
        "awaiting_desktop_privileged_totp",  # SEC-SKILL-P16A-011
    }
    assert set(_AUTH_FLOW_REGISTRY.keys()) == expected


def test_registry_values_are_callable():
    from backend.routers._auth_dispatcher import _AUTH_FLOW_REGISTRY
    for key, handler in _AUTH_FLOW_REGISTRY.items():
        assert callable(handler), f"{key} handler callable değil"


# ── handle_common_message: auth state routing ─────────────────────

@pytest.mark.asyncio
async def test_awaiting_totp_skips_text_routing():
    """awaiting_totp=True → _route_text çağrılmamalı (auth handler devralır)."""
    session = _make_session(awaiting_totp=True, pending_command="/restart")

    mock_route_text = AsyncMock()
    mock_handle_totp = AsyncMock()
    patcher_m, _ = _patch_messenger()

    # _AUTH_FLOW_REGISTRY zaten import zamanında oluşturuldu; patch yerine
    # _auth_flows.handle_totp'u patch'le — handler'ın gerçekte ne çağırdığını test et
    mock_smgr = MagicMock()
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mock_smgr.lock.return_value = mock_lock
    with patcher_m, \
         patch("backend.routers._dispatcher._route_text", mock_route_text), \
         patch("backend.routers._auth_flows.handle_totp", mock_handle_totp), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.get_session_mgr", return_value=mock_smgr):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session, InboundMessage(text="123456")
        )

    # text routing bypass edildi
    mock_route_text.assert_not_awaited()
    # gerçek totp handler çağrıldı
    mock_handle_totp.assert_awaited_once()


@pytest.mark.asyncio
async def test_awaiting_math_skips_text_routing():
    """awaiting_math_challenge=True → _route_text çağrılmamalı."""
    session = _make_session(awaiting_math_challenge=True, math_challenge_answer=42)

    mock_route_text = AsyncMock()
    mock_handle_math = AsyncMock()
    patcher_m, _ = _patch_messenger()

    mock_smgr = MagicMock()
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mock_smgr.lock.return_value = mock_lock
    with patcher_m, \
         patch("backend.routers._dispatcher._route_text", mock_route_text), \
         patch("backend.routers._auth_flows.handle_math_challenge", mock_handle_math), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.get_session_mgr", return_value=mock_smgr):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session, InboundMessage(text="42")
        )

    mock_route_text.assert_not_awaited()
    mock_handle_math.assert_awaited_once()


@pytest.mark.asyncio
async def test_awaiting_guardrail_skips_text_routing():
    """awaiting_guardrail_confirm=True → _route_text çağrılmamalı; yanıt istenir."""
    # Belirsiz yanıt gönder → guardrail handler yanıt sorar ama route_text'e gitmez
    session = _make_session(awaiting_guardrail_confirm=True, pending_guardrail_action="test")

    mock_route_text = AsyncMock()
    patcher_m, mock_msg = _patch_messenger()

    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)

    mock_smgr = MagicMock()
    mock_smgr.lock.return_value = mock_lock
    with patcher_m, \
         patch("backend.routers._dispatcher._route_text", mock_route_text), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.log_outbound"), \
         patch("backend.routers._auth_dispatcher.log_outbound"), \
         patch("backend.routers._dispatcher.get_session_mgr", return_value=mock_smgr), \
         patch("backend.routers._auth_dispatcher.get_session_mgr", return_value=mock_smgr):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session, InboundMessage(text="belki")
        )

    mock_route_text.assert_not_awaited()
    # guardrail handler yanıt beklediğini bildiriyor
    mock_msg.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_auth_state_routes_to_text(monkeypatch):
    """Auth state yok → _route_text çağrılmalı."""
    session = _make_session()

    mock_route_text = AsyncMock()
    patcher_m, _ = _patch_messenger()

    with patcher_m, \
         patch("backend.routers._dispatcher._route_text", mock_route_text), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.is_locked", return_value=False):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session, InboundMessage(text="merhaba")
        )

    mock_route_text.assert_awaited_once_with("905001234567", "merhaba", session)


# ── Cancel sözcükleri ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cancel_word_clears_totp_state():
    """!cancel geldiğinde TOTP akışı iptal edilmeli."""
    session = _make_session(awaiting_totp=True, pending_command="/restart")

    patcher_m, mock_msg = _patch_messenger()
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mock_session_mgr = MagicMock()
    mock_session_mgr.lock.return_value = mock_lock

    with patcher_m, \
         patch("backend.routers._dispatcher.get_session_mgr", return_value=mock_session_mgr), \
         patch("backend.routers._auth_dispatcher.get_session_mgr", return_value=mock_session_mgr), \
         patch("backend.routers._dispatcher.log_inbound"):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session, InboundMessage(text="/cancel")
        )

    assert session.get("awaiting_totp") is False
    mock_msg.send_text.assert_awaited_once()
    assert "iptal" in mock_msg.send_text.call_args[0][1]


@pytest.mark.asyncio
async def test_cancel_word_clears_totp_state():
    session = _make_session(awaiting_totp=True, pending_command="!shutdown")

    patcher_m, mock_msg = _patch_messenger()
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mock_session_mgr = MagicMock()
    mock_session_mgr.lock.return_value = mock_lock

    with patcher_m, \
         patch("backend.routers._dispatcher.get_session_mgr", return_value=mock_session_mgr), \
         patch("backend.routers._auth_dispatcher.get_session_mgr", return_value=mock_session_mgr), \
         patch("backend.routers._dispatcher.log_inbound"):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session, InboundMessage(text="iptal")
        )

    assert session.get("awaiting_totp") is False
    mock_msg.send_text.assert_awaited_once()


# ── Guardrail confirm handler ─────────────────────────────────────

@pytest.mark.asyncio
async def test_guardrail_no_answer_prompts_again():
    """Belirsiz yanıt → evet/hayır tekrar istenmeli."""
    session = _make_session(awaiting_guardrail_confirm=True, pending_guardrail_action="test action")

    patcher_m, mock_msg = _patch_messenger()
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mock_session_mgr = MagicMock()
    mock_session_mgr.lock.return_value = mock_lock

    with patcher_m, \
         patch("backend.routers._dispatcher.get_session_mgr", return_value=mock_session_mgr), \
         patch("backend.routers._auth_dispatcher.get_session_mgr", return_value=mock_session_mgr), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.log_outbound"), \
         patch("backend.routers._auth_dispatcher.log_outbound"):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session, InboundMessage(text="belki")
        )

    # session hâlâ guardrail bekliyor
    assert session.get("awaiting_guardrail_confirm") is True
    mock_msg.send_text.assert_awaited_once()
    assert "evet" in mock_msg.send_text.call_args[0][1]


@pytest.mark.asyncio
async def test_guardrail_yes_transitions_to_owner_totp():
    """evet yanıtı → owner TOTP akışına geçmeli."""
    session = _make_session(awaiting_guardrail_confirm=True, pending_guardrail_action="rm -rf /tmp/x")

    patcher_m, mock_msg = _patch_messenger()
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mock_session_mgr = MagicMock()
    mock_session_mgr.lock.return_value = mock_lock

    with patcher_m, \
         patch("backend.routers._dispatcher.get_session_mgr", return_value=mock_session_mgr), \
         patch("backend.routers._auth_dispatcher.get_session_mgr", return_value=mock_session_mgr), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.log_outbound"), \
         patch("backend.routers._auth_dispatcher.log_outbound"):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session, InboundMessage(text="evet")
        )

    assert session.get("awaiting_guardrail_confirm") is False
    assert session.get("awaiting_totp") is True
    assert session.get("pending_bridge_message") == "rm -rf /tmp/x"
    mock_msg.send_text.assert_awaited_once()
    assert "TOTP" in mock_msg.send_text.call_args[0][1]


# ── Mesaj tipi routing ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_sticker_message_sends_ack():
    session = _make_session()
    patcher_m, mock_msg = _patch_messenger()

    with patcher_m, \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.log_outbound"), \
         patch("backend.routers._dispatcher.is_locked", return_value=False):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "sticker", session, InboundMessage(extra_desc="🎉")
        )

    mock_msg.send_text.assert_awaited_once()
    assert "Sticker" in mock_msg.send_text.call_args[0][1]


@pytest.mark.asyncio
async def test_unknown_message_type_sends_warning():
    session = _make_session()
    patcher_m, mock_msg = _patch_messenger()

    with patcher_m, \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.is_locked", return_value=False):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "unknown_type", session
        )

    mock_msg.send_text.assert_awaited_once()
    assert "unknown_type" in mock_msg.send_text.call_args[0][1]


# ── SEC-SCAN2-R14 — _MAX_MESSAGE_LENGTH truncation ───────────────────────────


def test_max_message_length_constant_is_positive():
    """_MAX_MESSAGE_LENGTH pozitif bir integer olmalı."""
    from backend.routers._dispatcher import _MAX_MESSAGE_LENGTH
    assert isinstance(_MAX_MESSAGE_LENGTH, int)
    assert _MAX_MESSAGE_LENGTH > 0


def test_max_message_length_constant_value():
    """_MAX_MESSAGE_LENGTH değeri 32000 olmalı (SEC-SCAN2-R14)."""
    from backend.routers._dispatcher import _MAX_MESSAGE_LENGTH
    assert _MAX_MESSAGE_LENGTH == 32_000


@pytest.mark.asyncio
async def test_short_message_not_truncated():
    """Normal uzunluktaki mesaj (< 32000 karakter) truncate edilmez."""
    session = _make_session()
    short_text = "Merhaba, bu kısa bir mesaj."

    mock_route_text = AsyncMock()
    patcher_m, _ = _patch_messenger()

    with patcher_m, \
         patch("backend.routers._dispatcher._route_text", mock_route_text), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.is_locked", return_value=False):
        from backend.routers import _dispatcher
        from backend.app_types import InboundMessage
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session,
            InboundMessage(text=short_text),
        )

    # _route_text'e orijinal metin aynen iletilmeli
    mock_route_text.assert_awaited_once()
    _, passed_text, _ = mock_route_text.call_args[0]
    assert passed_text == short_text


@pytest.mark.asyncio
async def test_oversized_message_truncated_to_max_length():
    """32001 karakterlik mesaj → 32000 karakter veya daha az olarak truncate edilir."""
    from backend.routers._dispatcher import _MAX_MESSAGE_LENGTH

    session = _make_session()
    long_text = "x" * (_MAX_MESSAGE_LENGTH + 1)

    mock_route_text = AsyncMock()
    patcher_m, _ = _patch_messenger()

    with patcher_m, \
         patch("backend.routers._dispatcher._route_text", mock_route_text), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.is_locked", return_value=False):
        from backend.routers import _dispatcher
        from backend.app_types import InboundMessage
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session,
            InboundMessage(text=long_text),
        )

    mock_route_text.assert_awaited_once()
    _, passed_text, _ = mock_route_text.call_args[0]
    assert len(passed_text) <= _MAX_MESSAGE_LENGTH


@pytest.mark.asyncio
async def test_truncated_message_is_valid_string():
    """Truncation sonrası mesaj geçerli bir string olmalı."""
    from backend.routers._dispatcher import _MAX_MESSAGE_LENGTH

    session = _make_session()
    long_text = "a" * (_MAX_MESSAGE_LENGTH * 2)

    mock_route_text = AsyncMock()
    patcher_m, _ = _patch_messenger()

    with patcher_m, \
         patch("backend.routers._dispatcher._route_text", mock_route_text), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.is_locked", return_value=False):
        from backend.routers import _dispatcher
        from backend.app_types import InboundMessage
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "text", session,
            InboundMessage(text=long_text),
        )

    mock_route_text.assert_awaited_once()
    _, passed_text, _ = mock_route_text.call_args[0]
    assert isinstance(passed_text, str)
    assert len(passed_text) > 0


# ── BUG-RTE-1: WhatsApp medya yolunda kilit + auth-flow kapısı ─────

class _PassingChain:
    """GuardChain stub — zincir her zaman geçer, test kapıya odaklanır."""

    async def check(self, ctx):
        return MagicMock(passed=True)


def _wa_media_msg(msg_type: str = "image") -> dict:
    return {
        "from": "905001234567",
        "id": "wamid.TEST",
        "type": msg_type,
        msg_type: {"id": "media-1", "mime_type": "image/jpeg"},
    }


async def _run_wa_media(*, locked: bool, session, auth_consumed: bool = False):
    """whatsapp_router._handle_message'ı medya mesajıyla çalıştırır.

    Returns: (handle_image AsyncMock, messenger AsyncMock)
    """
    from backend.routers import whatsapp_router

    s_mgr = MagicMock()
    s_mgr.get.return_value = session
    patcher_m, messenger = _patch_messenger()
    mock_image = AsyncMock()

    with patcher_m, \
         patch("backend.routers._dispatcher.is_locked", return_value=locked), \
         patch("backend.routers._dispatcher.handle_auth_flow",
               AsyncMock(return_value=auth_consumed)), \
         patch("backend.routers._media_handlers.handle_image", mock_image):
        await whatsapp_router._handle_message(
            _wa_media_msg(), {}, raw_payload={},
            guard_chain=_PassingChain(), s_mgr=s_mgr,
        )

    return mock_image, messenger


@pytest.mark.asyncio
async def test_wa_media_blocked_while_locked():
    """BUG-RTE-1: kilitliyken gelen fotoğraf Bridge'e iletilmemeli."""
    mock_image, messenger = await _run_wa_media(locked=True, session=_make_session())

    mock_image.assert_not_awaited()
    messenger.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_wa_media_defers_to_active_auth_flow():
    """BUG-RTE-1: bekleyen TOTP akışı varken medya normal işlenmemeli."""
    session = _make_session(awaiting_totp=True)
    mock_image, _ = await _run_wa_media(
        locked=False, session=session, auth_consumed=True
    )

    mock_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_wa_media_passes_when_unlocked_and_no_auth_flow():
    """Kapı açıkken medya akışı bozulmamalı (regresyon koruması)."""
    mock_image, _ = await _run_wa_media(locked=False, session=_make_session())

    mock_image.assert_awaited_once()


# ── BUG-RTE-3: metin dışı mesajlar sahte başarısız deneme saymamalı ─

@pytest.mark.asyncio
async def test_sticker_does_not_count_as_totp_attempt():
    """Sticker boş kod olarak doğrulanmamalı; TOTP kilit sayacı artmamalı."""
    session = _make_session(awaiting_totp=True, pending_command="/restart")

    mock_handle_totp = AsyncMock()
    patcher_m, mock_msg = _patch_messenger()

    with patcher_m, \
         patch("backend.routers._auth_flows.handle_totp", mock_handle_totp), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.log_outbound"), \
         patch("backend.routers._dispatcher.is_locked", return_value=False):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "sticker", session, InboundMessage(extra_desc="🎉")
        )

    mock_handle_totp.assert_not_awaited()
    # akış açık kalır — kullanıcı kodu tekrar girebilir
    assert session.get("awaiting_totp") is True
    # tek bilgilendirme gönderilir (sticker ack'i de çalışmaz — mesaj tüketildi)
    mock_msg.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_interactive_does_not_count_as_math_attempt():
    """Buton yanıtı matematik challenge sayacını artırmamalı."""
    session = _make_session(
        awaiting_math_challenge=True, math_challenge_answer=42, math_fail_count=0
    )

    mock_handle_math = AsyncMock()
    patcher_m, mock_msg = _patch_messenger()

    with patcher_m, \
         patch("backend.routers._auth_flows.handle_math_challenge", mock_handle_math), \
         patch("backend.routers._dispatcher.log_inbound"), \
         patch("backend.routers._dispatcher.is_locked", return_value=False):
        from backend.routers import _dispatcher
        await _dispatcher.handle_common_message(
            "905001234567", "msg-001", "interactive", session,
            InboundMessage(reply_id="cmd_dashboard"),
        )

    mock_handle_math.assert_not_awaited()
    assert session.get("math_fail_count") == 0
    assert session.get("awaiting_math_challenge") is True
    mock_msg.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_media_does_not_count_as_totp_attempt():
    """WhatsApp medya yolu (run_pre_dispatch_gate, text="") de deneme saymamalı."""
    session = _make_session(awaiting_totp=True)

    mock_handle_totp = AsyncMock()
    patcher_m, mock_msg = _patch_messenger()

    with patcher_m, \
         patch("backend.routers._auth_flows.handle_totp", mock_handle_totp), \
         patch("backend.routers._dispatcher.is_locked", return_value=False):
        from backend.routers import _dispatcher
        consumed = await _dispatcher.run_pre_dispatch_gate(
            "905001234567", "image", "", "msg-001", session, "tr"
        )

    # mesaj yine tüketilir (BUG-RTE-1 kapısı korunur) ama deneme sayılmaz
    assert consumed is True
    mock_handle_totp.assert_not_awaited()
    assert session.get("awaiting_totp") is True
    mock_msg.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_text_reply_still_reaches_totp_handler():
    """Regresyon: metin yanıtı doğrulayıcıya ulaşmaya devam etmeli."""
    session = _make_session(awaiting_totp=True)

    mock_handle_totp = AsyncMock()
    patcher_m, _ = _patch_messenger()

    mock_smgr = MagicMock()
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mock_smgr.lock.return_value = mock_lock

    with patcher_m, \
         patch("backend.routers._auth_flows.handle_totp", mock_handle_totp), \
         patch("backend.routers._dispatcher.is_locked", return_value=False), \
         patch("backend.routers._auth_dispatcher.get_session_mgr", return_value=mock_smgr):
        from backend.routers import _dispatcher
        consumed = await _dispatcher.run_pre_dispatch_gate(
            "905001234567", "text", "123456", "msg-001", session, "tr"
        )

    assert consumed is True
    mock_handle_totp.assert_awaited_once()


# ── SEC-AUTH-4: sentetik mesaj webhook timestamp'ini taşımalı ──────
# RWEB-CONC-4'ün bayat-mesaj koruması _auth_flows.handle_totp içindeki
# msg["timestamp"] okumasına dayanır; dispatcher bu alanı üretmezse koruma
# üretim yolunda hiç çalışmaz (yalnızca msg dict'ini elle veren testlerde).


async def _run_totp_gate(msg_ts):
    """run_pre_dispatch_gate'i TOTP beklerken çalıştırır; handle_totp'a giden msg'i döndürür."""
    session = _make_session(awaiting_totp=True)

    mock_handle_totp = AsyncMock()
    patcher_m, _ = _patch_messenger()

    mock_smgr = MagicMock()
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mock_smgr.lock.return_value = mock_lock

    with patcher_m, \
         patch("backend.routers._auth_flows.handle_totp", mock_handle_totp), \
         patch("backend.routers._dispatcher.is_locked", return_value=False), \
         patch("backend.routers._auth_dispatcher.get_session_mgr", return_value=mock_smgr):
        from backend.routers import _dispatcher
        await _dispatcher.run_pre_dispatch_gate(
            "905001234567", "text", "123456", "msg-001", session, "tr", msg_ts=msg_ts,
        )

    mock_handle_totp.assert_awaited_once()
    return mock_handle_totp.call_args[0][1]


@pytest.mark.asyncio
async def test_totp_synthetic_msg_carries_timestamp():
    """msg_ts verildiğinde sentetik mesaj timestamp taşımalı (yaş kontrolü aktif)."""
    msg = await _run_totp_gate(1_760_000_000.0)
    assert msg.get("timestamp") == 1_760_000_000.0


@pytest.mark.asyncio
async def test_totp_synthetic_msg_omits_unknown_timestamp():
    """Zaman damgası bilinmiyorsa alan eklenmez → kontrol atlanır (fail-open)."""
    msg = await _run_totp_gate(None)
    assert "timestamp" not in msg


def test_parse_inbound_timestamp_accepts_str_and_int():
    """WhatsApp string, Telegram int gönderir; ikisi de float'a çevrilmeli."""
    from backend.routers._dispatcher import parse_inbound_timestamp
    assert parse_inbound_timestamp("1760000000") == 1_760_000_000.0
    assert parse_inbound_timestamp(1_760_000_000) == 1_760_000_000.0
    assert parse_inbound_timestamp(None) is None
    assert parse_inbound_timestamp("bozuk") is None


@pytest.mark.asyncio
async def test_wa_webhook_timestamp_reaches_totp_handler():
    """Uçtan uca: WhatsApp webhook `timestamp` alanı doğrulayıcıya ulaşmalı."""
    from backend.routers import whatsapp_router

    session = _make_session(awaiting_totp=True)
    s_mgr = MagicMock()
    s_mgr.get.return_value = session

    mock_handle_totp = AsyncMock()
    patcher_m, _ = _patch_messenger()

    mock_smgr = MagicMock()
    mock_lock = MagicMock()
    mock_lock.__aenter__ = AsyncMock(return_value=None)
    mock_lock.__aexit__ = AsyncMock(return_value=False)
    mock_smgr.lock.return_value = mock_lock

    wa_msg = {
        "from": "905001234567", "id": "wamid.TEST", "type": "text",
        "timestamp": "1760000000", "text": {"body": "123456"},
    }

    with patcher_m, \
         patch("backend.routers._auth_flows.handle_totp", mock_handle_totp), \
         patch("backend.routers._dispatcher.is_locked", return_value=False), \
         patch("backend.routers._auth_dispatcher.get_session_mgr", return_value=mock_smgr):
        await whatsapp_router._handle_message(
            wa_msg, {}, raw_payload={}, guard_chain=_PassingChain(), s_mgr=s_mgr,
        )

    mock_handle_totp.assert_awaited_once()
    assert mock_handle_totp.call_args[0][1].get("timestamp") == 1_760_000_000.0
