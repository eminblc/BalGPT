"""Paylaşılan çalışma zamanı state'i (SRP).

Router dosyalarında modül düzeyinde dict tanımlanmaz.
Tüm paylaşılan state buradadır.
"""
from __future__ import annotations

import contextvars
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Generator

# Tüm state mutasyonlarını korumak için tek bir threading.Lock.
# asyncio.Lock kullanılmıyor: bu fonksiyonlar hem sync hem async çağrı
# noktalarından erişilebilir; threading.Lock asyncio event-loop içinde
# de güvenlidir (GIL sayesinde atomik okuma/yazma zaten sağlanmıştı;
# lock ile explicit kritik bölge tanımlanmış olur).
_state_lock = threading.Lock()

# ── Uygulama kilidi ──────────────────────────────────────────────────────────
# Başlangıçta kilitli; /unlock + TOTP ile açılır, /lock + TOTP ile tekrar kilitlenir.
_locked: bool = True


def is_locked() -> bool:
    """Uygulama kilitli mi?"""
    with _state_lock:
        return _locked


def set_locked(value: bool) -> None:
    """Kilit durumunu değiştir."""
    global _locked
    with _state_lock:
        _locked = value


# ── Aktif LLM modeli ─────────────────────────────────────────────────────────
# None = config.settings.default_model kullan (varsayılan)
# Servis yeniden başlatılana kadar kalıcı; /model komutuyla değiştirilir.
_active_model: str | None = None


def get_active_model() -> str | None:
    """Çalışma zamanında seçilen LLM modelini döndürür; ayarlanmamışsa None."""
    with _state_lock:
        return _active_model


def set_active_model(model: str | None) -> None:
    """Çalışma zamanı LLM modelini global olarak değiştirir."""
    global _active_model
    with _state_lock:
        _active_model = model


# ── Aktif effort seviyesi ────────────────────────────────────────────────────
# Claude Code CLI `--effort <low|medium|high|max>` flag'i için aktif seviye.
# None = CLI varsayılanı kullan; /effort komutuyla değiştirilir, restart sonrası
# DB'den (user_settings) geri yüklenir.
_VALID_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high", "max"})
_active_effort: str | None = None


def get_active_effort() -> str | None:
    """Çalışma zamanında seçilen effort seviyesini döndürür; ayarlanmamışsa None."""
    with _state_lock:
        return _active_effort


def set_active_effort(effort: str | None) -> None:
    """Çalışma zamanı effort seviyesini global olarak değiştirir.

    Geçersiz değer (low/medium/high/max dışı) sessizce yok sayılır; None ile
    sıfırlanabilir (CLI varsayılanına dön).
    """
    global _active_effort
    with _state_lock:
        if effort is None or effort in _VALID_EFFORTS:
            _active_effort = effort


# ── Aktif Extended Thinking toggle ───────────────────────────────────────────
# VS Code'daki "Thinking" toggle'ının Telegram karşılığı (effort'tan bağımsız).
# False (varsayılan) → effort seviyesi seçili olsa bile thinking payload/flag gönderilmez.
# True               → effort seviyesi seçili ise thinking + budget_tokens ile gönderilir.
# DB'de "thinking" key'i altında "1"/"0" olarak kalıcı.
_active_thinking: bool = False


def get_active_thinking() -> bool:
    """Extended Thinking şu an aktif mi?"""
    with _state_lock:
        return _active_thinking


def set_active_thinking(enabled: bool) -> None:
    """Extended Thinking toggle'ını global olarak değiştirir."""
    global _active_thinking
    with _state_lock:
        _active_thinking = bool(enabled)


# ── Sesli Asistan — kalıcı aç/kapa switch'i (RVOICE-3 §5.9) ─────────────────
# Varsayılanı `.env`'deki VOICE_ENABLED belirler (main.py startup'ta set edilir);
# `POST /remote/api/voice/enabled` ile değiştirilince user_settings'e
# ("voice_enabled" key) kalıcı yazılır ve restart sonrası geri yüklenir.
_voice_runtime_enabled: bool = True


def get_voice_runtime_enabled() -> bool:
    """Voice asistanı şu an aktif mi (kalıcı runtime switch)?"""
    with _state_lock:
        return _voice_runtime_enabled


def set_voice_runtime_enabled(enabled: bool) -> None:
    """Voice runtime switch'ini global olarak değiştirir."""
    global _voice_runtime_enabled
    with _state_lock:
        _voice_runtime_enabled = bool(enabled)


# ── Sesli Asistan — pasif mod (RVOICE-3 §5.4) ───────────────────────────────
# Açıkken proaktif seslendirmenin tamamı susturulur (tüketici: RVOICE-7);
# mikrofon/duplex etkilenmez, yalnızca kullanıcı konuşunca cevap verilir.
# Tek kullanıcılı sistemde aynı anda tek voice oturumu olur — global tutulur.
_voice_passive_mode: bool = False


