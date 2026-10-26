"""EXEC-ITEM-MODEL-1 — backlog sihirbazının "model kipi" adımı (SRP).

Paralel seçildikten sonra, model sorulmadan önce iki seçenek sunulur:

  * **Otomatik** (varsayılan, ilk satır): her madde kendi etiketine (`[@opus/high]`) ve kural
    tablosuna göre koşar. Ardından sorulan model + effort koşunun YEDEĞİdir — etiketi olmayan
    ve hiçbir kurala uymayan maddelerde kullanılır (bugünkü `model` / `effort` parametresi).
  * **Hepsini tek modelle zorla**: sorulan model + effort `force_model` / `force_effort` olarak
    gider; etiket ve kurallar yok sayılır. Effort zorlanınca thinking her maddede açılır, bu
    yüzden bu kipte thinking sorusu atlanır.

Seçim `pending["_model_mode"]`'da tutulur (gövdeye girmez). Gövdeye çevirme tek noktada:
`apply_model_mode` (`menu._trigger_backlog_executor` çağırır). Komut belirteci
(`/backlog run … force=opus/high`) zorlamayı zaten verdiyse kip ve model adımları atlanır.

Prefix kayıtları `PREFIX_HANDLERS`'tadır (menu.py `_PREFIX`'e eklenir, OCP).
"""
from __future__ import annotations

from typing import Callable

from ..adapters.messenger import get_messenger as _get_messenger
from ..i18n import t
from .backlog_executor.engines import DEFAULT_ENGINE_ID

MODE_KEY = "_model_mode"
MODE_AUTO = "auto"
MODE_FORCE = "force"
_MODES = (MODE_AUTO, MODE_FORCE)


def _pending_backlog(session: dict) -> dict | None:
    pending = session.get("_pending_parallel")
    return pending if isinstance(pending, dict) and pending.get("cmd") == "backlog" else None


def has_token_force(params: dict) -> bool:
    """Komut belirteci (`force=…`) zorlamayı zaten verdi mi?"""
    return bool(params.get("force_model") or params.get("force_effort"))


def mode_of(pending: dict | None) -> str:
    return (pending or {}).get(MODE_KEY, MODE_AUTO)


def is_force(pending: dict | None) -> bool:
    return mode_of(pending) == MODE_FORCE


def model_note(pending: dict | None, lang: str) -> str:
    """Model / effort sorusunun altına eklenen kip açıklaması."""
    return t(f"backlog_mode.note_{mode_of(pending)}", lang)


async def send_backlog_mode_step(sender: str, session: dict, pending: dict) -> None:
    """Paralel seçiminden sonraki adım: Otomatik / Zorla. Belirteç zorlamışsa doğrudan son soru."""
    lang = session.get("lang", "tr")
    if has_token_force(pending.get("params", {})):
        pending[MODE_KEY] = MODE_FORCE
        from . import menu

        await menu._ask_backlog_auto_continue(sender, session)
        return
    await _get_messenger().send_buttons(
        sender,
        t("backlog_mode.ask", lang),
        [
            {"id": f"backlogmode_{MODE_AUTO}", "title": t("backlog_mode.btn_auto", lang)},
            {"id": f"backlogmode_{MODE_FORCE}", "title": t("backlog_mode.btn_force", lang)},
        ],
    )


async def _hp_backlog_mode_select(sender: str, suffix: str, session: dict) -> None:
    """backlogmode_auto|force: kip kaydedilir, motor / model adımı gelir."""
    pending = _pending_backlog(session)
    lang = session.get("lang", "tr")
    if pending is None or suffix not in _MODES:
        await _get_messenger().send_text(sender, t("parallel.no_pending", lang))
        return
    pending[MODE_KEY] = suffix
    from .menu_engine import send_backlog_model_step

    await send_backlog_model_step(sender, lang, pending)


def _force_model_value(params: dict) -> str | None:
    """Sihirbazda seçilen takma adın zorlamada aynı modeli göstermesi.

    Claude Code'da `sonnet` / `opus` / `fable` takma adları sohbet kataloğunda eski sürümlerdir
    (Sonnet 4.6, Opus 4.8, Fable 5); zorlamada aynı yazım "ailenin güncel sürümü" demektir.
    Listede görülen model koşsun diye aile adıyla çakışan takma ad tam model kimliğine çevrilir.
    """
    alias = params.get("model")
    if not alias:
        return None
    if (params.get("engine") or DEFAULT_ENGINE_ID) != DEFAULT_ENGINE_ID:
        return alias
    from ..adapters.llm.llm_factory import resolve_model_alias
    from ..adapters.llm.model_catalog import FAMILY_CURRENT_ALIASES

    if alias in FAMILY_CURRENT_ALIASES and FAMILY_CURRENT_ALIASES[alias] != alias:
        return resolve_model_alias(alias) or alias
    return alias


def apply_model_mode(pending: dict) -> dict:
    """Gövdeye gidecek parametreler: Zorla kipinde model/effort → force_model/force_effort."""
    params = dict(pending.get("params", {}))
    if not is_force(pending) or has_token_force(params):
        return params
    force_model = _force_model_value(params)
    force_effort = params.get("effort")
    params.pop("model", None)
    params.pop("effort", None)
    params["thinking"] = False
    if force_model:
        params["force_model"] = force_model
    if force_effort:
        params["force_effort"] = force_effort
    return params


def summary_line(params: dict, lang: str) -> str:
    """Başlatma mesajındaki seçim satırı: Zorla X / Otomatik + yedek X."""
    if has_token_force(params):
        return t(
            "backlog_mode.launched_force", lang,
            model=params.get("force_model") or "—", effort=params.get("force_effort") or "—",
        )
    effort = params.get("effort") if params.get("thinking") else None
    return t(
        "backlog_mode.launched_auto", lang,
        model=params.get("model") or t("backlog_mode.cli_default", lang), effort=effort or "—",
    )


PREFIX_HANDLERS: list[tuple[str, Callable]] = [
    ("backlogmode_", _hp_backlog_mode_select),
]
