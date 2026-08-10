"""`request.state` üzerinden route/dependency → `RemoteCcAuditMiddleware` bağlamı (RCC-6).

Dependency'ler ve route handler'lar bu iki fonksiyonla `request.state`'e kısa
audit alanları bırakır (`remote_cc_<key>`); `_audit_middleware.py` isteğin
sonunda bunları okuyup TEK bir log satırına yazar. Starlette'te
`HTTPConnection.state`, `scope["state"]` dict'ine yaslanır — aynı istek
içinde farklı `Request` sarmalayıcıları (dependency'ninki, middleware'inki)
AYNI scope'u paylaştığı için burada yazılan değerler middleware'den güvenle
okunabilir.

`stash_audit_state` HER ZAMAN best-effort'tur: `request` `None` olabilir ya da
`.state` taşımayabilir — bazı test dosyaları (`test_remote_cc_gate.py::
_fake_request`, `test_remote_cc_chat.py`) FastAPI DI'ı bypass edip ilgili
fonksiyonları `SimpleNamespace(headers=...)` veya `request=None` ile doğrudan
çağırıyor. Bu yüzden burada sır YOK — yalnızca client_id/scope/jti/job_id/
kısa param özeti gibi zaten-hassas-olmayan alanlar taşınır (SEC-L2).
"""
from __future__ import annotations

from typing import Any

_PREFIX = "remote_cc_"


def stash_audit_state(request: Any, **fields: str) -> None:
    """`fields`'daki her `key: value`'yu `request.state.remote_cc_<key>` olarak yazar.

    `request` `None`'sa ya da `.state` yoksa sessizce no-op (bkz. modül docstring'i).
    """
    state = getattr(request, "state", None)
    if state is None:
        return
    for key, value in fields.items():
        setattr(state, _PREFIX + key, value)


__all__ = ["stash_audit_state"]
