"""EXEC-ENGINE-PLUGGABLE-001 — backlog sihirbazının kodlama motoru adımları (SRP).

menu.py'nin backlog akışına tek bir uzatma noktasından bağlanır: paralel ve model kipi
(EXEC-ITEM-MODEL-1, `menu_backlog_mode.py`) seçildikten sonra `send_backlog_model_step`
çağrılır. Model sorusu kipin açıklamasını taşır (Otomatik → yedek model; Zorla → hepsi).

  * `BACKLOG_ENGINES` birden çok motor sunuyorsa → motor listesi (`backlogengine_<id>`).
  * Motor `claude-code` → bugünkü Claude model listesi (`backlogmodel_…`, menu.py) ve
    bugünkü effort → düşünme → otomatik devam adımları.
  * Başka motor → o motorun model listesi (`backlogemodel_<alias>` / `…default` = CLI'nin
    kendi varsayılanı) → motor effort tanıyorsa effort listesi (`backlogeeffort_<seviye>`;
    effort seçmek düşünmeyi açar) → otomatik devam sorusu.
  * Tek motor sunuluyorsa (varsayılan ayar) motor sorulmaz; projenin varsayılan motoru
    Claude dışıysa doğrudan onun model listesi gelir, değilse akış bugünküyle birebir aynı.

Prefix kayıtları `PREFIX_HANDLERS`'tadır (menu.py `_PREFIX`'e eklenir, OCP).
"""
from __future__ import annotations

import logging
from typing import Callable

from ..adapters.messenger import get_messenger as _get_messenger
from ..i18n import t
from .backlog_executor.engines import (
    DEFAULT_ENGINE_ID,
    EngineDescriptor,
    ProjectEngineConfig,
    get_engine_catalog,
    offered_engines,
)

logger = logging.getLogger(__name__)

_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_DEFAULT_MODEL_SUFFIX = "default"


def _engine_title(descriptor: EngineDescriptor) -> str:
    return f"🧪 {descriptor.label}" if descriptor.experimental else descriptor.label


async def _project_engine_id(project_id: str) -> str:
    """Projenin varsayılan motoru (metadata.executor_engine.engine); okunamazsa claude-code."""
    if not project_id:
        return DEFAULT_ENGINE_ID
    try:
        from ..store.repositories.project_repo import project_get

        config = ProjectEngineConfig.from_project(await project_get(project_id))
    except Exception as exc:  # noqa: BLE001 — menü adımı DB hatasında bugünkü akışa düşer
        logger.debug("menu_engine: proje motoru okunamadı (%s): %s", project_id, exc)
        return DEFAULT_ENGINE_ID
    descriptor = get_engine_catalog().get(config.engine)
    return descriptor.engine_id if descriptor is not None else DEFAULT_ENGINE_ID


async def send_backlog_model_step(sender: str, lang: str, pending: dict) -> None:
    """Paralel seçiminden sonraki adım: motor listesi ya da motorun model listesi."""
    from ..config import get_settings

    catalog = get_engine_catalog()
    offered = offered_engines(get_settings(), catalog)
    if len(offered) > 1:
        rows = [{"id": f"backlogengine_{d.engine_id}", "title": _engine_title(d)} for d in offered]
        await _get_messenger().send_list(
            sender, t("backlog_engine.ask", lang),
            [{"title": t("backlog_engine.section_title", lang), "rows": rows}],
        )
        return
    engine_id = await _project_engine_id(pending.get("params", {}).get("project_id", ""))
    await _send_engine_model_picker(sender, lang, pending, catalog.require(engine_id))


