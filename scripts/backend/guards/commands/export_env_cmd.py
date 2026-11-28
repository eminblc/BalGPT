"""/export-env komutu — env config yedeği (SEC-INJ-3).

Neden ayrı komut:
  `env` kapsamı `totp_secret`, `api_key`, `anthropic_api_key`, WhatsApp/Telegram
  token'ları, CREDENTIAL_* site şifrelerini ve tarayıcı oturum çerezlerini arşive **düz metin** yazar
  (BACKUP_ENCRYPTION_KEY tanımlı değilse şifreleme de yoktur).
  `/export` komutu Perm.OWNER — TOTP istemez; secret dökümü bu seviyede olmamalı.
  İzin seviyesi komut sınıfının `perm` attribute'undan okunduğu için (SSOT),
  kapsam bazlı TOTP ancak ayrı bir komutla ifade edilebilir → OCP: mevcut
  ExportCommand'a dallanma eklenmez, yeni dosya + registry kaydı yapılır.

Akış (her iki giriş noktası da TOTP'ye çıkar):
  /export env  ya da  "Env Konfigürasyon" butonu
      → ExportCommand session.start_totp(cmd="/export-env")
      → handle_totp doğrularsa bu komut çalışır
  /export-env doğrudan yazılırsa
      → _text_router Perm.OWNER_TOTP görür → TOTP ister → bu komut çalışır

Kod tekrarı yok: arşiv üretme/gönderme akışı _export_runner.ExportRunner'da.
"""
from __future__ import annotations

import logging

from ._export_runner import ENV_EXPORT_CMD_ID, ExportRunner
from .registry import registry
from ..permission import Perm

logger = logging.getLogger(__name__)


class ExportEnvCommand:
    """Env config içeren yedeği owner TOTP doğrulamasından sonra üretir.

    SRP: Yalnızca kapsamı sabitler; üretim/gönderim ExportRunner'a delege edilir.
    """

    cmd_id      = ENV_EXPORT_CMD_ID
    perm        = Perm.OWNER_TOTP
    hidden      = True          # /help listesinde görünmez — giriş noktası `/export env`
    label       = "Env Yedeği"
    description = "Env config (token/secret) içeren yedek — owner TOTP gerektirir."
    usage       = "/export env"

    async def execute(self, sender: str, arg: str, session: dict) -> None:  # noqa: ARG002
        from ...features.backup._scope import ExportScope

        lang = session.get("lang", "tr")
        logger.warning(
            "Env config yedeği üretiliyor — owner TOTP doğrulandı (SEC-INJ-3)"
        )
        # Oturum çerezleri de secret sınıfında (SEC-SKILL-P16A-035): yalnız bu TOTP kapısından geçer.
        scope = ExportScope(include_env_config=True, include_browser_sessions=True)
        await ExportRunner().run(sender, scope, lang)


registry.register(ExportEnvCommand())
