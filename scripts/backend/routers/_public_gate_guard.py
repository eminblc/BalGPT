"""Public gate (kill-switch) doğrulama katmanı — REMOTE-CF-4.

`/remote/*` route'larına router seviyesinde `Depends(public_gate_guard)`
olarak, `cf_guard`'dan SONRA eklenir. Varsayılan kapalı: yalnızca owner'ın
`/public-on` komutuyla (Perm.OWNER_TOTP) açtığı sürece istekler geçer;
`/public-off` veya 60 dk activity-idle-timeout ile tekrar kapanır
(bkz. `guards/runtime_state.py`, `guards/commands/public_gate_cmd.py`,
`main.py` idle-timeout döngüsü).

Kapı kapalıyken jenerik 503 döner — 403/401 gibi bir kod "böyle bir uç nokta
var ama yetkim yok" bilgisini sızdırır; 503 yalnızca "şu an kullanılamıyor"
der ve kill-switch'in varlığını/mekanizmasını gizler (kanal-nötr).
"""
from __future__ import annotations

from fastapi import HTTPException

from ..guards.runtime_state import is_public_gate_open, touch_public_gate_activity

_UNAVAILABLE = HTTPException(status_code=503, detail="Service unavailable")


async def public_gate_guard() -> None:
    """FastAPI dependency — `/remote/*` route'larına `Depends(cf_guard)`'dan sonra eklenir."""
    if not is_public_gate_open():
        raise _UNAVAILABLE
    touch_public_gate_activity()
