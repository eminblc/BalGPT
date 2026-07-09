"""/upload-file komutu — Telegram üzerinden dosya yükleme akışını başlatır (UPLOAD-1).

Yalnızca Telegram messenger'da aktiftir (MESSENGER_TYPE=telegram); diğer
platformlarda devre dışı olduğunu belirten bir mesaj gösterir.

Akış: /upload-file → proje seçim listesi (uploadproj_<id>) → hızlı dizin
seçimi (uploaddir_<kind>) veya özel yol girişi → dosya bekleniyor → upload_done.
Devamı: features/menu.py (_hp_upload_project_select, _hp_upload_dir_select,
_h_upload_done), routers/_text_router.py (_wiz_upload_path_input).
"""
from __future__ import annotations

from .registry import registry
from ..permission import Perm


class UploadFileCommand:
    cmd_id      = "/upload-file"
    perm        = Perm.OWNER
    label       = "Dosya Yükle"
    description = "Telegram üzerinden bilgisayarda seçtiğin bir klasöre dosya yükler (yalnızca Telegram)."
    usage       = "/upload-file"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...i18n import t

        lang      = session.get("lang", "tr")
        messenger = get_messenger()

        if settings.messenger_type.lower() != "telegram":
            await messenger.send_text(sender, t("upload.telegram_only", lang))
            return

        from ...features.file_upload import list_upload_targets

        targets = await list_upload_targets()
        if not targets:
            await messenger.send_text(sender, t("upload.no_targets", lang))
            return

        rows = [
            {
                "id": f"uploadproj_{p['id']}",
                "title": p["name"][:24],
                "description": p.get("path", "")[:50],
            }
            for p in targets
        ]
        await messenger.send_list(
            sender,
            t("upload.select_target", lang),
            [{"title": t("upload.section_title", lang), "rows": rows}],
        )


registry.register(UploadFileCommand())
