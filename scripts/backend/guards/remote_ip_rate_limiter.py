"""IP-bazlı rate limiter + global circuit breaker — `/remote/*` için (REMOTE-7 SRP).

`rate_limiter.py`'deki `RateLimiter` (sliding window) sınıfını iki ayrı
pencere için tekrar kullanır:
  - per-IP  : tek bir IP'nin dakikada gönderebileceği istek sayısı.
  - global  : tüm IP'lerin toplamı — ani/dağıtık patlamalarda origin'i
              korumak için circuit breaker (WhatsApp/API rate limiter'larından
              farklı olarak tek bir sabit anahtar kullanır).

Bu modül DB/network/Telegram bilmez (SRP) — ban kararı ve bildirim
`routers/_remote_rate_limit_guard.py`'de, mevcut `remote_ban_repo` (REMOTE-CF-3)
ile koordineli olarak (çift sayaç açmadan) verilir.
"""
from __future__ import annotations

from .rate_limiter import RateLimiter

_GLOBAL_KEY = "__global__"


class RemoteIpRateLimiter:
    """`/remote/*` route'ları için per-IP + global sliding window limiter."""

    def __init__(self, max_per_ip_per_minute: int = 30, max_global_per_minute: int = 300) -> None:
        self._per_ip = RateLimiter(max_per_minute=max_per_ip_per_minute)
        self._global = RateLimiter(max_per_minute=max_global_per_minute)

    def check_global(self) -> bool:
        """True → global circuit breaker sınırı aşılmadı."""
        return self._global.check(_GLOBAL_KEY)

    def check_ip(self, ip: str) -> bool:
        """True → bu IP için sınır aşılmadı."""
        return self._per_ip.check(ip)
