"""Sesli asistan (RVOICE-1..10) dupleks ince ayarı + test kapsamı (RVOICE-8).

Kapsam (plan `research/voice_asistan_plani_2026-07-12.md` + BACKLOG RVOICE-8):
  - Barge-in/yankı savunması: mute açıkken ses segmentleri sunucuda da yok
    sayılır (istemci tarafı AEC/VAD eşiği JS katmanında olduğundan burada test
    edilmez — yalnızca sunucunun ikinci savunma katmanı ve `barge_in`/
    `cancel_tts` no-op semantiği).
  - STT worker restart/watchdog (`stt_service.py::STTService._watchdog_loop`).
  - `/remote/voice/ws` auth + segment boyut limiti testleri.
  - `VoiceConcierge.answer_status()` — mock durum kaynaklarıyla (agent_run_repo,
    notification_store, voice_task_registry).
  - Aç/kapa runtime switch'inin aktif voice WS'lerini düşürmesi
    (`runtime_control.py::apply_voice_enabled_change`).
  - `VoiceProjectResolver` proje adı fuzzy/fonetik eşleme testleri (RVOICE-10).
"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest
from fastapi import WebSocketDisconnect
from unittest.mock import AsyncMock, MagicMock, patch

from backend.adapters.llm.result import CompletionResult
from backend.features.voice.announcer import VoiceAnnouncer
from backend.features.voice.concierge import (
    VoiceConcierge, VoiceIntent, VoiceIntentClassifier, VoiceStatusCollector,
)
from backend.features.voice.project_context import (
    ProjectMatch, ProjectResolutionKind, VoicePendingProjectFlow, VoiceProjectResolver,
)
from backend.features.voice.speech_text_normalizer import normalize_for_speech
from backend.features.voice.stt_service import STTError, STTService
from backend.features.voice.task_router import VoiceTaskRouter
from backend.features.voice.tts_service import PiperTTSProvider, TTSError, TTSService
from backend.features.voice.xtts_provider import XTTSProvider
from backend.routers.remote._voice import (
    _handle_utterance, _resolve_pending_confirmation, _resolve_pending_detail, voice_ws,
)


# ── STT worker restart/watchdog (RVOICE-1) ──────────────────────────────────

def test_stt_watchdog_restarts_dead_worker():
    """Worker process çökmüşse (`is_alive() -> False`) watchdog otomatik yeniden başlatır."""
    svc = STTService()
    svc._spawn_worker = MagicMock()
    svc._process = MagicMock(is_alive=MagicMock(return_value=False), exitcode=1)

    calls = {"n": 0}

    def fake_sleep(_seconds):
        calls["n"] += 1
        if calls["n"] >= 2:
            svc._stopping = True

    with patch("backend.features.voice.stt_service.time.sleep", side_effect=fake_sleep):
        svc._watchdog_loop()

    svc._spawn_worker.assert_called_once()


def test_stt_watchdog_leaves_alive_worker_untouched():
    svc = STTService()
    svc._spawn_worker = MagicMock()
    svc._process = MagicMock(is_alive=MagicMock(return_value=True))

    def fake_sleep(_seconds):
        svc._stopping = True

    with patch("backend.features.voice.stt_service.time.sleep", side_effect=fake_sleep):
        svc._watchdog_loop()

    svc._spawn_worker.assert_not_called()


def test_stt_unload_now_stops_alive_process_without_breaking_restart():
    """`unload_now()` (kill-switch) süreci durdurur ama watchdog/`_stopping` bayrağını bozmaz —
    bir sonraki `transcribe()` çağrısı worker'ı otomatik yeniden başlatabilmeli (RVOICE-3 §5.9)."""
    svc = STTService()
    process = MagicMock()
    process.is_alive.side_effect = [True, False]
    svc._process = process

    svc.unload_now()

    process.join.assert_called_once()
    assert svc._process is None
    assert svc._stopping is False


def test_stt_unload_now_noop_when_no_process():
    svc = STTService()
    svc._process = None
    svc.unload_now()  # crash etmemeli
    assert svc._process is None


# ── `/remote/voice/ws` auth + limit testleri (RVOICE-3) ─────────────────────

class _FakeReceive:
    """`websocket.receive()` (Starlette düşük seviye API) mesaj sırasını simüle eder."""

    def __init__(self, messages: list[dict]):
        self._messages = list(messages) + [{"type": "websocket.disconnect"}]
        self._i = 0

    async def __call__(self):
        msg = self._messages[self._i]
        self._i += 1
        if msg["type"] == "websocket.disconnect":
            # RVOICE-WS-UTTERANCE-QUEUE-1: sözceler arka plandaki sıralı tüketicide
            # işlenir; gerçekte kopuş ondan sonra gelir — tüketiciye tur ver.
            for _ in range(10):
                await asyncio.sleep(0)
        return msg


def _mock_voice_ws(messages: list[dict], *, cookie: str | None = "faketoken"):
    ws = MagicMock()
    ws.cookies = {"remote_session": cookie} if cookie else {}
    ws.accept = AsyncMock()
    ws.close = AsyncMock()
    ws.send_json = AsyncMock()
    ws.receive = _FakeReceive(messages)
    return ws


def _mock_guard(*, session_valid: bool = True):
    guard = MagicMock()
    guard.sessions.verify = MagicMock(return_value=("owner",) if session_valid else None)
    return guard


def _voice_ws_patches(*, runtime_enabled: bool = True, guard=None):
    """`voice_ws` çağrısı için ortak patch seti — guard + runtime switch + soket kaydı."""
    return [
        patch("backend.routers.remote._voice.get_remote_auth_guard", return_value=guard or _mock_guard()),
        patch("backend.routers.remote._voice.get_voice_runtime_enabled", return_value=runtime_enabled),
        patch("backend.routers.remote._voice.register_remote_socket"),
        patch("backend.routers.remote._voice.unregister_remote_socket"),
        patch("backend.routers.remote._voice.get_voice_messenger", return_value=MagicMock(
            flush_pending=AsyncMock(), send_text=AsyncMock(),
        )),
    ]


@pytest.mark.asyncio
async def test_voice_ws_invalid_session_closes_4401():
    ws = _mock_voice_ws([], cookie=None)
    guard = _mock_guard(session_valid=False)

    with patch("backend.routers.remote._voice.get_remote_auth_guard", return_value=guard):
        await voice_ws(ws)

    ws.close.assert_awaited_once_with(code=4401)
    ws.accept.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_ws_runtime_disabled_closes_kill_switch_code():
    ws = _mock_voice_ws([])
    patches = _voice_ws_patches(runtime_enabled=False)
    with patches[0], patches[1]:
        await voice_ws(ws)

    ws.close.assert_awaited_once_with(code=4404)
    ws.accept.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_ws_muted_audio_is_dropped_defense_in_depth():
    """Mute açıkken gelen binary segmentler sunucu tarafında da yok sayılır — barge-in
    imkânsız hale gelir (istemci zaten mikrofonu kapatır, bu ikinci savunma katmanıdır)."""
    ws = _mock_voice_ws([
        {"type": "websocket.receive", "text": json.dumps({"type": "mute", "on": True})},
        {"type": "websocket.receive", "bytes": b"\x00\x01\x02\x03"},
        {"type": "websocket.receive", "text": json.dumps({"type": "utterance_end"})},
    ])
    patches = _voice_ws_patches()
    stt = MagicMock(transcribe=AsyncMock())

    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice.get_stt_service", return_value=stt):
        await voice_ws(ws)

    stt.transcribe.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_ws_oversized_segment_sends_error_and_clears_buffer():
    ws = _mock_voice_ws([
        {"type": "websocket.receive", "bytes": b"x" * 20},
        {"type": "websocket.receive", "text": json.dumps({"type": "utterance_end"})},
    ])
    patches = _voice_ws_patches()
    stt = MagicMock(transcribe=AsyncMock())

    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice.get_stt_service", return_value=stt), \
         patch("backend.routers.remote._voice.settings") as fake_settings:
        fake_settings.voice_stt_max_bytes = 10
        await voice_ws(ws)

    error_calls = [c for c in ws.send_json.await_args_list if c.args[0].get("type") == "error"]
    assert len(error_calls) == 1
    # Segment sınırı aşıldığında buffer temizlenir -> utterance_end'de STT hiç çağrılmaz.
    stt.transcribe.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_ws_barge_in_and_cancel_tts_are_noop():
    """`barge_in`/`cancel_tts` sunucu tarafında no-op'tur — gerçek durdurma istemci
    playback'inde yapılır (RVOICE-3 §5.4 docstring). Bağlantı crash etmemeli."""
    ws = _mock_voice_ws([
        {"type": "websocket.receive", "text": json.dumps({"type": "barge_in"})},
        {"type": "websocket.receive", "text": json.dumps({"type": "cancel_tts"})},
    ])
    patches = _voice_ws_patches()

    with patches[0], patches[1], patches[2], patches[3], patches[4]:
        await voice_ws(ws)

    # Yalnızca başlangıç state mesajı gönderilmeli, ek bir reply/error yok.
    kinds = [c.args[0].get("type") for c in ws.send_json.await_args_list]
    assert kinds == ["state"]


@pytest.mark.asyncio
async def test_voice_ws_passive_mode_updates_global_flag():
    ws = _mock_voice_ws([
        {"type": "websocket.receive", "text": json.dumps({"type": "passive", "on": True})},
    ])
    patches = _voice_ws_patches()

    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice.set_voice_passive_mode") as set_passive:
        await voice_ws(ws)

    # İlk çağrı istemci tercihi; sonuncusu bağlantı kapanınca sıfırlama (RVOICE-AUDIT-008).
    assert set_passive.call_args_list[0].args == (True,)
    assert set_passive.call_args_list[-1].args == (False,)


# ── VoiceConcierge — concierge cevabı (mock durum kaynakları, RVOICE-4) ─────

