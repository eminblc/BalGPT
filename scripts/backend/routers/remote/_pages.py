"""Statik sayfa route'ları — /remote, /remote/terminal, /remote/chat, /remote/status.

RWEB-REFAC-1: `remote_client_router.py`'den ayrıştırıldı (SRP); davranış aynı.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, JSONResponse

from .._public_gate_guard import public_gate_guard
from ._shared import _HTTP_GUARDS

_STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "static" / "remote"
_NO_STORE_HEADERS = {"Cache-Control": "no-store, must-revalidate"}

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
async def terminal_page() -> FileResponse:
    """Web terminal sayfası — xterm.js frontend, `static/remote/terminal.html` (REMOTE-6)."""
    return FileResponse(_STATIC_DIR / "terminal.html", headers=_NO_STORE_HEADERS)


@router.get("/chat", dependencies=_HTTP_GUARDS)
async def chat_page() -> FileResponse:
    """Web chat sayfası — çok-oturumlu Claude Code chat arayüzü, `static/remote/chat.html` (Part C)."""
    return FileResponse(_STATIC_DIR / "chat.html", headers=_NO_STORE_HEADERS)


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