def get_voice_passive_mode() -> bool:
    """Pasif mod açık mı (proaktif seslendirme susturulmalı mı)?"""
    with _state_lock:
        return _voice_passive_mode


def set_voice_passive_mode(enabled: bool) -> None:
    """Pasif mod toggle'ını global olarak değiştirir (`/remote/voice/ws` `passive` kontrolü)."""
    global _voice_passive_mode
    with _state_lock:
        _voice_passive_mode = bool(enabled)


# ── Sesli Asistan — "sormadan paralel başlat" (RVOICE-5 §5.6) ───────────────
# Kapalıyken (varsayılan): iş sürerken yeni bir görev sözü gelirse önce sesli
# teyit istenir ("Şu an X sürüyor — bunu paralel başlatayım mı?"). Açıkken bu
# teyit atlanır, görev doğrudan kendi paralel `web_voice_*` oturumunda başlar.
# `voice_runtime_enabled` deseniyle simetrik: `.env`'de varsayılan yok (her
# zaman False başlar), `POST /remote/api/voice/auto_parallel` ile değiştirilince
# user_settings'e ("voice_auto_parallel" key) kalıcı yazılır (bkz. main.py startup).
_voice_auto_parallel: bool = False


def get_voice_auto_parallel_enabled() -> bool:
    """"Sormadan paralel başlat" ayarı açık mı?"""
    with _state_lock:
        return _voice_auto_parallel


def set_voice_auto_parallel_enabled(enabled: bool) -> None:
    """"Sormadan paralel başlat" ayarını global olarak değiştirir."""
    global _voice_auto_parallel
    with _state_lock:
        _voice_auto_parallel = bool(enabled)


# Bridge son durum bildirimleri: { number: {"text": str, "ts": float} }
_last_status: dict[str, dict] = {}

_STATUS_TTL        = 1800.0   # 30 dakika — tamamlanmayan işlemleri temizle
_STATUS_CLEANUP_IV = 300.0    # 5 dakikada bir lazy temizlik
_last_cleanup: float = 0.0


def _maybe_evict(now: float) -> None:
    """TTL süresi geçmiş durum kayıtlarını temizle. _state_lock tutularak çağrılmalı."""
    global _last_cleanup
    if now - _last_cleanup < _STATUS_CLEANUP_IV:
        return
    stale = [k for k, v in _last_status.items() if now - v["ts"] > _STATUS_TTL]
    for k in stale:
        del _last_status[k]
    _last_cleanup = now


def record_status(number: str, text: str) -> None:
    """⚙️ ile başlayan bildirimleri kaydet, ✅/❌ ile temizle."""
    now = time.time()
    with _state_lock:
        _maybe_evict(now)
        if text.startswith("⚙️"):
            _last_status[number] = {"text": text, "ts": now}
        elif text.startswith(("✅", "❌")):
            _last_status.pop(number, None)


def get_last_status(number: str) -> dict | None:
    with _state_lock:
        return _last_status.get(number)


# ── Scan iptali ──────────────────────────────────────────────────────────────
# True → devam eden scan chunk döngüsü en kısa sürede durmalı.
# AllScansRunner başlarken clear_scan_cancel() çağırır (stale flag temizliği).
_scan_cancel_requested: bool = False


def request_scan_cancel() -> None:
    """Aktif scan'in iptalini iste; bir sonraki chunk kontrolünde durur."""
    global _scan_cancel_requested
    with _state_lock:
        _scan_cancel_requested = True


def clear_scan_cancel() -> None:
    """İptal flag'ini sıfırla; yeni bir scan başlamadan önce çağrılmalı."""
    global _scan_cancel_requested
    with _state_lock:
        _scan_cancel_requested = False


def is_scan_cancel_requested() -> bool:
    """İptal flag'i set edilmişse True döner."""
    with _state_lock:
        return _scan_cancel_requested


# ── Scan çalışma kilidi ──────────────────────────────────────────────────────
# True → bir scan background task'i şu an aktif; yeni scan başlatılamaz.
# Backlog executor bu flag'i okumaz/yazmaz — sadece scan'ler kilitler.
_scan_running: bool = False


def set_scan_running(value: bool) -> None:
    """Scan çalışma bayrağını değiştir (True = aktif, False = boşta)."""
    global _scan_running
    with _state_lock:
        _scan_running = value


def is_scan_running() -> bool:
    """Halihazırda bir scan çalışıyor mu?"""
    with _state_lock:
        return _scan_running


# ── Aktif scan run_id takibi ─────────────────────────────────────────────────
# AllScansRunner ve dış komutların (pause/resume) aktif run_id'yi bilmesi için.
_active_scan_run_id: str | None = None


def set_active_scan_run_id(run_id: str | None) -> None:
    """Aktif scan run_id'sini kaydet (scan başlarken set, bitince None)."""
    global _active_scan_run_id
    with _state_lock:
        _active_scan_run_id = run_id