def _fake_completion(text: str) -> CompletionResult:
    return CompletionResult(
        text=text, model_id="claude-haiku-4-5", model_name="Haiku 4.5",
        backend="anthropic", input_tokens=10, output_tokens=5,
    )


@pytest.mark.asyncio
async def test_concierge_classify_intent_status_rule_based_no_llm_call():
    classifier = VoiceIntentClassifier()
    with patch("backend.features.voice.concierge.get_scan_llm") as get_llm:
        result = await classifier.classify("ne durumdasın, iş bitti mi?")
    assert result is VoiceIntent.STATUS
    get_llm.assert_not_called()


@pytest.mark.asyncio
async def test_concierge_classify_intent_cancel_rule_based():
    classifier = VoiceIntentClassifier()
    with patch("backend.features.voice.concierge.get_scan_llm") as get_llm:
        result = await classifier.classify("dur, iptal et")
    assert result is VoiceIntent.CANCEL
    get_llm.assert_not_called()


@pytest.mark.asyncio
async def test_concierge_classify_intent_other_no_hint_words_skips_llm():
    classifier = VoiceIntentClassifier()
    with patch("backend.features.voice.concierge.get_scan_llm") as get_llm:
        result = await classifier.classify("bana bir fıkra anlat")
    assert result is VoiceIntent.OTHER
    get_llm.assert_not_called()


@pytest.mark.asyncio
async def test_concierge_classify_intent_ambiguous_hint_falls_back_to_llm():
    classifier = VoiceIntentClassifier()
    llm = MagicMock()
    llm.complete = AsyncMock(return_value=_fake_completion("status"))
    with patch("backend.features.voice.concierge.get_scan_llm", return_value=llm), \
         patch("backend.features.voice.concierge._log_token_usage", AsyncMock()):
        # "iş" ipucu kelimesi içeriyor ama kural regex'ine tam uymuyor.
        result = await classifier.classify("iş nasıl gidiyor acaba")
    assert result is VoiceIntent.STATUS
    llm.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_concierge_answer_status_uses_mocked_status_sources():
    """Durum toplayıcının üç kaynağı (aktif run, sesli görev kaydı, bildirimler)
    mock'lanır; LLM'e giden bağlamda bu sinyallerin göründüğü doğrulanır."""
    collector = VoiceStatusCollector()

    active_run = {
        "agent_type": "scanner", "project_id": "proj-1",
        "started_at": 0.0, "duration_ms": None,
    }
    task_record = MagicMock(
        project_name="ProjeBir", text="commit at", started_at=0.0,
    )
    notif = {"text": "Tarama tamamlandı."}

    with patch("backend.features.voice.concierge.agent_run_repo") as run_repo, \
         patch("backend.features.voice.concierge.get_notification_store") as get_store, \
         patch("backend.features.voice.concierge.get_voice_task_registry") as get_registry, \
         patch("backend.features.voice.concierge.time.time", return_value=100.0):
        run_repo.agent_run_list_active = AsyncMock(return_value=[active_run])
        run_repo.agent_run_list = AsyncMock(return_value=[])
        get_store.return_value.list_recent = MagicMock(return_value=[notif])
        get_registry.return_value.active_records = MagicMock(return_value=[task_record])

        context = await collector.collect()

    assert "scanner" in context
    assert "ProjeBir" in context
    assert "Tarama tamamlandı." in context

    concierge = VoiceConcierge(classifier=MagicMock(), collector=collector)
    llm = MagicMock()
    llm.complete = AsyncMock(return_value=_fake_completion("Tarama sürüyor, birkaç dakikaya biter."))
    with patch("backend.features.voice.concierge.agent_run_repo") as run_repo, \
         patch("backend.features.voice.concierge.get_notification_store") as get_store, \
         patch("backend.features.voice.concierge.get_voice_task_registry") as get_registry, \
         patch("backend.features.voice.concierge.get_scan_llm", return_value=llm), \
         patch("backend.features.voice.concierge._log_token_usage", AsyncMock()):
        run_repo.agent_run_list_active = AsyncMock(return_value=[active_run])
        run_repo.agent_run_list = AsyncMock(return_value=[])
        get_store.return_value.list_recent = MagicMock(return_value=[notif])
        get_registry.return_value.active_records = MagicMock(return_value=[task_record])

        answer = await concierge.answer_status("ne durumdasın", "tr")

    assert answer == "Tarama sürüyor, birkaç dakikaya biter."
    llm.complete.assert_awaited_once()
    sent_system_prompt = llm.complete.await_args.kwargs["messages"][0]["content"]
    assert "scanner" in sent_system_prompt


@pytest.mark.asyncio
async def test_concierge_answer_status_falls_back_on_llm_error():
    collector = MagicMock()
    collector.collect = AsyncMock(return_value="Aktif işler:\n- scanner")
    concierge = VoiceConcierge(classifier=MagicMock(), collector=collector)

    with patch("backend.features.voice.concierge.get_scan_llm", side_effect=RuntimeError("boom")):
        answer = await concierge.answer_status("ne durumdasın", "tr")

    assert answer  # i18n fallback metni — boş değil
    assert isinstance(answer, str)


# ── Aç/kapa switch'in aktif voice WS'leri düşürmesi (RVOICE-3 §5.9) ─────────

@pytest.mark.asyncio
async def test_apply_voice_enabled_change_off_closes_sockets_and_unloads_workers():
    from backend.features.voice.runtime_control import apply_voice_enabled_change

    ws1, ws2 = MagicMock(close=AsyncMock()), MagicMock(close=AsyncMock())
    stt = MagicMock(unload_now=MagicMock())
    tts = MagicMock(unload_now=MagicMock())

    with patch("backend.guards.runtime_state.get_voice_runtime_enabled", return_value=True), \
         patch("backend.guards.runtime_state.set_voice_runtime_enabled") as set_enabled, \
         patch("backend.guards.runtime_state.pop_active_remote_sockets_by_kind", return_value=[ws1, ws2]), \
         patch("backend.store.repositories.settings_repo.user_setting_set", AsyncMock()), \
         patch("backend.features.voice.stt_service.get_stt_service", return_value=stt), \
         patch("backend.features.voice.tts_service.get_tts_service", return_value=tts):
        changed = await apply_voice_enabled_change("owner", False)

    assert changed is True
    set_enabled.assert_called_once_with(False)
    ws1.close.assert_awaited_once_with(code=4404)
    ws2.close.assert_awaited_once_with(code=4404)
    stt.unload_now.assert_called_once()
    tts.unload_now.assert_called_once()


@pytest.mark.asyncio
async def test_apply_voice_enabled_change_noop_when_already_in_target_state():
    from backend.features.voice.runtime_control import apply_voice_enabled_change

    with patch("backend.guards.runtime_state.get_voice_runtime_enabled", return_value=True), \
         patch("backend.guards.runtime_state.set_voice_runtime_enabled") as set_enabled, \
         patch("backend.guards.runtime_state.pop_active_remote_sockets_by_kind") as pop_sockets:
        changed = await apply_voice_enabled_change("owner", True)

    assert changed is False
    set_enabled.assert_not_called()
    pop_sockets.assert_not_called()


@pytest.mark.asyncio
async def test_apply_voice_enabled_change_on_does_not_touch_sockets():
    from backend.features.voice.runtime_control import apply_voice_enabled_change

    with patch("backend.guards.runtime_state.get_voice_runtime_enabled", return_value=False), \
         patch("backend.guards.runtime_state.set_voice_runtime_enabled") as set_enabled, \
         patch("backend.guards.runtime_state.pop_active_remote_sockets_by_kind") as pop_sockets, \
         patch("backend.store.repositories.settings_repo.user_setting_set", AsyncMock()):
        changed = await apply_voice_enabled_change("owner", True)

    assert changed is True
    set_enabled.assert_called_once_with(True)
    pop_sockets.assert_not_called()


# ── VoiceProjectResolver — proje adı fuzzy/fonetik eşleme (RVOICE-10) ───────

def _project(pid: str, name: str) -> dict:
    return {"id": pid, "name": name, "path": f"/data/projects/{pid}"}


@pytest.mark.asyncio
async def test_project_resolver_matches_exact_substring():
    resolver = VoiceProjectResolver()
    with patch(
        "backend.features.voice.project_context.project_repo.project_list",
        AsyncMock(return_value=[_project("p1", "DemoV5"), _project("p2", "Balgpt")]),
    ):
        resolution = await resolver.classify("demov5 projesini commitle ve pushla")
    assert resolution.kind is ProjectResolutionKind.MATCHED
    assert resolution.match.project_id == "p1"


@pytest.mark.asyncio
async def test_project_resolver_tolerates_case_and_turkish_chars():
    resolver = VoiceProjectResolver()
    with patch(
        "backend.features.voice.project_context.project_repo.project_list",
        AsyncMock(return_value=[_project("p1", "Güvenlik Ağı")]),
    ):
        resolution = await resolver.classify("GUVENLIK AGI projesinde ne durumda bakar mısın")
    assert resolution.kind is ProjectResolutionKind.MATCHED
    assert resolution.match.project_id == "p1"


@pytest.mark.asyncio
async def test_project_resolver_tolerates_number_word_variant():
    """"beş" (yazıyla) <-> "5" (rakam) eşleşmesi — plan §5.6 madde 1'de açıkça istenen tolerans."""
    resolver = VoiceProjectResolver()
    with patch(
        "backend.features.voice.project_context.project_repo.project_list",
        AsyncMock(return_value=[_project("p1", "proje5")]),
    ):
        resolution = await resolver.classify("proje beş üzerinde çalış")
    assert resolution.kind is ProjectResolutionKind.MATCHED
    assert resolution.match.project_id == "p1"


@pytest.mark.asyncio
async def test_project_resolver_no_match_returns_none_kind():
    resolver = VoiceProjectResolver()
    with patch(
        "backend.features.voice.project_context.project_repo.project_list",
        AsyncMock(return_value=[_project("p1", "DemoV5")]),
    ):
        resolution = await resolver.classify("bugün hava nasıl")
    assert resolution.kind is ProjectResolutionKind.NONE


