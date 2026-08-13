"""Remote CC gate (kill-switch) doğrulama katmanı — RCC-2.

`__init__.py`'de router seviyesinde `Depends(remote_cc_gate_guard)` olarak,
`cf_guard`'dan SONRA eklenir. Varsayılan kapalı: yalnızca owner'ın `/cc-on`
komutuyla açtığı sürece istekler geçer; `/cc-off` veya idle-timeout
(`features/remote_cc/service.py`'nin idle-watcher'ı) ile tekrar kapanır.

`_public_gate_guard.py`/`_git_gate_guard.py` ile aynı gerekçeyle jenerik 503
döner — 403/401 gibi kodlar "böyle bir servis var ama yetkim yok" bilgisini
sızdırır; 503 yalnızca "şu an kullanılamıyor" der.

**RCC-KEEPALIVE-1 — bu guard idle sayacını BESLEMEZ.** Önceden buradan
`touch_remote_cc_gate_activity()` çağrılıyordu; router seviyesinde, yani JWT
doğrulamasından önce çalıştığı için kimliği doğrulanmamış bir çağıran (her
isteğinde 401 alan biri) kapıyı süresiz açık tutabiliyordu. Keep-alive
politikası artık tek yerde: `_keepalive.py` (bkz. o modülün docstring'i).
Bu guard yalnızca "kapı açık mı?" sorusunu yanıtlar.
"""
from __future__ import annotations

from fastapi import HTTPException

from ...guards.runtime_state import is_remote_cc_gate_open

_UNAVAILABLE = HTTPException(status_code=503, detail="Service unavailable")


async def remote_cc_gate_guard() -> None:
    """FastAPI dependency — `/remote-cc/*` route'larına `Depends(cf_guard)`'dan sonra eklenir."""
    if not is_remote_cc_gate_open():
        raise _UNAVAILABLE
