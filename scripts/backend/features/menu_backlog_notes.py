"""EXEC-POSTRUN-NOTES-1 — backlog sihirbazının son sorusu: "koşu bitince executor notlarını analiz edeyim mi?" (SRP).

Otomatik devam seçiminden sonra (ya da o soru sorulmadıysa hemen) sorulur:

  * `backlognotes_yes` → `params["analyze_comments"] = True`: zincir TEMİZ bitince ana klonda not analizi
    oturumu açılır (`backlog_executor/_notes_analysis.py`); `/cancel`, zorla iptal ve altyapı hatası analizi keser.
  * `backlognotes_no`  → bugünkü davranış.

Kuru çalışmada sorulmaz (not üretmez). Seçim başlangıç mesajında tek satırla görünür (`launched_line`).
Prefix kaydı `PREFIX_HANDLERS`'tadır (menu.py `_PREFIX`'e eklenir, OCP).
"""
from __future__ import annotations

from typing import Callable

from ..adapters.messenger import get_messenger as _get_messenger
from ..i18n import t

PARAM = "analyze_comments"


def _pending_backlog(session: dict) -> dict | None:
    pending = session.get("_pending_parallel")
    return pending if isinstance(pending, dict) and pending.get("cmd") == "backlog" else None


async def ask_notes_analysis(sender: str, session: dict) -> None:
    """Sihirbazın son adımı; kuru çalışmada sormadan başlatır."""
    from . import menu

    lang = session.get("lang", "tr")
    pending = _pending_backlog(session)
    if pending is None:
        await _get_messenger().send_text(sender, t("parallel.no_pending", lang))
        return
    if pending["params"].get("dry_run"):
        pending["params"][PARAM] = False
        await menu._trigger_backlog_executor(sender, session)
        return
    await _get_messenger().send_buttons(
        sender,
        t("backlog_notes.ask", lang),
        [
            {"id": "backlognotes_yes", "title": t("backlog_notes.yes", lang)},
            {"id": "backlognotes_no", "title": t("backlog_notes.no", lang)},
        ],
    )


async def _hp_backlog_notes_select(sender: str, suffix: str, session: dict) -> None:
    """backlognotes_yes | backlognotes_no — seçim kaydedilir, koşu başlatılır."""
    from . import menu

    pending = _pending_backlog(session)
    if pending is None:
        await _get_messenger().send_text(sender, t("parallel.no_pending", session.get("lang", "tr")))
        return
    pending["params"][PARAM] = suffix == "yes"
    await menu._trigger_backlog_executor(sender, session)


def launched_line(params: dict, lang: str) -> str | None:
    """Başlangıç mesajının satırı — yalnız analiz seçildiyse (kuru çalışmada hiç)."""
    if params.get("dry_run") or not params.get(PARAM):
        return None
    return t("backlog_notes.launched_yes", lang)


PREFIX_HANDLERS: list[tuple[str, Callable]] = [
    ("backlognotes_", _hp_backlog_notes_select),
]
