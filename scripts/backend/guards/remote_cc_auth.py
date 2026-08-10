"""RCC-1 — Uzak Claude Code API için HS256 JWT access token servisi.

`/remote-cc/*` (RCC-2, henüz yazılmadı) makine-makine erişimi için kısa ömürlü
JWT kullanır — `guards/remote_auth_guard.py`'deki insan girişi (parola+TOTP+
session cookie) akışından tamamen ayrı bir kimlik doğrulama yüzeyi:

  1. İstemci `client_id` + `client_secret` ile `POST /remote-cc/auth/token`'a
     istek yapar (`RemoteCcClientCredentialsVerifier` — sabit-zaman karşılaştırma).
  2. Doğrulama başarılıysa `RemoteCcTokenService.issue()` HS256 imzalı access
     token üretir; istenen `scope`, `settings.remote_cc_allowed_scopes_set` ile
     kesiştirilir (istemci config'te izin verilenden fazlasını isteyemez).
  3. Sonraki her istekte `RemoteCcTokenService.verify()` imza + `exp` + `aud`
     doğrular, geçerliyse claim'leri döner.

Refresh token YOK — istemci süresi dolunca client_credentials ile yeniden
token alır. Global iptal: `remote_cc_jwt_secret` rotasyonu veya `/cc-off`
(RCC-2) — tekil token iptali (jti blacklist) bu fazda kapsam dışı.

Detay: research/remote-cc-api_2026-08-10.md §4.
"""
from __future__ import annotations

import logging
import secrets
import time
import uuid
from dataclasses import dataclass

import jwt

from ..config import settings

logger = logging.getLogger(__name__)

_JWT_ALGORITHM = "HS256"
_TOKEN_AUDIENCE = "remote-cc"


@dataclass(frozen=True)
class RemoteCcTokenClaims:
    """Doğrulanmış access token'ın claim'leri (`RemoteCcTokenService.verify()` dönüşü)."""
    sub: str
    scope: tuple[str, ...]
    jti: str
    iat: int
    exp: int


class RemoteCcClientCredentialsVerifier:
    """`client_id` + `client_secret` doğrulaması — sabit-zaman karşılaştırma (SRP)."""

    def verify(self, client_id: str, client_secret: str) -> bool:
        expected_id = settings.remote_cc_client_id
        expected_secret = settings.remote_cc_client_secret.get_secret_value()
        if not expected_id or not expected_secret:
            logger.warning("remote_cc_auth: remote_cc_client_id/remote_cc_client_secret tanımlı değil")
            return False
        id_ok = secrets.compare_digest(client_id.encode("utf-8"), expected_id.encode("utf-8"))
        secret_ok = secrets.compare_digest(client_secret.encode("utf-8"), expected_secret.encode("utf-8"))
        return id_ok and secret_ok


class RemoteCcTokenService:
    """HS256 access token üretimi + doğrulaması (SRP).

    Claim'ler: `sub` (client_id), `aud="remote-cc"`, `scope`, `jti`, `iat`, `exp`.
    TTL: `settings.remote_cc_token_ttl_minutes` (varsayılan 30 dk).
    """

    def issue(self, subject: str, requested_scope: list[str]) -> str:
        """Yeni access token üretir.

        `requested_scope`, `settings.remote_cc_allowed_scopes_set` ile
        kesiştirilir — istemci config'te izin verilenden fazla scope alamaz.
        """
        allowed = settings.remote_cc_allowed_scopes_set
        granted_scope = sorted({s for s in requested_scope if s in allowed})
        now = int(time.time())
        payload = {
            "sub": subject,
            "aud": _TOKEN_AUDIENCE,
            "scope": granted_scope,
            "jti": uuid.uuid4().hex,
            "iat": now,
            "exp": now + settings.remote_cc_token_ttl_minutes * 60,
        }
        secret = settings.remote_cc_jwt_secret.get_secret_value()
        return jwt.encode(payload, secret, algorithm=_JWT_ALGORITHM)

    def verify(self, token: str) -> RemoteCcTokenClaims | None:
        """Token'ı doğrular; geçerliyse claim'leri, değilse `None` döner.

        Süre dolumu / bozuk imza / yanlış `aud` / eksik claim — hepsi `None`
        ile sonuçlanır; neden yalnızca debug logda kalır, istemciye asla sızmaz.
        """
        secret = settings.remote_cc_jwt_secret.get_secret_value()
        if not secret:
            logger.error("remote_cc_auth: remote_cc_jwt_secret tanımlı değil")
            return None
        try:
            payload = jwt.decode(token, secret, algorithms=[_JWT_ALGORITHM], audience=_TOKEN_AUDIENCE)
            return RemoteCcTokenClaims(
                sub=payload["sub"],
                scope=tuple(payload.get("scope", [])),
                jti=payload["jti"],
                iat=payload["iat"],
                exp=payload["exp"],
            )
        except (jwt.PyJWTError, KeyError) as exc:
            logger.debug("remote_cc_auth: token doğrulama başarısız: %s", exc)
            return None
