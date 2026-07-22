"""git.example.invalid → Gitea reverse-proxy — GITGATE-4.

`_registry.py` bu router'ı `app.host(settings.git_gate_public_hostname, router)`
ile Host-bazlı mount eder (path prefix DEĞİL): cloudflared ingress'i
`git.example.invalid` için doğrudan Gitea'ya (`:3000`) değil bu FastAPI portuna
yönlendirir; cloudflared path'i olduğu gibi taşır, biz de path'i olduğu gibi
Gitea'ya iletiriz — hiçbir path rewrite gerekmez.

Kapı kapalıyken (`git_gate_guard`) jenerik 503 döner. Açıkken tüm metod/
path/header/body akışı (`httpx.AsyncClient.send(..., stream=True)` +
`StreamingResponse`) büyük repo clone/push payload'larını belleğe almadan
Gitea'ya (`GITEA_LOCAL_URL`) iletir.

Kendi `/docs` uç noktası yoktur (`docs_url=None` vb.) — bu sub-app internet
tarafından doğrudan görülebilir bir hostname'e mount edilir.
"""
from __future__ import annotations

import logging

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from ..config import settings
from ..features.git_gate import get_proxy_client
from ._git_gate_guard import git_gate_guard

logger = logging.getLogger(__name__)

router = FastAPI(title="git-gate-proxy", docs_url=None, redoc_url=None, openapi_url=None)

# Host, Content-Length: hedef client tarafından yeniden hesaplanır/ayarlanır.
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length",
})

_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]


@router.api_route("/{path:path}", methods=_METHODS, dependencies=[Depends(git_gate_guard)])
async def proxy(path: str, request: Request):
    """Gitea'ya (`GITEA_LOCAL_URL`) transparan reverse-proxy — gate açıkken çalışır."""
    target_url = f"{settings.gitea_local_url}/{path}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    fwd_headers = [(k, v) for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP]

    client = get_proxy_client()
    try:
        req = client.build_request(
            request.method, target_url, headers=fwd_headers, content=request.stream(),
        )
        resp = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        logger.error("Git gate proxy — Gitea'ya ulaşılamadı: %s", exc)
        return JSONResponse({"detail": "Bad Gateway"}, status_code=502)

    response = StreamingResponse(
        resp.aiter_raw(),
        status_code=resp.status_code,
        background=BackgroundTask(resp.aclose),
    )
    # `.items()`/dict kullanılmaz: birden fazla `Set-Cookie` header'ı (Gitea
    # login'de session + redirect_to + CSRF cookie'lerini AYRI header'lar
    # olarak set eder) dict'te aynı key altında ezilir ya da `.items()`
    # virgülle tek header'a birleştirir — tarayıcı bunu tek/eksik cookie
    # olarak görür ve login/2FA formu CSRF hatasıyla sessizce başarısız olur.
    # `raw_headers`'ı doğrudan `multi_items()`'tan kurmak yinelenenleri korur.
    response.raw_headers = [
        (k.encode("latin-1"), v.encode("latin-1"))
        for k, v in resp.headers.multi_items()
        if k.lower() not in _HOP_BY_HOP
    ]
    return response
