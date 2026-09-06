"""RemoteCcJobCallbackNotifier — job bitişinde opsiyonel HMAC-imzalı webhook POST'u (RCC-7).

`_chat_job.py::_run_chat_job` ve `_tools.py::_run_backlog_job` job'ı terminal
duruma (`done`/`failed`) taşıdıktan HEMEN SONRA, çağıran `callback_url`
verdiyse `fire_job_callback()`'i çağırır — ikisinin de kullandığı TEK ortak
giriş noktasıdır (job'ı DB'den tekrar okuma + notifier çağırma mantığı iki
router dosyasında ayrı ayrı tekrarlanmaz).

Polling (`_jobs.py::get_job`, RCC-3) birincil erişim yolu olarak KALIR — dev
makinesi NAT arkasında olabilir, gelen webhook'u dinleyecek bir sunucu hiç
çalıştırmıyor olabilir. Bu yüzden `notify()` tamamen best-effort'tur:
gönderim sonuna kadar başarısız olsa bile job'ın done/failed durumu zaten
DB'de kalıcıdır ve `GET /remote-cc/jobs/{id}` her zaman doğru sonucu döner.
`notify()` hiçbir İstisna fırlatmaz — çağıran job runner'ların akışını
asla bozmaz (`_notify_owner_*` fonksiyonlarının `_chat.py`'deki "hataları
yut" deseniyle aynı gerekçe).

Güvenlik:
  - `callback_url` şeması `https` OLMALI + host'u
    `remote_cc_callback_allowed_hosts_set` (config allowlist, CSV) içinde
    olmalı — `git_push` tool'unun `remote_cc_git_push_allowed_projects_set`
    ile aynı "boş allowlist = hiçbir şey izinli değil" kuralı (RCC-4,
    `routers/remote_cc/_tools.py::GitPushTool`). Bu kontrol job OLUŞTURULURKEN
    değil, gönderim ANINDA yapılır — allowlist admin tarafından `.env`'de
    sonradan değişebilir, oluşturma-anı kontrolü stale olurdu. `_ChatRequest`/
    `BacklogRunParams` yalnızca temel biçimi (https:// öneki) doğrular.
  - İmza: `X-RCC-Timestamp` (unix saniye, string) + `X-RCC-Signature:
    sha256=<hex>` — imzalanan mesaj `f"{timestamp}.{body}"` (Stripe/GitHub
    webhook deseniyle aynı replay-koruması: alıcı timestamp'i kendi
    saatiyle karşılaştırıp aşırı eskiyse reddedebilir).
    `remote_cc_callback_secret` boşsa gönderim tamamen atlanır — imzasız/
    boş-anahtarlı bir webhook güvenli değildir.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from urllib.parse import urlparse

import httpx

from ...config import settings

logger = logging.getLogger(__name__)

_MAX_ATTEMPTS = 3
_BACKOFF_BASE_SECONDS = 2.0
_REQUEST_TIMEOUT_SECONDS = 10.0


class RemoteCcJobCallbackNotifier:
    """Job done/failed olduğunda `callback_url`'e imzalı POST atar (best-effort, SRP)."""

    async def notify(self, callback_url: str, job: dict) -> None:
        """`job` dict'ini (`remote_cc_job_repo` şeması — `_jobs.py::_JobResponse` ile aynı
        alanlar) imzalı JSON body olarak `callback_url`'e POST eder.

        `_MAX_ATTEMPTS` deneme, aralarında üstel backoff (`_BACKOFF_BASE_SECONDS
        * 2^(attempt-1)`). https + host allowlist şartını karşılamayan ya da
        secret tanımsız olan URL'ler sessizce (yalnızca log) atlanır.
        """
        job_id = job.get("id", "?")
        secret = settings.remote_cc_callback_secret.get_secret_value()
        if not secret:
            logger.warning(
                "remote_cc callback: remote_cc_callback_secret boş — gönderim atlandı job_id=%s",
                job_id,
            )
            return
        if not self._is_allowed(callback_url):
            logger.warning(
                "remote_cc callback: reddedilen callback_url (https + host allowlist şartı) "
                "job_id=%s url=%s", job_id, callback_url,
            )
            return

        body = json.dumps(job, ensure_ascii=False).encode("utf-8")
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-RCC-Timestamp": timestamp,
            "X-RCC-Signature": f"sha256={self._sign(secret, timestamp, body)}",
        }

        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT_SECONDS) as client:
                    resp = await client.post(callback_url, content=body, headers=headers)
                if resp.status_code < 300:
                    return
                logger.warning(
                    "remote_cc callback: HTTP %s job_id=%s attempt=%d/%d",
                    resp.status_code, job_id, attempt, _MAX_ATTEMPTS,
                )
            except httpx.HTTPError as exc:
                logger.warning(
                    "remote_cc callback: gönderim hatası job_id=%s attempt=%d/%d err=%s",
                    job_id, attempt, _MAX_ATTEMPTS, exc,
                )
            except Exception:  # noqa: BLE001 — best-effort, job runner'ı asla düşürmemeli
                logger.exception(
                    "remote_cc callback: beklenmeyen hata job_id=%s attempt=%d/%d",
                    job_id, attempt, _MAX_ATTEMPTS,
                )
            if attempt < _MAX_ATTEMPTS:
                await asyncio.sleep(_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))

        logger.error(
            "remote_cc callback: %d denemenin tümü başarısız job_id=%s url=%s",
            _MAX_ATTEMPTS, job_id, callback_url,
        )

    def _is_allowed(self, url: str) -> bool:
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        if parsed.scheme != "https" or not parsed.hostname:
            return False
        return parsed.hostname in settings.remote_cc_callback_allowed_hosts_set

    def _sign(self, secret: str, timestamp: str, body: bytes) -> str:
        message = timestamp.encode("utf-8") + b"." + body
        return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


_notifier: RemoteCcJobCallbackNotifier | None = None


def get_remote_cc_job_callback_notifier() -> RemoteCcJobCallbackNotifier:
    """Modül düzeyinde singleton — `job_service.py::get_remote_cc_job_service` ile aynı desen."""
    global _notifier
    if _notifier is None:
        _notifier = RemoteCcJobCallbackNotifier()
    return _notifier


async def fire_job_callback(callback_url: str | None, job_id: str) -> None:
    """`callback_url` verilmişse job kaydını DB'den okuyup webhook bildirimini tetikler.

    `_chat_job.py::_run_chat_job` ve `_tools.py::_run_backlog_job`'ın job'ı
    terminal duruma taşıdıktan hemen sonra çağırdığı PAYLAŞILAN tek giriş
    noktası. `callback_url` boş/None ise hiçbir şey yapmaz (settings/httpx'e
    hiç dokunmaz).
    """
    if not callback_url:
        return
    from ...store.repositories import remote_cc_job_repo  # job_service.py'deki lazy-import gerekçesiyle aynı (DIP)

    job = await remote_cc_job_repo.remote_cc_job_get(job_id)
    if job is not None:
        await get_remote_cc_job_callback_notifier().notify(callback_url, job)


__all__ = ["RemoteCcJobCallbackNotifier", "get_remote_cc_job_callback_notifier", "fire_job_callback"]
