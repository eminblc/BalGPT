"""/root-project komutu — [DEPRECATED] CMD-PROJ-MERGE-1 ile /project'e birleşti.

Geriye dönük uyumluluk için korunuyor; tüm çağrılar aynı argümanla
ProjectFocusCommand'e delege edilir (OCP: yeni birleşik sınıf + ince alias shim).
"""
from __future__ import annotations

from .registry import registry
from ..permission import Perm
from .project_focus_cmd import ProjectFocusCommand

_delegate = ProjectFocusCommand()


class RootProjectCommand:
    cmd_id      = "/root-project"
    perm        = Perm.OWNER
    label       = "Root Proje Seç [Deprecated]"
    description = "[Deprecated — /project kullanın] Root ajana proje bağlamı atar; cwd ve CLAUDE.md o projeye göre değişir."
    usage       = "/root-project <proje-id>"
    hidden      = True

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        await _delegate.execute(sender, arg, session)


registry.register(RootProjectCommand())
