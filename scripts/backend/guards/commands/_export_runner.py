"""ExportRunner — yedek arşivi üretir ve messenger üzerinden gönderir.

SRP: Yalnızca "kapsam → arşiv → gönder → geçici dosyayı sil" akışını yürütür.
     Kapsam çözümleme `/export` komutunda, TOTP kapısı `/export-env` komutundadır.

SEC-INJ-3: Aynı akış iki komut tarafından kullanılır —
  /export      (Perm.OWNER)       → secret içermeyen kapsamlar
  /export-env  (Perm.OWNER_TOTP)  → env config (token/secret) içeren kapsam
Kod tekrarı yerine ortak sınıf; her iki komut da bu akışa delege eder.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from ...security import private_tmp

logger = logging.getLogger(__name__)

ENV_EXPORT_CMD_ID = "/export-env"
"""Env config yedeğini üreten TOTP korumalı komutun kimliği (SSOT)."""


class ExportRunner:
    """Verilen kapsamla yedek üretir ve kullanıcıya dosya olarak gönderir.

    DIP: ExportService ve messenger factory üzerinden alınır.
    """

    async def run(self, sender: str, scope, lang: str) -> None:
        """Yedeği oluştur, gönder, geçici dosyayı temizle.

        Args:
            sender: Alıcı kimliği (owner).
            scope:  ExportScope — hangi verinin arşive gireceği.
            lang:   Mesaj dili.
        """
        from ...adapters.messenger import get_messenger, MediaMessenger
        from ...features.export_service import get_export_service
        from ...i18n import t

        send = get_messenger().send_text
        await send(sender, t("backup.export_start", lang))

        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        tmp_path  = await private_tmp.get_private_tmp().new_file_async(prefix=f"backup_{timestamp}_", suffix=".99rb")

        try:
            service  = get_export_service()
            manifest = await service.create_backup(scope, tmp_path)
        except Exception:
            logger.exception("Export komutu hatası")
            tmp_path.unlink(missing_ok=True)
            await send(sender, t("backup.export_error", lang))
            return

        if not tmp_path.exists():
            logger.error("Export dosyası oluşturuldu ancak bulunamadı: %s", tmp_path)
            await send(sender, t("backup.export_error", lang))
            return

        size_kb  = tmp_path.stat().st_size // 1024
        tables   = len(manifest.table_row_counts)
        files    = manifest.file_count
        caption  = t("backup.export_caption", lang,
                     size=size_kb, tables=tables, files=files)

        messenger = get_messenger()
        if isinstance(messenger, MediaMessenger):
            try:
                await messenger.send_document(sender, str(tmp_path), tmp_path.name, caption)
            except FileNotFoundError:
                logger.exception("Export dosyası gönderim öncesi kayboldu: %s", tmp_path)
                await send(sender, t("backup.export_send_error", lang))
            except Exception:
                logger.exception("Export dosyası gönderilemedi: %s", tmp_path)
                await send(sender, t("backup.export_send_error", lang))
        else:
            # Medya desteği yok — en azından özet gönder
            await send(sender, caption)

        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Geçici export dosyası silinemedi: %s", tmp_path)
