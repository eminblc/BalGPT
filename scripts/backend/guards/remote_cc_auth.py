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

RCC-11 — uzun ömürlü MCP token (Seçenek A, research/remote-cc-mcp-wrapper_
2026-08-11.md §7): `token_use` claim'i iki JWT ailesini ayırır — `"api"`
(yukarıdaki client_credentials akışı, varsayılan) | `"mcp"` (yalnızca
`/cc-token-new` komutu basar, `guards/commands/remote_cc_token_cmd.py`).
`issue()` (client_credentials, `_auth.py`) bu ikinci aileyi HİÇ üretmez —
yalnızca ayrı `issue_mcp()` metodu üretir, dolayısıyla "client_credentials
MCP token basmaz" garantisi çağrı grafiğinden statik olarak görülebilir.
MCP token'ların tekil-aktif-token / anında-iptal modeli `gen` claim'i +
`RemoteCcMcpTokenGenerationStore` (settings_repo tabanlı sayaç) ile
uygulanır: `/cc-token-new` VE `/cc-token-revoke` sayacı artırır, `routers/
remote_cc/_jwt_guard.py` her `token_use=mcp` istekte güncel sayacı JWT'nin
`gen`'iyle karşılaştırır — uyuşmazsa token (süresi dolmamış olsa bile)
reddedilir.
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

# RCC-11 — settings_repo (user_settings) anahtarları, tek-aktif-MCP-token modeli.
_MCP_GENERATION_KEY = "remote_cc_mcp_token_generation"
_MCP_ACTIVE_KEY     = "remote_cc_mcp_token_active"
_MCP_ISSUED_AT_KEY  = "remote_cc_mcp_token_issued_at"
_MCP_EXPIRES_AT_KEY = "remote_cc_mcp_token_expires_at"


@dataclass(frozen=True)
class RemoteCcTokenClaims:
    """Doğrulanmış access token'ın claim'leri (`RemoteCcTokenService.verify()` dönüşü)."""
    sub: str
    scope: tuple[str, ...]
    jti: str
    iat: int
    exp: int
    token_use: str = "api"    # RCC-11: "api" (client_credentials) | "mcp" (/cc-token-new)
    gen: int | None = None    # RCC-11: yalnızca token_use="mcp" için anlamlı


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
            "token_use": "api",
        }
        secret = settings.remote_cc_jwt_secret.get_secret_value()
        return jwt.encode(payload, secret, algorithm=_JWT_ALGORITHM)

    def issue_mcp(self, subject: str, generation: int) -> str:
        """RCC-11 — uzun ömürlü MCP token üretir; yalnızca `/cc-token-new` çağırır.

        `issue()`'dan (client_credentials) BİLEREK ayrı bir metot: o akış bu
        metodu hiç referans almaz, "client_credentials yolu MCP token
        basmaz" garantisi böylece çağrı grafiğinden statik olarak görülebilir.
        Scope istemciden gelmez — `settings.remote_cc_mcp_allowed_scopes_set`
        (chat HARİÇ, yalnızca `_tools.py` registry tool'ları) sabit olarak
        verilir. TTL gün cinsindendir (`remote_cc_mcp_token_ttl_days`) —
        `remote_cc_token_ttl_minutes`'tan çok daha uzun ömürlü olduğu için
        ayrı bir ayar/birim. `generation`, çağıranın (`RemoteCcMcpToken
        GenerationStore`) o an bastığı sayaç değeridir — `gen` claim'ine
        aynen yazılır.
        """
        granted_scope = sorted(settings.remote_cc_mcp_allowed_scopes_set)
        now = int(time.time())
        payload = {
            "sub": subject,
            "aud": _TOKEN_AUDIENCE,
            "scope": granted_scope,
            "jti": uuid.uuid4().hex,
            "iat": now,
            "exp": now + settings.remote_cc_mcp_token_ttl_days * 86400,
            "token_use": "mcp",
            "gen": generation,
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
                token_use=payload.get("token_use", "api"),
                gen=payload.get("gen"),
            )
        except (jwt.PyJWTError, KeyError) as exc:
            logger.debug("remote_cc_auth: token doğrulama başarısız: %s", exc)
            return None


