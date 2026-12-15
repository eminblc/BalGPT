"""RVOICE-WS-UTTERANCE-QUEUE-1 — sesli soket sözceyi işlerken kontrol mesajlarını bekletmesin.

Önceden `voice_ws` alma döngüsü `await _handle_utterance(...)` ile STT + niyet
sınıflandırmasını satır içi bekliyordu; bu sürede gelen `mute`/`passive`/
`barge_in` mesajları işlenmiyordu. Artık sözceler bağlantı başına tek
tüketicili, sıralı bir kuyruğa (`VoiceUtteranceQueue`) girer; kontrol mesajları
döngüde hemen uygulanır.

Kapsam:
  - sözce işlenirken gelen `passive` / `mute` hemen uygulanır,
  - iki sözce yine sırayla (iç içe geçmeden) işlenir,
  - `mute` açılınca kuyrukta bekleyen sözceler düşer, işlenmekte olan tamamlanır,
  - kuyruk sınırı aşılınca yeni sözce reddedilir + hata mesajı,
  - tüketicideki istisna tüketiciyi öldürmez (RVOICE-AUDIT-004 korunur),
  - kopuşta tüketici iptal edilip beklenir; `mark_closed` → `unregister` sırası korunur.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.routers.remote._voice import voice_ws

_MOD = "backend.routers.remote._voice"


class _ScriptedReceive:
    """`websocket.receive()` sahtesi — adımlar ya mesaj (dict) ya da önce koşulan async çağrı.

    Async çağrı adımları "o anda istemci bir sonraki mesajı gönderir"den önce
    sunucu tarafında olanları gözlemlemek / serbest bırakmak için kullanılır.
    Sonda otomatik bir `websocket.disconnect` döner.
    """

    def __init__(self, steps: list):
        self._steps = list(steps) + [{"type": "websocket.disconnect"}]
        self._i = 0

    async def __call__(self):
        # Gerçek soketteki ağ gecikmesinin yerine: arka plan tüketicisine birkaç tur ver.
        for _ in range(3):
            await asyncio.sleep(0)
        while True:
            step = self._steps[self._i]
            self._i += 1
            if callable(step):
                await step()
                continue
            return step


def _ws(steps: list):
    ws = MagicMock()
    ws.cookies = {"remote_session": "faketoken"}
    ws.accept = AsyncMock()
    ws.close = AsyncMock()
    ws.send_json = AsyncMock()
    ws.receive = _ScriptedReceive(steps)
    return ws


def _audio(data: bytes) -> dict:
    return {"type": "websocket.receive", "bytes": data}


def _ctrl(payload: dict) -> dict:
    return {"type": "websocket.receive", "text": json.dumps(payload)}


_END = _ctrl({"type": "utterance_end"})


def _common_patches():
    guard = MagicMock()
    guard.sessions.verify = MagicMock(return_value=("owner",))
    return [
        patch(f"{_MOD}.get_remote_auth_guard", return_value=guard),
        patch(f"{_MOD}.get_voice_runtime_enabled", return_value=True),
        patch(f"{_MOD}.register_remote_socket"),
        patch(f"{_MOD}.unregister_remote_socket"),
        patch(f"{_MOD}.get_voice_messenger", return_value=MagicMock(
            flush_pending=AsyncMock(), send_text=AsyncMock(),
        )),
        patch(f"{_MOD}.get_active_remote_sockets", return_value=[]),
    ]


class _BlockingHandler:
    """`_handle_utterance` sahtesi: her sözce `release` olayına kadar bekler, olayları kaydeder.

    Eski (satır içi bekleyen) koddaki kilitlenmeyi önlemek için bekleme süre sınırlıdır;
    süre dolarsa `("timeout", seg)` kaydedilir — yeni kodda hiç görülmemeli.
    """

    def __init__(self, events: list, *, wait_s: float = 0.3):
        self.events = events
        self.release = asyncio.Event()
        self._wait_s = wait_s

    async def __call__(self, _sock, segment: bytes, *_args) -> None:
        self.events.append(("start", segment))
        try:
            await asyncio.wait_for(self.release.wait(), self._wait_s)
        except asyncio.TimeoutError:
            self.events.append(("timeout", segment))
        self.events.append(("end", segment))


async def _until(predicate, timeout: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            return
        await asyncio.sleep(0.005)


async def _run(ws, extra_patches: list) -> None:
    patches = _common_patches() + extra_patches
    for p in patches:
        p.start()
    try:
        await asyncio.wait_for(voice_ws(ws), 3.0)
    finally:
        for p in reversed(patches):
            p.stop()


# ── voice_ws davranışı ──────────────────────────────────────────────────────

async def test_passive_and_mute_applied_while_utterance_is_processing():
    events: list = []
    handler = _BlockingHandler(events)

    async def release_and_wait():
        # Kontrol mesajları işlendi mi? Sözce hâlâ işlenirken bakılır.
        events.append(("snapshot", tuple(events)))
        handler.release.set()
        await _until(lambda: ("end", b"A") in events)

    ws = _ws([
        _audio(b"A"), _END,
        _ctrl({"type": "passive", "on": True}),
        _ctrl({"type": "mute", "on": True}),
        _audio(b"muted-noise"), _END,
        release_and_wait,
    ])
    set_passive = MagicMock(side_effect=lambda on: events.append(("passive", on)))
    await _run(ws, [
        patch(f"{_MOD}._handle_utterance", handler),
        patch(f"{_MOD}.set_voice_passive_mode", set_passive),
    ])

    assert ("timeout", b"A") not in events, events
    snapshot = next(e[1] for e in events if e[0] == "snapshot")
    # passive, sözce A bitmeden uygulanmış olmalı.
    assert snapshot == (("start", b"A"), ("passive", True))
    # mute A işlenirken uygulandı → ardından gelen ses yok sayıldı, ikinci sözce hiç işlenmedi.
    assert [e for e in events if e[0] == "start"] == [("start", b"A")]


async def test_two_utterances_are_processed_in_order_without_overlap():
    events: list = []
    handler = _BlockingHandler(events)

    async def release_and_wait():
        events.append(("snapshot", tuple(events)))
        handler.release.set()
        await _until(lambda: ("end", b"B") in events)

    ws = _ws([_audio(b"A"), _END, _audio(b"B"), _END, release_and_wait])
    await _run(ws, [
        patch(f"{_MOD}._handle_utterance", handler),
        patch(f"{_MOD}.set_voice_passive_mode"),
    ])

    assert ("timeout", b"A") not in events and ("timeout", b"B") not in events, events
    snapshot = next(e[1] for e in events if e[0] == "snapshot")
    assert snapshot == (("start", b"A"),)  # B, A bitmeden başlamadı
    assert [e for e in events if e[0] != "snapshot"] == [
        ("start", b"A"), ("end", b"A"), ("start", b"B"), ("end", b"B"),
    ]


async def test_mute_drops_pending_utterances_but_finishes_in_flight_one():
    events: list = []
    handler = _BlockingHandler(events)

    async def release_and_wait():
        handler.release.set()
        await _until(lambda: ("end", b"A") in events)
        await asyncio.sleep(0.02)  # B yanlışlıkla kuyrukta kaldıysa işlenmesine fırsat ver

    ws = _ws([
        _audio(b"A"), _END, _audio(b"B"), _END,
        _ctrl({"type": "mute", "on": True}),
        release_and_wait,
    ])
    await _run(ws, [
        patch(f"{_MOD}._handle_utterance", handler),
        patch(f"{_MOD}.set_voice_passive_mode"),
    ])

    assert [e for e in events if e[0] in ("start", "end")] == [("start", b"A"), ("end", b"A")]


async def test_queue_full_rejects_new_utterance_with_error():
    from backend.routers.remote import _voice

    events: list = []
    handler = _BlockingHandler(events, wait_s=2.0)
    limit = _voice._MAX_PENDING_UTTERANCES
    steps: list = [_audio(b"A"), _END]

    async def wait_started():
        await _until(lambda: ("start", b"A") in events)

    steps.append(wait_started)
    for i in range(limit + 1):
        steps += [_audio(f"Q{i}".encode()), _END]

    async def release_and_wait():
        handler.release.set()
        await _until(lambda: sum(1 for e in events if e[0] == "end") == limit + 1)

    steps.append(release_and_wait)
    ws = _ws(steps)
    await _run(ws, [
        patch(f"{_MOD}._handle_utterance", handler),
        patch(f"{_MOD}.set_voice_passive_mode"),
    ])

    started = [e[1] for e in events if e[0] == "start"]
    assert started == [b"A"] + [f"Q{i}".encode() for i in range(limit)]
    errors = [c.args[0] for c in ws.send_json.await_args_list if c.args[0].get("type") == "error"]
    assert len(errors) == 1
    assert errors[0]["message"]  # yerelleştirilmiş metin (anahtar değil)
    assert "utterance_queue_full" not in errors[0]["message"]


async def test_consumer_survives_exception_and_processes_next_utterance():
    handled: list = []

    async def flaky(_sock, segment: bytes, *_args):
        handled.append(segment)
        if segment == b"A":
            raise RuntimeError("boom")

    async def wait_both():
        await _until(lambda: len(handled) == 2)

    ws = _ws([_audio(b"A"), _END, _audio(b"B"), _END, wait_both])
    await _run(ws, [
        patch(f"{_MOD}._handle_utterance", flaky),
        patch(f"{_MOD}.set_voice_passive_mode"),
    ])

    assert handled == [b"A", b"B"]
    kinds = [c.args[0].get("type") for c in ws.send_json.await_args_list]
    assert kinds == ["state", "error", "state"]  # RVOICE-AUDIT-004: hata + dinleme state'i


async def test_disconnect_cancels_in_flight_utterance_and_keeps_close_order():
    started = asyncio.Event()
    cancelled = asyncio.Event()
    order: list = []

    async def never_ends(sock, _segment, *_args):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            order.append(("cancelled", sock.is_open))
            cancelled.set()
            raise

    async def wait_started():
        await asyncio.wait_for(started.wait(), 1.0)

    ws = _ws([_audio(b"A"), _END, wait_started])
    unregister = MagicMock(side_effect=lambda s: order.append(("unregister", s.is_open)))
    await _run(ws, [
        patch(f"{_MOD}._handle_utterance", never_ends),
        patch(f"{_MOD}.set_voice_passive_mode"),
        patch(f"{_MOD}.unregister_remote_socket", unregister),
    ])

    assert cancelled.is_set()
    # Tüketici, soket kaydı silinmeden önce durdurulup beklendi; unregister anında soket kapalı.
    assert order == [("cancelled", True), ("unregister", False)]


# ── VoiceUtteranceQueue birim testleri ──────────────────────────────────────

async def test_queue_close_cancels_consumer_and_rejects_later_submits():
    from backend.features.voice.utterance_queue import VoiceUtteranceQueue

    started = asyncio.Event()

    async def handler(_seg: bytes) -> None:
        started.set()
        await asyncio.sleep(30)

    q = VoiceUtteranceQueue(handler, max_pending=2)
    assert q.submit(b"A") is True
    await asyncio.wait_for(started.wait(), 1.0)
    await asyncio.wait_for(q.aclose(), 1.0)
    assert q.submit(b"B") is False
    await q.aclose()  # idempotent


async def test_queue_swallows_handler_exception_and_logs(caplog):
    import logging

    from backend.features.voice.utterance_queue import VoiceUtteranceQueue

    seen: list = []
    done = asyncio.Event()

    async def handler(seg: bytes) -> None:
        seen.append(seg)
        if seg == b"A":
            raise RuntimeError("son savunma hattı")
        done.set()

    q = VoiceUtteranceQueue(handler, max_pending=2)
    with caplog.at_level(logging.ERROR, logger="backend.features.voice.utterance_queue"):
        q.submit(b"A")
        q.submit(b"B")
        await asyncio.wait_for(done.wait(), 1.0)
    await q.aclose()

    assert seen == [b"A", b"B"]
    assert any("son savunma hattı" in (r.exc_text or "") or r.exc_info for r in caplog.records)


async def test_queue_drop_pending_returns_dropped_count():
    from backend.features.voice.utterance_queue import VoiceUtteranceQueue

    release = asyncio.Event()
    seen: list = []

    async def handler(seg: bytes) -> None:
        seen.append(seg)
        await release.wait()

    q = VoiceUtteranceQueue(handler, max_pending=3)
    q.submit(b"A")
    await asyncio.sleep(0)  # A tüketiciye geçsin
    q.submit(b"B")
    q.submit(b"C")
    assert q.drop_pending() == 2
    release.set()
    await asyncio.sleep(0.01)
    await q.aclose()
    assert seen == [b"A"]
