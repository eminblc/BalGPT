"""`POST /remote-cc/tools/{tool}` — `_tools.py` registry'sinin HTTP yüzeyi (RCC-10).

`_tools.py` (RCC-4) tam bir tool registry (`backlog_run`, `backlog_status`,
`git_push`, `agents_active`) + `RemoteCcToolRegistry.dispatch()` taşıyordu ama
bunu tüketen bir route hiç yazılmamıştı (RCC-5/6/8/9 executor notları,
`EXECUTORS_COMMENTS.md`, bu boşluğu tekrar tekrar işaretledi — bkz.
docs/guides/remote-cc-api.md §5.5). Bu dosya o eksik tüketicidir; `_jobs.py`/
`_chat.py` ile birebir aynı ince-REST-katmanı deseni — iş mantığı `_tools.py`
(+ oradaki tool `execute()` metotları) içinde yaşamaya devam eder, bu dosya
yalnızca guard/scope/HTTP-hata çevirisi yapar.

Scope kontrolü — `_tools.py::RemoteCcToolRegistry.dispatch()`'in kendi
docstring'inin ZORUNLU kıldığı sıra: `tool.required_scope in claims.scope`
kontrolü `dispatch()`'ten (param doğrulama + `execute()`) ÖNCE, burada
(`_require_tool_scope`) yapılır — `dispatch()` scope hiç bilmez, yalnızca
tool_id + ham param sözlüğü alır. `_require_tool_scope`, `_jobs.py::
_require_jobs_read` / `_chat.py::_require_chat_scope` ile aynı Depends-zinciri
deseni: `remote_cc_jwt_guard`'dan (Bearer JWT doğrulama, zaten `client_id`/
`scope`/`jti`'yi audit state'ine yazar) SONRA, route handler'ından ÖNCE çalışır
— FastAPI bunu handler gövdesi hiç başlamadan reddeder.

Guard zinciri (tam sıra, `__init__.py` docstring'iyle aynı): `cf_guard` →
`remote_cc_rate_limit_guard` → `remote_cc_gate_guard` (üçü de router seviyesi,
`__init__.py`) → `remote_cc_jwt_guard` → `_require_tool_scope` (ikisi de bu
route seviyesinde). **KRİTİK — loopback muafiyeti YOK**: `__init__.py`
docstring'indeki gerekçeyle aynı, bu route `require_api_key_or_localhost`
benzeri hiçbir bypass kullanmaz.

Hata haritalama (`_tool_error_to_http`): `RemoteCcToolError.code` değerleri
ikiye ayrılır —
  - `tool_not_found` (404) / `invalid_params` (422): `registry.dispatch()`'in
    KENDİ (tool-bağımsız) sözleşmesi — sabit, OCP kapsamı dışı.
  - Her şey (`project_not_found`, `not_a_repo`, `project_not_allowed`, ve
    gelecekte eklenecek herhangi bir tool'un kendi hata kodu): tek bir genel
    `400` durumuna düşer, `{"code", "message"}` gövdesinde taşınır. Yeni bir
    tool eklemek (`_tools.py`'nin kendi OCP deseni: yeni dosya +
    `registry.register()`) bu dosyada HİÇBİR değişiklik gerektirmez — tool'a
    özel bir HTTP status haritası tutmak, her yeni tool'da bu dosyayı
    güncellemeyi zorunlu kılardı (CLAUDE.md OCP kuralına aykırı).

`tool_not_found` burada iki kez kontrol edilir gibi görünebilir
(`_require_tool_scope` + `dispatch()`'in kendi savunması) — kasıtlı: registry
başlangıçta (import zamanında) doldurulup bir daha değişmediği için pratikte
TOCTOU riski yok, ama `dispatch()`'in kendi savunmasını (doğrudan çağrılan
testler için) bozmadan route'un HER İKİ noktada da 404 dönmesi ucuz ve güvenli.

Request body: tool'a özel `param_model`'in alanlarını DOĞRUDAN taşıyan JSON
nesnesi (zarf YOK — research/remote-cc-api_2026-08-10.md §6: "body: project,
prefix, max_items, ..."). Parametresiz tool'lar (`agents_active`) için gövde
opsiyoneldir (`Body(default_factory=dict)` — boş istek gövdesi `{}` sayılır).

RCC-6 audit notu: `remote_cc_tool` alanı `_audit_middleware.py`de baştan beri
tanımlıydı ama tüketicisi yoktu (`"-"` sabit kalıyordu) — bu dosya artık
`stash_audit_state(request, tool=tool)` ile onu da dolduruyor.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from ...guards.remote_cc_auth import RemoteCcTokenClaims
from ._audit_state import stash_audit_state
from ._jwt_guard import remote_cc_jwt_guard
from ._request_meta import client_ip
from ._tools import RemoteCcToolError, registry

logger = logging.getLogger(__name__)

_TOOL_NOT_FOUND = HTTPException(status_code=404, detail="tool_not_found")
_INSUFFICIENT_SCOPE = HTTPException(status_code=403, detail="insufficient_scope")

# registry.dispatch()'in tool-bağımsız (sabit) hata kodları — bkz. modül docstring'i.
_STABLE_ERROR_STATUS = {
    "tool_not_found": 404,
    "invalid_params": 422,
}
_DEFAULT_TOOL_ERROR_STATUS = 400


def _tool_error_to_http(exc: RemoteCcToolError) -> HTTPException:
    status_code = _STABLE_ERROR_STATUS.get(exc.code, _DEFAULT_TOOL_ERROR_STATUS)
    return HTTPException(status_code=status_code, detail={"code": exc.code, "message": exc.message})


async def _require_tool_scope(
    tool: str,
    claims: RemoteCcTokenClaims = Depends(remote_cc_jwt_guard),
) -> RemoteCcTokenClaims:
    resolved = registry.get(tool)
    if resolved is None:
        raise _TOOL_NOT_FOUND
    if resolved.required_scope not in claims.scope:
        raise _INSUFFICIENT_SCOPE
    return claims


router = APIRouter()


@router.post("/tools/{tool}")
async def call_tool(
    tool: str,
    payload: dict[str, Any] = Body(default_factory=dict),
    claims: RemoteCcTokenClaims = Depends(_require_tool_scope),
    request: Request = None,
) -> dict:
    """Tool'u senkron çalıştırır — sonucu (uzun işler için `{"job_id": ...}`) döner.

    `request` BİLEREK opsiyonel — `_chat.py::chat()` ile aynı gerekçe: testler
    bu handler'ı FastAPI DI'ı bypass ederek `request=None` ile doğrudan çağırır.
    """
    stash_audit_state(request, tool=tool)
    try:
        result = await registry.dispatch(
            tool, payload, caller_client_id=claims.sub, caller_ip=client_ip(request),
        )
    except RemoteCcToolError as exc:
        raise _tool_error_to_http(exc) from exc
    logger.info("remote_cc tool call: tool=%s client=%s", tool, claims.sub)
    return result


__all__ = ["router"]