@dataclass(frozen=True)
class RemoteCcMcpTokenState:
    """`RemoteCcMcpTokenGenerationStore` durumu — `/cc-token-status` bunu render eder."""
    generation: int
    active: bool
    issued_at: float | None
    expires_at: float | None


class RemoteCcMcpTokenGenerationStore:
    """RCC-11 — tek-aktif-MCP-token modeli için generation sayacı (settings_repo, SRP).

    `/cc-token-new` VE `/cc-token-revoke` her ikisi de generation'ı artırır —
    `new` yeni değeri basılan JWT'nin `gen` claim'ine yazar (`active=True`),
    `revoke` yalnızca sayacı artırıp `active=False` işaretler (yeni token
    basılmaz). Böylece önceden basılmış HER token — süresi dolmamış olsa
    bile — bir sonraki `new`/`revoke` çağrısında anında geçersiz olur:
    `routers/remote_cc/_jwt_guard.py` her `token_use=mcp` istekte `state()`'i
    okuyup JWT'nin `gen` claim'iyle karşılaştırır (jti blacklist YOK —
    tasarım gereği tek bir global sayaç yeterli, çünkü aynı anda yalnızca
    bir MCP token "aktif" kabul edilir).

    Tek kullanıcılı sistem: durum `settings.owner_id` altında `user_settings`
    tablosunda tutulur (`/public-on` ↔ `public_gate_open` ile aynı desen,
    bkz. `guards/commands/public_gate_cmd.py`). Eşzamanlı iki `/cc-token-new`
    çağrısı arasında kilit YOK — tek-owner WhatsApp/Telegram akışında bu risk
    diğer sayaç tabanlı özelliklerle (ör. `runtime_state`'teki public-gate
    uzatma sayacı) aynı gerekçeyle kabul edilebilir kabul edildi.
    """

    async def state(self) -> RemoteCcMcpTokenState:
        from ..store.repositories.settings_repo import user_setting_get

        owner = settings.owner_id
        gen_raw     = await user_setting_get(owner, _MCP_GENERATION_KEY, "0")
        active_raw  = await user_setting_get(owner, _MCP_ACTIVE_KEY, "0")
        issued_raw  = await user_setting_get(owner, _MCP_ISSUED_AT_KEY, None)
        expires_raw = await user_setting_get(owner, _MCP_EXPIRES_AT_KEY, None)
        return RemoteCcMcpTokenState(
            generation=int(gen_raw or "0"),
            active=active_raw == "1",
            issued_at=float(issued_raw) if issued_raw else None,
            expires_at=float(expires_raw) if expires_raw else None,
        )

    async def issue_new(self) -> RemoteCcMcpTokenState:
        """Generation'ı artırır + `active=True` + issued/expires_at damgalar."""
        from ..store.repositories.settings_repo import user_setting_set

        current = await self.state()
        now = time.time()
        new_state = RemoteCcMcpTokenState(
            generation=current.generation + 1,
            active=True,
            issued_at=now,
            expires_at=now + settings.remote_cc_mcp_token_ttl_days * 86400,
        )
        owner = settings.owner_id
        await user_setting_set(owner, _MCP_GENERATION_KEY, str(new_state.generation))
        await user_setting_set(owner, _MCP_ACTIVE_KEY, "1")
        await user_setting_set(owner, _MCP_ISSUED_AT_KEY, str(new_state.issued_at))
        await user_setting_set(owner, _MCP_EXPIRES_AT_KEY, str(new_state.expires_at))
        return new_state

    async def revoke(self) -> RemoteCcMcpTokenState:
        """Generation'ı artırır + `active=False` — basılmış her token anında geçersiz."""
        from ..store.repositories.settings_repo import user_setting_set

        current = await self.state()
        new_state = RemoteCcMcpTokenState(
            generation=current.generation + 1,
            active=False,
            issued_at=current.issued_at,
            expires_at=current.expires_at,
        )
        owner = settings.owner_id
        await user_setting_set(owner, _MCP_GENERATION_KEY, str(new_state.generation))
        await user_setting_set(owner, _MCP_ACTIVE_KEY, "0")
        return new_state