def get_active_scan_run_id() -> str | None:
    """Şu an çalışan scan'in run_id'sini döndürür; yoksa None."""
    with _state_lock:
        return _active_scan_run_id


# ── Global scan duraklatma ───────────────────────────────────────────────────
# AllScansRunner scan_type döngüsü başında kontrol eder.
# ScannerAgent/ReviewerAgent için per-run_id pause: ScanPauseStore kullanır.
_scan_pause_requested: bool = False


def request_scan_pause() -> None:
    """Aktif scan'i durdur (global flag + aktif run_id'nin dosya state'i)."""
    global _scan_pause_requested
    from ..features.scan_pipeline.scan_pause_store import ScanPauseStore  # noqa: PLC0415
    with _state_lock:
        _scan_pause_requested = True
        run_id = _active_scan_run_id
    if run_id:
        ScanPauseStore.request_pause(run_id)


def request_scan_resume() -> None:
    """Duraklatılmış scan'i devam ettir (global flag + aktif run_id'nin dosya state'i)."""
    global _scan_pause_requested
    from ..features.scan_pipeline.scan_pause_store import ScanPauseStore  # noqa: PLC0415
    with _state_lock:
        _scan_pause_requested = False
        run_id = _active_scan_run_id
    if run_id:
        ScanPauseStore.request_resume(run_id)


def clear_scan_pause() -> None:
    """Global pause flag'ini sıfırla; yeni bir scan başlamadan önce çağrılmalı."""
    global _scan_pause_requested
    with _state_lock:
        _scan_pause_requested = False


def is_scan_pause_requested() -> bool:
    """Global pause flag'i set edilmişse True döner."""
    with _state_lock:
        return _scan_pause_requested


# ── Backlog executor iptali (proje bazlı) ────────────────────────────────────
# CONC-PROJ-1: Eskiden tek global bool'du — tek bir projenin iptali tüm
# projelerin executor'unu durduruyordu. Artık proje_id → bool map'i; her
# projenin iptal durumu birbirinden bağımsız. BacklogExecutorAgent.run()
# başlangıcında ilgili proje için clear_backlog_cancel(project_id) çağırır.
_backlog_cancel_requested: dict[str, bool] = {}


def request_backlog_cancel(project_id: str) -> None:
    """Belirtilen projenin aktif backlog executor'ının iptalini iste."""
    global _backlog_cancel_requested
    with _state_lock:
        _backlog_cancel_requested[project_id] = True


def clear_backlog_cancel(project_id: str) -> None:
    """Belirtilen projenin iptal flag'ini sıfırla; yeni bir executor başlamadan önce çağrılmalı."""
    global _backlog_cancel_requested
    with _state_lock:
        _backlog_cancel_requested[project_id] = False


def is_backlog_cancel_requested(project_id: str) -> bool:
    """Belirtilen projenin backlog executor iptal flag'i set edilmişse True döner."""
    with _state_lock:
        return _backlog_cancel_requested.get(project_id, False)


# ── Backlog executor kuyruk sayacı (proje bazlı) ─────────────────────────────
# CONC-PROJ-1: proje_id → aktif+bekleyen run sayısı. Aynı proje için "Tümü"
# akışında 3 ayrı POST geldiğinde o projenin sayacı 3 olur; farklı bir proje
# için gelen run kendi sayacında ayrı ilerler — projeler birbirini bloklamaz.
# is_first kararı, aynı proje kuyruğuna giren ilk run'ın cancel flag'ini
# temizleme yetkisi olduğunu söyler — sonradan gelen kuyruklananlar (aynı
# projede counter > 1 iken enter olanlar) cancel state'ini paylaşır.
_active_backlog_runs: dict[str, int] = {}


def enter_backlog_run(project_id: str) -> bool:
    """Projenin kuyruğuna yeni bir backlog run kaydet; bu run, kuyruğa giren ilk mi?

    Returns:
        True → bu projenin kuyruğu şu ana kadar boştu; bu run
        ``clear_backlog_cancel(project_id)`` çağırma yetkisine sahiptir (taze başlangıç).
        False → bu run aynı projenin kuyruğuna bağlı; önceki cancel state'i miras alır.
    """
    global _active_backlog_runs
    with _state_lock:
        current = _active_backlog_runs.get(project_id, 0)
        was_empty = (current == 0)
        _active_backlog_runs[project_id] = current + 1
        return was_empty


def exit_backlog_run(project_id: str) -> None:
    """run() exit'inde projenin kuyruk sayacını azalt."""
    global _active_backlog_runs
    with _state_lock:
        current = _active_backlog_runs.get(project_id, 0)
        if current > 0:
            _active_backlog_runs[project_id] = current - 1


def get_backlog_queue_size(project_id: str) -> int:
    """Belirtilen projenin aktif + bekleyen backlog run sayısı (0 → idle)."""
    with _state_lock:
        return _active_backlog_runs.get(project_id, 0)


