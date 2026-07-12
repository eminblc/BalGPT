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
import json
import queue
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
from backend.features.voice.stt_service import STTService
from backend.features.voice.tts_service import PiperTTSProvider, TTSError, TTSService
from backend.features.voice.xtts_provider import XTTSProvider
from backend.routers.remote._voice import voice_ws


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

    set_passive.assert_called_once_with(True)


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
        AsyncMock(return_value=[_project("p1", "sampleapp"), _project("p2", "Balgpt")]),
    ):
        resolution = await resolver.classify("sampleapp projesini commitle ve pushla")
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
        AsyncMock(return_value=[_project("p1", "sampleapp")]),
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
        ProjectMatch("p1", "sampleapp", "/data/p1", 0.9),
        ProjectMatch("p2", "Balgpt", "/data/p2", 0.9),
    ]
    resolved = VoicePendingProjectFlow.match_candidate_by_reply("sampleapp v5 olsun", candidates)
    assert resolved is not None
    assert resolved.project_id == "p1"

    assert VoicePendingProjectFlow.match_candidate_by_reply("hiçbiri", candidates) is None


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
    return XTTSProvider(
        model_dir=tmp_path, speaker_wav=tmp_path / "speaker.wav",
        device_pref="cpu", language="tr",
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
        # Gerçek worker süreci başlatmadan hata yolunu tetikler (izole birim testi).
        provider._spawn_worker = MagicMock()
        provider._response_q = MagicMock()
        provider._response_q.get = MagicMock(return_value=("error", "checkpoint bulunamadı"))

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


# ── XTTSProvider mock testleri (RVOICE-XTTS-6, bağımlı: RVOICE-XTTS-3) ──────
# Gerçek worker süreci hiç spawn edilmez (torch/coqui-tts yükü ağır) — STT
# testlerindeki desen izlenir: `_process`/`_response_q` doğrudan mock'lanır.

def test_xtts_provider_ensure_loaded_spawns_worker_and_marks_ready(tmp_path):
    provider = _xtts_provider(tmp_path)

    def _fake_spawn():
        provider._process = MagicMock(is_alive=MagicMock(return_value=True))

    provider._spawn_worker = MagicMock(side_effect=_fake_spawn)
    provider._response_q = MagicMock()
    provider._response_q.get = MagicMock(return_value=("ready", "cuda"))

    provider.ensure_loaded()

    assert provider.is_loaded() is True
    assert provider._active_device == "cuda"


def test_xtts_provider_ensure_loaded_raises_on_worker_error(tmp_path):
    """RVOICE-XTTS-2/3'te bulunan cudnn uyuşmazlığı gibi worker-içi hatalar
    `TTSError` olarak parent'a taşınmalı, process başlatılmış sayılmamalı."""
    provider = _xtts_provider(tmp_path)
    provider._spawn_worker = MagicMock()
    provider._response_q = MagicMock()
    provider._response_q.get = MagicMock(return_value=("error", "CUDNN_STATUS_SUBLIBRARY_VERSION_MISMATCH"))

    with pytest.raises(TTSError, match="CUDNN_STATUS_SUBLIBRARY_VERSION_MISMATCH"):
        provider.ensure_loaded()
    assert provider.is_loaded() is False


def test_xtts_provider_ensure_loaded_raises_on_timeout(tmp_path):
    provider = _xtts_provider(tmp_path)
    provider._spawn_worker = MagicMock()
    provider._response_q = MagicMock()
    provider._response_q.get = MagicMock(side_effect=queue.Empty)

    with pytest.raises(TTSError, match="timeout"):
        provider.ensure_loaded()


def test_xtts_provider_is_loaded_false_when_device_not_set():
    provider = _xtts_provider(Path("/tmp"))
    provider._process = MagicMock(is_alive=MagicMock(return_value=True))
    provider._active_device = None
    assert provider.is_loaded() is False


def test_xtts_provider_is_loaded_false_when_process_dead():
    provider = _xtts_provider(Path("/tmp"))
    provider._process = MagicMock(is_alive=MagicMock(return_value=False))
    provider._active_device = "cpu"
    assert provider.is_loaded() is False


def test_xtts_provider_synthesize_before_loaded_raises():
    provider = _xtts_provider(Path("/tmp"))
    with pytest.raises(TTSError):
        provider.synthesize("merhaba")


def test_xtts_provider_synthesize_happy_path_returns_audio_bytes():
    provider = _xtts_provider(Path("/tmp"))
    provider._process = MagicMock(is_alive=MagicMock(return_value=True))
    provider._active_device = "cpu"
    provider._request_q = MagicMock()
    provider._response_q = MagicMock()
    provider._response_q.get = MagicMock(return_value=("fixed-job-id", True, b"wavbytes"))

    with patch("backend.features.voice.xtts_provider.uuid.uuid4") as fake_uuid:
        fake_uuid.return_value.hex = "fixed-job-id"
        result = provider.synthesize("merhaba")

    assert result == b"wavbytes"
    provider._request_q.put.assert_called_once_with(("fixed-job-id", "merhaba"))


def test_xtts_provider_synthesize_mismatched_job_id_raises():
    provider = _xtts_provider(Path("/tmp"))
    provider._process = MagicMock(is_alive=MagicMock(return_value=True))
    provider._active_device = "cpu"
    provider._request_q = MagicMock()
    provider._response_q = MagicMock()
    provider._response_q.get = MagicMock(return_value=("other-job-id", True, b"wavbytes"))

    with pytest.raises(TTSError):
        provider.synthesize("merhaba")


def test_xtts_provider_synthesize_worker_failure_raises():
    provider = _xtts_provider(Path("/tmp"))
    provider._process = MagicMock(is_alive=MagicMock(return_value=True))
    provider._active_device = "cpu"
    provider._request_q = MagicMock()
    provider._response_q = MagicMock()

    with patch("backend.features.voice.xtts_provider.uuid.uuid4") as fake_uuid:
        fake_uuid.return_value.hex = "job-x"
        provider._response_q.get = MagicMock(return_value=("job-x", False, "CUDA out of memory"))
        with pytest.raises(TTSError, match="CUDA out of memory"):
            provider.synthesize("merhaba")


def test_xtts_provider_unload_terminates_alive_process():
    provider = _xtts_provider(Path("/tmp"))
    process = MagicMock()
    process.is_alive.side_effect = [True, False]
    provider._process = process
    provider._active_device = "cpu"
    provider._request_q = MagicMock()

    provider.unload()

    process.join.assert_called_once()
    assert provider._process is None
    assert provider._active_device is None


def test_xtts_provider_unload_noop_when_no_process():
    provider = _xtts_provider(Path("/tmp"))
    provider.unload()  # crash etmemeli
    assert provider._process is None