@pytest.mark.asyncio
async def test_project_resolver_ambiguous_close_scores_returns_candidates():
    resolver = VoiceProjectResolver()
    # "projeal" ifadesi hem "proje alfa" hem "proje alt" adaylarına yakın skor verir.
    with patch(
        "backend.features.voice.project_context.project_repo.project_list",
        AsyncMock(return_value=[_project("p1", "proje alfa"), _project("p2", "proje alt")]),
    ):
        resolution = await resolver.classify("projeal üzerinde devam et")
    assert resolution.kind in (ProjectResolutionKind.AMBIGUOUS, ProjectResolutionKind.MATCHED)
    # Eşik altı kalmışsa NONE olamaz — proje adı ipucu barındıran bir söz.
    assert resolution.kind is not ProjectResolutionKind.NONE


def test_pending_project_flow_classify_queue_or_parallel():
    assert VoicePendingProjectFlow.classify_queue_or_parallel("yine de paralel başlat") == "parallel"
    assert VoicePendingProjectFlow.classify_queue_or_parallel("kuyruğa al") == "queue"
    assert VoicePendingProjectFlow.classify_queue_or_parallel("bilemedim") is None


def test_pending_project_flow_match_candidate_by_reply():
    candidates = [
        ProjectMatch("p1", "DemoV5", "/data/p1", 0.9),
        ProjectMatch("p2", "Balgpt", "/data/p2", 0.9),
    ]
    resolved = VoicePendingProjectFlow.match_candidate_by_reply("demo v5 olsun", candidates)
    assert resolved is not None
    assert resolved.project_id == "p1"

    assert VoicePendingProjectFlow.match_candidate_by_reply("hiçbiri", candidates) is None


# ── Bekleyen teyit akışları — belirsiz cevapta içerik yutulmaması (RVOICE-QUALITY-2) ──
# Regresyon: eski davranış "detayını ister misin?" / "paralel başlatayım mı?"
# teyitlerine evet/hayır İÇERMEYEN belirsiz bir cevap geldiğinde, söylenen şeyi
# hiç işlemeden doğrudan kalıp red cevabına ("Tamam, ...değilim.") düşürüyordu —
# kullanıcının o an sorduğu tamamen alakasız bir soru asla cevaplanmıyordu
# (ekran görüntülerinde gözlemlenen bug). Artık belirsiz cevapta teyit temizlenir
# (bir daha sorulmaz) ama söz normal intent sınıflandırmasına düşer.

def _mock_ws_send_json():
    ws = MagicMock()
    ws.send_json = AsyncMock()
    return ws


@pytest.mark.asyncio
async def test_resolve_pending_confirmation_explicit_yes_starts_task():
    ws = _mock_ws_send_json()
    task_router = MagicMock(pop_pending_confirmation=MagicMock(return_value="orijinal görev sözü"))
    pending_project = MagicMock(busy_confirm_match=None)

    with patch("backend.routers.remote._voice._start_voice_task") as start_task, \
         patch("backend.routers.remote._voice.get_voice_messenger", return_value=MagicMock(send_text=AsyncMock())):
        consumed = await _resolve_pending_confirmation(
            ws, task_router, pending_project, "evet başlat", "owner", None, "tr",
        )

    assert consumed is True
    start_task.assert_called_once()
    ws.send_json.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_pending_confirmation_explicit_no_sends_declined_message():
    ws = _mock_ws_send_json()
    task_router = MagicMock(pop_pending_confirmation=MagicMock(return_value="orijinal görev sözü"))
    pending_project = MagicMock(busy_confirm_match=None)
    messenger = MagicMock(send_text=AsyncMock())

    with patch("backend.routers.remote._voice._start_voice_task") as start_task, \
         patch("backend.routers.remote._voice.get_voice_messenger", return_value=messenger):
        consumed = await _resolve_pending_confirmation(
            ws, task_router, pending_project, "hayır iptal et", "owner", None, "tr",
        )

    assert consumed is True
    start_task.assert_not_called()
    messenger.send_text.assert_awaited_once()
    assert messenger.send_text.await_args.args[1] == "Tamam, başlatmadım."


@pytest.mark.asyncio
async def test_resolve_pending_confirmation_ambiguous_reply_falls_through_without_reply():
    """RVOICE-QUALITY-2 kök neden testi: belirsiz cevapta teyit temizlenir ama
    ne kalıp red mesajı gönderilir ne de state — çağıranın sözü normal akışa
    düşürebilmesi için."""
    ws = _mock_ws_send_json()
    task_router = MagicMock(pop_pending_confirmation=MagicMock(return_value="orijinal görev sözü"))
    pending_project = MagicMock(busy_confirm_match=ProjectMatch("p1", "my-project", "/data/p1", 0.9))
    messenger = MagicMock(send_text=AsyncMock())

    with patch("backend.routers.remote._voice._start_voice_task") as start_task, \
         patch("backend.routers.remote._voice.get_voice_messenger", return_value=messenger):
        consumed = await _resolve_pending_confirmation(
            ws, task_router, pending_project, "yarın hava nasıl olacak", "owner", None, "tr",
        )

    assert consumed is False
    start_task.assert_not_called()
    messenger.send_text.assert_not_awaited()
    ws.send_json.assert_not_awaited()
    task_router.pop_pending_confirmation.assert_called_once()
    # Teyit bilgisi (proje bağlamı dahil) yine de temizlendi — bir daha sorulmaz.
    assert pending_project.busy_confirm_match is None


@pytest.mark.asyncio
async def test_resolve_pending_detail_explicit_yes_speaks_full_detail():
    ws = _mock_ws_send_json()
    messenger = MagicMock(
        pop_pending_detail=MagicMock(return_value="tam uzun detay metni"),
        speak_full_detail=AsyncMock(),
        send_text=AsyncMock(),
    )

    with patch("backend.routers.remote._voice.get_voice_messenger", return_value=messenger):
        consumed = await _resolve_pending_detail(ws, "evet detaylı anlat", "owner", "tr")

    assert consumed is True
    messenger.speak_full_detail.assert_awaited_once_with("tam uzun detay metni")
    messenger.send_text.assert_not_awaited()
    ws.send_json.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_pending_detail_explicit_no_sends_declined_message():
    ws = _mock_ws_send_json()
    messenger = MagicMock(
        pop_pending_detail=MagicMock(return_value="tam uzun detay metni"),
        speak_full_detail=AsyncMock(),
        send_text=AsyncMock(),
    )

    with patch("backend.routers.remote._voice.get_voice_messenger", return_value=messenger):
        consumed = await _resolve_pending_detail(ws, "hayır gerek yok", "owner", "tr")

    assert consumed is True
    messenger.speak_full_detail.assert_not_awaited()
    messenger.send_text.assert_awaited_once()
    assert messenger.send_text.await_args.args[1] == "Tamam, detaya girmeyeyim."


@pytest.mark.asyncio
async def test_resolve_pending_detail_ambiguous_reply_falls_through_without_reply():
    """RVOICE-QUALITY-2 kök neden testi (ekran görüntülerinde gözlemlenen bug)."""
    ws = _mock_ws_send_json()
    messenger = MagicMock(
        pop_pending_detail=MagicMock(return_value="tam uzun detay metni"),
        speak_full_detail=AsyncMock(),
        send_text=AsyncMock(),
    )

    with patch("backend.routers.remote._voice.get_voice_messenger", return_value=messenger):
        consumed = await _resolve_pending_detail(ws, "yarın toplantım var mı acaba", "owner", "tr")

    assert consumed is False
    messenger.speak_full_detail.assert_not_awaited()
    messenger.send_text.assert_not_awaited()
    ws.send_json.assert_not_awaited()
    messenger.pop_pending_detail.assert_called_once()


@pytest.mark.asyncio
async def test_handle_utterance_ambiguous_detail_reply_falls_through_to_new_intent():
    """Uçtan uca kablolama testi: 'detayını ister misin?' teyidi bekliyorken
    gelen belirsiz bir söz artık sessizce yutulmuyor, gerçek bir yeni istek
    gibi intent sınıflandırmasına giriyor ve cevaplanıyor (RVOICE-QUALITY-2)."""
    ws = _mock_ws_send_json()
    messenger = MagicMock(
        has_pending_detail=MagicMock(return_value=True),
        pop_pending_detail=MagicMock(return_value="eski detay metni"),
        speak_full_detail=AsyncMock(),
        send_text=AsyncMock(),
    )
    stt = MagicMock(transcribe=AsyncMock(return_value={"text": "yarın hava nasıl olacak"}))
    concierge = MagicMock(
        classify_intent=AsyncMock(return_value=VoiceIntent.STATUS),
        answer_status=AsyncMock(return_value="Yarın için bir plan görünmüyor."),
    )
    task_router = VoiceTaskRouter()
    pending_project = VoicePendingProjectFlow()

    with patch("backend.routers.remote._voice.get_voice_messenger", return_value=messenger), \
         patch("backend.routers.remote._voice.get_stt_service", return_value=stt), \
         patch("backend.routers.remote._voice.get_session_mgr",
               return_value=MagicMock(get=MagicMock(return_value={"lang": "tr"}))), \
         patch("backend.routers.remote._voice.get_voice_concierge", return_value=concierge), \
         patch("backend.routers.remote._voice.settings") as fake_settings:
        fake_settings.owner_id = "owner"
        await _handle_utterance(ws, b"\x00\x01", task_router, pending_project)

    # Belirsiz cevaba kalıp "detaya girmeyeyim" DEĞİL, gerçek soru cevabı gitmiş olmalı.
    messenger.send_text.assert_awaited_once_with("owner", "Yarın için bir plan görünmüyor.")
    concierge.classify_intent.assert_awaited_once_with("yarın hava nasıl olacak")


