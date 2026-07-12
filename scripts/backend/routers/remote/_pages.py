"""Statik sayfa route'ları — /remote, /remote/terminal, /remote/chat, /remote/status.

RWEB-REFAC-1: `remote_client_router.py`'den ayrıştırıldı (SRP); davranış aynı.
RWEB-CHAT-1: `/remote/chat` artık statik HTML servis etmiyor, `/remote/app#/chat`'e
yönlendiriyor — bkz. `chat_page()`.
RWEB-TERM-3: `/remote/terminal` de aynı desenle `/remote/app#/terminal`'e
yönlendiriyor — bkz. `terminal_page()`.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from .._public_gate_guard import public_gate_guard
from ._shared import _API_GUARDS, _ASSET_GUARDS, _HTTP_GUARDS

_STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "static" / "remote"
_APP_STATIC_DIR = _STATIC_DIR / "app"
_VOICE_STATIC_DIR = _STATIC_DIR / "voice"
_NO_STORE_HEADERS = {"Cache-Control": "no-store, must-revalidate"}
# REMOTE-ASSET-1: asset dosya adları content-hash taşımadığı için uzun bir
# max-age güvenli değil (deploy sonrası eski JS/CSS servis edilmeye devam
# eder) — kısa bir max-age, sayfa içi art arda navigasyon/yenilemelerde
# tarayıcının her seferinde origin'e istek atmasını (ve rate limit sayacını
# tüketmesini) önlerken güncellemelerin birkaç dakika içinde yansımasını sağlar.
_ASSET_CACHE_HEADERS = {"Cache-Control": "public, max-age=300"}

router = APIRouter(prefix="/remote")


@router.get("", dependencies=_HTTP_GUARDS)
async def login_page() -> FileResponse:
    """Login sayfası — statik HTML, `static/remote/index.html`.

    `no-store`: login formu/JS'i tarayıcı veya ara katman (CDN/tunnel) önbelleğe
    almasın — aksi halde login akışı güncellendiğinde eski JS servis edilmeye
    devam eder (bkz. REMOTE-LOGIN-REDIRECT-CACHE-1).
    """
    return FileResponse(_STATIC_DIR / "index.html", headers=_NO_STORE_HEADERS)


@router.get("/terminal", dependencies=_HTTP_GUARDS)
async def terminal_page() -> RedirectResponse:
    """Eski bağımsız web terminal sayfası (REMOTE-6, `terminal.html`) — RWEB-TERM-3 ile
    işlevi app kabuğundaki `#/terminal` route'una (sekmeli, kalıcı PTY tabanlı
    xterm.js) taşındı. Eski bookmark/link'ler için `/remote/app#/terminal`
    yönlendirmesi yapılır (bkz. `chat_page` — aynı desen).
    """
    return RedirectResponse(url="/remote/app#/terminal", headers=_NO_STORE_HEADERS)


@router.get("/chat", dependencies=_HTTP_GUARDS)
async def chat_page(request: Request) -> RedirectResponse:
    """Eski bağımsız web chat sayfası (Part C, `chat.html`) — RWEB-CHAT-1 ile
    işlevi app kabuğundaki `#/chat` route'una taşındı. Eski bookmark/link'ler
    için `/remote/app#/chat` yönlendirmesi yapılır; `session_id` query param'ı
    varsa (eski derin link biçimi) hash alt-yoluna taşınır.
    """
    session_id = request.query_params.get("session_id", "")
    target = "/remote/app#/chat" + (f"/{session_id}" if session_id else "")
    return RedirectResponse(url=target, headers=_NO_STORE_HEADERS)


@router.get("/app", dependencies=_HTTP_GUARDS)
async def app_shell() -> FileResponse:
    """SPA app kabuğu (RWEB-1) — hash-router ile tüm alt sayfalar (chat, projeler,
    terminal, ...) bu tek `static/remote/app/index.html` üzerinden render edilir.
    """
    return FileResponse(_APP_STATIC_DIR / "index.html", headers=_NO_STORE_HEADERS)


@router.get("/app/{asset_path:path}", dependencies=_ASSET_GUARDS)
async def app_asset(asset_path: str) -> FileResponse:
    """SPA statik asset'leri (css/js) — path-traversal koruması (RWEB-1): `resolve()`
    edilen yol `static/remote/app/` kökü altında kalmıyorsa veya dosya yoksa 404.

    `StaticFiles` mount kullanılmaz (plan §3.1) — mount, router seviyesindeki
    guard'ları (`_ASSET_GUARDS`, `public_gate_guard`) bypass eder.

    REMOTE-ASSET-1: `_HTTP_GUARDS` yerine `_ASSET_GUARDS` kullanılır — bu
    route rate limit sayacına dahil edilmez (bkz. `_shared.py` açıklaması).
    """
    candidate = (_APP_STATIC_DIR / asset_path).resolve()
    if _APP_STATIC_DIR not in candidate.parents or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(candidate, headers=_ASSET_CACHE_HEADERS)


@router.get("/voice", dependencies=_HTTP_GUARDS)
async def voice_shell() -> FileResponse:
    """Sesli asistan SPA'sı (RVOICE-6) — `static/remote/voice/index.html`.

    RWEB-1 app kabuğuna bağımlı DEĞİL (ayrı, tek sayfalık uygulama); WS kanalı
    `/remote/voice/ws` (RVOICE-3, `_voice.py`) ile aynı prefix'i paylaşır ama
    ayrı bir route tablosundadır (HTTP GET ile WebSocket route çakışmaz).
    """
    return FileResponse(_VOICE_STATIC_DIR / "index.html", headers=_NO_STORE_HEADERS)


@router.get("/voice/{asset_path:path}", dependencies=_ASSET_GUARDS)
async def voice_asset(asset_path: str) -> FileResponse:
    """Sesli asistan SPA statik asset'leri (css/js) — `app_asset` ile aynı desen:
    path-traversal koruması + `StaticFiles` mount kullanılmaz (guard bypass riski).

    REMOTE-ASSET-1: `_HTTP_GUARDS` yerine `_ASSET_GUARDS` kullanılır (bkz. `app_asset`).
    """
    candidate = (_VOICE_STATIC_DIR / asset_path).resolve()
    if _VOICE_STATIC_DIR not in candidate.parents or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(candidate, headers=_ASSET_CACHE_HEADERS)


@router.get("/api/i18n", dependencies=_API_GUARDS)
async def i18n_bundle() -> JSONResponse:
    """SPA (RWEB-1) için `web.*` çeviri bundle'ı (RWEB-I18N-1).

    Dil, WhatsApp/Telegram'daki `/lang` komutuyla aynı kaynaktan okunur —
    owner'ın in-memory `SessionState`'i (`get_session_mgr().get(owner_id)`,
    bkz. `_chat._process_remote_message`'daki aynı desen) — böylece web arayüzü
    diğer kanallarla dil bakımından senkron kalır, ayrı bir tercih saklanmaz.
    """
    from ...config import settings
    from ...guards import get_session_mgr
    from ...i18n import get_namespace

    session = get_session_mgr().get(settings.owner_id)
    lang = session.get("lang", "tr") if session else "tr"
    return JSONResponse({"lang": lang, "strings": get_namespace("web", lang)})


@router.get("/status", dependencies=_HTTP_GUARDS)
async def gate_status(remaining: float = Depends(public_gate_guard)) -> JSONResponse:
    """REMOTE-CF-5: Nötr oturum-süresi bilgisi (kanal/komut adı içermez).

    `remaining`, router seviyesindeki `Depends(public_gate_guard)` çağrısının
    (aynı istek içinde cache'lenmiş) dönüş değeridir — touch'tan ÖNCEki kalan
    saniye. Frontend bunu sayfa yüklenirken TEK sefer okuyup yerel bir
    countdown ile "yakında sona erebilir" banner'ını gösterir; sürekli
    polling yapmaz (aksi halde her istek idle sayacını sıfırlar).
    """
    return JSONResponse({"remaining_seconds": max(0, int(remaining))})
