"""`/remote-cc/*` tam istek audit middleware — `outputs/logs/remote_cc.log` (RCC-6).

`_cf_guard.py::RawPeerCaptureMiddleware` ile aynı ham ASGI middleware deseni;
`main.py`de o middleware'den SONRA global olarak eklenir. Yalnızca
`/remote-cc` path prefix'i için çalışır, diğer tüm trafik için no-op'tur
(path kontrolü en başta — maliyet yalnızca bu prefix'e düşen isteklerde).

Neden ASGI middleware (route-seviyesi dependency değil): reddedilen istekler
(cf_guard 403, gate kapalı 503, JWT geçersiz 401, rate limit 429, geçersiz
client_credentials 401/429) route handler'ına HİÇ ulaşmadan `HTTPException`
fırlatır — bunları TEK bir merkezi noktadan, gerçek HTTP status koduyla
yakalamanın tek yolu tüm route/dependency zincirini saran bir dış middleware'dir
(research doc §4.1: "TÜM istekler — reddedilenler dahil"). `send` callable'ı
sarmalanarak `http.response.start` mesajından gerçek status code okunur;
`BaseHTTPMiddleware` kullanılmıyor — bu proje hiçbir yerde onu kullanmıyor ve
gövde tamponlama gereksiz yan etki taşır (bu middleware body'ye hiç dokunmaz).

Route/dependency katmanları context'i `request.state` üzerinden bırakır
(`_audit_state.py::stash_audit_state`):
  remote_cc_client_id     — `_jwt_guard.py` (başarılı doğrulama) / `_auth.py` (denenen client_id)
  remote_cc_scope         — `_jwt_guard.py` (virgülle ayrılmış granted scope)
  remote_cc_jti           — `_auth.py` (yeni üretilen token'ın jti'si — SEC-L2: token'ın
                             KENDİSİ asla loglanmaz, yalnızca jti)
  remote_cc_tool          — henüz tüketicisi yok (`_tools.py` dispatch route'u açık —
                             bkz. o dosyanın docstring'i); alan "-" kalır
  remote_cc_job_id        — `_chat.py` (job oluşturulunca)
  remote_cc_param_summary — her route kendi kısa (sır içermeyen) özetini yazar

`job_id` `GET /jobs/{job_id}` için path'ten ayrıca çıkarılır (route'a
dokunmadan) — o değer zaten URL'de, state'e ihtiyaç yok.

SEC-L2: bu dosya hiçbir header/body OKUMAZ — yalnızca CF-Ray, ham peer,
method, path, yukarıdaki state alanları ve status/süreyi loglar.
`Authorization`/`Cf-Access-Client-Secret` gibi header'lar zaten
`logging_config.py::SensitiveHeaderFilter`'dan bir kez daha geçer
(defense-in-depth) ama bu dosya onları hiç okumadığı için maskeye bağımlı
değildir.
"""
from __future__ import annotations

import logging
import re
import time

from starlette.requests import Request

logger = logging.getLogger("backend.routers.remote_cc_audit")

_PREFIX = "/remote-cc"
_JOB_ID_FROM_PATH_RE = re.compile(r"^/remote-cc/jobs/([^/]+)$")


class RemoteCcAuditMiddleware:
    """Ham ASGI middleware — `main.py`de `app.add_middleware(...)` ile global eklenir."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(_PREFIX):
            await self.app(scope, receive, send)
            return

        started = time.monotonic()
        status_box = {"code": 0}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status_box["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            self._log(scope, status_box["code"], time.monotonic() - started)

    def _log(self, scope, status: int, duration_s: float) -> None:
        request = Request(scope)
        state = request.state
        raw_client = scope.get("raw_client")

        job_id = getattr(state, "remote_cc_job_id", None)
        if not job_id:
            path_match = _JOB_ID_FROM_PATH_RE.match(scope["path"])
            job_id = path_match.group(1) if path_match else "-"

        params = getattr(state, "remote_cc_param_summary", None)
        if not params:
            query = scope.get("query_string", b"").decode("utf-8", errors="replace")
            params = query or "-"

        logger.info(
            "remote_cc_request cf_ray=%s peer=%s client_id=%s method=%s path=%s "
            "tool=%s scope=%s params=%s status=%d duration_ms=%d job_id=%s",
            request.headers.get("cf-ray", "-"),
            raw_client[0] if raw_client else "-",
            getattr(state, "remote_cc_client_id", None) or "-",
            scope["method"],
            scope["path"],
            getattr(state, "remote_cc_tool", None) or "-",
            getattr(state, "remote_cc_scope", None) or "-",
            params,
            # Handler öncesi (dependency) reddi durumunda ASGI response hiç
            # başlamamış olabilir (status_box hâlâ 0) — bu yalnızca
            # ServerErrorMiddleware'in (Starlette'in otomatik en dış katmanı)
            # yakalayacağı gerçek bir unhandled exception'da olur; 500 varsay.
            status or 500,
            int(duration_s * 1000),
            job_id,
        )


__all__ = ["RemoteCcAuditMiddleware"]
