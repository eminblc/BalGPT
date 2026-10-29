"""Paylaşılan çalışma zamanı state'i (SRP).

Router dosyalarında modül düzeyinde dict tanımlanmaz.
Tüm paylaşılan state buradan erişilir.

AUDIT-024: dosya 889 satıra ulaşmıştı ve birbirinden bağımsız beş sorumluluk
(public kapı + soket kaydı, remote-cc kapısı + cancelled-job seti, backlog
iptal bayrağı + kuyruk sayacı, login onayı) tek `_state_lock` altında
duruyordu. Bunlar `guards/state/` altında kendi kilidine sahip dört sınıfa
ayrıldı (`PublicGateState`, `RemoteCcGateState`, `BacklogRunState`,
`LoginApprovalState`); bu modül onların singleton'larına delege eden ince
fonksiyonları eski adlarıyla dışa aktarmaya devam eder — çağıranlar değişmez.
Geri kalan state (uygulama kilidi, aktif model/effort/thinking, voice
switch'leri, scan bayrakları, bridge sorguları, izin istekleri, context-local
kayıtlar, git gate) burada ve `_state_lock` altında kalır.
"""
from __future__ import annotations

import contextvars
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Generator

from .state import (
    PUBLIC_GATE_IDLE_TIMEOUT_SECONDS,
    PUBLIC_GATE_MAX_EXTENDS,
    PUBLIC_GATE_WARNING_LEAD_SECONDS,
    PendingLoginApproval,
    backlog_run_state,
    login_approval_state,
    public_gate_state,
    remote_cc_gate_state,
)

# AUDIT-024 geriye dönük uyumluluk: state sınıflara taşındı, ama eski modül
# düzeyindeki adlar da dışa aktarılmaya devam ediyor. Aşağıdakiler CANLI
# nesnelerdir (kopya değil) — `.clear()` gerçekten ilgili sınıfın state'ini
# sıfırlar; mevcut testler bu seam'i kullanıyor.
_backlog_cancel_requested = backlog_run_state.cancel_flags
_active_backlog_runs      = backlog_run_state.run_counters
_cancelled_queued_jobs    = remote_cc_gate_state.cancelled_jobs
_pending_login_approvals  = login_approval_state.pending
_PendingLoginApproval     = PendingLoginApproval

# Bu modülde KALAN state mutasyonlarını korumak için tek bir threading.Lock.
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
# ── Backlog executor iptali + kuyruk sayacı (proje bazlı) ───────────────────
# AUDIT-024: state ve kilit `guards/state/backlog_runs.py::BacklogRunState`
# içine taşındı; buradaki fonksiyonlar singleton'a delege eden ince kabuklardır.
def request_backlog_cancel(project_id: str) -> None:
    """Belirtilen projenin aktif backlog executor'ının iptalini iste."""
    backlog_run_state.request_cancel(project_id)


def clear_backlog_cancel(project_id: str) -> None:
    """Belirtilen projenin iptal flag'ini sıfırla; yeni bir executor başlamadan önce çağrılmalı."""
    backlog_run_state.clear_cancel(project_id)


def is_backlog_cancel_requested(project_id: str) -> bool:
    """Belirtilen projenin backlog executor iptal flag'i set edilmişse True döner."""
    return backlog_run_state.is_cancel_requested(project_id)


def request_backlog_force_cancel(project_id: str) -> None:
    """EXEC-FORCE-CANCEL-1: zorla iptal (normal iptal bayrağını da kaldırır)."""
    backlog_run_state.request_force_cancel(project_id)


def is_backlog_force_cancel_requested(project_id: str) -> bool:
    """Zorla iptal istendiyse True — kesilen madde başarısız deneme sayılmaz, ağaçlar korunur."""
    return backlog_run_state.is_force_cancel_requested(project_id)


def register_backlog_task(project_id: str, task: object) -> None:
    backlog_run_state.register_task(project_id, task)


def unregister_backlog_task(project_id: str, task: object) -> None:
    backlog_run_state.unregister_task(project_id, task)


def backlog_tasks(project_id: str) -> list:
    """Projenin koşan (ve kuyrukta bekleyen) `run()` görevleri."""
    return backlog_run_state.tasks(project_id)


def enter_backlog_run(project_id: str) -> bool:
    """Projenin kuyruğuna yeni bir backlog run kaydet; bu run, kuyruğa giren ilk mi?"""
    return backlog_run_state.enter_run(project_id)


def exit_backlog_run(project_id: str) -> None:
    """run() exit'inde projenin kuyruk sayacını azalt."""
    backlog_run_state.exit_run(project_id)


def get_backlog_queue_size(project_id: str) -> int:
    """Belirtilen projenin aktif + bekleyen backlog run sayısı (0 → idle)."""
    return backlog_run_state.queue_size(project_id)


def get_active_backlog_project_ids() -> list[str]:
    """Şu an kuyruğu boş olmayan (aktif veya bekleyen run'ı olan) proje ID'lerini döndürür."""
    return backlog_run_state.active_project_ids()


# ── Remote CC job iptal işareti — queued→cancelled yarışı (RCC-JOBCANCEL-1) ──
# AUDIT-024: `guards/state/remote_cc_gate.py::RemoteCcGateState` içine taşındı.
def mark_remote_cc_job_cancelled(job_id: str) -> None:
    """Job_id'yi "queued iken iptal edildi" olarak işaretle (cancel endpoint çağırır)."""
    remote_cc_gate_state.mark_job_cancelled(job_id)


