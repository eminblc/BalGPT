"""MirroringMessenger + NotificationStore testleri — RWEB-NOTIF-1."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


@pytest.fixture(autouse=True)
def reset_notification_store():
    from backend.adapters.messenger import notification_store as ns
    ns.reset_notification_store()
    yield
    ns.reset_notification_store()


# ── NotificationStore ──────────────────────────────────────────────

def test_notification_store_add_and_list():
    from backend.adapters.messenger.notification_store import get_notification_store

    store = get_notification_store()
    item = store.add("merhaba")
    assert item["text"] == "merhaba"
    assert item["read"] is False
    assert store.list_recent() == [item]
    assert store.unread_count() == 1


def test_notification_store_mark_all_read():
    from backend.adapters.messenger.notification_store import get_notification_store

    store = get_notification_store()
    store.add("a")
    store.add("b")
    assert store.unread_count() == 2
    store.mark_all_read()
    assert store.unread_count() == 0
    assert all(item["read"] for item in store.list_recent())


def test_notification_store_ring_buffer_caps_at_100():
    from backend.adapters.messenger.notification_store import get_notification_store

    store = get_notification_store()
    for i in range(105):
        store.add(f"msg-{i}")
    items = store.list_recent()
    assert len(items) == 100
    # En eski 5 kayıt atılmış olmalı, en yeni kayıt son eklenen olmalı
    assert items[0]["text"] == "msg-5"
    assert items[-1]["text"] == "msg-104"


# ── MirroringMessenger ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_mirroring_messenger_send_text_mirrors_and_delegates():
    from backend.adapters.messenger.mirroring_messenger import MirroringMessenger
    from backend.adapters.messenger.notification_store import get_notification_store

    inner = AsyncMock()
    inner.supports_interactive_buttons = True
    inner.supports_media = True

    with patch("backend.adapters.messenger.mirroring_messenger.get_active_remote_sockets", return_value=[]):
        m = MirroringMessenger(inner)
        await m.send_text("905001234567", "Merhaba dünya")

    inner.send_text.assert_awaited_once_with("905001234567", "Merhaba dünya")
    store = get_notification_store()
    assert [item["text"] for item in store.list_recent()] == ["Merhaba dünya"]


@pytest.mark.asyncio
async def test_mirroring_messenger_send_typing_not_mirrored():
    from backend.adapters.messenger.mirroring_messenger import MirroringMessenger
    from backend.adapters.messenger.notification_store import get_notification_store

    inner = AsyncMock()
    m = MirroringMessenger(inner)
    await m.send_typing("905001234567")

    inner.send_typing.assert_awaited_once_with("905001234567")
    assert get_notification_store().list_recent() == []


@pytest.mark.asyncio
async def test_mirroring_messenger_pushes_to_active_ws():
    from backend.adapters.messenger.mirroring_messenger import MirroringMessenger

    inner = AsyncMock()
    fake_ws = AsyncMock()

    with patch("backend.adapters.messenger.mirroring_messenger.get_active_remote_sockets", return_value=[fake_ws]):
        m = MirroringMessenger(inner)
        await m.send_text("905001234567", "ping")

    fake_ws.send_json.assert_awaited_once()
    payload = fake_ws.send_json.call_args[0][0]
    assert payload["type"] == "notification"
    assert payload["notification"]["text"] == "ping"


@pytest.mark.asyncio
async def test_mirroring_messenger_ws_push_failure_does_not_block_send():
    """Bir soketin push'u patlarsa asıl mesaj gönderimi (inner.send_text) yine de yapılmalı."""
    from backend.adapters.messenger.mirroring_messenger import MirroringMessenger

    inner = AsyncMock()
    broken_ws = MagicMock()
    broken_ws.send_json = AsyncMock(side_effect=RuntimeError("boom"))

    with patch("backend.adapters.messenger.mirroring_messenger.get_active_remote_sockets", return_value=[broken_ws]):
        m = MirroringMessenger(inner)
        await m.send_text("905001234567", "ping")

    inner.send_text.assert_awaited_once()


def test_mirroring_messenger_reflects_capability_flags():
    from backend.adapters.messenger.mirroring_messenger import MirroringMessenger

    inner = MagicMock()
    inner.supports_interactive_buttons = True
    inner.supports_media = False

    m = MirroringMessenger(inner)
    assert m.supports_interactive_buttons is True
    assert m.supports_media is False
