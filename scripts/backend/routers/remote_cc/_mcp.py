"""`POST /remote-cc/mcp` — `_tools.py` registry'sinin MCP streamable HTTP yüzeyi (RCC-9).

`_tools_dispatch.py` (RCC-10) AYNI registry'yi (`_tools.py::registry` — tool
listesi/dispatch mantığı BİR KEZ yazılı, iki taşıma katmanı tüketir) REST
olarak sarmalıyordu; bu dosya onu MCP streamable HTTP olarak sarmalar — uzak
Claude Code'da `claude mcp add --transport http` ile eklenebilir bir sunucu.
Tasarım kökeni: research/remote-cc-mcp-wrapper_2026-08-11.md §5 (implementasyon
taslağı) + §7 (2026-08-12 KARAR, Seçenek A: uzun ömürlü MCP token — kendisi
RCC-11'de, `guards/commands/remote_cc_token_cmd.py` + `guards/remote_cc_auth.py
::issue_mcp()`).

Resmî `mcp` Python SDK KULLANILMIYOR (bilinçli karar, research doc §4): paket
ne kurulu ne `requirements/core.txt`'te; sarmalanacak yüzey küçük (yalnızca
`initialize` / `notifications/initialized` / `ping` / `tools/list` /
`tools/call` — resources/prompts/sampling/logging YOK, hiçbiri `initialize`
yanıtındaki `capabilities`'te ilan edilmiyor) ve B seçeneği (OAuth 2.1)
reddedildiği için SDK'nın asıl ağırlığı olan OAuth yardımcılarının hiçbir
faydası olmazdı. Elle JSON-RPC 2.0, mevcut FastAPI + pydantic ile yeterli —
RCC-1'in PyJWT'yi pinlediği gibi yeni bir bağımlılık pinlemeye gerek kalmadı.

Streamable HTTP'nin "stateless" alt kümesi implemente edilir:
  - Tek endpoint, yalnızca POST (GET/DELETE için FastAPI'nin otomatik 405'i
    yeterli — spec, sunucu-tetiklemeli SSE akışı ve açık oturum sonlandırma
    gibi opsiyonel özellikleri desteklemeyen sunucuların 405 dönmesine
    açıkça izin verir).
  - `Mcp-Session-Id` YOK — her istek `Authorization: Bearer <token>` ile
    kendi kimliğini taşır (`remote_cc_jwt_guard`), sunucu istekler arasında
    hiçbir oturum durumu tutmaz; spec, oturuma ihtiyacı olmayan sunucuların
    bu mekanizmayı hiç uygulamamasına izin verir.
  - Yanıt her zaman TEK bir JSON nesnesi (`application/json`) — SSE
    (`text/event-stream`) hiç kullanılmaz; sunucu-tetiklemeli push yok.
    `backlog_run` (tek uzun-koşan tool) `_tools.py` seviyesinde zaten arka
    plana alınıp hemen `job_id` döndüğü için MCP çağrısı asla bloklanmaz
    (`_tools_dispatch.py`'nin REST yüzeyiyle birebir aynı davranış). Takip
    `GET /remote-cc/jobs/{id}` (RCC-3) ile, taşıma katmanından bağımsız
    yapılır.
  - Toplu (JSON-RPC batch/array) istekler DESTEKLENMEZ — MCP'nin 2025-06-18
    spec revizyonu batching'i protokolden zaten çıkardı.

Auth — `Depends(remote_cc_jwt_guard)` bu route'a da (diğer korumalı
route'lar gibi) route seviyesinde eklenir, `token_use` alanına göre BİR
KISITLAMA GETİRİLMEZ: hem `token_use="api"` (kısa ömürlü client_credentials)
hem `token_use="mcp"` (RCC-11, uzun ömürlü) token'lar bu endpoint'e
erişebilir — gerçek yetki sınırı zaten `claims.scope`'tur (`tools/list`
filtreler, `tools/call` `dispatch()`'ten ÖNCE kontrol eder); `_tools_dispatch.
py` (RCC-10) da aynı iki token ailesini ayrım yapmadan kabul ediyordu. RCC-9
özelinde `/cc-token-new` gerekliliğinin nedeni statik `--header`'ın yenileme
kancası taşımaması (research doc §2) — bu bir SUNUCU yetkilendirme kısıtlaması
değil, bir İSTEMCİ ergonomi çözümüdür; MCP token zaten dar bir scope kümesiyle
basılıyor (`chat` HARİÇ — bkz. `issue_mcp()` docstring'i), sunucu tarafında
ayrıca `token_use` kısıtlaması eklemek gereksiz karmaşıklık olurdu.

Guard zinciri (tam sıra, `__init__.py` docstring'iyle aynı — KRİTİK: loopback
muafiyeti YOK): `cf_guard` → `remote_cc_rate_limit_guard` → `remote_cc_gate_
guard` (üçü router seviyesi) → `remote_cc_jwt_guard` (bu dosyada, route
seviyesi). Gate kapalıyken (varsayılan) HER istek `remote_cc_gate_guard`'da
503'e düşer — istek bu router'a hiç ulaşmaz; istemci tarafında bu `claude mcp
list`'te "failed" olarak görünür (beklenen davranış, `/cc-on` gerekir — bkz.
docs/guides/remote-cc-api.md).

Hata modeli — MCP'nin kendi ayrımı (resmî spec: "Protocol Errors" vs "Tool
Execution Errors"), `_tools_dispatch.py::_tool_error_to_http`'in HTTP-status
haritasıyla BİREBİR aynı ayrımın MCP karşılığı:
  - Protokol hatası (JSON-RPC `error` nesnesi, `-32602 Invalid params`):
    bilinmeyen `tools/call.name`, yetersiz scope (İKİSİ DE AYNI jenerik
    "Bilinmeyen tool" mesajıyla — yetersiz scope'lu istemciye tool'un var
    olup olmadığı sızdırılmaz), `RemoteCcToolError` kodu `tool_not_found`/
    `invalid_params` (registry.dispatch()'in tool-bağımsız sabit sözleşmesi).
  - Tool çalıştırma hatası (`result.isError=true`, `content` metninde
    mesaj): `execute()` içinde fırlatılan HER TÜRLÜ diğer `RemoteCcToolError`
    (`project_not_found`, `not_a_repo`, `project_not_allowed`, ileride
    eklenecek herhangi bir kod) — `_tools_dispatch.py`'nin genel 400
    durumuyla aynı OCP gerekçesi: yeni bir tool yeni bir hata kodu eklese
    bile bu dosya hiç değişmez.
  - Beklenmeyen (RemoteCcToolError OLMAYAN) istisnalar burada YAKALANMAZ —
    `_tools_dispatch.py` ile aynı: FastAPI'nin varsayılan 500 davranışına
    düşer, gerçek bir bug'ı sahte bir `isError` zarfının arkasına gizlemez.

`tools/list` açıklamaları (`description`) `_tools.py`'deki her tool
SINIFININ docstring'inin ilk satırından türetilir (`_tool_description`) —
`RemoteCcTool` Protocol'üne yeni bir `description` alanı EKLENMEZ (OCP + LSP
riski: `@runtime_checkable` Protocol'e zorunlu yeni bir üye eklemek, onu
henüz tanımlamayan 4 mevcut tool sınıfının `RemoteCcToolRegistry.register()`
içindeki `isinstance()` kontrolünü import anında KIRAR — `_tools.py`'ye hiç
dokunulmuyor, araştırma notundaki OCP kısıtına birebir uyar).

Gövde ayrıştırması BİLEREK `Body(SomeModel)` DEĞİL, ham `await request.json()`
— zarfın şekli `method`'a göre değişir (`initialize` vs `tools/call` farklı
`params` şemaları taşır) ve FastAPI'nin otomatik 422 gövdesi JSON-RPC şeklinde
değildir; malformed girdi için de spec'e uygun bir JSON-RPC `error` nesnesi
dönebilmek adına ayrıştırma tamamen elle yapılır.

Audit: `stash_audit_state(request, tool=name)` yalnızca `tools/call`'da
çağrılır — `_tools_dispatch.py` ile birebir aynı alan adı, `remote_cc.log`da
REST ile aynı şemada görünür (RCC-6, `_audit_middleware.py`). `initialize`/
`tools/list`/`ping`/notification'lar için `remote_cc_tool` "-" kalır
(tool-spesifik olmayan diğer route'larla aynı davranış). `remote_cc_jwt_guard`
zaten HER istekte `client_id`/`scope`/`jti`'yi stash eder (`_jwt_guard.py`) —
bu üçü MCP çağrılarında da otomatik kapsanır.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from ...guards.remote_cc_auth import RemoteCcTokenClaims
from ._audit_state import stash_audit_state
from ._jwt_guard import remote_cc_jwt_guard
from ._request_meta import client_ip
from ._tools import RemoteCcToolError, registry

logger = logging.getLogger(__name__)

_JSONRPC = "2.0"
_PROTOCOL_VERSION_FALLBACK = "2025-06-18"
_SERVER_NAME = "99-root-remote-cc"
_SERVER_VERSION = "1.0.0"

# JSON-RPC 2.0 standart hata kodları (https://www.jsonrpc.org/specification#error_object).
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602

# registry.dispatch()'in tool-bağımsız (sabit) hata kodları → MCP protokol hatası.
# _tools_dispatch.py::_STABLE_ERROR_STATUS ile aynı ayrım (bkz. modül docstring'i).
_PROTOCOL_LEVEL_TOOL_ERRORS = frozenset({"tool_not_found", "invalid_params"})


def _result(request_id: Any, result: dict) -> dict:
    return {"jsonrpc": _JSONRPC, "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": _JSONRPC, "id": request_id, "error": {"code": code, "message": message}}


def _tool_description(tool: Any) -> str:
    doc = type(tool).__doc__ or tool.tool_id
    return doc.strip().split("\n")[0].strip()


def _handle_initialize(request_id: Any, params: dict) -> dict:
    client_version = params.get("protocolVersion")
    return _result(request_id, {
        "protocolVersion": client_version or _PROTOCOL_VERSION_FALLBACK,
        "capabilities": {"tools": {}},
        "serverInfo": {"name": _SERVER_NAME, "version": _SERVER_VERSION},
    })


def _handle_tools_list(request_id: Any, claims: RemoteCcTokenClaims) -> dict:
    tools = []
    for tool_id in registry.all_ids():
        tool = registry.get(tool_id)
        if tool is None or tool.required_scope not in claims.scope:
            continue
        tools.append({
            "name": tool.tool_id,
            "description": _tool_description(tool),
            "inputSchema": tool.param_model.model_json_schema(),
        })
    return _result(request_id, {"tools": tools})


async def _handle_tools_call(
    request_id: Any,
    params: dict,
    claims: RemoteCcTokenClaims,
    request: Request = None,
) -> dict:
    name = params.get("name")
    if not isinstance(name, str) or not name:
        return _error(request_id, _INVALID_PARAMS, "'name' alanı zorunlu (string)")

    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    elif not isinstance(arguments, dict):
        return _error(request_id, _INVALID_PARAMS, "'arguments' bir nesne olmalı")

    tool = registry.get(name)
    if tool is None or tool.required_scope not in claims.scope:
        # Bilinmeyen tool'la aynı mesaj — yetersiz scope'lu istemciye tool'un
        # VAR OLUP OLMADIĞI sızdırılmaz (bkz. modül docstring'i).
        return _error(request_id, _INVALID_PARAMS, f"Bilinmeyen tool: {name!r}")

    stash_audit_state(request, tool=name)
    try:
        result = await registry.dispatch(
            name, arguments, caller_client_id=claims.sub, caller_ip=client_ip(request),
        )
    except RemoteCcToolError as exc:
        if exc.code in _PROTOCOL_LEVEL_TOOL_ERRORS:
            return _error(request_id, _INVALID_PARAMS, exc.message)
        return _result(request_id, {"content": [{"type": "text", "text": exc.message}], "isError": True})

    text = json.dumps(result, ensure_ascii=False)
    return _result(request_id, {"content": [{"type": "text", "text": text}], "isError": False})


async def _handle_message(
    body: dict,
    claims: RemoteCcTokenClaims,
    request: Request = None,
) -> dict | None:
    """Tek bir JSON-RPC nesnesini işler; notification ise (id yok) `None` döner."""
    request_id = body.get("id")
    method = body.get("method")
    params = body.get("params")
    if not isinstance(params, dict):
        params = {}

    if request_id is None:
        # notifications/initialized (ve tanımadığımız herhangi bir notification) —
        # MCP'de notification'lara asla yanıt gövdesi dönülmez (spec).
        logger.debug("remote_cc mcp notification: method=%s", method)
        return None

    if method == "initialize":
        return _handle_initialize(request_id, params)
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _handle_tools_list(request_id, claims)
    if method == "tools/call":
        return await _handle_tools_call(request_id, params, claims, request)
    return _error(request_id, _METHOD_NOT_FOUND, f"Method not found: {method}")


router = APIRouter()


@router.post("/mcp")
async def mcp_endpoint(
    request: Request,
    claims: RemoteCcTokenClaims = Depends(remote_cc_jwt_guard),
) -> Response:
    """Tek JSON-RPC 2.0 nesnesi al, tek JSON nesnesi (ya da notification için 202) dön."""
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001 — istemciden gelen keyfi/bozuk gövde, hepsi "Parse error"a düşer
        logger.debug("remote_cc mcp: gövde JSON olarak ayrıştırılamadı: %s", exc)
        return _json_response(_error(None, _PARSE_ERROR, "Parse error"), status_code=400)

    if not isinstance(body, dict) or body.get("jsonrpc") != _JSONRPC or "method" not in body:
        req_id = body.get("id") if isinstance(body, dict) else None
        return _json_response(_error(req_id, _INVALID_REQUEST, "Invalid Request"), status_code=400)

    response_body = await _handle_message(body, claims, request)
    if response_body is None:
        return Response(status_code=202)
    return _json_response(response_body)


def _json_response(payload: dict, status_code: int = 200) -> Response:
    return Response(content=json.dumps(payload), media_type="application/json", status_code=status_code)


__all__ = ["router"]
