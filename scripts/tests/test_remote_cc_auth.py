"""RemoteCcTokenService / RemoteCcClientCredentialsVerifier testleri — RCC-1.

Kapsam: HS256 üret/doğrula mutlu yol, scope daraltma, süre dolumu, bozuk imza,
yanlış `aud`, client_credentials sabit-zaman karşılaştırma.
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import jwt
from jwt.utils import base64url_decode, base64url_encode
from pydantic import SecretStr

from backend.guards import remote_cc_auth
from backend.guards.remote_cc_auth import (
    RemoteCcClientCredentialsVerifier,
    RemoteCcTokenService,
)

_JWT_SECRET = "test-jwt-secret-not-real-0123456789"


def _mock_settings(
    *,
    client_id: str = "dev-machine",
    client_secret: str = "s3cr3t",
    jwt_secret: str = _JWT_SECRET,
    ttl_minutes: int = 30,
    allowed_scopes: str = "chat,jobs:read,backlog:read",
) -> MagicMock:
    s = MagicMock()
    s.remote_cc_client_id = client_id
    s.remote_cc_client_secret = SecretStr(client_secret)
    s.remote_cc_jwt_secret = SecretStr(jwt_secret)
    s.remote_cc_token_ttl_minutes = ttl_minutes
    s.remote_cc_allowed_scopes_set = {p.strip() for p in allowed_scopes.split(",") if p.strip()}
    return s


# ── RemoteCcClientCredentialsVerifier — sabit-zaman karşılaştırma ────

def test_client_credentials_correct_pair_verifies():
    verifier = RemoteCcClientCredentialsVerifier()
    with patch.object(remote_cc_auth, "settings", _mock_settings()):
        assert verifier.verify("dev-machine", "s3cr3t") is True


def test_client_credentials_wrong_secret_rejected():
    verifier = RemoteCcClientCredentialsVerifier()
    with patch.object(remote_cc_auth, "settings", _mock_settings()):
        assert verifier.verify("dev-machine", "wrong") is False


def test_client_credentials_wrong_id_rejected():
    verifier = RemoteCcClientCredentialsVerifier()
    with patch.object(remote_cc_auth, "settings", _mock_settings()):
        assert verifier.verify("someone-else", "s3cr3t") is False


def test_client_credentials_unconfigured_fails_closed():
    """client_id/secret hiç tanımlanmamışsa (boş) doğrulama daima reddetmeli."""
    verifier = RemoteCcClientCredentialsVerifier()
    with patch.object(remote_cc_auth, "settings", _mock_settings(client_id="", client_secret="")):
        assert verifier.verify("dev-machine", "s3cr3t") is False


# ── RemoteCcTokenService — mutlu yol ─────────────────────────────────

def test_issue_then_verify_round_trip():
    service = RemoteCcTokenService()
    with patch.object(remote_cc_auth, "settings", _mock_settings()):
        token = service.issue("dev-machine", ["chat", "jobs:read"])
        claims = service.verify(token)
    assert claims is not None
    assert claims.sub == "dev-machine"
    assert claims.scope == ("chat", "jobs:read")
    assert claims.jti
    assert claims.exp > claims.iat


# ── Scope daraltma ─────────────────────────────────────────────────

def test_issue_narrows_scope_to_allowed_set():
    """İstemci izin verilenden fazla scope isterse fazlası sessizce düşer."""
    service = RemoteCcTokenService()
    with patch.object(remote_cc_auth, "settings", _mock_settings(allowed_scopes="chat,jobs:read")):
        token = service.issue("dev-machine", ["chat", "git:push", "unknown:scope"])
        claims = service.verify(token)
    assert claims is not None
    assert claims.scope == ("chat",)


def test_issue_empty_allowed_scopes_grants_nothing():
    service = RemoteCcTokenService()
    with patch.object(remote_cc_auth, "settings", _mock_settings(allowed_scopes="")):
        token = service.issue("dev-machine", ["chat", "jobs:read"])
        claims = service.verify(token)
    assert claims is not None
    assert claims.scope == ()


# ── Süre dolumu ────────────────────────────────────────────────────

def test_verify_rejects_expired_token():
    now = int(time.time())
    expired_payload = {
        "sub": "dev-machine", "aud": "remote-cc", "scope": ["chat"],
        "jti": "expired-jti", "iat": now - 3600, "exp": now - 1,
    }
    token = jwt.encode(expired_payload, _JWT_SECRET, algorithm="HS256")
    service = RemoteCcTokenService()
    with patch.object(remote_cc_auth, "settings", _mock_settings()):
        assert service.verify(token) is None


# ── Bozuk imza ─────────────────────────────────────────────────────

def _tamper_signature(token: str) -> str:
    """İmzanın çözülmüş baytlarında bir bit çevirir — TEST-FLAKY-1.

    Son base64url karakterini elle değiştirmek (`token[:-1] + "A"`) YETMEZ:
    HS256 imzası 32 bayt → 43 base64url karakteri, ve son karakter yalnızca 4
    anlamlı bit taşır; kalan 2 bit padding'dir ve çözümlemede atılır. Bu yüzden
    aynı 4-bitlik gruptaki karakterler (ör. 'A'/'B'/'C'/'D') tıpatıp aynı 32
    baytı çözer. İmza 'A' ile bitiyorsa — ki kodlayıcı kanonik biçim ürettiği
    için 16'da 1 ihtimalle biter — "bozulmuş" token gerçekte hiç bozulmamış
    olur, `verify()` doğru şekilde claim döner ve test ~%6 oranında sallanırdı
    (5000 koşuda 305 hata ölçüldü). Baytı çözüp bit çevirmek imzayı her
    seferinde deterministik olarak geçersiz kılar.
    """
    header, payload, signature = token.split(".")
    raw = base64url_decode(signature.encode("ascii"))
    flipped = bytes([raw[0] ^ 0x01]) + raw[1:]
    return f"{header}.{payload}.{base64url_encode(flipped).decode('ascii')}"


def test_verify_rejects_tampered_signature():
    service = RemoteCcTokenService()
    with patch.object(remote_cc_auth, "settings", _mock_settings()):
        token = service.issue("dev-machine", ["chat"])
        assert service.verify(_tamper_signature(token)) is None


def test_verify_rejects_token_signed_with_wrong_secret():
    now = int(time.time())
    payload = {
        "sub": "dev-machine", "aud": "remote-cc", "scope": ["chat"],
        "jti": "x", "iat": now, "exp": now + 60,
    }
    token = jwt.encode(payload, "a-completely-different-secret", algorithm="HS256")
    service = RemoteCcTokenService()
    with patch.object(remote_cc_auth, "settings", _mock_settings()):
        assert service.verify(token) is None


# ── Yanlış aud ─────────────────────────────────────────────────────

def test_verify_rejects_wrong_audience():
    now = int(time.time())
    payload = {
        "sub": "dev-machine", "aud": "some-other-audience", "scope": ["chat"],
        "jti": "x", "iat": now, "exp": now + 60,
    }
    token = jwt.encode(payload, _JWT_SECRET, algorithm="HS256")
    service = RemoteCcTokenService()
    with patch.object(remote_cc_auth, "settings", _mock_settings()):
        assert service.verify(token) is None


def test_verify_rejects_missing_audience_claim():
    now = int(time.time())
    payload = {"sub": "dev-machine", "scope": ["chat"], "jti": "x", "iat": now, "exp": now + 60}
    token = jwt.encode(payload, _JWT_SECRET, algorithm="HS256")
    service = RemoteCcTokenService()
    with patch.object(remote_cc_auth, "settings", _mock_settings()):
        assert service.verify(token) is None


# ── Yapılandırma eksikliği ───────────────────────────────────────────

def test_verify_fails_closed_when_jwt_secret_unconfigured():
    now = int(time.time())
    token = jwt.encode(
        {"sub": "x", "aud": "remote-cc", "scope": [], "jti": "j", "iat": now, "exp": now + 60},
        "whatever", algorithm="HS256",
    )
    service = RemoteCcTokenService()
    with patch.object(remote_cc_auth, "settings", _mock_settings(jwt_secret="")):
        assert service.verify(token) is None
