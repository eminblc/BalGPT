"""EXEC-LAST-SETTINGS-1 — son ayarların kısa özeti (SRP: yalnız biçimleme).

`render_summary` saf işlevdir; o anki değerleri (`LastRunView`) `build_view` toplar. Madde sayısı
kayıttan değil dosyadan okunur: özet her zaman bugünü söyler.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
from dataclasses import dataclass
from pathlib import Path

from ..i18n import t
from .backlog_executor._auto_continue import auto_continue_cap
from .backlog_executor._last_settings import LastRunSettings
from .backlog_executor._last_settings_gate import LastRunGate
from .backlog_executor.parallel_policy import current_limits
from .backlog_executor.parser import BacklogParser
from .menu_backlog_mode import has_token_force, summary_line

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LastRunView:
    settings: LastRunSettings
    file_count: int
    open_items: int | None  # None: dosya okunamadı
    engine: str
    engine_is_project_default: bool
    auto_continue_cap: int


def _count_open_items(files: list[str], prefix: str) -> int | None:
    if not files:
        return None
    parser = BacklogParser()
    try:
        return sum(len(parser.get_pending_items(Path(path), prefix)) for path in files)
    except Exception as exc:  # noqa: BLE001 — özet sayı yüzünden düşmez
        logger.warning("backlog son ayarlar: madde sayılamadı: %s", exc)
        return None


async def build_view(settings: LastRunSettings, gate: LastRunGate) -> LastRunView:
    from ..config import get_settings
    from .menu_engine import _project_engine_id

    files = await gate.target_files(settings)
    chosen = settings.params.get("engine")
    return LastRunView(
        settings=settings,
        file_count=len(files),
        open_items=await asyncio.to_thread(_count_open_items, files, settings.params.get("prefix") or ""),
        engine=chosen or await _project_engine_id(settings.project_id),
        engine_is_project_default=not chosen,
        auto_continue_cap=auto_continue_cap(get_settings()),
    )


def _yes_no(value: object, lang: str) -> str:
    return t("backlog_last.yes_word" if value else "backlog_last.no_word", lang)


def _file_label(view: LastRunView, lang: str) -> str:
    if view.settings.all_files:
        return t("backlog_last.file_all", lang, n=view.file_count)
    return LastRunGate.file_label(view.settings)


def _items_line(view: LastRunView, lang: str) -> str:
    params = view.settings.params
    line = t(
        "backlog_last.line_items", lang,
        open="?" if view.open_items is None else view.open_items,
    )
    if params.get("prefix"):
        line += t("backlog_last.scope_prefix", lang, prefix=params["prefix"])
    if params.get("max_items"):
        line += t("backlog_last.scope_max", lang, n=params["max_items"])
    return line


def _parallel_line(params: dict, lang: str) -> str:
    parallel = params.get("parallel", 2)
    line = t("backlog_last.line_parallel", lang, n=parallel)
    if current_limits().needs_confirm(parallel):
        line += t("backlog_last.parallel_high", lang)
    if not has_token_force(params):  # zorlamada düşünme sorulmaz, effort açar
        line += t("backlog_last.line_thinking", lang, value=_yes_no(params.get("thinking"), lang))
    return line


def _engine_line(view: LastRunView, lang: str) -> str:
    key = "backlog_last.line_engine_default" if view.engine_is_project_default else "backlog_last.line_engine"
    return t(key, lang, engine=view.engine)


def _auto_continue_value(view: LastRunView, lang: str) -> str:
    """Koşunun göreceği değer: yoksa ayarın kendisi, tavanı aşan tavana çekilir (runner kuralı)."""
    wanted = view.settings.params.get("auto_continue")
    n = view.auto_continue_cap if wanted is None else min(wanted, view.auto_continue_cap)
    return t("auto_continue.times", lang, n=n) if n > 0 else t("auto_continue.off", lang)


def _defaults_line(settings: LastRunSettings, lang: str) -> str:
    fields = ", ".join(t(f"backlog_last.field_{name}", lang) for name in settings.defaulted)
    return t("backlog_last.line_defaults", lang, fields=fields)


def render_summary(view: LastRunView, lang: str) -> str:
    settings = view.settings
    params = settings.params
    when = datetime.datetime.fromtimestamp(settings.saved_at).strftime("%d.%m %H:%M")
    lines = [
        t("backlog_last.summary_title", lang, when=when),
        t("backlog_last.line_target", lang, project=settings.project_id, file=_file_label(view, lang)),
        _items_line(view, lang),
        _parallel_line(params, lang),
        summary_line(params, lang),
        _engine_line(view, lang),
        t("auto_continue.launched_line", lang, value=_auto_continue_value(view, lang)),
        t("backlog_last.line_notes", lang, value=_yes_no(params.get("analyze_comments"), lang)),
        t("backlog_last.line_dry", lang, value=_yes_no(params.get("dry_run"), lang)),
    ]
    if settings.defaulted:
        lines.append(_defaults_line(settings, lang))
    return "\n".join(lines)