# ── VoiceAnnouncer.shape_for_speech "done" kısaltması (RVOICE-QUALITY-1) ────
# Regresyon: eski davranış uzun her "done" cevabını (sohbet cevapları dahil)
# doğrudan "İş tamamlandı, detayını ister misin?" kalıbına indirgiyordu —
# gerçek içerik hiç seslendirilmiyordu. Artık ilk 1-2 cümle gerçekten
# seslendirilir, istem yalnızca fazladan içerik varsa eklenir.

def test_shape_for_speech_done_short_text_unchanged():
    announcer = VoiceAnnouncer()
    assert announcer.shape_for_speech("İyiyim, sen nasılsın?", kind="done") == "İyiyim, sen nasılsın?"


def test_shape_for_speech_done_speaks_first_two_sentences_then_prompts():
    announcer = VoiceAnnouncer()
    long_text = (
        "Bugün oldukça iyiyim, teşekkür ederim. "
        "Biraz yoğun bir gün geçiriyorum ama keyifli. "
        "Sabahtan beri birkaç görevi tamamladım ve şimdi yeni bir işe başlıyorum. "
        "Umarım sen de iyisindir."
    )
    shaped = announcer.shape_for_speech(long_text, kind="done", lang="tr")
    assert shaped.startswith("Bugün oldukça iyiyim, teşekkür ederim. Biraz yoğun bir gün geçiriyorum ama keyifli.")
    assert "detayını ister misin" in shaped.lower()


def test_shape_for_speech_done_exactly_two_sentences_no_prompt():
    announcer = VoiceAnnouncer()
    long_text = (
        "Bu birinci cümle epey uzun ve tek başına eşiği aşacak kadar karakter barındırıyor gerçekten. "
        "Bu da ikinci ve son cümle, yine oldukça uzun olacak şekilde yazıldı burada."
    )
    shaped = announcer.shape_for_speech(long_text, kind="done", lang="tr")
    assert shaped == long_text.strip()
    assert "detayını ister misin" not in shaped.lower()


# ── TTSProvider Protocol LSP — Piper/XTTS birbirinin yerine geçebilmeli ─────
# (RVOICE-XTTS-6). `TTSService` motora özel hiçbir şey bilmemeli; Piper ve
# XTTS aynı `TTSProvider` sözleşmesini uygular (bkz. tts_service.py docstring'i).

def _piper_provider(tmp_path) -> PiperTTSProvider:
    return PiperTTSProvider(voice_name="test-voice", model_dir=tmp_path)


def _xtts_provider(tmp_path) -> XTTSProvider:
    # RVOICE-XTTS-7: gerçek ensure_loaded() önce venv_python.is_file() kontrol
    # eder — testlerde spawn hiç gerçekleşmese de bu dosyanın var olması gerekir.
    venv_python = tmp_path / "xtts_venv_python"
    venv_python.write_text("")
    return XTTSProvider(
        model_dir=tmp_path, speaker_wav=tmp_path / "speaker.wav",
        device_pref="cpu", language="tr", venv_python=venv_python,
    )


@pytest.mark.parametrize("make_provider", [_piper_provider, _xtts_provider])
def test_tts_provider_lsp_initial_state_matches_protocol(tmp_path, make_provider):
    """Piper/XTTS ikisi de `TTSProvider` protokolünü uygular — başlangıç durumu
    (yüklenmemiş, string voice_name, no-op unload) her iki motorda da aynı
    sözleşmeye uymalı (LSP)."""
    provider = make_provider(tmp_path)
    assert isinstance(provider.voice_name, str) and provider.voice_name
    assert provider.is_loaded() is False
    provider.unload()  # yüklenmemişken de crash etmemeli
    assert provider.is_loaded() is False


@pytest.mark.parametrize("make_provider", [_piper_provider, _xtts_provider])
def test_tts_provider_lsp_missing_model_raises_tts_error(tmp_path, make_provider):
    """Model/checkpoint eksikken her iki motor da aynı `TTSError` sözleşmesiyle
    başarısız olmalı — `TTSService` hata tipini motordan bağımsız yakalayabilmeli."""
    provider = make_provider(tmp_path)
    if isinstance(provider, XTTSProvider):
        # Gerçek worker süreci başlatmadan hata yolunu tetikler (izole birim testi):
        # _spawn_worker() yerine doğrudan "fatal" protokol mesajını simüle eder.
        def _fake_spawn():
            provider._handle_message({"type": "fatal", "message": "checkpoint bulunamadı"})

        provider._spawn_worker = MagicMock(side_effect=_fake_spawn)

    with pytest.raises(TTSError):
        provider.ensure_loaded()
    assert provider.is_loaded() is False


@pytest.mark.parametrize("make_provider", [_piper_provider, _xtts_provider])
@pytest.mark.asyncio
async def test_tts_service_treats_providers_interchangeably(tmp_path, make_provider):
    """`TTSService` yalnızca `TTSProvider` protokolü üzerinden çalışır: aynı senaryo
    (ensure_loaded + synthesize + cache) hem Piper hem XTTS ile birebir aynı akışta
    çalışmalı (constructor injection, DIP+LSP)."""
    provider = make_provider(tmp_path)
    provider.ensure_loaded = MagicMock()
    provider.synthesize = MagicMock(return_value=b"RIFF....WAVEfake")
    provider.is_loaded = MagicMock(return_value=False)

    with patch("backend.features.voice.tts_service.get_settings") as get_settings:
        get_settings.return_value = MagicMock(
            voice_tts_cache_dir=str(tmp_path / "cache"),
            voice_tts_cache_max_files=10,
            voice_tts_idle_unload_s=60,
            voice_tts_token_ttl_s=60,
        )
        service = TTSService(provider)

    result = await service.synthesize_sentence("merhaba")

    assert result == b"RIFF....WAVEfake"
    provider.ensure_loaded.assert_called_once()
    provider.synthesize.assert_called_once_with("merhaba")


# ── XTTSProvider mock testleri (RVOICE-XTTS-7, bağımlı: RVOICE-XTTS-3/6) ────
# Gerçek worker süreci hiç spawn edilmez (izole venv + torch/coqui-tts yükü
# ağır) — `_spawn_worker()` mock'lanır ve stdout-reader thread'inin protokol
# mesajlarını işlediği `_handle_message()` doğrudan çağrılarak simüle edilir.
# `synthesize()` testlerinde `proc.stdin.write()` side_effect'i, gerçek
# stdout-reader thread'inin senkron olarak sonucu üretmesini taklit eder —
# böylece `event.wait()` gerçekte hiç beklemeden anında döner.

def test_xtts_provider_ensure_loaded_spawns_worker_and_marks_ready(tmp_path):
    provider = _xtts_provider(tmp_path)

    def _fake_spawn():
        provider._proc = MagicMock(poll=MagicMock(return_value=None))
        provider._handle_message({"type": "ready", "device": "cuda"})

    provider._spawn_worker = MagicMock(side_effect=_fake_spawn)

    provider.ensure_loaded()

    assert provider.is_loaded() is True
    assert provider._active_device == "cuda"


def test_xtts_provider_ensure_loaded_raises_on_worker_error(tmp_path):
    """RVOICE-XTTS-2/3'te bulunan cudnn uyuşmazlığı gibi worker-içi hatalar
    `TTSError` olarak parent'a taşınmalı, process yüklü sayılmamalı."""
    provider = _xtts_provider(tmp_path)

    def _fake_spawn():
        provider._proc = MagicMock(poll=MagicMock(return_value=None))
        provider._handle_message({"type": "fatal", "message": "CUDNN_STATUS_SUBLIBRARY_VERSION_MISMATCH"})

    provider._spawn_worker = MagicMock(side_effect=_fake_spawn)

    with pytest.raises(TTSError, match="CUDNN_STATUS_SUBLIBRARY_VERSION_MISMATCH"):
        provider.ensure_loaded()
    assert provider.is_loaded() is False


def test_xtts_provider_ensure_loaded_raises_on_timeout(tmp_path):
    provider = _xtts_provider(tmp_path)
    provider._spawn_worker = MagicMock()  # hiçbir zaman ready/fatal göndermez
    provider._ready_event.wait = MagicMock(return_value=False)  # gerçekte 180s beklememek için

    with pytest.raises(TTSError, match="timeout"):
        provider.ensure_loaded()
    assert provider.is_loaded() is False


def test_xtts_provider_is_loaded_false_when_device_not_set(tmp_path):
    provider = _xtts_provider(tmp_path)
    provider._proc = MagicMock(poll=MagicMock(return_value=None))
    provider._active_device = None
    assert provider.is_loaded() is False


def test_xtts_provider_is_loaded_false_when_process_dead(tmp_path):
    provider = _xtts_provider(tmp_path)
    provider._proc = MagicMock(poll=MagicMock(return_value=1))  # süreç çıkmış
    provider._active_device = "cpu"
    assert provider.is_loaded() is False


def test_xtts_provider_synthesize_before_loaded_raises(tmp_path):
    provider = _xtts_provider(tmp_path)
    with pytest.raises(TTSError):
        provider.synthesize("merhaba")


def test_xtts_provider_synthesize_happy_path_returns_audio_bytes(tmp_path):
    provider = _xtts_provider(tmp_path)
    provider._proc = MagicMock(poll=MagicMock(return_value=None))
    provider._active_device = "cpu"
    audio_b64 = base64.b64encode(b"wavbytes").decode("ascii")

    def _fake_write(line: str) -> None:
        msg = json.loads(line)
        provider._handle_message({
            "type": "result", "job_id": msg["job_id"], "ok": True, "audio_b64": audio_b64,
        })

    provider._proc.stdin.write = MagicMock(side_effect=_fake_write)

    result = provider.synthesize("merhaba")

    assert result == b"wavbytes"
    provider._proc.stdin.write.assert_called_once()
    provider._proc.stdin.flush.assert_called_once()


