"""Git gate doğrulama katmanı — GITGATE-4.

`git_gate_proxy_router.py`'nin tek route'una `Depends(git_gate_guard)` olarak
eklenir. Varsayılan kapalı: yalnızca owner'ın `/git-on` komutuyla açtığı
sürece istekler Gitea'ya proxy'lenir; `/git-off` ile tekrar kapanır (bkz.
`guards/runtime_state.py`, `guards/commands/git_gate_cmd.py`).

`_public_gate_guard.py` ile aynı gerekçeyle jenerik 503 döner — 403/401 gibi
kodlar "böyle bir servis var ama yetkim yok" bilgisini sızdırır; 503
yalnızca "şu an kullanılamıyor" der.
"""
from __future__ import annotations

from fastapi import HTTPException

from ..guards.runtime_state import is_git_gate_open

_UNAVAILABLE = HTTPException(status_code=503, detail="Service unavailable")


async def git_gate_guard() -> None:
    """FastAPI dependency — git gate proxy route'una `Depends(git_gate_guard)` olarak eklenir."""
    if not is_git_gate_open():
        raise _UNAVAILABLE