def get_active_backlog_project_ids() -> list[str]:
    """Şu an kuyruğu boş olmayan (aktif veya bekleyen run'ı olan) proje ID'lerini döndürür."""
    with _state_lock:
        return [pid for pid, n in _active_backlog_runs.items() if n > 0]


# ── Remote CC job iptal işareti — queued→cancelled yarışı (RCC-JOBCANCEL-1) ──
# `POST /remote-cc/jobs/{id}/cancel` bir job'ı DB'de `queued`dan `cancelled`a
# atomik çevirdiğinde (`remote_cc_job_repo.remote_cc_job_cancel_if_queued`)
# aynı job_id burada da işaretlenir. Arka plan görevi (`_execute_chat_job` /
# `_run_backlog_job`) `running`a geçmeden HEMEN önce burayı bir kez tüketir —
# DB'yi tekrar okumadan, ucuz bir bellek-içi kontrolle "ben zaten iptal
# edildim, Bridge'e/BacklogExecutor'a hiç gitme" der. DB round-trip'inin
# tersine, mevcut `_run_chat_job`/`_run_backlog_job` testlerinin
# `remote_cc_job_get`'i mock'lamasını gerektirmez.
# `consume_...` tüketilince kaydı siler — set, aynı anda bekleyen az sayıda
# job_id'nin ötesine büyümez (agent_run gibi diğer process-ömürlü küçük
# registry'lerle aynı gerekçe).
_cancelled_queued_jobs: set[str] = set()


def mark_remote_cc_job_cancelled(job_id: str) -> None:
    """Job_id'yi "queued iken iptal edildi" olarak işaretle (cancel endpoint çağırır)."""
    global _cancelled_queued_jobs
    with _state_lock:
        _cancelled_queued_jobs.add(job_id)


def consume_remote_cc_job_cancel(job_id: str) -> bool:
    """Job_id işaretliyse True döner ve işareti temizler (tek seferlik tüketim)."""
    global _cancelled_queued_jobs
    with _state_lock:
        if job_id in _cancelled_queued_jobs:
            _cancelled_queued_jobs.discard(job_id)
            return True
        return False


# ── Aktif bridge sorguları (RVOICE-15) ───────────────────────────────────────
# RVOICE-4'te not edilen boşluk: `agent_run_repo.agent_run_list_active()` yalnızca
# scanner/reviewer/backlog_executor run'larını görür — genel sohbet turn'lerinin
# (WhatsApp/Telegram/web chat, sesli görevler dahil) kendisi için ayrı bir
# in-memory registry yoktu. Burada session_id → {sender, text, project_id,
# started_at} tutulur; `routers/_bridge_client.py::forward()` her Bridge `/query`
# çağrısı başında kaydeder, `finally` bloğunda (başarı/hata farketmeksizin) siler.
_active_bridge_queries: dict[str, dict[str, Any]] = {}


def register_bridge_query(
    session_id: str, sender: str, text: str, project_id: str | None = None
) -> None:
    """Bir Bridge sorgusu başladığında kaydet (forward() başında çağrılır)."""
    global _active_bridge_queries
    with _state_lock:
        _active_bridge_queries[session_id] = {
            "sender": sender,
            "text": text,
            "project_id": project_id,
            "started_at": time.time(),
        }


def finish_bridge_query(session_id: str) -> None:
    """Bridge sorgusu bitince kaydı sil (forward() finally bloğunda çağrılır)."""
    global _active_bridge_queries
    with _state_lock:
        _active_bridge_queries.pop(session_id, None)


def get_active_bridge_queries() -> list[dict[str, Any]]:
    """Şu an devam eden tüm Bridge sorgularını (session_id dahil) döndürür."""
    with _state_lock:
        return [dict(v, session_id=k) for k, v in _active_bridge_queries.items()]


# ── Public gate (kill-switch) ────────────────────────────────────────────────
# REMOTE-CF-4: `/remote/*` varsayılan KAPALI. Yalnızca `/public-on` komutuyla
# (Perm.OWNER_TOTP) açılır; `/public-off` veya 60 dk activity-idle-timeout ile
# kapanır. DB'ye (settings_repo) yazılan son durum yalnızca denetim amaçlıdır —
# restart sonrası bu değer GERİ YÜKLENMEZ, kapı her zaman kapalı başlar
# (bkz. main.py lifespan).
#
# REMOTE-CF-5: Pencere kapanmadan PUBLIC_GATE_WARNING_LEAD_SECONDS önce owner'a
# uyarı gönderilir; `/public-extend` ile +60 dk uzatılabilir (maks.
# PUBLIC_GATE_MAX_EXTENDS kez, sunucu tarafında sayılır). Limit dolunca yeniden
# `/public-on` gerekir — sayaç yalnızca gate açılışında/kapanışında sıfırlanır.
PUBLIC_GATE_IDLE_TIMEOUT_SECONDS = 3600   # 60 dk
PUBLIC_GATE_WARNING_LEAD_SECONDS = 300    # 5 dk
PUBLIC_GATE_MAX_EXTENDS = 3