def test_xtts_provider_synthesize_unknown_job_id_is_ignored_then_times_out(tmp_path):
    """RVOICE-XTTS-7 kök neden testi: eski implementasyonda tek bir paylaşımlı
    `response_q.get()` yüzünden başka bir isteğin cevabı yanlış çağırana
    dönebilirdi (race). Yeni implementasyon job_id başına `threading.Event`
    kullanır — eşleşmeyen bir job_id gelen sonucu asla bu çağrıya bağlamamalı,
    bu çağrı timeout ile başarısız olmalı."""
    provider = _xtts_provider(tmp_path)
    provider._proc = MagicMock(poll=MagicMock(return_value=None))
    provider._active_device = "cpu"

    def _fake_write(line: str) -> None:
        provider._handle_message({
            "type": "result", "job_id": "baska-bir-job-id", "ok": True, "audio_b64": "eA==",
        })

    provider._proc.stdin.write = MagicMock(side_effect=_fake_write)

    with patch("backend.features.voice.xtts_provider._SYNTHESIZE_TIMEOUT_S", 0.05):
        with pytest.raises(TTSError, match="timeout"):
            provider.synthesize("merhaba")


def test_xtts_provider_synthesize_worker_failure_raises(tmp_path):
    provider = _xtts_provider(tmp_path)
    provider._proc = MagicMock(poll=MagicMock(return_value=None))
    provider._active_device = "cpu"

    def _fake_write(line: str) -> None:
        msg = json.loads(line)
        provider._handle_message({
            "type": "result", "job_id": msg["job_id"], "ok": False, "error": "CUDA out of memory",
        })

    provider._proc.stdin.write = MagicMock(side_effect=_fake_write)

    with pytest.raises(TTSError, match="CUDA out of memory"):
        provider.synthesize("merhaba")


def test_xtts_provider_unload_terminates_alive_process(tmp_path):
    provider = _xtts_provider(tmp_path)
    process = MagicMock()
    process.poll = MagicMock(return_value=None)  # canlı
    provider._proc = process
    provider._active_device = "cpu"

    provider.unload()

    process.stdin.close.assert_called_once()
    process.wait.assert_called_once()
    assert provider._proc is None
    assert provider._active_device is None


def test_xtts_provider_unload_noop_when_no_process(tmp_path):
    provider = _xtts_provider(tmp_path)
    provider.unload()  # crash etmemeli
    assert provider._proc is None


# ── speech_text_normalizer — TTS öncesi metin normalizasyonu (RVOICE-TTSQ-1) ─
# Kök neden regresyonu: backtick/emoji XTTS BPE sözlüğünde [UNK] token'ına
# düşüyor, otoregresif decoder komşu kelimeyi yutuyor ("da da da" kekelemesi —
# bkz. reports/done/voice_tts_kelime_yutma_analizi_2026-07-13.md Kanıt 2).

def test_normalize_strips_backticks_and_keeps_inner_word():
    """Şikayetteki gerçek cümle: backtick'ler [UNK] token'ına düşüp komşu
    kelimeyi ('projedeki') yutuyordu — backtick atılınca kelime bütün kalır."""
    text = "Projedeki `/model` komutu tablosundaki karşılığıyla."
    result = normalize_for_speech(text, lang="tr")
    assert "`" not in result
    assert "projedeki" in result.lower()
    assert "/model" in result


def test_normalize_strips_code_fence_keeps_inner_text():
    text = "Açıklama:\n```python\nprint('merhaba')\n```\nBitti."
    result = normalize_for_speech(text, lang="tr")
    assert "```" not in result
    assert "print('merhaba')" in result


def test_normalize_strips_bold_italic_markers():
    text = "Şu an **claude-fable-5** (Fable 5) modeliyle çalışıyorum."
    result = normalize_for_speech(text, lang="tr")
    assert "*" not in result
    assert "claude-fable-5" in result


def test_normalize_strips_headers():
    result = normalize_for_speech("# Başlık\nİçerik burada.", lang="tr")
    assert "#" not in result
    assert "Başlık" in result


def test_normalize_converts_table_row_to_plain_text_and_drops_separator():
    text = "| Kolon A | Kolon B |\n|---|---|\n| değer1 | değer2 |"
    result = normalize_for_speech(text, lang="tr")
    assert "|" not in result
    assert "değer1" in result and "değer2" in result


def test_normalize_converts_bullet_points_to_sentences():
    text = "- ilk madde\n- ikinci madde"
    result = normalize_for_speech(text, lang="tr")
    assert result.count(".") >= 2
    assert "-" not in result.replace("ilk madde.", "").replace("ikinci madde.", "")


def test_normalize_strips_emojis():
    text = "✅ Tamamlandı ⚠️ dikkat 🔴 kritik"
    result = normalize_for_speech(text, lang="tr")
    assert "✅" not in result
    assert "⚠️" not in result
    assert "🔴" not in result
    assert "Tamamlandı" in result and "dikkat" in result and "kritik" in result


def test_normalize_replaces_em_dash_with_comma():
    result = normalize_for_speech("Birinci kısım — ikinci kısım.", lang="tr")
    assert "—" not in result
    assert "," in result


def test_normalize_replaces_url_with_localized_word():
    result_tr = normalize_for_speech("Bkz. https://example.com/foo", lang="tr")
    assert "https://" not in result_tr
    assert "bağlantı" in result_tr

    result_en = normalize_for_speech("See https://example.com/foo", lang="en")
    assert "https://" not in result_en
    assert "link" in result_en


def test_normalize_simplifies_uppercase_hyphenated_id():
    result = normalize_for_speech("Detay: EXEC-EFFORT-FABLE-1 doğrulandı.", lang="tr")
    assert "EXEC-EFFORT-FABLE-1" not in result
    assert "EXEC EFFORT FABLE 1" in result


def test_normalize_expands_year_number_to_turkish_words():
    """RVOICE-TTSQ-5: cümle sonu `2026.` deseni coqui'nin Türkçe cleaner'ında
    ordinal'e (ikibinyirmialtıncı) düşüyordu — sayı önceden kelimeye çevrilince
    coqui'nin karşısına hiç rakam çıkmıyor."""
    result = normalize_for_speech("Bu değişiklik 2026.", lang="tr")
    assert "2026" not in result
    assert "iki bin yirmi altı" in result


def test_normalize_number_expansion_skips_single_digit_numbers():
    """Tek haneli sayılar (ID'lerin son parçası dahil) kasıtlı olarak
    dokunulmadan bırakılır — bkz. test_normalize_simplifies_uppercase_hyphenated_id."""
    result = normalize_for_speech("3 elma aldım.", lang="tr")
    assert "3 elma" in result


def test_normalize_number_expansion_skips_decimal_numbers():
    """Ondalık sayılar (`3.14` gibi) noktanın hemen ardından rakam geldiği için
    dönüştürülmez — nokta ayracı bozulmasın diye kasıtlı olarak atlanır."""
    result = normalize_for_speech("Oran 3.14 civarında.", lang="tr")
    assert "3.14" in result


def test_normalize_number_expansion_only_applies_to_turkish():
    """Sayı okunuşu yalnızca `lang="tr"` için uygulanır — İngilizce metinde
    rakamlar olduğu gibi kalır."""
    result = normalize_for_speech("The year is 2026.", lang="en")
    assert "2026" in result


def test_normalize_collapses_whitespace_and_blank_lines():
    result = normalize_for_speech("Birinci satır.\n\n\nİkinci satır.   Fazla   boşluk.", lang="tr")
    assert "  " not in result
    assert "\n" not in result


def test_normalize_empty_or_blank_text_returns_empty_string():
    assert normalize_for_speech("", lang="tr") == ""
    assert normalize_for_speech("   ", lang="tr") == ""


def test_normalize_short_plain_text_passes_through_unchanged():
    assert normalize_for_speech("Merhaba, nasılsın?", lang="tr") == "Merhaba, nasılsın?"


@pytest.mark.asyncio
async def test_voice_messenger_send_text_normalizes_before_synthesis():
    """RVOICE-TTSQ-1 kablolama testi: `VoiceMessenger.send_text()` markdown'lı
    metni TTS'e vermeden önce normalize eder — ekrana giden `text` alanı ise
    TAM/orijinal kalmalı (yalnızca sentezlenen metin temizlenir)."""
    from backend.adapters.messenger.voice_messenger import VoiceMessenger

    messenger = VoiceMessenger()
    tts_service = MagicMock(synthesize_sentences=AsyncMock(return_value=["tok1"]))
    announcer = MagicMock(should_speak=MagicMock(return_value=True))
    announcer.shape_for_speech = MagicMock(side_effect=lambda text, kind, lang: text)

    raw_text = "Sonuç: `/model` komutu ✅ tamamlandı."

    with patch("backend.features.voice.announcer.get_voice_announcer", return_value=announcer), \
         patch("backend.features.voice.tts_service.get_tts_service", return_value=tts_service), \
         patch.object(VoiceMessenger, "_resolve_lang", return_value="tr"), \
         patch("backend.guards.runtime_state.get_active_remote_sockets", return_value=[]):
        await messenger.send_text("owner", raw_text)

    tts_service.synthesize_sentences.assert_awaited_once()
    synthesized_arg = tts_service.synthesize_sentences.await_args.args[0]
    assert "`" not in synthesized_arg
    assert "✅" not in synthesized_arg
    # Ekrana/transcript'e giden metin değişmeden kalmalı.
    assert messenger._queue[0]["text"] == raw_text


# ── RVOICE-AUDIT-001 — WS eşzamanlı yazım + kapanış sonrası push + iptal/kuyruk ──

@pytest.mark.asyncio
async def test_voice_socket_serializes_concurrent_sends():
    """İki eşzamanlı `send_json()` aynı anda ham sokete inmemeli — sarmalayıcı kilitler."""
    from backend.features.voice.voice_socket import VoiceSocket

    in_flight = {"now": 0, "max": 0}

    async def slow_send(_payload):
        in_flight["now"] += 1
        in_flight["max"] = max(in_flight["max"], in_flight["now"])
        await asyncio.sleep(0.01)
        in_flight["now"] -= 1

    raw = MagicMock(send_json=AsyncMock(side_effect=slow_send))
    sock = VoiceSocket(raw)

    results = await asyncio.gather(*(sock.send_json({"type": "reply", "i": i}) for i in range(5)))

    assert all(results)
    assert in_flight["max"] == 1
    assert raw.send_json.await_count == 5


