"""/git-on, /git-off, /git-status komutları — GITGATE-4.

`git.example.invalid` erişimini aç/kapatır. İki bağımsız parça birlikte
yönetilir (bkz. `features/git_gate/service.py`):
  - HTTPS: `routers/git_gate_proxy_router.py` gate'i (restart gerekmeden anlık).
  - SSH: ngrok yerel API'siyle açılan dinamik `gitea-ssh` TCP tüneli
    (adres her açılışta değişir — Telegram/WhatsApp mesajıyla iletilir).

Zaman pencereli otomatik kapanış YOK (kullanıcı kararı, GITGATE-USER-3):
yalnızca `/git-on` ve `/git-off` ile manuel açılıp kapanır.

`/git-on` → Perm.OWNER_TOTP (dışa açan yön, güçlü doğrulama).
`/git-off` → Perm.OWNER_CONFIRM (kill-switch — PUBGATE-CONFIRM-1 ile aynı
gerekçe: TOTP brute-force kilidi acil kapatmayı engellememeli).
`/git-status` → Perm.OWNER (salt okunur).
"""
from __future__ import annotations

from .registry import registry
from ..permission import Perm


def _split_ssh_url(ssh_url: str) -> tuple[str, str]:
    """`tcp://host:port` → (host, port)."""
    host_port = ssh_url.removeprefix("tcp://")
    host, _, port = host_port.partition(":")
    return host, port


class GitGateOnCommand:
    cmd_id      = "/git-on"
    perm        = Perm.OWNER_TOTP
    label       = "Git Erişimini Aç"
    description = "git.example.invalid'a HTTPS + SSH erişimini açar."
    usage       = "/git-on"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...features.git_gate import get_git_gate_service
        from ...i18n import t

        lang = session.get("lang", "tr")
        hostname = settings.git_gate_public_hostname
        result = await get_git_gate_service().open()

        if not hostname:
            await get_messenger().send_text(sender, t("git_gate.no_hostname", lang))
            return

        if result["ssh_url"]:
            ssh_host, ssh_port = _split_ssh_url(result["ssh_url"])
            msg = t("git_gate.opened", lang, hostname=hostname, ssh_host=ssh_host, ssh_port=ssh_port)
        else:
            msg = t("git_gate.opened_ssh_failed", lang, hostname=hostname)

        await get_messenger().send_text(sender, msg)


class GitGateOffCommand:
    cmd_id      = "/git-off"
    # Kill-switch — TOTP'suz (bkz. modül docstring, PUBGATE-CONFIRM-1 emsali).
    perm        = Perm.OWNER_CONFIRM
    label       = "Git Erişimini Kapat"
    description = "git.example.invalid erişimini kapatır (HTTPS + SSH)."
    usage       = "/git-off"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...features.git_gate import get_git_gate_service
        from ...i18n import t

        await get_git_gate_service().close()
        lang = session.get("lang", "tr")
        await get_messenger().send_text(sender, t("git_gate.closed", lang))


class GitGateStatusCommand:
    cmd_id      = "/git-status"
    perm        = Perm.OWNER
    label       = "Git Erişim Durumu"
    description = "git.example.invalid şu an açık mı, SSH tüneli aktif mi gösterir."
    usage       = "/git-status"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...features.git_gate import get_git_gate_service
        from ...i18n import t

        lang = session.get("lang", "tr")
        hostname = settings.git_gate_public_hostname or "git.example.invalid"
        status = get_git_gate_service().status()

        if not status["http_open"]:
            msg = t("git_gate.status_closed", lang)
        elif status["ssh_url"]:
            ssh_host, ssh_port = _split_ssh_url(status["ssh_url"])
            msg = t("git_gate.status_open", lang, hostname=hostname, ssh_host=ssh_host, ssh_port=ssh_port)
        else:
            msg = t("git_gate.status_open_no_ssh", lang, hostname=hostname)

        await get_messenger().send_text(sender, msg)


registry.register(GitGateOnCommand())
registry.register(GitGateOffCommand())
registry.register(GitGateStatusCommand())