async def _send_engine_model_picker(sender: str, lang: str, pending: dict, descriptor: EngineDescriptor) -> None:
    from .menu_backlog_mode import model_note

    note = model_note(pending, lang)
    if descriptor.engine_id == DEFAULT_ENGINE_ID:
        from . import menu

        await menu._send_model_picker(sender, "backlogmodel_", "scan_model.ask_backlog", lang, note=note)
        return
    pending["_engine"] = descriptor.engine_id
    rows = [{"id": f"backlogemodel_{_DEFAULT_MODEL_SUFFIX}", "title": t("backlog_engine.btn_default_model", lang)}]
    rows += [{"id": f"backlogemodel_{m.alias}", "title": m.label} for m in descriptor.models]
    await _get_messenger().send_list(
        sender, t("backlog_engine.ask_model", lang, engine=descriptor.label) + f"\n\n{note}",
        [{"title": t("backlog_engine.section_models", lang), "rows": rows}],
    )


def _pending_backlog(session: dict) -> dict | None:
    pending = session.get("_pending_parallel")
    return pending if isinstance(pending, dict) and pending.get("cmd") == "backlog" else None


async def _reject(sender: str, session: dict) -> None:
    await _get_messenger().send_text(sender, t("parallel.no_pending", session.get("lang", "tr")))


async def _hp_backlog_engine_select(sender: str, suffix: str, session: dict) -> None:
    """backlogengine_<id>: koşunun motoru kaydedilir, motorun model listesi gelir."""
    pending = _pending_backlog(session)
    descriptor = get_engine_catalog().get(suffix)
    if pending is None or descriptor is None:
        await _reject(sender, session)
        return
    pending["params"]["engine"] = descriptor.engine_id
    await _send_engine_model_picker(sender, session.get("lang", "tr"), pending, descriptor)


async def _hp_backlog_engine_model_select(sender: str, suffix: str, session: dict) -> None:
    """backlogemodel_<alias>|default: model kaydedilir; effort ya da otomatik devam sorusu."""
    pending = _pending_backlog(session)
    descriptor = get_engine_catalog().get(pending.get("_engine")) if pending else None
    aliases = {m.alias for m in descriptor.models} if descriptor else set()
    if descriptor is None or (suffix != _DEFAULT_MODEL_SUFFIX and suffix not in aliases):
        await _reject(sender, session)
        return
    lang = session.get("lang", "tr")
    pending["params"]["model"] = None if suffix == _DEFAULT_MODEL_SUFFIX else suffix
    if descriptor.supports_effort:
        rows = [
            {"id": f"backlogeeffort_{level}", "title": t(f"effort.btn_{level}", lang)}
            for level in _EFFORT_ORDER if level in descriptor.effort_levels
        ]
        rows.append({"id": "backlogeeffort_none", "title": t("backlog_engine.btn_no_effort", lang)})
        await _get_messenger().send_list(
            sender, t("effort.ask_backlog", lang),
            [{"title": t("effort.section_title", lang), "rows": rows}],
        )
        return
    pending["params"]["effort"] = None
    pending["params"]["thinking"] = False
    await _ask_auto_continue(sender, session)


async def _hp_backlog_engine_effort_select(sender: str, suffix: str, session: dict) -> None:
    """backlogeeffort_<seviye>|none: effort kaydedilir (seçildiyse düşünme açık), otomatik devam sorusu."""
    pending = _pending_backlog(session)
    descriptor = get_engine_catalog().get(pending.get("_engine")) if pending else None
    if descriptor is None:
        await _reject(sender, session)
        return
    effort = suffix if suffix in descriptor.effort_levels else None
    pending["params"]["effort"] = effort
    pending["params"]["thinking"] = effort is not None
    await _ask_auto_continue(sender, session)


async def _ask_auto_continue(sender: str, session: dict) -> None:
    from . import menu

    await menu._ask_backlog_auto_continue(sender, session)


PREFIX_HANDLERS: list[tuple[str, Callable]] = [
    ("backlogengine_", _hp_backlog_engine_select),
    ("backlogemodel_", _hp_backlog_engine_model_select),
    ("backlogeeffort_", _hp_backlog_engine_effort_select),
]