@pytest.mark.asyncio
async def test_voice_socket_drops_sends_after_close_without_raising():
    """Bağlantı koptuktan sonra geç kalan announcer/messenger push'u istisna üretmemeli."""
    from backend.features.voice.voice_socket import VoiceSocket

    raw = MagicMock(send_json=AsyncMock(), close=AsyncMock())
    sock = VoiceSocket(raw)
    sock.mark_closed()

    assert await sock.send_json({"type": "reply"}) is False
    raw.send_json.assert_not_awaited()
    await sock.close(code=4404)  # kapalıyken idempotent — ham close çağrılmaz
    raw.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_socket_marks_closed_when_raw_send_fails():
    from backend.features.voice.voice_socket import VoiceSocket

    raw = MagicMock(send_json=AsyncMock(side_effect=RuntimeError("closed")))
    sock = VoiceSocket(raw)

    with pytest.raises(RuntimeError):
        await sock.send_json({"type": "reply"})
    assert sock.is_open is False
    assert await sock.send_json({"type": "reply"}) is False


@pytest.mark.asyncio
async def test_voice_ws_registers_wrapper_and_marks_it_closed_on_disconnect():
    """`register_remote_socket` ham soketi değil `VoiceSocket`'i almalı; kopunca kapalı işaretlenmeli."""
    from backend.features.voice.voice_socket import VoiceSocket

    ws = _mock_voice_ws([])
    patches = _voice_ws_patches()
    with patches[0], patches[1], patches[2] as register, patches[3] as unregister, patches[4]:
        await voice_ws(ws)

    registered = register.call_args.args[0]
    assert isinstance(registered, VoiceSocket)
    assert registered.raw is ws
    assert registered.is_open is False
    assert unregister.call_args.args[0] is registered


@pytest.mark.asyncio
async def test_task_router_logs_task_exception_instead_of_silently_dropping(caplog):
    router = VoiceTaskRouter()

    async def failing(_session_id: str) -> None:
        raise RuntimeError("bridge patladı")

    import logging as _logging
    with caplog.at_level(_logging.ERROR, logger="backend.features.voice.task_router"):
        sid = router.start("commit at", failing)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    assert router.is_busy() is False
    assert any("bridge patladı" in rec.message or "istisnayla bitti" in rec.message for rec in caplog.records)
    assert sid.startswith("web_voice_")


@pytest.mark.asyncio
async def test_start_voice_task_cancel_drops_project_queue_instead_of_autostarting():
    """"dur" → aktif görev iptal edilince aynı projenin kuyruğu OTOMATİK başlamamalı (RVOICE-AUDIT-001)."""
    from backend.features.voice.project_context import VoiceTaskRegistry
    from backend.routers.remote._voice import _start_voice_task

    registry = VoiceTaskRegistry()
    match = ProjectMatch("p1", "my-project", "/data/p1", 0.9)
    registry.enqueue("p1", MagicMock(match=match))
    router = VoiceTaskRouter()

    async def never_finishes(*_a, **_kw):
        await asyncio.sleep(10)

    with patch("backend.routers.remote._voice.get_voice_task_registry", return_value=registry), \
         patch("backend.routers.remote._voice._voice_guard_chain") as chain, \
         patch("backend.routers.remote._voice._dispatcher") as dispatcher, \
         patch("backend.routers.remote._voice._start_next_queued_task", AsyncMock()) as start_next, \
         patch("backend.routers.remote._voice.settings") as fake_settings:
        fake_settings.owner_id = "owner"
        chain.check = AsyncMock(return_value=MagicMock(passed=True))
        dispatcher.handle_common_message = AsyncMock(side_effect=never_finishes)
        _start_voice_task(router, "testleri çalıştır", "owner", None, "tr", match=match)
        await asyncio.sleep(0.01)
        assert registry.active_for_project("p1") is not None
        for entry in list(router._active.values()):
            entry.task.cancel()
        await asyncio.sleep(0.01)

    assert registry.active_for_project("p1") is None
    assert registry.pop_queued("p1") is None  # kuyruk düşürüldü
    start_next.assert_not_awaited()


# ── RVOICE-AUDIT-002 — STT worker çökme/timeout/sentinel dayanıklılığı ────────

@pytest.mark.asyncio
async def test_stt_watchdog_crash_fails_pending_futures_immediately():
    """Worker çökünce o anda bekleyen transcribe() timeout'u (90 sn) beklemeden STTError almalı."""
    svc = STTService()
    svc._spawn_worker = MagicMock()
    svc._process = MagicMock(is_alive=MagicMock(return_value=False), exitcode=-9)

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    svc._pending["job-1"] = fut
    calls = {"n": 0}

    def fake_sleep(_seconds):
        calls["n"] += 1
        if calls["n"] >= 2:
            svc._stopping = True

    with patch("backend.features.voice.stt_service.time.sleep", side_effect=fake_sleep):
        await loop.run_in_executor(None, svc._watchdog_loop)
    await asyncio.sleep(0.01)

    assert fut.done()
    with pytest.raises(STTError, match="çöktü"):
        fut.result()
    assert svc._pending == {}
    svc._spawn_worker.assert_called_once()


def test_stt_watchdog_survives_spawn_failure():
    """`_spawn_worker` patlarsa watchdog thread'i ölmemeli (bir sonraki turda tekrar dener)."""
    svc = STTService()
    svc._spawn_worker = MagicMock(side_effect=RuntimeError("spawn hatası"))
    svc._process = MagicMock(is_alive=MagicMock(return_value=False), exitcode=1)
    calls = {"n": 0}

    def fake_sleep(_seconds):
        calls["n"] += 1
        if calls["n"] >= 3:
            svc._stopping = True

    with patch("backend.features.voice.stt_service.time.sleep", side_effect=fake_sleep):
        svc._watchdog_loop()  # istisna sızmamalı

    assert svc._spawn_worker.call_count == 2


def test_stt_unload_now_drains_stale_sentinel_from_request_queue():
    """Worker sentinel'i tüketmeden terminate edildiyse kuyrukta kalan `None` sonraki
    worker'ı ilk okumada çıkartırdı — unload sonrası kuyruk boş olmalı."""
    svc = STTService()
    process = MagicMock()
    process.is_alive.side_effect = [True, True, False]  # join sonrası hâlâ canlı → terminate
    svc._process = process
    svc._request_q = MagicMock()
    stale = [None]
    svc._request_q.get_nowait = MagicMock(side_effect=lambda: stale.pop() if stale else (_ for _ in ()).throw(__import__("queue").Empty()))

    svc.unload_now()

    process.terminate.assert_called_once()
    assert stale == []
    assert svc._process is None


@pytest.mark.asyncio
async def test_stt_transcribe_timeout_recycles_hung_worker():
    """Yanıt vermeyen worker timeout sonrası geri dönüştürülmeli (terminate + None) —
    sonraki istekler takılı sürecin arkasında sıraya girmemeli."""
    svc = STTService()
    svc._max_utterance_s = -30  # 30 sn payla birlikte süre 0 → istek hemen zaman aşımına düşer
    process = MagicMock(is_alive=MagicMock(return_value=True))
    svc._process = process
    svc._ensure_started = MagicMock()
    svc._request_q = MagicMock()
    svc._request_q.get_nowait = MagicMock(side_effect=__import__("queue").Empty())

    with pytest.raises(STTError, match="timeout"):
        await svc.transcribe(b"\x00" * 10)

    process.terminate.assert_called_once()
    assert svc._process is None
    assert svc._pending == {}


def test_stt_reader_ignores_result_for_already_cancelled_future():
    """`wait_for` iptal ettiği future'a geç gelen sonuç InvalidStateError üretmemeli."""
    loop = asyncio.new_event_loop()
    try:
        fut = loop.create_future()
        fut.cancel()
        STTService._resolve_future_threadsafe(fut, {"text": "geç geldi"})
        loop.run_until_complete(asyncio.sleep(0))
        assert fut.cancelled()
    finally:
        loop.close()


# ── RVOICE-AUDIT-003 — TTS yedek motor (XTTS→Piper), sentez kilidi, token süpürme ──

class _StubProvider:
    """`TTSProvider` protokolünün test için minimal, davranışı ayarlanabilir uygulaması."""

    def __init__(self, name: str, *, load_error: str | None = None, synth_error: str | None = None):
        self.name, self.load_error, self.synth_error = name, load_error, synth_error
        self.loaded = False
        self.unload_calls = 0

    @property
    def voice_name(self) -> str:
        return self.name

    def is_loaded(self) -> bool:
        return self.loaded

    def ensure_loaded(self) -> None:
        if self.load_error:
            raise TTSError(self.load_error)
        self.loaded = True

    def synthesize(self, text: str) -> bytes:
        if self.synth_error:
            raise TTSError(self.synth_error)
        return f"{self.name}:{text}".encode()

    def unload(self) -> None:
        self.loaded = False
        self.unload_calls += 1


def test_fallback_provider_falls_back_when_primary_fails_to_load():
    from backend.features.voice.tts_service import FallbackTTSProvider

    primary = _StubProvider("xtts", load_error="venv yok")
    fallback = _StubProvider("piper")
    provider = FallbackTTSProvider(primary, fallback, retry_after_s=300)

    provider.ensure_loaded()

    assert provider.is_loaded() is True
    assert provider.active is fallback
    assert provider.voice_name == "piper"  # önbellek anahtarı aktif motoru yansıtmalı
    assert provider.synthesize("merhaba") == b"piper:merhaba"