_public_gate_open: bool = False
_public_gate_last_activity: float = 0.0
_public_gate_extend_count: int = 0
_public_gate_warning_sent: bool = False
# ws → kind ("chat" | "terminal") — REMOTE-CF-6: WebMessenger yalnızca "chat"
# soketlerine chat payload'ı (text/buttons/list) push etmeli; terminal soketi
# yalnızca kendi {"type":"output"|"totp_required"|"totp_result"} protokolünü
# bekler (bkz. EXECUTORS_COMMENTS.md REMOTE-6 notu — önceden ayrım yoktu).
_active_remote_sockets: dict[Any, str] = {}

# RWEB-UI-1: ws → session_id ("web_<hex>"), yalnızca kind="chat" soketleri için
# doldurulur. Birden fazla sekme/soket AYNI ANDA açıkken WebMessenger._deliver()
# yanıtı yalnızca ilgili session_id'nin soketine iletebilsin diye eklendi —
# önceden get_active_remote_sockets("chat") TÜM sekmelere broadcast ediyordu.
_remote_socket_session_id: dict[Any, str] = {}


def is_public_gate_open() -> bool:
    """Public remote erişim kapısı şu an açık mı?"""
    with _state_lock:
        return _public_gate_open


def set_public_gate_open(value: bool) -> None:
    """Kapı durumunu değiştirir; açılışta activity zamanlayıcısını ve uzatma/uyarı state'ini sıfırlar."""
    global _public_gate_open, _public_gate_last_activity, _public_gate_extend_count, _public_gate_warning_sent
    with _state_lock:
        _public_gate_open = value
        _public_gate_last_activity = time.time() if value else 0.0
        _public_gate_extend_count = 0
        _public_gate_warning_sent = False


def touch_public_gate_activity() -> None:
    """Kapı açıkken her `/remote/*` isteğinde çağrılır — idle-timeout sayacını ve uyarı flag'ini sıfırlar."""
    global _public_gate_last_activity, _public_gate_warning_sent
    with _state_lock:
        if _public_gate_open:
            _public_gate_last_activity = time.time()
            _public_gate_warning_sent = False


def get_public_gate_idle_seconds() -> float:
    """Kapı açıldığından/son aktiviteden bu yana geçen saniye; kapalıysa 0.0."""
    with _state_lock:
        if not _public_gate_open:
            return 0.0
        return time.time() - _public_gate_last_activity


def get_public_gate_remaining_seconds() -> float:
    """Idle-timeout'a kalan saniye — TOUCH'TAN ÖNCE okunmalı (nötr banner için).

    `public_gate_guard` çağrısında touch_public_gate_activity()'den önce
    hesaplanıp döndürülür; aksi halde her istek kendi süresini sıfırlayıp
    her zaman "tam pencere" raporlar.
    """
    with _state_lock:
        if not _public_gate_open:
            return 0.0
        idle = time.time() - _public_gate_last_activity
        return max(0.0, PUBLIC_GATE_IDLE_TIMEOUT_SECONDS - idle)


def is_public_gate_warning_sent() -> bool:
    """5 dk kala owner'a uyarı gönderildi mi? (aynı yaklaşma döngüsünde tekrar göndermemek için)."""
    with _state_lock:
        return _public_gate_warning_sent


def mark_public_gate_warning_sent() -> None:
    """Uyarı gönderildi olarak işaretle — bir sonraki activity/extend'e kadar tekrar gönderilmez."""
    global _public_gate_warning_sent
    with _state_lock:
        _public_gate_warning_sent = True


def get_public_gate_extend_count() -> int:
    """Şu anki gate-open oturumunda kaç kez `/public-extend` kullanıldığını döndürür."""
    with _state_lock:
        return _public_gate_extend_count


def extend_public_gate() -> bool:
    """`/public-extend` — kapı açıksa ve limit dolmadıysa idle sayacını sıfırlar (+60 dk).

    Returns:
        True → uzatma uygulandı. False → kapı kapalı ya da PUBLIC_GATE_MAX_EXTENDS
        limitine ulaşıldı (yeniden `/public-on` gerekir).
    """
    global _public_gate_last_activity, _public_gate_extend_count, _public_gate_warning_sent
    with _state_lock:
        if not _public_gate_open:
            return False
        if _public_gate_extend_count >= PUBLIC_GATE_MAX_EXTENDS:
            return False
        _public_gate_extend_count += 1
        _public_gate_last_activity = time.time()
        _public_gate_warning_sent = False
        return True


def register_remote_socket(ws: Any, kind: str, session_id: str | None = None) -> None:
    """Aktif bir `/remote/ws`|`/remote/terminal` bağlantısını kayda al.

    `kind` ∈ {"chat", "terminal"} — gate kapanınca hepsi force-disconnect
    edilir (`pop_active_remote_sockets`), ama `WebMessenger` yalnızca "chat"
    soketlerine push eder (`get_active_remote_sockets("chat")`).

    `session_id` (RWEB-UI-1): yalnızca `kind="chat"` için anlamlıdır — hangi
    sekmenin/sohbetin bu soketle temsil edildiğini kaydeder, `WebMessenger`
    yanıtı yalnızca aynı `session_id`'ye sahip soket(ler)e iletebilsin diye.
    """
    with _state_lock:
        _active_remote_sockets[ws] = kind
        if session_id is not None:
            _remote_socket_session_id[ws] = session_id


