"""EXEC-FORCE-CANCEL-1 — `/force-cancel` (Telegram `/force_cancel`): iki onaylı zorla durdurma (SRP).

Akış (owner K4, 2026-10-30 — iki düğme, her adım 2 dk, oturuma bağlı):
  1. Proje: argüman, tek koşan proje ya da seçim listesi (`forcecancel_pick_<pid>`).
  2. "owner misin? Süren maddeler yarıda kesilir" → `forcecancel_ok1_<pid>` / `forcecancel_no`.
  3. "Son onay: ZORLA DURDUR" → `forcecancel_ok2_<pid>` / `forcecancel_no`.
  4. `ForceCanceller.cancel` → tek rapor mesajı.

Eski mesajdaki düğme, süresi dolmuş ya da sırası atlanmış onay hiçbir şey durdurmaz. İş `_force_cancel.py`'de.
Prefix kaydı `PREFIX_HANDLERS`'tadır (menu.py `_PREFIX`'e eklenir, OCP).
"""
from __future__ import annotations

import time
from typing import Callable

from ..adapters.messenger import get_messenger as _get_messenger
from ..i18n import t

PENDING_KEY = "_pending_force_cancel"
STEP_TTL_S = 120


def _lang(session: dict) -> str:
    return session.get("lang", "tr")


async def start_force_cancel(sender: str, project_arg: str, session: dict) -> None:
    from ..guards.runtime_state import get_active_backlog_project_ids

    lang = _lang(session)
    active = get_active_backlog_project_ids()
    if project_arg:
        await _ask(sender, project_arg, 1, session)
    elif len(active) == 1:
        await _ask(sender, active[0], 1, session)
    elif not active:
        await _get_messenger().send_text(sender, t("force_cancel.none_running", lang))
    else:
        await _get_messenger().send_buttons(
            sender, t("force_cancel.pick", lang),
            [{"id": f"forcecancel_pick_{pid}", "title": pid} for pid in active[:3]],
        )


async def _ask(sender: str, project_id: str, step: int, session: dict) -> None:
    lang = _lang(session)
    session[PENDING_KEY] = {"project_id": project_id, "step": step, "at": time.time()}
    yes_id, yes_title, text = (
        (f"forcecancel_ok1_{project_id}", t("force_cancel.yes1", lang), t("force_cancel.ask1", lang, project=project_id))
        if step == 1 else
        (f"forcecancel_ok2_{project_id}", t("force_cancel.yes2", lang), t("force_cancel.ask2", lang, project=project_id))
    )
    await _get_messenger().send_buttons(
        sender, text, [{"id": yes_id, "title": yes_title}, {"id": "forcecancel_no", "title": t("force_cancel.no", lang)}],
    )


def _valid(pending: object, project_id: str, step: int) -> bool:
    return (
        isinstance(pending, dict)
        and pending.get("project_id") == project_id
        and pending.get("step") == step
        and time.time() - float(pending.get("at", 0)) <= STEP_TTL_S
    )


async def _hp_force_cancel(sender: str, suffix: str, session: dict) -> None:
    """forcecancel_pick_<pid> | forcecancel_ok1_<pid> | forcecancel_ok2_<pid> | forcecancel_no."""
    lang = _lang(session)
    if suffix.startswith("pick_"):
        await _ask(sender, suffix[len("pick_"):], 1, session)
        return
    pending = session.pop(PENDING_KEY, None)
    if suffix.startswith("ok1_") and _valid(pending, suffix[len("ok1_"):], 1):
        await _ask(sender, suffix[len("ok1_"):], 2, session)
        return
    if suffix.startswith("ok2_") and _valid(pending, suffix[len("ok2_"):], 2):
        await _run(sender, suffix[len("ok2_"):], lang)
        return
    if suffix == "no":
        await _get_messenger().send_text(sender, t("force_cancel.kept", lang))
        return
    await _get_messenger().send_text(sender, t("force_cancel.expired", lang))


async def _run(sender: str, project_id: str, lang: str) -> None:
    from .backlog_executor._force_cancel import create_force_canceller

    messenger = _get_messenger()
    await messenger.send_text(sender, t("force_cancel.working", lang, project=project_id))
    report = await create_force_canceller().cancel(project_id)
    lines = [t(
        "force_cancel.done", lang, project=project_id, sessions=len(report.sessions_killed),
        tasks=report.tasks_cancelled, items=report.items_reset,
    )]
    if report.merge_aborted:
        lines.append(t("force_cancel.merge_aborted", lang))
    if not report.running:
        lines.append(t("force_cancel.was_idle", lang))
    tidied = getattr(report, "hygiene", None)
    if isinstance(tidied, dict):  # EXEC-STALE-CLEANUP-1
        trees, branches = tidied.get("trees") or {}, tidied.get("branches") or {}
        lines.append(t(
            "force_cancel.tidied", lang, branches=len(branches.get("retired") or []),
            trees=len(trees.get("removed") or []), kept=len(trees.get("kept") or []),
        ))
    lines += [f"⚠️ {problem}" for problem in report.problems]
    await messenger.send_text(sender, "\n".join(lines))


PREFIX_HANDLERS: list[tuple[str, Callable]] = [
    ("forcecancel_", _hp_force_cancel),
]
