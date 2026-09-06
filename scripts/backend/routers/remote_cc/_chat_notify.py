"""`/remote-cc/chat` job'larının owner bildirimleri (AUDIT-026).

`_chat.py`'den ayrıldı. İki AYRI bildirim sınıfı burada bir arada durur ki
farkları tek bakışta görünsün:

* `_notify_owner_needs_owner` — ertelenemez GÜVENLİK uyarısı. Uzak görev bir
  guardrail adımına takılıp onu atladığında gider; `remote_cc_notify_owner`
  ayarından bağımsızdır (`notifier.security`).
* `_notify_owner_job_started` / `_notify_owner_job_finished` — RCC-6 rutin
  bilgilendirmesi, `remote_cc_notify_owner` ile kapatılabilir
  (`notifier.routine`).
"""
from __future__ import annotations

from ...features.remote_cc.notify import get_remote_cc_notifier


async def _notify_owner_needs_owner(
    client_id: str, conversation_id: str, job_id: str, reason: str, source_ip: str | None = None,
) -> None:
    """Ertelenemez güvenlik uyarısı — `remote_cc_notify_owner` ayarından bağımsız gider."""
    await get_remote_cc_notifier().security(
        "remote_cc.chat_needs_owner",
        source_ip=source_ip,
        client_id=client_id, conversation_id=conversation_id,
        job_id=job_id, reason=reason,
    )


def _preview(text: str, limit: int = 80) -> str:
    text = text.strip().replace("\n", " ")
    return text[:limit] + ("…" if len(text) > limit else "")


async def _notify_owner_job_started(
    client_id: str, job_id: str, message: str, source_ip: str | None = None,
) -> None:
    """Rutin başlangıç bildirimi (RCC-6) — `remote_cc_notify_owner` ile kapatılabilir.

    `_notify_owner_needs_owner`'dan AYRI: bu ertelenebilir bir bilgilendirmedir,
    güvenlik uyarısı değildir. RCC-DETECT-1: kaynak IP satırı eklendi ve
    gönderim hatası artık `logger.warning` (bkz. `features/remote_cc/notify.py`).
    """
    await get_remote_cc_notifier().routine(
        "remote_cc.chat_job_started",
        source_ip=source_ip,
        client_id=client_id, job_id=job_id, preview=_preview(message),
    )


async def _notify_owner_job_finished(
    client_id: str, job_id: str, status: str, summary: str, source_ip: str | None = None,
) -> None:
    """Rutin bitiş bildirimi (RCC-6) — `remote_cc_notify_owner` ile kapatılabilir."""
    await get_remote_cc_notifier().routine(
        "remote_cc.chat_job_finished",
        source_ip=source_ip,
        client_id=client_id, job_id=job_id, status=status, preview=_preview(summary),
    )


__all__ = [
    "_notify_owner_needs_owner",
    "_notify_owner_job_started",
    "_notify_owner_job_finished",
]