def unregister_remote_socket(ws: Any) -> None:
    """Bağlantı kendiliğinden kapandığında kayıttan çıkar."""
    with _state_lock:
        _active_remote_sockets.pop(ws, None)
        _remote_socket_session_id.pop(ws, None)


def pop_active_remote_sockets() -> list[Any]:
    """Tüm aktif remote bağlantılarını (chat+terminal) döndürüp kaydı temizler (force-disconnect akışı için)."""
    with _state_lock:
        sockets = list(_active_remote_sockets.keys())
        _active_remote_sockets.clear()
        return sockets


def pop_active_remote_sockets_by_kind(kind: str) -> list[Any]:
    """Yalnızca belirtilen `kind`'a ait aktif bağlantıları döndürüp kayıttan çıkarır.

    `pop_active_remote_sockets()`'ın aksine diğer kind'ları (chat/terminal/
    notification) etkilemez — voice kill-switch (RVOICE-3 §5.9) yalnızca
    `/remote/voice/ws` bağlantılarını zorla kapatabilsin diye eklendi.
    """
    with _state_lock:
        matching = [ws for ws, k in _active_remote_sockets.items() if k == kind]
        for ws in matching:
            del _active_remote_sockets[ws]
        return matching


def get_active_remote_sockets(kind: str) -> list[Any]:
    """Belirtilen `kind` ("chat"|"terminal") için aktif bağlantıların SALT-OKUNUR kopyasını döndürür.

    REMOTE-5/REMOTE-CF-6: `WebMessenger` bu fonksiyonla mesaj push edeceği
    soketleri okur; `pop_active_remote_sockets()`'ın aksine kaydı temizlemez.
    """
    with _state_lock:
        return [ws for ws, k in _active_remote_sockets.items() if k == kind]


def get_chat_sockets_for_session(session_id: str) -> list[Any]:
    """RWEB-UI-1: yalnızca verilen `session_id`'ye kayıtlı "chat" soketlerini döndürür.

    `WebMessenger._deliver()` hedef `session_id` biliniyorsa bunu kullanır —
    böylece yanıt yalnızca ilgili sekmeye gider, açık diğer sekmelere değil.
    """
    with _state_lock:
        return [
            ws for ws, k in _active_remote_sockets.items()
            if k == "chat" and _remote_socket_session_id.get(ws) == session_id
        ]


# ── Remote login — Telegram onay bekleyen giriş istekleri (REMOTE-CF-6) ──────
# Parola+TOTP doğru geçtikten sonra, `/remote/login` isteği (async, aynı
# process içinde) owner'ın Telegram'dan Evet/Hayır demesini bekler. Bekleme
# `asyncio.Event` ile yapılır — request handler `event.wait()` üzerinde
# bloklanır, Telegram callback_query handler'ı (farklı bir request/coroutine)
# `resolve_login_approval()` ile event'i tetikler. `threading.Lock` burada da
# yeterli: dict mutasyonu kısa ve atomik: `asyncio.Event` nesnesinin kendisi
# ayrı bir senkronizasyon primitifi, lock sadece dict erişimini korur.
class _PendingLoginApproval:
    __slots__ = ("event", "approved", "ip", "user_agent", "created_at")

    def __init__(self, ip: str, user_agent: str) -> None:
        import asyncio
        self.event = asyncio.Event()
        self.approved: bool | None = None
        self.ip = ip
        self.user_agent = user_agent
        self.created_at = time.time()


_pending_login_approvals: dict[str, _PendingLoginApproval] = {}


def create_pending_login_approval(ip: str, user_agent: str) -> str:
    """Yeni bir onay-bekleyen giriş kaydı oluşturur, kısa bir pending-id döner.

    Telegram `callback_data` 64 byte sınırlıdır (`login_ok:`/`login_no:` +
    bu id ≤ 64 byte kalmalı) — 8 hex karakter yeterli entropi + kısalık.
    """
    import secrets
    pid = secrets.token_hex(4)
    with _state_lock:
        _pending_login_approvals[pid] = _PendingLoginApproval(ip, user_agent)
    return pid


def get_pending_login_approval(pid: str) -> _PendingLoginApproval | None:
    with _state_lock:
        return _pending_login_approvals.get(pid)


def resolve_login_approval(pid: str, approved: bool) -> bool:
    """Telegram buton callback'i tarafından çağrılır — bekleyen isteği uyandırır.

    Kayıt bulunamazsa (zaten timeout ile temizlenmiş) False döner, no-op.
    """
    with _state_lock:
        pending = _pending_login_approvals.get(pid)
    if pending is None:
        return False
    pending.approved = approved
    pending.event.set()
    return True


