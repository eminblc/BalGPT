"""/root-exit komutu — [DEPRECATED] CMD-PROJ-MERGE-1 ile /project none'a birleşti.

Geriye dönük uyumluluk için korunuyor; çağrı "/project none" ile aynı
ProjectFocusCommand'e delege edilir (OCP: yeni birleşik sınıf + ince alias shim).
"""
from __future__ import annotations

from .registry import registry
from ..permission import Perm
from .project_focus_cmd import ProjectFocusCommand

_delegate = ProjectFocusCommand()


class RootExitCommand:
    cmd_id      = "/root-exit"
    perm        = Perm.OWNER
    label       = "Root'tan Çık [Deprecated]"
    description = "[Deprecated — /project none kullanın] Root proje bağlamından çıkar; ana ajan 99-root diziniyle devam eder."
    usage       = "/root-exit"
    hidden      = True

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        await _delegate.execute(sender, "none", session)


registry.register(RootExitCommand())
