"""EXEC-STOP-CONFIRM-1 — "Durdur" düğmesi executor'ı onaysız durdurmaz (menu_backlog_stop.py)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _messenger():
    m = MagicMock()
    m.send_buttons = AsyncMock()
    m.send_text = AsyncMock()
    return m


class _Posts:
    def __init__(self, fail: bool = False):
        self.bodies = []
        self.fail = fail

    def client(self, *_a, **_kw):
        posts = self

        class _C:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_e):
                return False

            async def post(self, url, json=None):
                if posts.fail:
                    raise ConnectionError("servis kapalı")
                posts.bodies.append((url, json))
                return MagicMock(status_code=200, text="")

        return _C()


@pytest.fixture
def patched():
    from backend.features import menu, menu_backlog_stop

    m = _messenger()
    posts = _Posts()
    with patch.object(menu, "_get_messenger", return_value=m), \
         patch.object(menu_backlog_stop, "_get_messenger", return_value=m), \
         patch("httpx.AsyncClient", side_effect=posts.client):
        yield SimpleNamespace(menu=menu, stop=menu_backlog_stop, m=m, posts=posts)


async def test_stop_button_asks_confirmation_and_does_not_cancel(patched):
    session = {"lang": "tr"}
    await patched.menu.handle_menu_reply("u1", "backlog_cancel_proj-a", session)
    assert patched.posts.bodies == []
    ids = [b["id"] for b in patched.m.send_buttons.await_args.args[2]]
    assert ids == ["backlogstop_ok_proj-a", "backlogstop_no"]
    assert "proj-a" in patched.m.send_buttons.await_args.args[1]


async def test_confirm_sends_cancel_request(patched):
    session = {"lang": "tr"}
    await patched.menu.handle_menu_reply("u1", "backlog_cancel_proj-a", session)
    await patched.menu.handle_menu_reply("u1", "backlogstop_ok_proj-a", session)
    assert patched.posts.bodies == [("http://localhost:8010/internal/backlog/cancel", {"project_id": "proj-a"})]
    assert patched.stop.PENDING_KEY not in session


async def test_no_keeps_executor_running(patched):
    session = {"lang": "tr"}
    await patched.menu.handle_menu_reply("u1", "backlog_cancel_proj-a", session)
    await patched.menu.handle_menu_reply("u1", "backlogstop_no", session)
    assert patched.posts.bodies == []
    assert patched.stop.PENDING_KEY not in session


async def test_confirm_without_fresh_request_is_ignored(patched):
    """Eski mesajdaki "Evet" düğmesi: oturumda bekleyen onay yok → durdurmaz."""
    await patched.menu.handle_menu_reply("u1", "backlogstop_ok_proj-a", {"lang": "tr"})
    assert patched.posts.bodies == []


async def test_expired_confirmation_is_ignored(patched):
    session = {"lang": "tr"}
    await patched.menu.handle_menu_reply("u1", "backlog_cancel_proj-a", session)
    session[patched.stop.PENDING_KEY]["at"] -= patched.stop.CONFIRM_TTL_S + 1
    await patched.menu.handle_menu_reply("u1", "backlogstop_ok_proj-a", session)
    assert patched.posts.bodies == []


async def test_confirmation_for_other_project_is_ignored(patched):
    session = {"lang": "tr"}
    await patched.menu.handle_menu_reply("u1", "backlog_cancel_proj-a", session)
    await patched.menu.handle_menu_reply("u1", "backlogstop_ok_proj-b", session)
    assert patched.posts.bodies == []


async def test_request_failure_is_reported(patched):
    patched.posts.fail = True
    session = {"lang": "tr"}
    await patched.menu.handle_menu_reply("u1", "backlog_cancel_proj-a", session)
    await patched.menu.handle_menu_reply("u1", "backlogstop_ok_proj-a", session)
    text = patched.m.send_text.await_args.args[1]
    assert "proj-a" in text and "gönderilemedi" in text