def pop_pending_login_approval(pid: str) -> None:
    """`/remote/login` handler'ı `finally` bloğunda çağırır — bellek sızıntısını önler."""
    with _state_lock:
        _pending_login_approvals.pop(pid, None)


# ── Araç onayı — bekleyen izin isteğinin Bridge session_id'si (BUG-RTE-2) ────
# Bridge, `/internal/send_permission_prompt` çağrısında izin isteğinin ait olduğu
# Bridge session_id'sini bildirir; kullanıcı butona bastığında ise dispatcher
# yalnızca `perm_a:<tool_use_id>` payload'ını görür. session_id'yi o anki session
# state'inden yeniden TÜRETMEK yanlıştır: web chat / sesli görev kanallarının
# session_id'si ("web_*") bir contextvar'da yaşar ve buton yanıtı BAŞKA bir istek
# bağlamında (Telegram/WhatsApp webhook) işlendiği için o contextvar boştur →
# "main" türetilir → Bridge `/permission_response` 404 döner → onay Bridge'e hiç
# ulaşmaz, araç izin zaman aşımıyla otomatik reddedilir. Bu yüzden istek
# gönderilirken session_id burada saklanır ve buton yanıtında geri okunur.
_MAX_PENDING_PERMISSIONS = 32
_pending_permission_sessions: OrderedDict[str, str] = OrderedDict()


def register_permission_request(request_id: str, session_id: str) -> None:
    """İzin isteğini (tool_use_id) ait olduğu Bridge session_id'si ile eşle.

    Kayıt sayısı `_MAX_PENDING_PERMISSIONS` ile sınırlıdır: kullanıcı butona hiç
    basmazsa Bridge isteği zaman aşımına düşürür ama buradaki kayıt kalır — en
    eski kayıtlar düşürülerek sınırsız büyüme engellenir.
    """
    if not request_id or not session_id:
        return
    with _state_lock:
        _pending_permission_sessions[request_id] = session_id
        _pending_permission_sessions.move_to_end(request_id)
        while len(_pending_permission_sessions) > _MAX_PENDING_PERMISSIONS:
            _pending_permission_sessions.popitem(last=False)


def pop_permission_request(request_id: str) -> str | None:
    """Kaydı tüketerek Bridge session_id'sini döner; kayıt yoksa None.

    Tek kullanımlıktır (Bridge tarafındaki `pendingApprovals` da ilk yanıtta
    silinir) — aynı butona ikinci kez basılması kayıt bulamaz ve çağıran taraf
    "izin isteği artık geçerli değil" yolunu izler.
    """
    with _state_lock:
        return _pending_permission_sessions.pop(request_id, None)


# ── Web chat kanalı — context-local session_id + messenger yönlendirme ──────
# REMOTE-CF-6/Part C: `/remote/ws` üzerinden işlenen bir mesajın (1) yanıtının
# `get_messenger()` üzerinden Telegram'a değil web soketine gitmesi, (2) Bridge
# `session_id`'sinin Telegram'ın `main` oturumundan bağımsız web-özel bir
# session_id kullanması gerekir. İkisi de AYNI contextvar ile çözülür — web
# kanalı işlenirken bu değer o web oturumunun session_id'sine ("web_<hex>")
# set edilir; None ise Telegram/WhatsApp'ın normal davranışı değişmeden sürer.
# contextvars task-local'dır — eşzamanlı Telegram isteklerini etkilemez.
_web_session_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_web_session_ctx", default=None,
)


def get_active_web_session_id() -> str | None:
    """Şu an işlenmekte olan mesaj web kanalından mı geliyor — geliyorsa session_id'sini döner."""
    return _web_session_ctx.get()


@contextmanager
def web_channel_context(session_id: str) -> Generator[None]:
    """`/remote/ws` mesaj işleme sırasında `get_messenger()`'ı web soketine ve
    Bridge `session_id`'sini `session_id`'ye yönlendirir. Kullanım:

        with web_channel_context("web_abc123"):
            await _dispatcher.handle_common_message(...)
    """
    token = _web_session_ctx.set(session_id)
    try:
        yield
    finally:
        _web_session_ctx.reset(token)


# ── Sesli görev proje bağlamı — çoklu proje (RVOICE-10) ──────────────────────
# `web_channel_context` ile SİMETRİK ama farklı amaç: o hangi soket/session_id'ye
# yanıt gideceğini taşır, bu contextvar ise hangi proje dizininin Bridge'e
# EXPLICIT olarak bildirileceğini taşır. `features/voice/project_context.py`
# sözdeki proje adını çözer; `routers/remote/_voice.py::_start_voice_task` her
# paralel görevi kendi contextvar kopyasıyla başlatır (asyncio.create_task()
# ebeveyn context'i kopyalar — iki paralel sesli görev birbirinin proje
# bağlamını GÖRMEZ). `routers/_bridge_client.py::_forward_to_main_bridge` bu
# değer set edilmişse global `data/active_context.json` fallback'ini atlayıp
# doğrudan bu proje yolunu gönderir — paralel farklı-proje görevlerinde çapraz
# bağlam sızmasının önlenmesi bu contextvar'ın TEK amacıdır.
_voice_task_project_ctx: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "_voice_task_project_ctx", default=None,
)


