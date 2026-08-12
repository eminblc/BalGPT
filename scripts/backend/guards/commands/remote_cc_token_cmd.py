"""/cc-token-new, /cc-token-revoke, /cc-token-status komutları — RCC-11.

Uzun ömürlü MCP token yönetimi (research/remote-cc-mcp-wrapper_2026-08-11.md
§7, Seçenek A). RCC-9 (MCP sarmalayıcı, henüz yazılmadı) `claude mcp add` +
statik `Authorization: Bearer <token>` header'ı kullanacak — bu header hiçbir
yenileme kancası taşımadığından, RCC-1'in kısa ömürlü (`remote_cc_token_
ttl_minutes`, dakika) client_credentials JWT'sinden AYRI, uzun ömürlü
(`remote_cc_mcp_token_ttl_days`, gün) bir token türü gerekiyordu.

Üç ayrı `cmd_id` (`/cc-token new|revoke|status` yerine): `routers/
_text_router.py` izin kontrolünü YALNIZCA ilk boşluk-ayrılı token'a
(`text.split()[0]`) göre yapar — tek bir `/cc-token` komutu üç alt-eylem için
üç farklı `Perm` seviyesi taşıyamazdı. `/cc-on`/`/cc-off`/`/cc-status`
(`remote_cc_gate_cmd.py`) ve `/git-on`/`/git-off`/`/git-status`
(`git_gate_cmd.py`) ile aynı desen.

Yetki:
  /cc-token-new    → Perm.OWNER_TOTP    (/cc-on ile aynı seviye — üretim owner-onaylı)
  /cc-token-revoke → Perm.OWNER_CONFIRM (kill-switch — PUBGATE-CONFIRM-1 ile aynı
                      fail-safe gerekçe: TOTP kilidi acil iptali engellememeli)
  /cc-token-status → Perm.OWNER         (salt okunur)

SEC-L2: token DEĞERİ hiçbir `logger.*` çağrısına asla geçirilmez — yalnızca
`get_messenger().send_text()` ile owner'a gönderilir. Bu çağrı yolu
`log_outbound`'a hiç dokunmaz (guard/command katmanı doğrudan messenger'ı
çağırır, bkz. `remote_cc_gate_cmd.py`/`public_gate_cmd.py` ile aynı desen) ve
`whatsapp/cloud_api.py::send_text` yalnızca HATA durumunda Meta'nın yanıt
gövdesini loglar — giden mesaj metnini asla loglamaz. Loglanan tek şey
generation sayısıdır (`_auth.py::_peek_jti` ile aynı SEC-L2 deseni: token'ın
kendisi değil, kimliğini taşıyan küçük bir sayaç/kimlik).
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from .registry import registry
from ..permission import Perm
from ..remote_cc_auth import RemoteCcMcpTokenGenerationStore, RemoteCcTokenService

logger = logging.getLogger(__name__)

_SECONDS_PER_DAY = 86400


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")


class RemoteCcTokenNewCommand:
    cmd_id      = "/cc-token-new"
    perm        = Perm.OWNER_TOTP
    label       = "MCP Token Üret"
    description = "Uzun ömürlü MCP token üretir (önceki token'ı anında geçersiz kılar)."
    usage       = "/cc-token-new"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...i18n import t

        lang  = session.get("lang", "tr")
        store = RemoteCcMcpTokenGenerationStore()
        state = await store.issue_new()
        token = RemoteCcTokenService().issue_mcp("mcp", state.generation)

        logger.info(
            "remote_cc MCP token üretildi: generation=%d ttl_days=%d",
            state.generation, settings.remote_cc_mcp_token_ttl_days,
        )

        msg = t(
            "remote_cc.token_new", lang,
            generation=state.generation,
            token=token,
            ttl_days=settings.remote_cc_mcp_token_ttl_days,
            expires_at=_fmt_ts(state.expires_at),
            scope=", ".join(sorted(settings.remote_cc_mcp_allowed_scopes_set)) or "-",
        )
        await get_messenger().send_text(sender, msg)


class RemoteCcTokenRevokeCommand:
    cmd_id      = "/cc-token-revoke"
    # Kill-switch — TOTP'suz (bkz. modül docstring, PUBGATE-CONFIRM-1 emsali).
    perm        = Perm.OWNER_CONFIRM
    label       = "MCP Token İptal Et"
    description = "Aktif MCP token'ı anında geçersiz kılar."
    usage       = "/cc-token-revoke"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...i18n import t

        lang  = session.get("lang", "tr")
        state = await RemoteCcMcpTokenGenerationStore().revoke()

        logger.info("remote_cc MCP token iptal edildi: generation=%d", state.generation)

        await get_messenger().send_text(
            sender, t("remote_cc.token_revoked", lang, generation=state.generation),
        )


class RemoteCcTokenStatusCommand:
    cmd_id      = "/cc-token-status"
    perm        = Perm.OWNER
    label       = "MCP Token Durumu"
    description = "Aktif MCP token olup olmadığını, üretim/son kullanma zamanını gösterir."
    usage       = "/cc-token-status"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...i18n import t

        lang  = session.get("lang", "tr")
        state = await RemoteCcMcpTokenGenerationStore().state()

        if not state.active or state.expires_at is None:
            msg = t("remote_cc.token_status_inactive", lang)
        elif state.expires_at <= time.time():
            msg = t(
                "remote_cc.token_status_expired", lang,
                generation=state.generation, expires_at=_fmt_ts(state.expires_at),
            )
        else:
            remaining_days = max(0, int((state.expires_at - time.time()) // _SECONDS_PER_DAY))
            msg = t(
                "remote_cc.token_status_active", lang,
                generation=state.generation,
                issued_at=_fmt_ts(state.issued_at) if state.issued_at else "-",
                expires_at=_fmt_ts(state.expires_at),
                remaining_days=remaining_days,
                scope=", ".join(sorted(settings.remote_cc_mcp_allowed_scopes_set)) or "-",
            )
        await get_messenger().send_text(sender, msg)


registry.register(RemoteCcTokenNewCommand())
registry.register(RemoteCcTokenRevokeCommand())
registry.register(RemoteCcTokenStatusCommand())
