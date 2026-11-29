"""Guards paketi — her modül tek bir güvenlik sorumluluğu taşır (SRP).

Dışarıdan kullanım:
    from .guards import blacklist_mgr, rate_limiter, session_mgr, perm_mgr, dedup, Perm
"""
from .blacklist import BlacklistManager
from .permission import PermissionManager, Perm
from .rate_limiter import RateLimiter
from .session import SessionManager
from .deduplication import DedupGuard
from .runtime_state import record_status, get_last_status
from .output_filter import filter_response
from .capability_guard import CapabilityGuard
from .remote_auth_guard import RemoteAuthGuard
from .totp_replay import TotpReplayGuard
from ..constants import INBOUND_DEDUP_TTL, UNAUTHORIZED_NOTIFY_PER_MINUTE

blacklist_mgr    = BlacklistManager()
# SEC-REMOTE-TOTP-REPLAY-1: tüketilmiş TOTP adımlarının TEK kaydı — mesajlaşma
# kanalı (`perm_mgr`) ile uzak web girişi/PTY TOTP'si (`remote_auth_guard`)
# paylaşır; bir kanalda kullanılan kod öbüründe yeniden kabul edilmez.
totp_replay_guard = TotpReplayGuard()
perm_mgr         = PermissionManager(replay_guard=totp_replay_guard)
rate_limiter     = RateLimiter()
# SEC-AUTH-1: yetkisiz erişim bildirimleri için ayrı limiter — owner'ın istek
# bütçesini tüketmesin diye `rate_limiter` ile paylaşılmaz.
unauthorized_notify_limiter = RateLimiter(max_per_minute=UNAUTHORIZED_NOTIFY_PER_MINUTE)
session_mgr      = SessionManager()
dedup            = DedupGuard(ttl=INBOUND_DEDUP_TTL)  # BUG-RTE-4: Meta retry penceresini kapsar
capability_guard = CapabilityGuard()  # cfg=None → settings içsel olarak okunur
remote_auth_guard = RemoteAuthGuard(replay_guard=totp_replay_guard)  # REMOTE-CF-3 — parola+TOTP+session katmanı


# ── FastAPI Depends provider'ları (SOLID-DIP2) ───────────────────────────────
# Testlerde `app.dependency_overrides[get_session_mgr] = lambda: mock` şeklinde
# override edilir; singleton'a doğrudan bağımlılık ortadan kalkar.

def get_session_mgr() -> SessionManager:
    return session_mgr


def get_blacklist_mgr() -> BlacklistManager:
    return blacklist_mgr


def get_rate_limiter() -> RateLimiter:
    return rate_limiter


def get_unauthorized_notify_limiter() -> RateLimiter:
    return unauthorized_notify_limiter


def get_dedup() -> DedupGuard:
    return dedup


def get_perm_mgr() -> PermissionManager:
    return perm_mgr


def get_capability_guard() -> CapabilityGuard:
    return capability_guard


def get_remote_auth_guard() -> RemoteAuthGuard:
    return remote_auth_guard


__all__ = [
    "blacklist_mgr", "perm_mgr", "rate_limiter", "session_mgr", "dedup",
    "unauthorized_notify_limiter",
    "Perm", "record_status", "get_last_status",
    "filter_response",
    "capability_guard", "remote_auth_guard",
    # DI provider'ları
    "get_session_mgr", "get_blacklist_mgr", "get_rate_limiter",
    "get_unauthorized_notify_limiter",
    "get_dedup", "get_perm_mgr", "get_capability_guard", "get_remote_auth_guard",
]
