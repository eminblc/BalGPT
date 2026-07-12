"""/cli-update komutu — bundled Claude Code CLI'yi npm registry'deki en güncel
sürüme günceller, ardından yalnızca Bridge servisini yeniden başlatır
(personal-agent'ın kendisi etkilenmez, API kesintiye uğramaz).

Neden gerekli: Claude Code CLI'nin `--effort` flag'ini hangi modellerde kabul
ettiği (bkz. `adapters/llm/bridge_provider.py::_supports_cli_effort`,
`features/menu.py`) Anthropic'in hiçbir API'sinden otomatik doğrulanamaz — bu
bilgi yalnızca dondurulmuş `node_modules/@anthropic-ai/claude-code` paketinin
kaynağında var. Anthropic yeni bir model çıkardığında genelde CLI'yi de o
modeli tanıyacak şekilde günceller; `ModelCatalogRefresher`
(`services/model_catalog_refresher.py`) günlük olarak yeni bir CLI sürümü var
mı diye bildirir, bu komut ise güncellemeyi owner TOTP arkasında fiilen uygular
(otomatik `npm install` güvenlik açısından istenmiyor — bkz. plan).

Yetki: OWNER_TOTP — matematik challenge + owner TOTP gerektirir (`/restart`,
`/project-delete` ile aynı seviye — canlı Bridge servisini etkileyen bir işlem).
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx

from .registry import registry
from ._runtime import detect_runtime
from ..permission import Perm

logger = logging.getLogger(__name__)

_NPM_REGISTRY_LATEST_URL = "https://registry.npmjs.org/@anthropic-ai/claude-code/latest"
_BRIDGE_DIR = Path(__file__).resolve().parent.parent.parent.parent / "claude-code-bridge"
_CLI_PACKAGE_JSON = _BRIDGE_DIR / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json"
_NPM_INSTALL_TIMEOUT = 120
_RESTART_TIMEOUT = 15


def _installed_version() -> str:
    try:
        return json.loads(_CLI_PACKAGE_JSON.read_text(encoding="utf-8")).get("version", "")
    except (OSError, ValueError):
        return ""


async def _latest_version() -> str:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(_NPM_REGISTRY_LATEST_URL)
        resp.raise_for_status()
        return resp.json().get("version", "")


async def _npm_install_latest() -> tuple[bool, str]:
    """`scripts/claude-code-bridge/` içinde `npm install` ile CLI'yi günceller."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "npm", "install", "@anthropic-ai/claude-code@latest",
            cwd=str(_BRIDGE_DIR),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=_NPM_INSTALL_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            return False, "npm install zaman aşımına uğradı"
        if proc.returncode != 0:
            return False, stderr_b.decode(errors="replace").strip()[:300] or "Bilinmeyen hata"
        return True, ""
    except Exception as exc:
        return False, str(exc)


async def _restart_bridge_only() -> tuple[bool, str]:
    """Yalnızca Bridge servisini ortama göre yeniden başlatır (personal-agent'a dokunmaz)."""
    runtime = detect_runtime()
    if runtime == "systemd":
        from ...services.bridge_monitor import restart_bridge_service
        return await restart_bridge_service()
    if runtime == "pm2":
        try:
            proc = await asyncio.create_subprocess_exec(
                "pm2", "restart", "99-bridge",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=_RESTART_TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                return False, "pm2 restart zaman aşımına uğradı"
            if proc.returncode == 0:
                return True, ""
            return False, stderr_b.decode(errors="replace").strip()[:300] or "Bilinmeyen hata"
        except Exception as exc:
            return False, str(exc)
    if runtime == "docker":
        try:
            from ...config import settings
            headers = {"X-Api-Key": settings.api_key.get_secret_value()}
            async with httpx.AsyncClient() as client:
                await client.post(f"{settings.claude_bridge_url}/restart", headers=headers, timeout=5)
            return True, ""
        except Exception as exc:
            return False, str(exc)
    return False, f"Bilinmeyen çalışma ortamı: {runtime}"


class CliUpdateCommand:
    cmd_id      = "/cli-update"
    perm        = Perm.OWNER_TOTP
    label       = "Claude Code CLI Güncelle"
    description = "Bundled Claude Code CLI'yi npm registry'deki en güncel sürüme günceller ve Bridge'i yeniden başlatır."
    usage       = "/cli-update"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...i18n import t

        lang = session.get("lang", "tr")
        messenger = get_messenger()

        installed = _installed_version()
        if not installed:
            await messenger.send_text(sender, t("cli_update.package_not_found", lang))
            return

        try:
            latest = await _latest_version()
        except Exception as exc:
            await messenger.send_text(sender, t("cli_update.registry_error", lang, error=str(exc)[:200]))
            return

        if not latest or latest == installed:
            await messenger.send_text(sender, t("cli_update.already_latest", lang, version=installed))
            return

        await messenger.send_text(sender, t("cli_update.updating", lang, installed=installed, latest=latest))

        ok, detail = await _npm_install_latest()
        if not ok:
            logger.error("/cli-update: npm install başarısız — %s", detail)
            await messenger.send_text(sender, t("cli_update.install_failed", lang, error=detail))
            return

        ok, detail = await _restart_bridge_only()
        if not ok:
            logger.error("/cli-update: bridge restart başarısız — %s", detail)
            await messenger.send_text(sender, t("cli_update.restart_failed", lang, error=detail))
            return

        logger.info("/cli-update: CLI %s -> %s güncellendi, bridge yeniden başlatıldı", installed, latest)
        await messenger.send_text(sender, t("cli_update.success", lang, version=latest))


registry.register(CliUpdateCommand())
