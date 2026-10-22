"""EXEC-CLOSING-1 — koşu sonu kapanış raporu: depo başına tek satırlık Telegram özeti (`_closing.py`)."""
from __future__ import annotations

import logging

from ._closing import ClosingReport, RepoReport, RepoState

logger = logging.getLogger(__name__)

# Kullanıcının bir şey yapması gereken durumlar mesajın başında ⚠️ ile işaretlenir.
_ATTENTION = frozenset({RepoState.DIVERGED, RepoState.AHEAD, RepoState.DIRTY, RepoState.LOCKED,
                        RepoState.WRONG_BRANCH, RepoState.REFUSED, RepoState.FAILED, RepoState.MISSING})


class ClosingMessenger:
    """Kapanış raporunu sahibine gönderir."""

    def __init__(self, lang: str = "tr") -> None:
        self._lang = lang

    def text(self, report: ClosingReport, project_name: str) -> str:
        from ...i18n import t

        repos = [report.main, *report.siblings]
        attention = any(r.state in _ATTENTION for r in repos)
        head = t("backlog.closing_header", self._lang, project=project_name, mark="⚠️" if attention else "✅")
        return "\n".join([head, *(self._line(t, r) for r in repos)])

    def _line(self, t, repo: RepoReport) -> str:
        line = t(f"backlog.closing_state_{repo.state.value}", self._lang, name=repo.name, detail=repo.detail)
        if repo.committed:
            line += t("backlog.closing_committed", self._lang, count=repo.committed)
        return line

    async def report(self, report: ClosingReport, project_name: str) -> None:
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings

            await get_messenger().send_text(settings.owner_id, self.text(report, project_name))
        except Exception as exc:  # noqa: BLE001
            logger.warning("ClosingMessenger: kapanış bildirimi gönderilemedi: %s", exc)
