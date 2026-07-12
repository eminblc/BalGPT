"""ModelCatalogRefresher — günlük Anthropic model + Claude Code CLI sürüm kontrolü.

`BridgeMonitor` (`services/bridge_monitor.py`) ile aynı desen: `asyncio`
arka plan döngüsü, `main.py` lifespan'dan `start()`/`stop()` ile yönetilir.

İki bağımsız kontrol yapar:
  1. Yeni bir Claude modeli var mı (`ModelCatalog` üzerinden canlı Anthropic
     Models API) — varsa `/model {alias}` ile hemen kullanılabileceğini
     (restart gerekmeden) bildirir.
  2. Bundled Claude Code CLI'nin (`scripts/claude-code-bridge/node_modules/
     @anthropic-ai/claude-code`) npm registry'deki en güncel sürümden eski
     olup olmadığı — CLI güncellemeleri genelde yeni modellerin `--effort`
     desteğini de birlikte getirir (bkz. `guards/commands/cli_update_cmd.py`).

Sert kural: değişiklik/güncelleme YOKSA hiçbir Telegram bildirimi gönderilmez
(sessiz). İlk çalıştırmada yalnızca baseline kaydedilir, bildirim gönderilmez
— aksi halde her restart sonrası "N yeni model bulundu" yanlış alarmı olurdu.
Aynı CLI sürümü için tekrar tekrar (günlük) bildirim gönderilmez — bir kez
bildirilen `latest` sürüm `settings_repo`'da işaretlenir.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx

from ..config import settings

logger = logging.getLogger(__name__)

_KNOWN_MODELS_KEY = "known_model_ids"
_CLI_NOTIFIED_VERSION_KEY = "cli_update_notified_version"

_NPM_REGISTRY_LATEST_URL = "https://registry.npmjs.org/@anthropic-ai/claude-code/latest"
_CLI_PACKAGE_JSON = (
    Path(__file__).resolve().parent.parent.parent
    / "claude-code-bridge" / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json"
)


class ModelCatalogRefresher:
    """Günlük model + CLI sürüm kontrolü (BridgeMonitor deseni, SRP)."""

    def __init__(
        self,
        notify_fn: Callable[[str], Coroutine[Any, Any, None]],
        check_interval_seconds: int,
    ) -> None:
        self._notify = notify_fn
        self._check_interval = check_interval_seconds
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        logger.info("ModelCatalogRefresher başlatıldı (interval=%ds)", self._check_interval)

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    # ── İç döngü ──────────────────────────────────────────────────

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._check_interval)
            try:
                await self._check_models()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("ModelCatalogRefresher: model kontrolü başarısız: %s", exc)
            try:
                await self._check_cli_version()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("ModelCatalogRefresher: CLI sürüm kontrolü başarısız: %s", exc)

    async def _check_models(self) -> None:
        if not settings.owner_id:
            return
        from ..adapters.llm.model_catalog import derive_alias, get_model_catalog
        from ..i18n import t
        from ..store.repositories.settings_repo import user_setting_get, user_setting_set

        catalog = get_model_catalog()
        models = await catalog.refresh(force=True)
        if not models:
            return  # canlı API'ye erişilemedi — sessizce geç, baseline'a dokunma

        current_ids = {m.get("id") for m in models if m.get("id")}
        stored_raw = await user_setting_get(settings.owner_id, _KNOWN_MODELS_KEY)
        if stored_raw is None:
            # İlk çalıştırma — yalnızca baseline kaydedilir, bildirim YOK.
            await user_setting_set(settings.owner_id, _KNOWN_MODELS_KEY, json.dumps(sorted(current_ids)))
            return

        try:
            known_ids: set = set(json.loads(stored_raw))
        except (ValueError, TypeError):
            known_ids = set()
        new_ids = current_ids - known_ids
        if not new_ids:
            return  # değişiklik yok — sessiz, bildirim YOK

        await user_setting_set(settings.owner_id, _KNOWN_MODELS_KEY, json.dumps(sorted(current_ids)))
        for m in models:
            mid = m.get("id")
            if mid not in new_ids:
                continue
            display_name = m.get("display_name") or mid
            alias = derive_alias(display_name)
            await self._notify(
                t(
                    "model_catalog.new_model_detected", "tr",
                    display_name=display_name, model_id=mid, alias=alias,
                )
            )

    async def _check_cli_version(self) -> None:
        if not settings.owner_id:
            return
        if not _CLI_PACKAGE_JSON.is_file():
            return
        from ..i18n import t
        from ..store.repositories.settings_repo import user_setting_get, user_setting_set

        try:
            installed = json.loads(_CLI_PACKAGE_JSON.read_text(encoding="utf-8")).get("version", "")
        except (ValueError, OSError):
            return
        if not installed:
            return

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(_NPM_REGISTRY_LATEST_URL)
            resp.raise_for_status()
            latest = resp.json().get("version", "")
        if not latest or latest == installed:
            return  # aynı sürüm — sessiz, bildirim YOK

        already_notified = await user_setting_get(settings.owner_id, _CLI_NOTIFIED_VERSION_KEY)
        if already_notified == latest:
            return  # bu sürüm için zaten bildirim gönderildi — günlük spam yapma

        await user_setting_set(settings.owner_id, _CLI_NOTIFIED_VERSION_KEY, latest)
        await self._notify(
            t("model_catalog.new_cli_version", "tr", latest=latest, installed=installed)
        )
