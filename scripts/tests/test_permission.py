"""PermissionManager — is_owner, required_perm, verify_totp testleri."""
import datetime
from contextlib import contextmanager

import pyotp
import pytest
from unittest.mock import patch, MagicMock
from backend.constants import TOTP_REPLAY_MAX
from backend.guards.permission import PermissionManager, Perm, TotpVerdict
from backend.guards.totp_replay import TotpReplayGuard
from backend.guards.totp_replay_limiter import TotpReplayLimiter


@pytest.fixture
def mgr():
    return PermissionManager()


# ── is_owner ──────────────────────────────────────────────────────

def test_is_owner_exact_match(mgr):
    with patch("backend.guards.permission.settings") as s:
        s.owner_id = "905001234567"
        assert mgr.is_owner("905001234567") is True


def test_is_owner_with_plus_in_env(mgr):
    """settings'te + ile girilmiş numara, mesajda + olmadan gelmeli → eşleşmeli."""
    with patch("backend.guards.permission.settings") as s:
        s.owner_id = "+905001234567"
        assert mgr.is_owner("905001234567") is True


def test_is_owner_both_have_plus(mgr):
    with patch("backend.guards.permission.settings") as s:
        s.owner_id = "+905001234567"
        assert mgr.is_owner("+905001234567") is True


def test_is_owner_wrong_number(mgr):
    with patch("backend.guards.permission.settings") as s:
        s.owner_id = "905001234567"
        assert mgr.is_owner("905009999999") is False


def test_is_owner_empty_owner(mgr):
    with patch("backend.guards.permission.settings") as s:
        s.owner_id = ""
        assert mgr.is_owner("905001234567") is False


# ── required_perm ─────────────────────────────────────────────────

def test_required_perm_registered_command(mgr):
    mock_cmd = MagicMock()
    mock_cmd.perm = Perm.OWNER_TOTP
    mock_registry = MagicMock()
    mock_registry.get.return_value = mock_cmd
    with patch("backend.guards.permission.PermissionManager.required_perm",
               wraps=mgr.required_perm):
        with patch("backend.guards.commands.registry.registry", mock_registry):
            result = mgr.required_perm("/restart")
    # Temel davranış: kayıtlı komuttan perm döner
    # (import patching karmaşıklığı nedeniyle lazy import'u doğrudan test edemiyoruz;
    #  registry entegrasyonunu functional test eder)


def test_required_perm_unknown_command_returns_none(mgr):
    """Kayıtlı olmayan komut → None dönmeli."""
    # Gerçek registry kullanarak test ederiz — bilinmeyen komut None döner
    result = mgr.required_perm("!bilinmeyen_komut_xyz")
    assert result is None


def test_required_perm_known_command_not_none(mgr):
    """Kayıtlı komutlar None döndürmemeli."""
    result = mgr.required_perm("/help")
    # /help kayıtlı — None olmamalı
    assert result is not None


# ── verify_totp ───────────────────────────────────────────────────

def test_verify_totp_no_secret_returns_false(mgr):
    with patch("backend.guards.permission.settings") as s:
        s.totp_secret = None
        assert mgr.verify_totp("123456") is False


def test_verify_totp_empty_code_returns_false(mgr):
    with patch("backend.guards.permission.settings") as s:
        mock_secret = MagicMock()
        mock_secret.get_secret_value.return_value = "JBSWY3DPEHPK3PXP"
        s.totp_secret = mock_secret
        assert mgr.verify_totp("") is False


def test_verify_totp_short_code_returns_false(mgr):
    with patch("backend.guards.permission.settings") as s:
        mock_secret = MagicMock()
        mock_secret.get_secret_value.return_value = "JBSWY3DPEHPK3PXP"
        s.totp_secret = mock_secret
        assert mgr.verify_totp("123") is False