def consume_remote_cc_job_cancel(job_id: str) -> bool:
    """Job_id işaretliyse True döner ve işareti temizler (tek seferlik tüketim)."""
    return remote_cc_gate_state.consume_job_cancel(job_id)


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
# AUDIT-024: state, kilit ve aktif soket kaydı
# `guards/state/public_gate.py::PublicGateState` içine taşındı; sabitler oradan
# yeniden dışa aktarılır (mevcut `from ...runtime_state import PUBLIC_GATE_*`
# çağrıları bozulmasın diye).
def is_public_gate_open() -> bool:
    """Public remote erişim kapısı şu an açık mı?"""
    return public_gate_state.is_open()


def set_public_gate_open(value: bool) -> None:
    """Kapı durumunu değiştirir; açılışta activity zamanlayıcısını ve uzatma/uyarı state'ini sıfırlar."""
    public_gate_state.set_open(value)


def touch_public_gate_activity() -> None:
    """Kapı açıkken her `/remote/*` isteğinde çağrılır — idle-timeout sayacını ve uyarı flag'ini sıfırlar."""
    public_gate_state.touch_activity()


def get_public_gate_idle_seconds() -> float:
    """Kapı açıldığından/son aktiviteden bu yana geçen saniye; kapalıysa 0.0."""
    return public_gate_state.idle_seconds()


def get_public_gate_remaining_seconds() -> float:
    """Idle-timeout'a kalan saniye — TOUCH'TAN ÖNCE okunmalı (nötr banner için)."""
    return public_gate_state.remaining_seconds()


def is_public_gate_warning_sent() -> bool:
    """5 dk kala owner'a uyarı gönderildi mi? (aynı yaklaşma döngüsünde tekrar göndermemek için)."""
    return public_gate_state.is_warning_sent()


def mark_public_gate_warning_sent() -> None:
    """Uyarı gönderildi olarak işaretle — bir sonraki activity/extend'e kadar tekrar gönderilmez."""
    public_gate_state.mark_warning_sent()


def get_public_gate_extend_count() -> int:
    """Şu anki gate-open oturumunda kaç kez `/public-extend` kullanıldığını döndürür."""
    return public_gate_state.extend_count()


def extend_public_gate() -> bool:
    """`/public-extend` — kapı açıksa ve limit dolmadıysa idle sayacını sıfırlar (+60 dk)."""
    return public_gate_state.extend()


def register_remote_socket(ws: Any, kind: str, session_id: str | None = None) -> None:
    """Aktif bir `/remote/ws`|`/remote/terminal` bağlantısını kayda al."""
    public_gate_state.register_socket(ws, kind, session_id)


def unregister_remote_socket(ws: Any) -> None:
    """Bağlantı kendiliğinden kapandığında kayıttan çıkar."""
    public_gate_state.unregister_socket(ws)


def pop_active_remote_sockets() -> list[Any]:
    """Tüm aktif remote bağlantılarını (chat+terminal) döndürüp kaydı temizler (force-disconnect akışı için)."""
    return public_gate_state.pop_sockets()


def pop_active_remote_sockets_by_kind(kind: str) -> list[Any]:
    """Yalnızca belirtilen `kind`'a ait aktif bağlantıları döndürüp kayıttan çıkarır."""
    return public_gate_state.pop_sockets_by_kind(kind)


def get_active_remote_sockets(kind: str) -> list[Any]:
    """Belirtilen `kind` ("chat"|"terminal") için aktif bağlantıların SALT-OKUNUR kopyasını döndürür."""
    return public_gate_state.get_sockets(kind)


def get_chat_sockets_for_session(session_id: str) -> list[Any]:
    """RWEB-UI-1: yalnızca verilen `session_id`'ye kayıtlı "chat" soketlerini döndürür."""
    return public_gate_state.get_chat_sockets_for_session(session_id)


# ── Remote login — Telegram onay bekleyen giriş istekleri (REMOTE-CF-6) ──────
# AUDIT-024: `guards/state/login_approval.py::LoginApprovalState` içine taşındı.
def create_pending_login_approval(ip: str, user_agent: str) -> str:
    """Yeni bir onay-bekleyen giriş kaydı oluşturur, kısa bir pending-id döner."""
    return login_approval_state.create(ip, user_agent)


def get_pending_login_approval(pid: str) -> PendingLoginApproval | None:
    return login_approval_state.get(pid)


def resolve_login_approval(pid: str, approved: bool) -> bool:
    """Telegram buton callback'i tarafından çağrılır — bekleyen isteği uyandırır."""
    return login_approval_state.resolve(pid, approved)


def pop_pending_login_approval(pid: str) -> None:
    """`/remote/login` handler'ı `finally` bloğunda çağırır — bellek sızıntısını önler."""
    login_approval_state.pop(pid)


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
# AUDIT-024: state ve kilit `guards/state/remote_cc_gate.py::RemoteCcGateState`
# içine taşındı (job iptal işaretleriyle birlikte, yukarıya bkz.).
def is_remote_cc_gate_open() -> bool:
    """/remote-cc/* kapısı şu an açık mı?"""
    return remote_cc_gate_state.is_open()


def set_remote_cc_gate_open(value: bool) -> None:
    """Kapı durumunu değiştirir; açılışta activity zamanlayıcısını sıfırlar."""
    remote_cc_gate_state.set_open(value)


def touch_remote_cc_gate_activity() -> None:
    """Kapı açıkken her `/remote-cc/*` isteğinde çağrılır — idle-timeout sayacını sıfırlar."""
    remote_cc_gate_state.touch_activity()


def get_remote_cc_gate_idle_seconds() -> float:
    """Kapı açıldığından/son aktiviteden bu yana geçen saniye; kapalıysa 0.0."""
    return remote_cc_gate_state.idle_seconds()

