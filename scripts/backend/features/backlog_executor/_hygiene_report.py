"""EXEC-STALE-CLEANUP-1 — temizlik raporunun Telegram satırı (`_hygiene.py`; SRP: yalnız metin + gönderim)."""
from __future__ import annotations

import logging
from typing import Callable

from ._hygiene import HygieneReport

logger = logging.getLogger(__name__)

_KEPT_PREVIEW = 3


def hygiene_lines(translate: Callable[..., str], lang: str, report: HygieneReport, project: str) -> list[str]:
    """Özet satırları: silinen dal/ağaç tek satır; korunan kirli ağaç ve silinemeyen dal varsa birer satır."""
    lines: list[str] = []
    if report.retired or report.removed_trees:
        lines.append(translate("backlog.hygiene_done", lang, project=project, branches=report.retired, trees=report.removed_trees))
    if report.kept_trees:
        names = ", ".join(f"`{k.path.parent.name}/{k.path.name}`" for k in report.kept_trees[:_KEPT_PREVIEW])
        if len(report.kept_trees) > _KEPT_PREVIEW:
            names += f" … +{len(report.kept_trees) - _KEPT_PREVIEW}"
        lines.append(translate("backlog.hygiene_dirty_kept", lang, project=project, n=len(report.kept_trees), list=names))
    if report.branches.failed:
        lines.append(translate(
            "backlog.hygiene_failed", lang, project=project, n=len(report.branches.failed),
            list=", ".join(f"`{o.branch}`" for o in report.branches.failed[:_KEPT_PREVIEW]),
        ))
    return lines


class HygieneMessenger:
    """Zincir sonu temizlik satırını sahibine gönderir (zincir özetinin hemen ardından)."""

    def __init__(self, lang: str = "tr") -> None:
        self._lang = lang

    def text(self, report: HygieneReport, project_name: str) -> str:
        from ...i18n import t

        return "\n".join(hygiene_lines(t, self._lang, report, project_name))

    async def report(self, report: HygieneReport, project_name: str) -> None:
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings

            await get_messenger().send_text(settings.owner_id, self.text(report, project_name))
        except Exception as exc:  # noqa: BLE001
            logger.warning("HygieneMessenger: temizlik bildirimi gönderilemedi: %s", exc)