def get_active_voice_task_project() -> dict | None:
    """Şu an işlenmekte olan sesli görev açıkça bir projeye mi bağlı — bağlıysa
    `{"id":..., "name":..., "path":...}` döner, değilse `None`."""
    return _voice_task_project_ctx.get()


@contextmanager
def voice_task_project_context(project: dict | None) -> Generator[None]:
    """Sesli görev bir projeye bağlıysa Bridge forward'ı bu bağlamı
    `data/active_context.json` yerine kullanır. Kullanım:

        with voice_task_project_context({"id": "x", "name": "X", "path": "/..."}):
            await _dispatcher.handle_common_message(...)

    `project=None` iken de güvenle çağrılabilir (no-op'a yakın — proje-özel
    olmayan sesli görevler eski davranışa, global active_context.json
    fallback'ine, düşer).
    """
    token = _voice_task_project_ctx.set(project)
    try:
        yield
    finally:
        _voice_task_project_ctx.reset(token)


# ── RWEB-TERM-2: PTY terminal oturumu açma TOTP-once bayrağı ─────────────────
# `POST /remote/api/terminals` ilk çağrıda TOTP ister; doğrulanınca bu
# remote-session (cookie'den çözülen session_id) için bir daha sorulmaz.
# In-memory, process ömrüyle sınırlı (servis restart'ında zaten tüm PTY
# oturumları da ölüyor — kullanıcı kararı, bkz. research/remote_web_app_plani).
_terminal_totp_verified_sessions: set[str] = set()


def mark_terminal_totp_verified(session_id: str) -> None:
    """Remote session'ı PTY terminal açma TOTP'sini bir kez doğrulamış olarak işaretler."""
    _terminal_totp_verified_sessions.add(session_id)


def is_terminal_totp_verified(session_id: str) -> bool:
    """Bu remote session daha önce PTY terminal açma TOTP'sini doğrulamış mı?"""
    return session_id in _terminal_totp_verified_sessions


# ── GITGATE-4: git.example.invalid aç/kapat kapısı ─────────────────────────────
# Varsayılan kapalı; fail-closed (public_gate ile aynı felsefe — restart
# sonrası her zaman kapalı başlar, kalıcı tutulmaz). Zaman pencereli
# otomatik kapanış YOK (kullanıcı kararı, GITGATE-USER-3): yalnızca
# /git-on ve /git-off ile manuel açılıp kapanır.
_git_gate_open: bool = False


def is_git_gate_open() -> bool:
    """git.example.invalid proxy kapısı açık mı?"""
    with _state_lock:
        return _git_gate_open


def set_git_gate_open(value: bool) -> None:
    """git.example.invalid proxy kapısını aç/kapat."""
    global _git_gate_open
    with _state_lock:
        _git_gate_open = value


# ── RCC-2: Remote Claude Code (/remote-cc/*) aç/kapat kapısı ────────────────
# git_gate ile aynı fail-closed felsefe (restart sonrası her zaman kapalı,
# kalıcı tutulmaz) + public_gate'in activity-idle-timeout izleme deseni
# (`remote_cc_gate_idle_minutes`, `features/remote_cc/service.py`'nin
# idle-watcher'ı tarafından kontrol edilir — bkz. o dosyanın docstring'i).
_remote_cc_gate_open: bool = False
_remote_cc_gate_last_activity: float = 0.0


def is_remote_cc_gate_open() -> bool:
    """/remote-cc/* kapısı şu an açık mı?"""
    with _state_lock:
        return _remote_cc_gate_open


def set_remote_cc_gate_open(value: bool) -> None:
    """Kapı durumunu değiştirir; açılışta activity zamanlayıcısını sıfırlar."""
    global _remote_cc_gate_open, _remote_cc_gate_last_activity
    with _state_lock:
        _remote_cc_gate_open = value
        _remote_cc_gate_last_activity = time.time() if value else 0.0


def touch_remote_cc_gate_activity() -> None:
    """Kapı açıkken her `/remote-cc/*` isteğinde çağrılır — idle-timeout sayacını sıfırlar."""
    global _remote_cc_gate_last_activity
    with _state_lock:
        if _remote_cc_gate_open:
            _remote_cc_gate_last_activity = time.time()


def get_remote_cc_gate_idle_seconds() -> float:
    """Kapı açıldığından/son aktiviteden bu yana geçen saniye; kapalıysa 0.0."""
    with _state_lock:
        if not _remote_cc_gate_open:
            return 0.0
        return time.time() - _remote_cc_gate_last_activity
