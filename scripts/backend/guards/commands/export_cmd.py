"""/export komutu — .99rb yedek dosyası oluşturur ve messenger üzerinden gönderir.

Alt komutlar:
  /export              → essential yedek (mesajlar, planlar, takvim, görevler)
  /export full         → tüm veri (medya dahil, sınır yok)
  /export media        → essential + medya dosyaları
  /export env          → essential + ortam konfigürasyonu (token, webhook vb.)

Akış:
  ExportRunner.run(scope) → ExportService.create_backup(/tmp/backup_*.99rb)
      ↓
  MediaMessenger.send_document(path, caption)
      ↓
  os.unlink(tmp_path)

SEC-INJ-3: `env` kapsamı tüm secret'ları (totp_secret, api_key, anthropic_api_key,
messenger token'ları, CREDENTIAL_*) arşive yazar. Bu kapsam bu komuttan
çalıştırılmaz; owner TOTP akışı başlatılıp Perm.OWNER_TOTP taşıyan
`/export-env` komutuna devredilir (export_env_cmd.py). Buton yolu
(_dispatcher.py `export_env`) da execute() üzerinden geçtiği için aynı kapıya
takılır.

Rapor referansı: §5.2.
"""
from __future__ import annotations

import logging

from ._export_runner import ENV_EXPORT_CMD_ID, ExportRunner
from .registry import registry
from ..permission import Perm

logger = logging.getLogger(__name__)


class ExportCommand:
    """Yedek oluşturur ve gönderir.

    SRP: Yalnızca export akışını koordine eder.
    DIP: ExportService ve get_messenger() factory üzerinden alınır.
    """

    cmd_id      = "/export"
    perm        = Perm.OWNER
    button_id   = "cmd_export"
    label       = "Yedek Al"
    description = "Veri yedeklerini oluşturur ve dosya olarak gönderir."
    usage       = "/export [full|media]"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...i18n import t

        lang  = session.get("lang", "tr")
        sub   = arg.strip().lower()
        send  = get_messenger().send_text

        if not sub:
            messenger = get_messenger()
            buttons = [
                {"id": "export_essential", "title": t("backup.btn_essential", lang)},
                {"id": "export_full",      "title": t("backup.btn_full",      lang)},
                {"id": "export_media",     "title": t("backup.btn_media",     lang)},
                {"id": "export_env",       "title": t("backup.btn_env",       lang)},
            ]
            await messenger.send_buttons(sender, t("backup.scope_prompt", lang), buttons)
            return

        scope = self._resolve_scope(sub)
        if scope is None:
            await send(sender, t("backup.usage", lang))
            return

        # SEC-INJ-3: secret döken kapsam bu komutta çalıştırılmaz — owner TOTP iste.
        # Kod doğrulanınca handle_totp /export-env komutunu çalıştırır.
        if scope.include_env_config:
            session.start_totp(cmd=ENV_EXPORT_CMD_ID)
            await send(sender, t("backup.env_totp_prompt", lang))
            logger.warning(
                "/export env — secret içeren yedek istendi, owner TOTP soruldu (SEC-INJ-3)"
            )
            return

        await ExportRunner().run(sender, scope, lang)

    # ------------------------------------------------------------------
    # Özel yardımcılar
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_scope(sub: str):
        """Alt komut adına göre ExportScope döndür; bilinmeyende None."""
        from ...features.backup._scope import ExportScope

        if sub in ("", "essential"):
            return ExportScope.essential()
        if sub == "full":
            return ExportScope.full()
        if sub == "media":
            return ExportScope(include_media=True)
        if sub == "env":
            return ExportScope(include_env_config=True)
        return None


registry.register(ExportCommand())
