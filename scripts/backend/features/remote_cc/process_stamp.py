"""AUDIT-015 — süreç başlangıç damgası (tek kaynak).

`GET /remote-cc/jobs/{id}` ve `POST /remote-cc/chat` yanıtları bu damgayı
`server_started_at` alanında taşır: `rcc` istemcisi ardışık poll'lar arasında
değerin değiştiğini görürse sunucunun yeniden başladığını anlar ve o job'ı
beklemeyi bırakır. AUDIT-001 sunucu ayağını (restart'ta `queued`/`running`
job'ları `failed`'a çevirme) hallediyordu; bu modül aynı olayın istemci
tarafından **tespit edilebilir** olmasını sağlar — job kaydı silinmiş,
erişilemez olmuş ya da temizlik yapılamamış olsa bile damga değişir.

Değer modül ilk import edildiği anda donar; uvicorn süreç başlangıcına
pratikte eşittir (import zinciri startup'ta çözülür). `health.py`'nin
`api_uptime_seconds` göstergesi de aynı damgayı kullanır — iki ayrı
`time.time()` tutulsaydı "uptime 5 sn ama server_started_at 3 dk önce" gibi
kendi içinde çelişen bir rapor mümkün olurdu.
"""
from __future__ import annotations

import time

#: Süreç başlangıcı (unix epoch, UTC). Süreç ömrü boyunca sabittir.
SERVER_STARTED_AT: float = time.time()


def server_started_at() -> float:
    """Pydantic `default_factory` olarak kullanılabilen erişimci."""
    return SERVER_STARTED_AT


__all__ = ["SERVER_STARTED_AT", "server_started_at"]
