"""`/remote-cc/chat` arka plan job'ının yürütücüsü (AUDIT-026).

`_chat.py`'den ayrıldı — orada kalan tek şey ince REST katmanıdır (`chat()`
job kaydını oluşturur ve bu modülün `_run_chat_job`'ını fire-and-forget
başlatır). Buradaki sıra: kapasite yuvası → `JobRunner.claim()` (ortak
`queued → running` kapısı, `_job_runner.py`) → session kilidi → Bridge →
terminal durum + yan etkiler (bildirim, callback, token kaydı, mesaj kaydı).

Terminal durum yazımının ÇAĞIRANDA kalmasının gerekçesi `_job_runner.py`
docstring'indedir: `backlog_run` ile ortak olan yalnızca giriş kapısıdır,
kapanış yan etkileri iki job türünde tamamen farklıdır.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

from ...config import settings
from ...features.remote_cc.concurrency import get_remote_cc_chat_limiter
from ...features.remote_cc.job_callback import fire_job_callback
from ...guards.runtime_state import is_remote_cc_gate_open
from ...store import message_logger
from ._chat_bridge import _bridge_error_detail, _bridge_error_message, _query_bridge
from ._chat_notify import (
    _notify_owner_job_finished,
    _notify_owner_needs_owner,
)
from ._job_runner import GATE_CLOSED_ERROR, JobRunner

logger = logging.getLogger(__name__)

# Yalnız önek; gerekçe kalan metnin `strip()`'i (S8786: `\s*(.+)$` örtüşüyordu).
_NEEDS_OWNER_RE = re.compile(r"^NEEDS_OWNER:", re.IGNORECASE)

# RCC-CHAT-LOCK-1: `_bridge_client.py::forward_locked`'daki lock-timeout
# hesabıyla birebir aynı formül — kilit anahtarının WhatsApp `sender:session_id`
# alanıyla aynı `session_mgr` registry'sinde çakışmaması için önek eklenir.
_LOCK_KEY_PREFIX = "remote_cc:"

# AUDIT-026: `queued → running` kapısı `_tools.py::_run_backlog_job` ile ortak.
_JOB_RUNNER = JobRunner("remote_cc chat")


def _extract_needs_owner(answer: str) -> tuple[str, str | None]:
    """Cevabın son boş olmayan satırı `NEEDS_OWNER: <gerekçe>` ise ayıklar.

    `backlog_executor/runner.py::_extract_status` ile aynı tolere-edici desen:
    markdown süslemesi (`**`/`` ` ``) soyulur, yalnızca SON boş-olmayan satır
    kontrol edilir. Eşleşme yoksa cevap değişmeden, gerekçe `None` döner.
    """
    lines = answer.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].strip().strip("*_`").strip()
        if not stripped:
            continue
        m = _NEEDS_OWNER_RE.match(stripped)
        reason = stripped[m.end():].strip() if m else ""
        if reason:
            return "\n".join(lines[:i]).rstrip(), reason
        break
    return answer, None


async def _record_chat_token_usage(job_id: str, model_id: str | None, usage: dict | None) -> None:
    """Bridge yanıtından usage verisini `task_token_usage`'a yazar (best-effort).

    `backlog_executor/runner.py::_record_item_token_usage` ile aynı desen —
    `task_type="remote_cc_chat"` ile ayırt edilir (backlog item'ları
    `task_type="backlog_item"` kullanıyor). Usage yoksa (eski Bridge
    sürümü ya da hiç token harcanmadıysa) sessizce atlar — token kaydı
    kritik değil, `_execute_chat_job`'ı asla düşürmemeli.
    """
    if not usage:
        return
    input_tokens: int = usage.get("input_tokens", 0)
    if input_tokens <= 0:
        return
    try:
        from ...store.repositories import token_stat_repo
        resolved_model_id = model_id or "(unknown)"
        await token_stat_repo.record_task_usage(
            task_id=job_id,
            task_type="remote_cc_chat",
            model_id=resolved_model_id,
            model_name=resolved_model_id,
            backend="bridge",
            input_tokens=input_tokens,
            output_tokens=usage.get("output_tokens", 0),
            cache_read=usage.get("cache_read_input_tokens", 0),
            cache_write=usage.get("cache_creation_input_tokens", 0),
        )
    except Exception:
        logger.warning("remote_cc chat: job %s token kaydı başarısız", job_id, exc_info=True)


async def _fail_chat_job(
    job_id: str, client_id: str, conversation_id: str, callback_url: str | None, error_msg: str,
    source_ip: str | None = None,
) -> None:
    """Job'ı `failed` işaretler + RCC-6/7 yan etkilerini tetikler (hata mesajı çağıran tarafta üretilir).

    Bridge hatası ve kilit zaman aşımı — iki farklı başarısızlık kaynağı,
    aynı terminal-durum kapanışı (`_execute_chat_job`'daki tekrarı önler).
    """
    from ...store.repositories import remote_cc_job_repo

    result = json.dumps({"error": error_msg}, ensure_ascii=False)
    await remote_cc_job_repo.remote_cc_job_update_status(job_id, "failed", result=result)
    await fire_job_callback(callback_url, job_id)
    message_logger.log_outbound(
        sender=client_id, msg_type="chat", content=error_msg, context_id="remote_cc",
        msg_id=f"remote_cc_{job_id}_out",
        raw_payload={"conversation_id": conversation_id, "job_id": job_id},
    )
    await _notify_owner_job_finished(client_id, job_id, "failed", error_msg, source_ip)


async def _run_chat_job(
    job_id: str, session_id: str, client_id: str, conversation_id: str, message: str, project_path: str,
    callback_url: str | None = None,
    model: str | None = None, effort: str | None = None, thinking: bool = False,
    source_ip: str | None = None,
) -> None:
    """RCC-CAP-1 kapağı — koşu yuvası boşalana kadar job `queued` kalır.

    Sınırlayıcının GEREKÇESİ ve "429 mı kuyruk mu" kararı
    `features/remote_cc/concurrency.py` docstring'indedir. Kapak burada,
    `_execute_chat_job`'ın DIŞINDA duruyor: job kaydı `chat()` içinde zaten
    oluşturuldu ve `queued` durumda; yuva beklenirken istemci `GET /jobs/{id}`
    ile bu durumu görmeye devam eder — yani bekleme, mevcut polling
    sözleşmesinin içinde görünür ve istemci tarafında hiçbir değişiklik
    gerektirmez.
    """
    async with get_remote_cc_chat_limiter().run_slot():
        await _execute_chat_job(
            job_id, session_id, client_id, conversation_id, message, project_path,
            callback_url, model, effort, thinking, source_ip,
        )


async def _execute_chat_job(
    job_id: str, session_id: str, client_id: str, conversation_id: str, message: str, project_path: str,
    callback_url: str | None = None,
    model: str | None = None, effort: str | None = None, thinking: bool = False,
    source_ip: str | None = None,
) -> None:
    """Arka plan görevinin gövdesi — job'ı running → done/failed günceller.

    `_tools.py::_run_backlog_job` ile birebir aynı fire-and-forget desen
    (`asyncio.create_task`, bu süreç ayakta olduğu sürece event loop task'ı
    GC etmez). RCC-6: terminal duruma ulaşınca cevabın TAM metni `messages`
    tablosuna (`message_logger.log_outbound`) yazılır ve rutin bitiş
    bildirimi gönderilir — başarı/başarısızlık fark etmeksizin. RCC-7:
    `callback_url` verildiyse aynı terminal durum geçişinde
    `fire_job_callback` çağrılır (best-effort, hiçbir İstisna fırlatmaz).
    RCC-CHAT-MODEL-1: terminal "done" durumuna geçmeden hemen önce
    `_record_chat_token_usage` ile Bridge'in döndürdüğü usage/model_id
    `task_token_usage`'a yazılır (`/tokens` komutunun okuduğu tablo).

    RCC-CHAT-LOCK-1: aynı `session_id`'ye (client+conversation) eş zamanlı
    iki `/chat` çağrısı, aynı Bridge session dosyasını `--resume` ile aynı
    anda okuyup yazabilirdi (race). `_bridge_client.py::forward_locked`'ın
    simetriği: yalnızca `_query_bridge` çağrısı `session_mgr` kilidiyle
    sarmalanır — ikinci istek kilit arkasında BEKLER, hata dönmez (kilit
    zaman aşımı hariç — o durumda da WhatsApp'taki forward_locked ile aynı
    davranış: bounded wait + net hata mesajı).

    RCC-JOBCANCEL-1 / AUDIT-007: `queued → running` geçişinin iptal koruması
    `JobRunner.claim()`'e taşındı (AUDIT-026) — gerekçesi `_job_runner.py`
    docstring'inde. Job zaten `running`a geçtikten SONRA gelen bir cancel
    için ayrı bir yol var: Bridge'e gerçek `/cancel` sinyali gönderilir, bu
    fonksiyon normal akışına devam eder ve aşağıdaki `bridge_result.get(
    "cancelled")` kontrolü terminal durumu `cancelled` olarak kapatır.
    """
    from ...guards import session_mgr
    from ...store.repositories import remote_cc_job_repo

    if not await _JOB_RUNNER.claim(job_id):
        return

    lock_timeout = max(30.0, settings.bridge_client_timeout * 0.05)
    lock = session_mgr.lock(f"{_LOCK_KEY_PREFIX}{session_id}")
    try:
        await asyncio.wait_for(lock.acquire(), timeout=lock_timeout)
    except asyncio.TimeoutError:
        logger.error(
            "remote_cc chat: job %s session lock zaman aşımı session_id=%s timeout=%.0fs",
            job_id, session_id, lock_timeout,
        )
        await _fail_chat_job(
            job_id, client_id, conversation_id, callback_url,
            f"Bu conversation_id şu an başka bir istek tarafından kullanılıyor, "
            f"{lock_timeout:.0f}s içinde boşalmadı.",
            source_ip,
        )
        return

    if not is_remote_cc_gate_open():
        # RCC-GATE-JOBS-1: kilit beklenirken kapı kapanmış olabilir (bekleme dakikalar sürebilir)
        # — `claim()` denetimi bu pencereyi kapsamaz; Bridge'e gitmeden bırak.
        lock.release()
        logger.warning("remote_cc chat: job %s kilit beklerken kapı kapandı, Bridge'e gidilmiyor", job_id)
        await remote_cc_job_repo.remote_cc_job_update_status(
            job_id, "cancelled", result=json.dumps({"error": GATE_CLOSED_ERROR}, ensure_ascii=False),
        )
        await fire_job_callback(callback_url, job_id)
        await _notify_owner_job_finished(client_id, job_id, "cancelled", "Kapı kapandı", source_ip)
        return

    try:
        bridge_result = await _query_bridge(session_id, message, project_path, model, effort, thinking)
    except Exception as exc:  # noqa: BLE001
        logger.exception(
            "remote_cc chat: job %s Bridge hatası%s", job_id, _bridge_error_detail(exc),
        )
        await _fail_chat_job(
            job_id, client_id, conversation_id, callback_url, _bridge_error_message(exc), source_ip,
        )
        return
    finally:
        lock.release()

    if bridge_result.get("cancelled"):
        # RCC-JOBCANCEL-1: Bridge FEAT-18 `/cancel`'ı (`cancelledSessions`) bu
        # session_id için tetiklenmişti — `/query` istisna FIRLATMADAN 200 +
        # `cancelled:true` döner (bkz. server.js `/query` catch bloğu). Terminal
        # durum "done" DEĞİL "cancelled" — GET /jobs/{id}'nin status alanı
        # istemcinin iptalin gerçekten uygulandığını ayırt edebilmesi için.
        logger.info("remote_cc chat: job %s Bridge tarafında iptal edildi (session_id=%s)", job_id, session_id)
        result = json.dumps({"error": "cancelled"}, ensure_ascii=False)
        await remote_cc_job_repo.remote_cc_job_update_status(job_id, "cancelled", result=result)
        await fire_job_callback(callback_url, job_id)
        await _notify_owner_job_finished(client_id, job_id, "cancelled", "İptal edildi", source_ip)
        return

    raw_answer = bridge_result.get("answer", "")
    message_logger.log_outbound(
        sender=client_id, msg_type="chat", content=raw_answer, context_id="remote_cc",
        msg_id=f"remote_cc_{job_id}_out",
        raw_payload={"conversation_id": conversation_id, "job_id": job_id},
    )

    answer, needs_owner_reason = _extract_needs_owner(raw_answer)
    result = json.dumps(
        {
            "answer": answer,
            "needs_owner": needs_owner_reason is not None,
            "needs_owner_reason": needs_owner_reason,
        },
        ensure_ascii=False,
    )
    await _record_chat_token_usage(job_id, bridge_result.get("model_id"), bridge_result.get("usage"))
    await remote_cc_job_repo.remote_cc_job_update_status(job_id, "done", result=result)
    logger.info(
        "remote_cc chat: job_id=%s conversation_id=%s needs_owner=%s",
        job_id, conversation_id, needs_owner_reason is not None,
    )
    await fire_job_callback(callback_url, job_id)
    await _notify_owner_job_finished(client_id, job_id, "done", answer, source_ip)
    if needs_owner_reason:
        await _notify_owner_needs_owner(
            client_id, conversation_id, job_id, needs_owner_reason, source_ip,
        )


__all__ = ["_run_chat_job", "_extract_needs_owner"]