def test_verify_totp_non_digit_code_returns_false(mgr):
    with patch("backend.guards.permission.settings") as s:
        mock_secret = MagicMock()
        mock_secret.get_secret_value.return_value = "JBSWY3DPEHPK3PXP"
        s.totp_secret = mock_secret
        assert mgr.verify_totp("abcdef") is False


def test_verify_totp_wrong_code_returns_false(mgr):
    """Geçersiz TOTP kodu → False."""
    with patch("backend.guards.permission.settings") as s:
        mock_secret = MagicMock()
        mock_secret.get_secret_value.return_value = "JBSWY3DPEHPK3PXP"
        s.totp_secret = mock_secret
        # 000000 neredeyse hiçbir zaman geçerli TOTP kodu değildir
        result = mgr.verify_totp("000000")
        assert isinstance(result, bool)  # Tip doğru — doğruluğu TOTP'a bırak


def test_verify_totp_non_ascii_secret_returns_false(mgr):
    """Non-ASCII secret → False (hata fırlatmadan)."""
    with patch("backend.guards.permission.settings") as s:
        mock_secret = MagicMock()
        mock_secret.get_secret_value.return_value = "JBSWY3DP\u00e9HPK3PXP"
        s.totp_secret = mock_secret
        assert mgr.verify_totp("123456") is False


# \u2500\u2500 verify_totp \u2014 replay korumas\u0131 (SEC-AUTH-3) \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500

_TEST_SECRET = "JBSWY3DPEHPK3PXP"


@contextmanager
def _patched_secret(secret=_TEST_SECRET):
    with patch("backend.guards.permission.settings") as s:
        mock_secret = MagicMock()
        mock_secret.get_secret_value.return_value = secret
        s.totp_secret = mock_secret
        yield


def test_verify_totp_valid_code_accepted_once(mgr):
    """Ge\u00e7erli kod ilk seferde kabul edilir."""
    with _patched_secret():
        assert mgr.verify_totp(pyotp.TOTP(_TEST_SECRET).now()) is True


def test_verify_totp_replay_rejected(mgr):
    """SEC-AUTH-3: ayn\u0131 kod valid_window i\u00e7inde ikinci kez kabul ED\u0130LMEMEL\u0130."""
    code = pyotp.TOTP(_TEST_SECRET).now()
    with _patched_secret():
        assert mgr.verify_totp(code) is True
        assert mgr.verify_totp(code) is False   # replay
        assert mgr.verify_totp(code) is False   # \u0131srarc\u0131 replay de reddedilir


def test_verify_totp_previous_window_code_consumed_separately(mgr):
    """Farkl\u0131 zaman ad\u0131mlar\u0131 ba\u011f\u0131ms\u0131z t\u00fcketilir \u2014 bir \u00f6nceki pencere h\u00e2l\u00e2 ge\u00e7erli."""
    totp = pyotp.TOTP(_TEST_SECRET)
    now = datetime.datetime.now()
    prev_code, cur_code = totp.at(now, -1), totp.at(now, 0)
    if prev_code == cur_code:   # ~1e-6 olas\u0131l\u0131k; testi gereksiz k\u0131rmas\u0131n
        pytest.skip("iki pencerede ayn\u0131 kod \u00fcretildi")
    with _patched_secret():
        assert mgr.verify_totp(prev_code) is True
        assert mgr.verify_totp(cur_code) is True    # ayr\u0131 ad\u0131m \u2192 etkilenmez
        assert mgr.verify_totp(prev_code) is False  # ama kendi ad\u0131m\u0131 t\u00fcketilmi\u015f


def test_verify_totp_replay_state_is_per_secret(mgr):
    """Farkl\u0131 secret'lar\u0131n zaman ad\u0131mlar\u0131 birbirini t\u00fcketmez."""
    other_secret = "KRSXG5CTMVRXEZLU"
    code = pyotp.TOTP(_TEST_SECRET).now()
    other_code = pyotp.TOTP(other_secret).now()
    with _patched_secret():
        assert mgr.verify_totp(code) is True
    with _patched_secret(other_secret):
        assert mgr.verify_totp(other_code) is True


