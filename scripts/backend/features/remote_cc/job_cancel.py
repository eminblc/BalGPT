"""RemoteCcJobCancelService — `POST /remote-cc/jobs/{id}/cancel` iş mantığı (RCC-JOBCANCEL-1).

`job_service.py`'deki `RemoteCcJobService` ile aynı SRP ayrımı: sorgu/bekleme
orada, iptal burada — ayrı bir sınıf, çünkü iptal salt-okunur değil ve
job_type'a göre TAMAMEN farklı iki alt sisteme (Bridge, backlog executor)
dokunuyor.

Üç sonuç dalı (`RemoteCcJobCancelOutcome.cancel`):
  "cancelled"        → job henüz `queued` idi, DB'de atomik olarak
                        `cancelled`a çevrildi (hiçbir alt sistem hiç
                        tetiklenmedi — `remote_cc_job_cancel_if_queued`).
  "cancel_requested"  → job `running`; iptal sinyali GÖNDERİLDİ ama
                        sonucu ASENKRON: chat → Bridge FEAT-18 `/cancel`
                        (`_cancel_bridge_session`) sürecin gerçek SIGTERM'i
                        için `_execute_chat_job`'ın beklemekte olduğu
                        `_query_bridge` çağrısının dönüşünü bekler ve terminal
                        durumu KENDİSİ yazar (bkz. `routers/remote_cc/_chat.py`
                        `bridge_result.get("cancelled")` dalı); backlog_run →
                        `runtime_state.request_backlog_cancel(project_id)`
                        yalnızca bir bayrak set eder, `BacklogExecutorAgent`
                        bir sonraki item sınırında bunu görüp kalan item'ları
                        atlar (`_execute_item`), zaten koşan item'ı kesmez.
                        AYRICA: Bridge `bridge_cancel_timeout` içinde yanıt
                        vermezse (`detail="bridge_unreachable"`, AUDIT-002) —
                        sinyal gitmemiş olabilir, süreç hâlâ koşuyor olabilir,
                        çağrı idempotent olarak tekrarlanabilir.
  "already_terminal"  → job zaten done/failed/cancelled İDİ, HİÇBİR şey
                        yapılmadı (idempotent) — VEYA job_type=chat + status=
                        running iken Bridge `no_active_session` dedi (bu
                        session_id için Bridge'de aktif süreç/onay yok;
                        muhtemelen job tam bu sırada bitti). Her iki durumda
                        da `status` alanı taze bir DB okumasıyla doldurulur.

Bilinen sınır (RCC-JOBCANCEL-1): aynı `conversation_id`'ye çakışan iki `/chat`
çağrısı `_LOCK_KEY_PREFIX` session kilidinde SERİLEŞTİRİLİR (bkz. `_chat.py`
RCC-CHAT-LOCK-1) — ikinci çağrının job'ı DB'de `running` görünür ama henüz
Bridge'e hiç ulaşmamıştır (kilit bekliyor). Böyle bir job'ı iptal etmek
Bridge'e aynı session_id için `/cancel` gönderir; o an Bridge'de gerçekten
çalışan BİRİNCİ çağrının süreci varsa YANLIŞLIKLA O öldürülür. Aynı
conversation_id'ye eşzamanlı istek atmak zaten nadir/istemci hatası
sayıldığından (tek client tipik akışta kendi kendini serileştirir) bu sınır
kabul edildi, çözümü Bridge'in job_id bazlı süreç izlemesini gerektirirdi.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import httpx

from ...config import settings
from .session_naming import build_chat_session_id

logger = logging.getLogger(__name__)

_TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled"})

#: `_cancel_bridge_session`'ın "Bridge yanıt vermedi" sentinel'i (AUDIT-002) —
#: Bridge'in gerçek `reason` değerleriyle çakışmaz.
_BRIDGE_UNREACHABLE = "bridge_unreachable"

_CANCELLED = "cancelled"
_CANCEL_REQUESTED = "cancel_requested"
_ALREADY_TERMINAL = "already_terminal"


@dataclass(frozen=True)
class RemoteCcJobCancelOutcome:
    """`POST /jobs/{id}/cancel` yanıt sözleşmesinin gövdesi (job_id router'da eklenir)."""

    job_type: str
    status: str
    cancel: str  # "cancelled" | "cancel_requested" | "already_terminal"
    detail: str | None = None


async def _cancel_bridge_session(session_id: str) -> str:
    """Bridge `POST /cancel {session_id}`'i çağırır, `reason` alanını döndürür.

    Olası dönüşler: `"sigterm_sent"` | `"approval_cancelled"` |
    `"no_active_session"` (bkz. `claude-code-bridge/server.js` FEAT-18).
    AUDIT-003: `"sigterm_sent"` (eski adı `"process_killed"`) yalnızca sinyalin
    GÖNDERİLDİĞİNİ söyler — Bridge, SIGTERM'e direnen süreci grace süresi
    sonunda SIGKILL'e yükseltir; ölümün doğrulandığı yer bridge.log'daki
    `CANCEL_EXIT` satırıdır. Bu yüzden burada job hâlâ `cancel_requested`tir.
    Bridge'e ulaşılamazsa (timeout/bağlantı hatası) `_BRIDGE_UNREACHABLE`
    döner — best-effort: istisna fırlatılmaz, çağıran tarafın idempotent
    tekrar denemesi güvenlidir. Bu sentinel `"no_active_session"`den ayrıdır:
    orada Bridge "böyle bir süreç yok" DEDİ, burada Bridge hiç KONUŞMADI —
    süreç hâlâ koşuyor olabilir, bu yüzden `_cancel_chat` bunu
    `already_terminal` değil `cancel_requested` olarak raporlar (AUDIT-002).

    AUDIT-002: timeout olarak `bridge_client_timeout` (2 saat) değil
    `bridge_cancel_timeout` (varsayılan 10 sn) kullanılır — iptal sinyali
    anında yanıtlanan kısa bir çağrıdır; Bridge takılıysa istemci (rcc)
    kendi ağ timeout'una düşmeden önce buradan dönmeliyiz.
    """
    url = f"{settings.claude_bridge_url}/cancel"
    timeout = float(settings.bridge_cancel_timeout)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                url,
                headers={"X-Api-Key": settings.api_key.get_secret_value()},
                json={"session_id": session_id},
            )
            resp.raise_for_status()
            body = resp.json()
            return body.get("reason", "no_active_session")
    except Exception:  # noqa: BLE001
        logger.warning("remote_cc job_cancel: Bridge /cancel çağrısı başarısız (session_id=%s)", session_id, exc_info=True)
        return _BRIDGE_UNREACHABLE