def test_fallback_provider_retries_primary_after_cooldown():
    from backend.features.voice.tts_service import FallbackTTSProvider

    primary = _StubProvider("xtts", load_error="çöktü")
    fallback = _StubProvider("piper")
    provider = FallbackTTSProvider(primary, fallback, retry_after_s=0)
    provider.ensure_loaded()
    assert provider.active is fallback

    # Cooldown (0 sn) doldu → is_loaded False dönerek yükleme yolunu zorlar.
    assert provider.is_loaded() is False
    primary.load_error = None  # birincil toparlandı
    provider.ensure_loaded()

    assert provider.active is primary
    assert provider.voice_name == "xtts"
    assert fallback.unload_calls == 1  # yedek bellekten bırakıldı


def test_fallback_provider_switches_on_primary_synthesis_error():
    from backend.features.voice.tts_service import FallbackTTSProvider

    primary = _StubProvider("xtts")
    fallback = _StubProvider("piper")
    provider = FallbackTTSProvider(primary, fallback)
    provider.ensure_loaded()
    assert provider.active is primary

    primary.synth_error = "worker süreci sonlandı"
    assert provider.synthesize("selam") == b"piper:selam"
    assert provider.active is fallback


def test_fallback_provider_raises_when_both_fail():
    from backend.features.voice.tts_service import FallbackTTSProvider

    provider = FallbackTTSProvider(
        _StubProvider("xtts", load_error="a"), _StubProvider("piper", load_error="b"),
    )
    with pytest.raises(TTSError, match="b"):
        provider.ensure_loaded()
    assert provider.is_loaded() is False


def _tts_service(tmp_path, provider) -> TTSService:
    with patch("backend.features.voice.tts_service.get_settings") as get_settings:
        get_settings.return_value = MagicMock(
            voice_tts_cache_dir=str(tmp_path / "cache"),
            voice_tts_cache_max_files=10,
            voice_tts_idle_unload_s=60,
            voice_tts_token_ttl_s=60,
        )
        return TTSService(provider)


@pytest.mark.asyncio
async def test_tts_service_caches_under_active_engine_key_after_fallback(tmp_path):
    """Piper çıktısı XTTS anahtarı altında kalıcılaşmamalı — anahtar aktif motora göre."""
    from backend.features.voice.tts_service import FallbackTTSProvider

    provider = FallbackTTSProvider(_StubProvider("xtts", load_error="yok"), _StubProvider("piper"))
    service = _tts_service(tmp_path, provider)

    audio = await service.synthesize_sentence("merhaba")

    assert audio == b"piper:merhaba"
    piper_key = service._cache_dir / (
        __import__("hashlib").sha256(b"piper:merhaba").hexdigest() + ".wav"
    )
    xtts_key = service._cache_dir / (
        __import__("hashlib").sha256(b"xtts:merhaba").hexdigest() + ".wav"
    )
    assert piper_key.is_file()
    assert not xtts_key.exists()


@pytest.mark.asyncio
async def test_tts_service_serializes_concurrent_synthesis(tmp_path):
    """Eşzamanlı synthesize_sentence() çağrıları motora aynı anda inmemeli."""
    import threading as _th
    import time as _time

    class _Slow(_StubProvider):
        def __init__(self):
            super().__init__("slow")
            self.in_flight = 0
            self.max_in_flight = 0
            self._m = _th.Lock()

        def synthesize(self, text: str) -> bytes:
            with self._m:
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
            _time.sleep(0.02)
            with self._m:
                self.in_flight -= 1
            return text.encode()

    provider = _Slow()
    service = _tts_service(tmp_path, provider)

    await asyncio.gather(*(service.synthesize_sentence(f"cümle {i}") for i in range(4)))

    assert provider.max_in_flight == 1


def test_tts_service_bounds_live_tokens(tmp_path):
    from backend.features.voice import tts_service as mod

    service = _tts_service(tmp_path, _StubProvider("p"))
    with patch.object(mod, "_MAX_LIVE_TOKENS", 3):
        tokens = [service._register_token(b"x") for _ in range(5)]

    assert service.live_token_count() == 3
    assert service.resolve_token(tokens[0]) is None  # en eski düştü
    assert service.resolve_token(tokens[-1]) == b"x"


def test_xtts_stale_process_eof_does_not_fail_new_worker(tmp_path):
    """unload() → ensure_loaded() ardışıkken eski sürecin geç EOF'u yeni worker'ın
    ready_event'ini "stdout EOF" hatasıyla kapatmamalı (RVOICE-AUDIT-003)."""
    provider = _xtts_provider(tmp_path)
    old_proc = MagicMock(poll=MagicMock(return_value=0))
    new_proc = MagicMock(poll=MagicMock(return_value=None))
    provider._proc = new_proc
    provider._ready_event.clear()

    # Eski sürecin geç "fatal"ı ve EOF'u yok sayılmalı.
    provider._handle_message({"type": "fatal", "message": "eski"}, proc=old_proc)
    assert not provider._ready_event.is_set()

    # Yeni sürecin ready'si normal işlenmeli.
    provider._handle_message({"type": "ready", "device": "cuda"}, proc=new_proc)
    assert provider._ready_event.is_set() and provider._ready_ok is True


# ── RVOICE-AUDIT-004 — concierge: N+1 sorgu, collect() hatası, söz-işleme hata kalkanı ──

@pytest.mark.asyncio
async def test_concierge_collector_fetches_history_once_for_many_runs():
    """Her aktif run için ayrı `agent_run_list` sorgusu atılmamalı (N+1)."""
    collector = VoiceStatusCollector()
    runs = [
        {"agent_type": "scanner", "project_id": "a", "started_at": 10.0},
        {"agent_type": "reviewer", "project_id": "b", "started_at": 990.0},
        {"agent_type": "scanner", "project_id": "c", "started_at": 10.0},
    ]
    completed = [
        {"agent_type": "scanner", "duration_ms": 120_000},
        {"agent_type": "scanner", "duration_ms": 60_000},
        {"agent_type": "reviewer", "duration_ms": 30_000},
    ]
    with patch("backend.features.voice.concierge.agent_run_repo") as run_repo, \
         patch("backend.features.voice.concierge.get_notification_store") as get_store, \
         patch("backend.features.voice.concierge.get_voice_task_registry") as get_registry, \
         patch("backend.features.voice.concierge.get_active_bridge_queries", return_value=[]), \
         patch("backend.features.voice.concierge.time.time", return_value=1000.0):
        run_repo.agent_run_list_active = AsyncMock(return_value=runs)
        run_repo.agent_run_list = AsyncMock(return_value=completed)
        get_store.return_value.list_recent = MagicMock(return_value=[])
        get_registry.return_value.active_records = MagicMock(return_value=[])
        context = await collector.collect()

    run_repo.agent_run_list.assert_awaited_once()
    assert "ortalama ~1 dk" in context   # scanner: (120+60)/2 sn → 1 dk
    assert "ortalama ~30 sn" in context  # reviewer: 30 sn → dakikaya yuvarlanıp "0 dk" olmamalı
    assert context.count("ortalama süre zaten aşıldı") == 2  # scanner'lar 990 sn'dir sürüyor > 90 sn


@pytest.mark.asyncio
async def test_concierge_answer_status_survives_collector_failure():
    collector = MagicMock()
    collector.collect = AsyncMock(side_effect=RuntimeError("db kilitli"))
    concierge = VoiceConcierge(classifier=MagicMock(), collector=collector)

    with patch("backend.features.voice.concierge.get_scan_llm") as get_llm:
        answer = await concierge.answer_status("ne durumdasın", "tr")

    assert answer and isinstance(answer, str)
    get_llm.assert_not_called()


@pytest.mark.asyncio
async def test_voice_ws_utterance_failure_reports_error_and_keeps_connection():
    """Söz işlenirken patlayan bir istisna bağlantıyı düşürmemeli; hata + dinleme state'i gitmeli."""
    ws = _mock_voice_ws([
        {"type": "websocket.receive", "bytes": b"RIFF"},
        {"type": "websocket.receive", "text": json.dumps({"type": "utterance_end"})},
        {"type": "websocket.receive", "text": json.dumps({"type": "passive", "on": False})},
    ])
    patches = _voice_ws_patches()
    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice._handle_utterance", AsyncMock(side_effect=RuntimeError("boom"))), \
         patch("backend.routers.remote._voice.set_voice_passive_mode") as set_passive:
        await voice_ws(ws)

    kinds = [c.args[0].get("type") for c in ws.send_json.await_args_list]
    assert kinds == ["state", "error", "state"]
    assert set_passive.call_args_list[0].args == (False,)  # loop hata sonrası devam etti


# ── RVOICE-AUDIT-005 — proje adı eşleştirmede kelime-içi yanlış pozitifler ──────

@pytest.mark.asyncio
async def test_project_resolver_short_name_does_not_match_inside_word():
    """"yap-api-yorsun" → `api` projesi DEĞİL (kısa adlar yalnızca tam kelime eşleşir)."""
    resolver = VoiceProjectResolver()
    with patch(
        "backend.features.voice.project_context.project_repo.project_list",
        AsyncMock(return_value=[_project("p1", "api"), _project("p2", "rcc"), _project("p3", "ui")]),
    ):
        none = await resolver.classify("şu an ne yapıyorsun bana anlatır mısın")
        build = await resolver.classify("build alıp sonucu gönder")
        exact = await resolver.classify("rcc projesinde testleri çalıştır")

    assert none.kind is ProjectResolutionKind.NONE
    assert build.kind is ProjectResolutionKind.NONE  # "b-ui-ld" içinde "ui" yakalanmamalı
    assert exact.kind is ProjectResolutionKind.MATCHED and exact.match.project_id == "p2"