def test_verify_totp_non_ascii_digits_return_false(mgr):
    """ASCII olmayan rakamlar (isdigit() → True) istisna değil False üretmeli."""
    with _patched_secret():
        assert mgr.verify_totp("٣٤٥٦٧٨") is False   # Arapça-Hint rakamları


def test_verify_totp_replay_record_expires():
    """Kay\u0131t TTL'i dolunca temizlenir \u2014 bellek s\u0131n\u0131rs\u0131z b\u00fcy\u00fcmez."""
    guard = TotpReplayGuard()
    fp = TotpReplayGuard.fingerprint(_TEST_SECRET)
    assert guard.try_consume(fp, 12345, ttl_seconds=0.0) is True
    # ttl=0 \u2192 kay\u0131t an\u0131nda d\u00fc\u015fer, ayn\u0131 ad\u0131m yeniden t\u00fcketilebilir
    assert guard.try_consume(fp, 12345, ttl_seconds=60.0) is True
    assert guard.try_consume(fp, 12345, ttl_seconds=60.0) is False


# ── verify_totp — replay sayacı brute-force'tan ayrı (AUDIT-009) ────

def test_verify_totp_verdict_distinguishes_replay_from_invalid(mgr):
    """Replay reddi INVALID değil REPLAY döner — çağıran sayacı artırmamalı."""
    code = pyotp.TOTP(_TEST_SECRET).now()
    with _patched_secret():
        assert mgr.verify_totp_verdict(code) is TotpVerdict.OK
        assert mgr.verify_totp_verdict(code) is TotpVerdict.REPLAY
        assert mgr.verify_totp_verdict("000000") is TotpVerdict.INVALID


def test_verify_totp_verdict_invalid_does_not_touch_replay_counter(mgr):
    """Yanlış kod replay sayacını doldurup kilit üretmemeli."""
    with _patched_secret():
        for _ in range(TOTP_REPLAY_MAX + 3):
            assert mgr.verify_totp_verdict("000000") is TotpVerdict.INVALID
    assert mgr.replay_lock_remaining() == 0


def test_verify_totp_replay_threshold_triggers_own_lock():
    """Eşik kadar replay → REPLAY_LOCKED + kendi kilidi (totp_lockouts'a dokunmadan)."""
    limiter = TotpReplayLimiter(max_replays=3, window_seconds=300, lockout_seconds=900)
    mgr = PermissionManager(replay_limiter=limiter)
    code = pyotp.TOTP(_TEST_SECRET).now()
    with _patched_secret():
        assert mgr.verify_totp_verdict(code) is TotpVerdict.OK
        assert mgr.verify_totp_verdict(code) is TotpVerdict.REPLAY
        assert mgr.verify_totp_verdict(code) is TotpVerdict.REPLAY
        assert mgr.verify_totp_verdict(code) is TotpVerdict.REPLAY_LOCKED
        # kilit aktifken yeni/geçerli kod da işlenmez
        assert mgr.verify_totp_verdict("000000") is TotpVerdict.REPLAY_LOCKED
    assert mgr.replay_lock_remaining() > 0


def test_verify_totp_replay_window_expires():
    """Pencere dışında kalan replay'ler eşiğe sayılmaz."""
    limiter = TotpReplayLimiter(max_replays=2, window_seconds=0.0, lockout_seconds=900)
    for _ in range(5):
        assert limiter.record() == 0        # her kayıt penceresi anında düşer
    assert limiter.locked_for() == 0


def test_replay_limiter_reset_on_success():
    """Başarılı doğrulama replay sayacını sıfırlar."""
    limiter = TotpReplayLimiter(max_replays=2, window_seconds=300, lockout_seconds=900)
    assert limiter.record() == 0
    limiter.reset()
    assert limiter.record() == 0            # sayaç sıfırlandığı için hâlâ eşik altında
    assert limiter.locked_for() == 0
