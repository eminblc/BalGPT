"""`/remote-cc/*` IP tabanlı rate limiter — RCC-6 (SRP).

`guards/api_rate_limiter.py` ile aynı desen: mevcut `RateLimiter` (sliding
window, in-memory) sınıfı sabit eşiklerle örneklenir — ayrı bir settings alanı
yok, `api_rate_limiter.py`'nin `_api_limiter = RateLimiter(max_per_minute=60)`
satırıyla aynı gerekçe (research doc §4 katman 5'teki "ör. 5/dk/IP" bir örnek,
zorunlu config alanı değil).

İki ayrı eşik:
  general_rate_limiter — `/remote-cc/*`'a düşen TÜM istekler (router seviyesi).
  token_rate_limiter   — yalnızca `POST /auth/token` (kimlik doğrulama denemesi
                          başına daha sıkı limit; genel limitin ÜSTÜNE eklenir).

Restart'ta sıfırlanır — bu, in-memory rate limiter'lar için bu projedeki
mevcut davranıştır (kalıcı olması gereken güvenlik durumu, örn. başarısız
client_credentials kilidi, ayrı ve DB-destekli `store/repositories/
remote_cc_auth_repo.py`'dedir).
"""
from __future__ import annotations

from .rate_limiter import RateLimiter

_TOKEN_MAX_PER_MINUTE = 5
_GENERAL_MAX_PER_MINUTE = 60

token_rate_limiter = RateLimiter(max_per_minute=_TOKEN_MAX_PER_MINUTE)
general_rate_limiter = RateLimiter(max_per_minute=_GENERAL_MAX_PER_MINUTE)