@pytest.mark.asyncio
async def test_project_resolver_long_name_windows_start_at_token_boundary():
    """Uzun adlar için pencere kelime ortasından açılmaz; bitişik söyleniş yine yakalanır."""
    resolver = VoiceProjectResolver()
    with patch(
        "backend.features.voice.project_context.project_repo.project_list",
        AsyncMock(return_value=[_project("p1", "kara-liste"), _project("p2", "sampleapp")]),
    ):
        joined = await resolver.classify("karaliste projesini güncelle")
        inside = await resolver.classify("ankarada listeyi güncelle")
        pet = await resolver.classify("kapıdaki köpeklerin durumu ne")

    assert joined.kind is ProjectResolutionKind.MATCHED and joined.match.project_id == "p1"
    assert inside.kind is ProjectResolutionKind.NONE
    assert pet.kind is ProjectResolutionKind.NONE


def test_score_project_name_token_sequence_and_short_names():
    from backend.features.voice.project_context import _score_project_name, _tokenize

    assert _score_project_name(_tokenize("güvenlik ağı projesi"), _tokenize("Güvenlik Ağı")) == 1.0
    assert _score_project_name(_tokenize("root projesinde"), _tokenize("root")) == 1.0
    assert _score_project_name(_tokenize("rootu değiştir"), _tokenize("rcc")) == 0.0
    assert _score_project_name(_tokenize("ui sayfasını aç"), _tokenize("ui")) == 1.0
    assert _score_project_name(_tokenize("kavga etme"), _tokenize("ui")) == 0.0


# ── RVOICE-AUDIT-006 — TTS terim/kısaltma sözlüğü, yüzde ve saat okunuşu ──────

def test_normalize_reads_english_tech_terms_with_turkish_dictionary():
    out = normalize_for_speech("Repository pattern ve use-case dosyalarını refactor ettim.", lang="tr")
    assert out == "ripozitori petırn ve yus keys dosyalarını rifaktır ettim."


def test_normalize_expands_turkish_abbreviations_percent_and_clock():
    out = normalize_for_speech("3 dk 20 sn sürdü, %50 tamamlandı. Saat 14:05 ve 09:30.", lang="tr")
    assert "3 dakika yirmi saniye" in out
    assert "yüzde elli" in out
    assert "on dört sıfır 5" in out
    assert "9 otuz" in out


def test_normalize_term_dictionary_matches_whole_words_only():
    out = normalize_for_speech("node_modules dizinini ve pushlanan branch'i kontrol et", lang="tr")
    assert "node_modules" in out          # alt çizgili bileşik kelime dokunulmaz
    assert "pushlanan" in out             # "push" kelime içinde eşleşmez
    assert "brenç'i" in out               # tam kelime "branch" okunuşa çevrilir


def test_normalize_term_dictionary_is_turkish_only():
    assert normalize_for_speech("Repository pattern", lang="en") == "Repository pattern"


def test_normalize_user_terms_file_overrides_package_defaults(tmp_path):
    from backend.features.voice import speech_text_normalizer as mod

    user_file = tmp_path / "voice_speech_terms.json"
    user_file.write_text(json.dumps({"terms": {"commit": "KOMİT-ÖZEL", "yeniterim": "okunuşu"}}), encoding="utf-8")
    with patch.object(mod, "_USER_TERMS_FILE", user_file):
        mod.reload_speech_terms()
        try:
            out = normalize_for_speech("commit ve yeniterim", lang="tr")
        finally:
            mod.reload_speech_terms()

    assert out == "KOMİT-ÖZEL ve okunuşu"
    # Önbellek temizlendi → paket varsayılanı geri geldi.
    assert normalize_for_speech("commit", lang="tr") == "komit"


def test_normalize_bad_user_terms_file_is_ignored(tmp_path):
    from backend.features.voice import speech_text_normalizer as mod

    user_file = tmp_path / "voice_speech_terms.json"
    user_file.write_text("{bozuk json", encoding="utf-8")
    with patch.object(mod, "_USER_TERMS_FILE", user_file):
        mod.reload_speech_terms()
        try:
            assert normalize_for_speech("commit", lang="tr") == "komit"
        finally:
            mod.reload_speech_terms()


# ── RVOICE-AUDIT-008 — WS şema doğrulama, segment atma, biçim koklama, süre limiti, pasif sıfırlama ──

def _wav_bytes(seconds: float, sample_rate: int = 16000) -> bytes:
    import io as _io
    import wave as _wave
    buf = _io.BytesIO()
    with _wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b"\x00\x00" * int(seconds * sample_rate))
    return buf.getvalue()


def test_parse_control_message_rejects_schema_violations():
    from backend.routers.remote._voice import _parse_control_message as parse

    assert parse(json.dumps({"type": "mute", "on": True})) == {"type": "mute", "on": True}
    assert parse(json.dumps({"type": "passive", "on": "false"})) is None   # bool değil → yok say
    assert parse(json.dumps({"type": "mute"})) is None                     # `on` eksik
    assert parse(json.dumps({"type": "utterance_end", "extra": 1})) == {"type": "utterance_end"}
    assert parse(json.dumps({"type": "shutdown"})) is None                 # bilinmeyen tip
    assert parse(json.dumps(["utterance_end"])) is None                    # dict değil
    assert parse("{bozuk") is None
    assert parse("x" * 5000) is None                                       # aşırı uzun


@pytest.mark.asyncio
async def test_voice_ws_string_on_does_not_mute_or_flip_passive():
    """`{"on":"false"}` gibi bool olmayan değerler önceden bool("false") → True sayılıyordu."""
    ws = _mock_voice_ws([
        {"type": "websocket.receive", "text": json.dumps({"type": "mute", "on": "false"})},
        {"type": "websocket.receive", "bytes": b"RIFF"},
        {"type": "websocket.receive", "text": json.dumps({"type": "utterance_end"})},
    ])
    patches = _voice_ws_patches()
    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice._handle_utterance", AsyncMock()) as handle, \
         patch("backend.routers.remote._voice.set_voice_passive_mode"):
        await voice_ws(ws)

    handle.assert_awaited_once()  # mute uygulanmadı → segment işlendi


@pytest.mark.asyncio
async def test_voice_ws_oversized_segment_discards_rest_until_utterance_end():
    """Limit aşıldıktan sonra gelen parçalar kırpık yeni segment gibi STT'ye gitmemeli;
    utterance_end'den sonraki söz ise normal işlenmeli."""
    ws = _mock_voice_ws([
        {"type": "websocket.receive", "bytes": b"x" * 20},   # limit aşıldı → error
        {"type": "websocket.receive", "bytes": b"y" * 5},    # aynı sözün devamı → atılmalı
        {"type": "websocket.receive", "text": json.dumps({"type": "utterance_end"})},
        {"type": "websocket.receive", "bytes": b"z" * 5},    # yeni söz → işlenmeli
        {"type": "websocket.receive", "text": json.dumps({"type": "utterance_end"})},
    ])
    patches = _voice_ws_patches()
    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice._handle_utterance", AsyncMock()) as handle, \
         patch("backend.routers.remote._voice.set_voice_passive_mode"), \
         patch("backend.routers.remote._voice.settings") as fake_settings:
        fake_settings.voice_stt_max_bytes = 10
        await voice_ws(ws)

    handle.assert_awaited_once()
    assert handle.await_args.args[1] == b"z" * 5


def test_sniff_audio_content_type_recognizes_wav_webm_ogg():
    from backend.features.voice.stt_service import _suffix_for_content_type, sniff_audio_content_type

    assert sniff_audio_content_type(_wav_bytes(0.1)) == "audio/wav"
    assert sniff_audio_content_type(b"\x1aE\xdf\xa3" + b"\x00" * 20) == "audio/webm"
    assert sniff_audio_content_type(b"OggS" + b"\x00" * 20) == "audio/ogg"
    assert sniff_audio_content_type(b"\x00" * 20) == "audio/webm"  # bilinmeyen → varsayılan
    assert _suffix_for_content_type(sniff_audio_content_type(_wav_bytes(0.1))) == ".wav"


def test_estimate_wav_duration_from_header():
    from backend.features.voice.stt_service import estimate_wav_duration_s

    assert abs(estimate_wav_duration_s(_wav_bytes(2.5)) - 2.5) < 0.01
    assert estimate_wav_duration_s(b"OggS" + b"\x00" * 60) is None
    assert estimate_wav_duration_s(b"RIFF") is None  # kırpık başlık


@pytest.mark.asyncio
async def test_stt_transcribe_enforces_duration_limit_from_wav_header():
    svc = STTService()
    svc._max_utterance_s = 1
    svc._max_bytes = 10 * 1024 * 1024
    svc._ensure_started = MagicMock()

    with pytest.raises(STTError, match="çok uzun"):
        await svc.transcribe(_wav_bytes(3.0))
    svc._ensure_started.assert_not_called()  # limit, worker'a hiç gitmeden uygulanır


@pytest.mark.asyncio
async def test_stt_transcribe_sniffs_suffix_for_worker_job():
    svc = STTService()
    svc._max_utterance_s = 60
    svc._ensure_started = MagicMock()
    svc._request_q = MagicMock()

    async def fake_wait_for(fut, timeout):
        return {"text": "ok"}

    with patch("backend.features.voice.stt_service.asyncio.wait_for", side_effect=fake_wait_for):
        await svc.transcribe(_wav_bytes(0.5))

    job = svc._request_q.put.call_args.args[0]
    assert job[2] == ".wav"  # önceden her segment `.webm` uzantısıyla yazılıyordu


@pytest.mark.asyncio
async def test_voice_ws_resets_passive_mode_only_when_last_socket_closes():
    patches = _voice_ws_patches()

    ws = _mock_voice_ws([])
    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice.get_active_remote_sockets", return_value=[]), \
         patch("backend.routers.remote._voice.set_voice_passive_mode") as set_passive:
        await voice_ws(ws)
    set_passive.assert_called_once_with(False)

    ws = _mock_voice_ws([])
    with patches[0], patches[1], patches[2], patches[3], patches[4], \
         patch("backend.routers.remote._voice.get_active_remote_sockets", return_value=[MagicMock()]), \
         patch("backend.routers.remote._voice.set_voice_passive_mode") as set_passive:
        await voice_ws(ws)
    set_passive.assert_not_called()  # başka voice soketi açık → global tercih korunur
