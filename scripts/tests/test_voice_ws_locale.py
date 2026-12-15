"""RVOICE-WS-LOCALE-1 — sesli soketin hata ve "kuyruk dolu" iletileri oturum dilinde gider.

`_handle_utterance` dili oturumdan okuyordu; `_process_utterance`
(`voice.utterance_failed`) ve `voice_ws` döngüsü (`voice.utterance_queue_full`)
ise sabit "tr" veriyordu. Oturum yoksa Türkçe kalır.
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

from backend.i18n import t
from backend.routers.remote import _voice
from backend.routers.remote._voice import voice_ws
from tests.test_voice_utterance_queue import (
    _END, _MOD, _BlockingHandler, _audio, _common_patches, _until, _ws,
)


def _session_mgr(session):
    mgr = MagicMock()
    mgr.get = MagicMock(return_value=session)
    return patch(f"{_MOD}.get_session_mgr", return_value=mgr)


async def _run(ws, extra: list) -> None:
    patches = _common_patches() + extra
    for p in patches:
        p.start()
    try:
        await asyncio.wait_for(voice_ws(ws), 3.0)
    finally:
        for p in reversed(patches):
            p.stop()


def _errors(ws) -> list[str]:
    return [c.args[0]["message"] for c in ws.send_json.await_args_list if c.args[0].get("type") == "error"]


async def _handler_failure(session) -> list[str]:
    async def boom(*_a, **_k):
        raise RuntimeError("boom")

    async def wait_error():
        await _until(lambda: any(
            c.args[0].get("type") == "error" for c in ws.send_json.await_args_list
        ))

    ws = _ws([_audio(b"A"), _END, wait_error])
    await _run(ws, [
        patch(f"{_MOD}._handle_utterance", boom),
        patch(f"{_MOD}.set_voice_passive_mode"),
        _session_mgr(session),
    ])
    return _errors(ws)


async def _queue_full(session) -> list[str]:
    events: list = []
    handler = _BlockingHandler(events, wait_s=2.0)
    limit = _voice._MAX_PENDING_UTTERANCES
    steps: list = [_audio(b"A"), _END]

    async def wait_started():
        await _until(lambda: ("start", b"A") in events)

    steps.append(wait_started)
    for i in range(limit + 1):
        steps += [_audio(f"Q{i}".encode()), _END]

    async def release():
        handler.release.set()
        await _until(lambda: sum(1 for e in events if e[0] == "end") == limit + 1)

    steps.append(release)
    ws = _ws(steps)
    await _run(ws, [
        patch(f"{_MOD}._handle_utterance", handler),
        patch(f"{_MOD}.set_voice_passive_mode"),
        _session_mgr(session),
    ])
    return _errors(ws)


async def test_handler_failure_uses_session_language():
    assert await _handler_failure({"lang": "en"}) == [t("voice.utterance_failed", "en")]


async def test_handler_failure_defaults_to_turkish_without_session():
    assert await _handler_failure(None) == [t("voice.utterance_failed", "tr")]


async def test_queue_full_uses_session_language():
    assert await _queue_full({"lang": "en"}) == [t("voice.utterance_queue_full", "en")]


async def test_queue_full_defaults_to_turkish_without_session():
    assert await _queue_full(None) == [t("voice.utterance_queue_full", "tr")]