class RemoteCcJobCancelService:
    """`remote_cc_jobs` iptal iş mantığı — job_type'a göre dallanır (SRP)."""

    async def cancel(self, job_id: str, *, client_id: str) -> RemoteCcJobCancelOutcome | None:
        """Job'ı iptal eder; sahipsiz/yok job için `None` döner (RCC-JOBOWN-1, router 404 çevirir)."""
        from ...guards.runtime_state import mark_remote_cc_job_cancelled
        from ...store.repositories import remote_cc_job_repo

        job = await remote_cc_job_repo.remote_cc_job_get(job_id, client_id=client_id)
        if job is None:
            return None

        if job["status"] == "queued":
            cancelled_now = await remote_cc_job_repo.remote_cc_job_cancel_if_queued(
                job_id, result=json.dumps({"error": "cancelled"}, ensure_ascii=False),
            )
            if cancelled_now:
                # RCC-JOBCANCEL-1: arka plan görevi (henüz `run_slot()`
                # bekliyor olabilir) DB'yi tekrar okumadan bunu görsün diye
                # bellek-içi de işaretlenir — bkz. `runtime_state.py` yorumu.
                mark_remote_cc_job_cancelled(job_id)
                return RemoteCcJobCancelOutcome(job_type=job["job_type"], status="cancelled", cancel=_CANCELLED)
            # Yarış kaybedildi (tam bu sırada running'e geçti) — taze oku, devam et.
            job = await remote_cc_job_repo.remote_cc_job_get(job_id, client_id=client_id)
            if job is None:
                return None

        if job["status"] in _TERMINAL_STATUSES:
            return RemoteCcJobCancelOutcome(job_type=job["job_type"], status=job["status"], cancel=_ALREADY_TERMINAL)

        # status == "running"
        if job["job_type"] == "chat":
            return await self._cancel_chat(job, job_id, client_id)
        if job["job_type"] == "backlog_run":
            return await self._cancel_backlog_run(job)

        logger.warning("remote_cc job_cancel: bilinmeyen job_type=%r (job_id=%s)", job["job_type"], job_id)
        return RemoteCcJobCancelOutcome(
            job_type=job["job_type"], status=job["status"], cancel=_ALREADY_TERMINAL,
            detail=f"job_type {job['job_type']!r} için cancel desteklenmiyor",
        )

    async def _cancel_chat(self, job: dict, job_id: str, client_id: str) -> RemoteCcJobCancelOutcome:
        conversation_id = job.get("conversation_id")
        if not conversation_id:
            return RemoteCcJobCancelOutcome(
                job_type="chat", status=job["status"], cancel=_CANCEL_REQUESTED,
                detail="conversation_id kaydı yok (job bu özellikten önce oluşturulmuş), "
                       "Bridge'e iptal sinyali gönderilemedi",
            )

        session_id = build_chat_session_id(client_id, conversation_id)
        reason = await _cancel_bridge_session(session_id)
        if reason == _BRIDGE_UNREACHABLE:
            # AUDIT-002: Bridge cevap vermedi (timeout/bağlantı hatası). Süreç hâlâ
            # koşuyor olabilir — `already_terminal` demek YANLIŞ olurdu; istemci
            # aynı çağrıyı idempotent olarak tekrarlayabilsin diye cancel_requested.
            return RemoteCcJobCancelOutcome(
                job_type="chat", status=job["status"], cancel=_CANCEL_REQUESTED,
                detail=_BRIDGE_UNREACHABLE,
            )
        if reason == "no_active_session":
            from ...store.repositories import remote_cc_job_repo

            refreshed = await remote_cc_job_repo.remote_cc_job_get(job_id, client_id=client_id)
            status = refreshed["status"] if refreshed else job["status"]
            return RemoteCcJobCancelOutcome(job_type="chat", status=status, cancel=_ALREADY_TERMINAL)

        return RemoteCcJobCancelOutcome(
            job_type="chat", status="running", cancel=_CANCEL_REQUESTED, detail=f"bridge_reason={reason}",
        )

    async def _cancel_backlog_run(self, job: dict) -> RemoteCcJobCancelOutcome:
        from ...guards.runtime_state import request_backlog_cancel

        project_id = job.get("project_id")
        if not project_id:
            return RemoteCcJobCancelOutcome(
                job_type="backlog_run", status=job["status"], cancel=_CANCEL_REQUESTED,
                detail="project_id kaydı yok (job bu özellikten önce oluşturulmuş), "
                       "cooperative iptal işaretlenemedi",
            )

        request_backlog_cancel(project_id)
        return RemoteCcJobCancelOutcome(job_type="backlog_run", status="running", cancel=_CANCEL_REQUESTED)


_service: RemoteCcJobCancelService | None = None


def get_remote_cc_job_cancel_service() -> RemoteCcJobCancelService:
    """Modül düzeyinde singleton — router bu fonksiyonla erişir."""
    global _service
    if _service is None:
        _service = RemoteCcJobCancelService()
    return _service


__all__ = ["RemoteCcJobCancelOutcome", "RemoteCcJobCancelService", "get_remote_cc_job_cancel_service"]
