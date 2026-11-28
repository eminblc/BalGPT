"""Public gate (kill-switch) doğrulama katmanı — REMOTE-CF-4.

`/remote/*` route'larına router seviyesinde `Depends(public_gate_guard)`
olarak eklenir (FastAPI router-seviyesi bağımlılıkları route-seviyesinden
ÖNCE çalıştığı için `cf_guard`/oturum doğrulamasından önce). Varsayılan kapalı: yalnızca owner'ın
`/public-on` komutuyla (Perm.OWNER_TOTP) açtığı sürece istekler geçer;
`/public-off` veya 60 dk activity-idle-timeout ile tekrar kapanır
(bkz. `guards/runtime_state.py`, `guards/commands/public_gate_cmd.py`,
`main.py` idle-timeout döngüsü).

Kapı kapalıyken jenerik 503 döner — 403/401 gibi bir kod "böyle bir uç nokta
var ama yetkim yok" bilgisini sızdırır; 503 yalnızca "şu an kullanılamıyor"
der ve kill-switch'in varlığını/mekanizmasını gizler (kanal-nötr).

REMOTE-CF-5: touch'tan ÖNCEki kalan saniyeyi döndürür — `/remote/status`
nötr banner endpoint'i bu değeri `Depends(public_gate_guard)` cache'inden
okur (aynı istekte iki kez çağrılmaz, FastAPI dependency cache'i sayesinde).
Mevcut route'lar dönüş değerini yok sayabilir, geriye dönük uyumludur.

SEC-SKILL-P16A-013: `public_gate_guard` idle sayacına DOKUNMAZ — yalnızca
kapı açık mı diye bakar. Guard `cf_guard`'dan ve oturum doğrulamasından önce
çalıştığından, burada touch edilirse kimliksiz (403/401 alan) trafik kill-switch'in
boşta kapanmasını süresiz engelleyebiliyordu (RCC-KEEPALIVE-1'in `/remote` eşi).
Dokunuş `public_gate_touch` ile, oturum doğrulamasından SONRA yapılır
(`remote/_shared.py::_API_GUARDS`); WS route'ları kimlik doğrulamadan sonra
kendileri `touch_public_gate_activity()` çağırır.
"""
from __future__ import annotations

from fastapi import HTTPException

from ..guards.runtime_state import (
    get_public_gate_remaining_seconds,
    is_public_gate_open,
    touch_public_gate_activity,
)

_UNAVAILABLE = HTTPException(status_code=503, detail="Service unavailable")


async def public_gate_guard() -> float:
    """FastAPI dependency — `/remote/*` router seviyesinde; yalnızca kapı durumunu denetler (touch yok)."""
    if not is_public_gate_open():
        raise _UNAVAILABLE
    return get_public_gate_remaining_seconds()


async def public_gate_touch() -> None:
    """Idle sayacını sıfırlar — YALNIZCA cf_guard + oturum doğrulaması geçtikten sonra çalışmalı."""
    touch_public_gate_activity()
