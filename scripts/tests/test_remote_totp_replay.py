"""Uzak web girişi / PTY TOTP'sinde replay koruması — SEC-REMOTE-TOTP-REPLAY-1.

`_RemoteTotpAuthenticator` eskiden `pyotp.TOTP.verify()` çağırıyordu; mesajlaşma
kanalında kullanılan bir kod ~90 sn boyunca uzak girişte yeniden kabul
ediliyordu. Artık `perm_mgr` ile ortak `TotpReplayGuard` örneğini kullanır.
"""
import asyncio
import datetime
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pyotp

from backend.guards.permission import PermissionManager, TotpVerdict
from backend.guards.remote_auth_guard import RemoteAuthGuard
from backend.guards.totp_replay import TotpReplayGuard
from backend.guards.totp_replay_limiter import TotpReplayLimiter

_SECRET = "JBSWY3DPEHPK3PXP"
_ADMIN_SECRET = "KRUGS4ZANFZSAYJA"


def _secret_mock(value: str) -> MagicMock:
    m = MagicMock()
    m.get_secret_value.return_value = value
    return m


@contextmanager
def _patched_settings(admin_secret: str = ""):
    """Her iki modülün `settings`'i aynı secret'larla yamanır."""
    with patch("backend.guards.permission.settings") as perm_s, \
         patch("backend.guards.remote_auth_guard.settings") as remote_s:
        for s in (perm_s, remote_s):
            s.totp_secret = _secret_mock(_SECRET)
            s.totp_secret_admin = _secret_mock(admin_secret)
        yield


def _shared_pair() -> tuple[PermissionManager, RemoteAuthGuard]:
    shared = TotpReplayGuard()
    return PermissionManager(replay_guard=shared), RemoteAuthGuard(replay_guard=shared)


def test_code_used_on_messenger_is_rejected_on_remote():
    """Kırmızı test: aynı kod önce perm_mgr, sonra RemoteAuthGuard → ikincisi reddedilir."""
    perm, remote = _shared_pair()
    code = pyotp.TOTP(_SECRET).now()
    with _patched_settings():
        assert perm.verify_totp(code) is True
        assert remote.verify_totp(code) is False
        assert remote.verify_totp_verdict(code) is TotpVerdict.REPLAY


def test_code_used_on_remote_is_rejected_on_messenger():
    perm, remote = _shared_pair()
    code = pyotp.TOTP(_SECRET).now()
    with _patched_settings():
        assert remote.verify_totp(code) is True
        assert perm.verify_totp_verdict(code) is TotpVerdict.REPLAY


def test_remote_code_is_single_use():
    remote = RemoteAuthGuard()
    code = pyotp.TOTP(_SECRET).now()
    with _patched_settings():
        assert remote.verify_totp_verdict(code) is TotpVerdict.OK
        assert remote.verify_totp_verdict(code) is TotpVerdict.REPLAY


def test_admin_secret_is_consumed_separately_from_owner_secret():
    """`totp_secret_admin` doluyken uzak kanal kendi secret'ıyla tüketir — adımlar karışmaz."""
    perm, remote = _shared_pair()
    with _patched_settings(admin_secret=_ADMIN_SECRET):
        assert perm.verify_totp(pyotp.TOTP(_SECRET).now()) is True
        assert remote.verify_totp(pyotp.TOTP(_ADMIN_SECRET).now()) is True


def _wrong_code() -> str:
    """Kabul penceresindeki hiçbir koda eşit olmayan 6 haneli kod."""
    totp = pyotp.TOTP(_SECRET)
    valid = {totp.at(totp.timecode(datetime.datetime.now()) * 30 + d * 30) for d in (-1, 0, 1)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in valid)


def test_remote_wrong_code_is_invalid_and_does_not_touch_replay_counter():
    limiter = TotpReplayLimiter(max_replays=1, window_seconds=300, lockout_seconds=900)
    remote = RemoteAuthGuard(replay_limiter=limiter)
    with _patched_settings():
        assert remote.verify_totp_verdict(_wrong_code()) is TotpVerdict.INVALID
    assert limiter.locked_for() == 0


def test_remote_replay_limiter_is_independent_from_perm_mgr():
    """Uzak kanaldaki ısrarlı replay `perm_mgr`'ı (dolayısıyla /restart TOTP'sini) kilitlemez."""
    shared = TotpReplayGuard()
    perm_limiter = TotpReplayLimiter(max_replays=2, window_seconds=300, lockout_seconds=900)
    remote_limiter = TotpReplayLimiter(max_replays=2, window_seconds=300, lockout_seconds=900)
    perm = PermissionManager(replay_guard=shared, replay_limiter=perm_limiter)
    remote = RemoteAuthGuard(replay_guard=shared, replay_limiter=remote_limiter)
    code = pyotp.TOTP(_SECRET).now()
    with _patched_settings():
        assert perm.verify_totp(code) is True
        assert remote.verify_totp_verdict(code) is TotpVerdict.REPLAY
        assert remote.verify_totp_verdict(code) is TotpVerdict.REPLAY_LOCKED
        assert remote.verify_totp_verdict(code) is TotpVerdict.REPLAY_LOCKED
    assert remote_limiter.locked_for() > 0
    assert perm_limiter.locked_for() == 0


def test_singletons_share_one_replay_guard():
    from backend.guards import perm_mgr, remote_auth_guard, totp_replay_guard
    assert perm_mgr._replay_guard is totp_replay_guard
    assert remote_auth_guard._totp_auth._replay_guard is totp_replay_guard
    assert remote_auth_guard._totp_auth._replay_limiter is not perm_mgr._replay_limiter


def _login_guard(verdict: TotpVerdict) -> RemoteAuthGuard:
    guard = RemoteAuthGuard()
    guard._password_auth = MagicMock(verify=MagicMock(return_value=True))
    guard._totp_auth = MagicMock(verify_verdict=MagicMock(return_value=verdict))
    guard._notifier = MagicMock(notify=AsyncMock(), notify_banned=AsyncMock())
    guard.is_banned = AsyncMock(return_value=(False, 0.0, False))
    return guard


def test_login_replayed_totp_fails_without_ban_failure():
    guard = _login_guard(TotpVerdict.REPLAY)
    with patch("backend.store.sqlite_store.remote_ban_record_failure", AsyncMock()) as fail:
        result = asyncio.run(guard.login("owner", "pw", "123456", "203.0.113.5", "ua"))
    assert result.success is False
    assert result.reason == "totp_replay"
    fail.assert_not_awaited()


def test_login_invalid_totp_still_records_ban_failure():
    guard = _login_guard(TotpVerdict.INVALID)
    with patch("backend.store.sqlite_store.remote_ban_record_failure", AsyncMock()) as fail:
        result = asyncio.run(guard.login("owner", "pw", "000000", "203.0.113.5", "ua"))
    assert result.success is False
    assert result.reason == "bad_totp"
    fail.assert_awaited_once_with("203.0.113.5:owner")
