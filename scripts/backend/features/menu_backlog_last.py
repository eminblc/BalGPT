"""EXEC-LAST-SETTINGS-1 — `/backlog` sihirbazının ilk adımı + "en son ayarlarla başlat" (SRP).

Akış:

  * İlk adım (`send_first_step`): Çalıştır / Durum; projenin kaydı varsa özet ve
    `backloglast_show_<pid>` düğmesi de gelir. Kayıt yoksa ya da bozuksa adım bugünküyle aynıdır.
  * `backloglast_show_<pid>`: kapılar denenir, geçerse özet + "owner misin?".
  * `backloglast_ok_<nonce>`: kapılar yeniden denenir, ekranda görülen ayarlar normal başlatma
    yolundan (`menu._trigger_backlog_executor`) geçer.
  * `backloglast_no_<nonce>`: başlatmadan ilk adıma döner.

Onay oturuma bağlıdır, `CONFIRM_TTL_S` saniye geçerlidir ve tek kullanımlıktır; düğme tek
kullanımlık bir nonce taşır: aynı düğmeye ikinci kez basmak ya da eski bir mesajın düğmesi koşu
başlatmaz (bkz. `menu_backlog_stop.py`).

Prefix kayıtları `PREFIX_HANDLERS`'tadır (menu.py `_PREFIX`'e eklenir, OCP).
"""
from __future__ import annotations

import logging
import secrets
import time
from typing import Callable

from ..adapters.messenger import get_messenger as _get_messenger
from ..i18n import t
from .backlog_executor._last_settings import LastRunSettings, last_settings_store
from .backlog_executor._last_settings_gate import GateRefusal, default_gate
from .menu_backlog_last_summary import build_view, render_summary

logger = logging.getLogger(__name__)

PENDING_KEY = "_pending_backlog_last"
CONFIRM_TTL_S = 120
#: Telegram `callback_data` sınırı (bayt). Aşan düğme bütün mesajı düşürür; seçenek hiç eklenmez.
_BUTTON_ID_MAX_BYTES = 64


async def _offer_summary(project_id: str, lang: str) -> str | None:
    """İlk adımdaki özet; kayıt yok, bozuk ya da proje silinmişse None. Sihirbazı asla düşürmez."""
    try:
        from ..store.repositories import project_repo

        settings = last_settings_store().load(project_id)
        if settings is None or await project_repo.project_get(project_id) is None:
            return None
        return render_summary(await build_view(settings, default_gate()), lang)
    except Exception as exc:  # noqa: BLE001
        logger.warning("backlog son ayarlar: özet üretilemedi (%s): %s", project_id, exc)
        return None


async def send_first_step(sender: str, lang: str, project_id: str) -> None:
    """Sihirbazın ilk adımı (WhatsApp sınırı: en çok 3 düğme, başlık ≤ 20 karakter)."""
    text = t("backlog.select_action", lang)
    buttons = [
        {"id": f"backlog_run_{project_id}", "title": t("backlog.btn_run", lang)},
        {"id": "backlog_status", "title": t("backlog.btn_status", lang)},
    ]
    offer_id = f"backloglast_show_{project_id}"
    summary = await _offer_summary(project_id, lang) if len(offer_id.encode()) <= _BUTTON_ID_MAX_BYTES else None
    if summary:
        text = f"{text}\n\n{summary}"
        buttons.insert(0, {"id": offer_id, "title": t("backlog_last.btn_offer", lang)})
    await _get_messenger().send_buttons(sender, text, buttons)


async def _back_to_wizard(sender: str, session: dict, project_id: str) -> None:
    """Sihirbaza dön: proje hâlâ varsa aynı projenin ilk adımı, yoksa `/backlog`un kendi girişi."""
    from ..store.repositories import project_repo

    if await project_repo.project_get(project_id) is not None:
        await send_first_step(sender, session.get("lang", "tr"), project_id)
        return
    from ..guards.commands.backlog_cmd import BacklogCommand

    await BacklogCommand().execute(sender, "", session)


async def _refuse(sender: str, session: dict, project_id: str, refusal: GateRefusal) -> None:
    lang = session.get("lang", "tr")
    await _get_messenger().send_text(sender, t(f"backlog_last.{refusal.key}", lang, **refusal.args))
    await _back_to_wizard(sender, session, project_id)


async def _hp_show(sender: str, project_id: str, session: dict) -> None:
    """backloglast_show_<pid>: kapılar geçerse özet + "owner misin?"."""
    lang = session.get("lang", "tr")
    settings = last_settings_store().load(project_id)
    if settings is None:
        await _refuse(sender, session, project_id, GateRefusal("err_no_record"))
        return
    gate = default_gate()
    result = await gate.check(settings)
    if result.refusal is not None:
        await _refuse(sender, session, project_id, result.refusal)
        return
    nonce = secrets.token_hex(8)
    session[PENDING_KEY] = {
        "nonce": nonce, "at": time.time(), "project_id": project_id,
        "params": settings.params, "all_files": settings.all_files,
    }
    summary = render_summary(await build_view(settings, gate), lang)
    await _get_messenger().send_buttons(
        sender,
        f"{summary}\n\n{t('backlog_last.confirm_ask', lang)}",
        [
            {"id": f"backloglast_ok_{nonce}", "title": t("backlog_last.yes", lang)},
            {"id": f"backloglast_no_{nonce}", "title": t("backlog_last.no", lang)},
        ],
    )


def _take_pending(session: dict, nonce: str) -> dict | None:
    """Onayı tek kullanımlık alır. Başka nonce (eski düğme) açık onaya dokunmaz."""
    pending = session.get(PENDING_KEY)
    if not isinstance(pending, dict) or pending.get("nonce") != nonce:
        return None
    session.pop(PENDING_KEY, None)
    return pending if time.time() - float(pending.get("at", 0)) <= CONFIRM_TTL_S else None


async def _send_expired(sender: str, session: dict) -> None:
    await _get_messenger().send_text(sender, t("backlog_last.expired", session.get("lang", "tr")))


async def _hp_ok(sender: str, nonce: str, session: dict) -> None:
    """backloglast_ok_<nonce>: kapılardan yeniden geçer, normal başlatma yolunu çağırır."""
    from . import menu

    pending = _take_pending(session, nonce)
    if pending is None:
        await _send_expired(sender, session)
        return
    project_id = pending["project_id"]
    settings = LastRunSettings(pending["params"], all_files=pending["all_files"])
    result = await default_gate().check(settings)
    if result.refusal is not None:
        await _refuse(sender, session, project_id, result.refusal)
        return
    launch: dict = {"cmd": "backlog", "params": dict(settings.params)}
    if settings.all_files:
        launch["_all_backlog_files"] = list(result.files)
    session["_pending_parallel"] = launch
    if not await menu._trigger_backlog_executor(sender, session):
        await _back_to_wizard(sender, session, project_id)


async def _hp_no(sender: str, nonce: str, session: dict) -> None:
    """backloglast_no_<nonce>: başlatmaz, ilk adıma döner."""
    pending = _take_pending(session, nonce)
    if pending is None:
        await _send_expired(sender, session)
        return
    await _back_to_wizard(sender, session, pending["project_id"])


PREFIX_HANDLERS: list[tuple[str, Callable]] = [
    ("backloglast_show_", _hp_show),
    ("backloglast_ok_", _hp_ok),
    ("backloglast_no_", _hp_no),
]
