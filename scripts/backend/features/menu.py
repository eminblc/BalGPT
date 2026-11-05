"""Ana menü ve interactive reply handler (SRP).

WhatsApp buton/liste menü içerikleri ve reply yönlendirmesi burada.
Proje prefix handler'ları: menu_project.py
"""
from __future__ import annotations

import datetime
from typing import Callable

from ..adapters.messenger import get_messenger as _get_messenger
from ..i18n import t
from .menu_project import PREFIX_HANDLERS as _PROJECT_PREFIX_HANDLERS
from .menu_engine import PREFIX_HANDLERS as _ENGINE_PREFIX_HANDLERS
from .menu_backlog_force_cancel import PREFIX_HANDLERS as _FORCE_CANCEL_PREFIX_HANDLERS
from .menu_backlog_notes import (
    PREFIX_HANDLERS as _NOTES_PREFIX_HANDLERS,
    ask_notes_analysis,
    launched_line as _notes_launched_line,
)
from .menu_backlog_stop import (
    PREFIX_HANDLERS as _STOP_PREFIX_HANDLERS,
    ask_stop_confirm as ask_backlog_stop_confirm,
)
from .menu_backlog_last import (
    PREFIX_HANDLERS as _LAST_PREFIX_HANDLERS,
    send_first_step as _send_backlog_first_step,
)
from .menu_backlog_mode import (
    PREFIX_HANDLERS as _MODE_PREFIX_HANDLERS,
    apply_model_mode,
    is_force,
    model_note,
    send_backlog_mode_step,
    summary_line as _mode_summary_line,
)
from .backlog_executor._auto_continue import auto_continue_cap, auto_continue_options
from .backlog_executor._last_settings import remember_launch as _remember_backlog_launch
from .backlog_executor.parallel_policy import current_limits


# ── Exact-match handlers — signature: (sender, session) ──────────────────

async def _h_menu_chat(sender: str, session: dict) -> None:
    await _get_messenger().send_text(sender, t("menu.chat_mode", session.get("lang", "tr")))


async def _h_menu_plans(sender: str, session: dict) -> None:
    from .plans import list_plans, format_plan_list
    plans = await list_plans()
    await _get_messenger().send_text(sender, format_plan_list(plans, lang=session.get("lang", "tr")))


async def _h_menu_projects(sender: str, session: dict) -> None:
    from .projects import list_projects, format_project_list
    lang     = session.get("lang", "tr")
    projects = await list_projects()
    if not projects:
        await _get_messenger().send_buttons(
            sender,
            t("menu.no_projects", lang),
            [
                {"id": "project_new",  "title": t("menu.new_project_btn", lang)},
                {"id": "menu_chat",    "title": t("menu.chat_btn", lang)},
            ],
        )
    else:
        page = session.get("menu_page", 0)
        menu = format_project_list(projects, page, lang=lang)
        await _get_messenger().send_list(sender, t("menu.projects_title", lang), menu["sections"])


async def _h_project_new(sender: str, session: dict) -> None:
    await _get_messenger().send_text(sender, t("menu.new_project_prompt", session.get("lang", "tr")))
    session.start_project_name()


async def _h_wiz_auto_arch_yes(sender: str, session: dict) -> None:
    from .project_wizard import handle_auto_arch_reply
    await handle_auto_arch_reply(sender, "wiz_auto_arch_yes", session)


async def _h_wiz_auto_arch_no(sender: str, session: dict) -> None:
    from .project_wizard import handle_auto_arch_reply
    await handle_auto_arch_reply(sender, "wiz_auto_arch_no", session)


async def _h_wiz_arch_accept(sender: str, session: dict) -> None:
    # WIZ-LLM-4: Önizleme kabul edildi → AI önerileri session'da kalır,
    # seçenekler menüsüne geç. Gerçek scaffold tüketimi WIZ-LLM-5'te.
    from .project_wizard import ask_options
    await ask_options(sender, session)


async def _h_wiz_arch_edit(sender: str, session: dict) -> None:
    from .project_wizard import ask_arch_edit_input
    await ask_arch_edit_input(sender, session)


async def _h_wiz_arch_skip(sender: str, session: dict) -> None:
    # Önizleme atlandı → AI alanlarını temizle, seçenekler menüsüne geç.
    for key in ("wiz_ai_desc", "wiz_ai_arch", "wiz_ai_stack",
                "wiz_ai_dirs", "wiz_ai_prev_json"):
        session.pop(key, None)
    from .project_wizard import ask_options
    await ask_options(sender, session)


async def _h_wiz_options_confirm(sender: str, session: dict) -> None:
    from .project_wizard import handle_options_reply
    await handle_options_reply(sender, "wiz_options_confirm", session)


async def _h_wiz_path_keep(sender: str, session: dict) -> None:
    from .project_wizard import handle_path_keep
    await handle_path_keep(sender, session)


async def _h_wiz_path_change(sender: str, session: dict) -> None:
    from .project_wizard import ask_path_input
    await ask_path_input(sender, session)


async def _h_wiz_service_more(sender: str, session: dict) -> None:
    from .project_wizard import ask_service_name
    await ask_service_name(sender, session)


async def _h_wiz_show_summary(sender: str, session: dict) -> None:
    from .project_wizard import show_summary
    await show_summary(sender, session)


async def _h_wiz_confirm(sender: str, session: dict) -> None:
    from .project_wizard import confirm_create
    await confirm_create(sender, session)


async def _h_wiz_confirm_overwrite(sender: str, session: dict) -> None:
    # Mevcut dizin uyarısı onaylandı → bayrağı set et ve oluşturmaya devam et (O-2)
    from .project_wizard import confirm_create
    session.set_wizard_overwrite_confirmed()
    await confirm_create(sender, session)


async def _h_wiz_edit_options(sender: str, session: dict) -> None:
    from .project_wizard import handle_edit_summary
    await handle_edit_summary(sender, session)


async def _h_wiz_cancel(sender: str, session: dict) -> None:
    from .project_wizard import cancel_wizard
    await cancel_wizard(sender, session)


async def _h_menu_calendar(sender: str, session: dict) -> None:
    from .calendar import list_upcoming, format_event_list
    events = await list_upcoming()
    await _get_messenger().send_text(sender, format_event_list(events, lang=session.get("lang", "tr")))


async def _h_menu_history(sender: str, session: dict) -> None:
    from .history import get_recent_messages, format_history
    msgs = await get_recent_messages(sender, limit=15)
    await _get_messenger().send_text(sender, format_history(msgs, lang=session.get("lang", "tr")))


async def _h_menu_tasks(sender: str, session: dict) -> None:
    from .scheduler import list_active_tasks
    lang  = session.get("lang", "tr")
    tasks = await list_active_tasks()
    if not tasks:
        await _get_messenger().send_text(sender, t("menu.no_tasks", lang))
    else:
        lines = [t("menu.tasks_header", lang)]
        for task in tasks[:10]:
            nxt = datetime.datetime.fromtimestamp(task["next_run"]).strftime("%d.%m %H:%M") if task.get("next_run") is not None else "?"
            lines.append(f"• {task['description']} — {nxt}")
        await _get_messenger().send_text(sender, "\n".join(lines))


async def _h_cmd_lang(sender: str, session: dict) -> None:
    lang = session.get("lang", "tr")
    await _get_messenger().send_buttons(
        sender,
        t("menu.lang_choose", lang),
        [
            {"id": "lang_tr", "title": t("lang.label_tr", lang)},
            {"id": "lang_en", "title": t("lang.label_en", lang)},
        ],
    )


async def _h_lang_tr(sender: str, session: dict) -> None:
    session["lang"] = "tr"
    from ..store.repositories.settings_repo import user_setting_set
    await user_setting_set(sender, "lang", "tr")
    await _get_messenger().send_text(sender, t("lang.changed", "tr", code="TR"))


async def _h_lang_en(sender: str, session: dict) -> None:
    session["lang"] = "en"
    from ..store.repositories.settings_repo import user_setting_set
    await user_setting_set(sender, "lang", "en")
    await _get_messenger().send_text(sender, t("lang.changed", "en", code="EN"))


async def _h_menu_status(sender: str, session: dict) -> None:
    import httpx
    from ..config import settings
    lang = session.get("lang", "tr")
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(
                f"{settings.claude_bridge_url}/status",
                headers={"X-Api-Key": settings.api_key.get_secret_value()},
            )
            data = r.json()
            sessions = data.get("active_sessions", [])
            msg = t("menu.bridge_ok", lang, sessions=len(sessions))
    except Exception:
        msg = t("menu.bridge_error", lang)
    await _get_messenger().send_text(sender, msg)


async def _h_noop(_sender: str, _session: dict) -> None:
    """Section başlığı butonları — tıklanırsa sessizce yoksay."""


async def _h_noroot_y(sender: str, session: dict) -> None:
    """noroot_y — 99-root projesi ile devam et.

    Pending işlemin project_id'sini 99-root ile doldurur,
    sonraki adıma geçer (scan → üçüncü taraf sorusu; backlog → paralel sorusu).
    """
    from ..i18n import t as _t

    lang    = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return

    from ..guards.commands._root_project_helpers import ensure_99root_in_db

    try:
        project = await ensure_99root_in_db()
    except Exception as _exc:
        import logging as _logging
        _logging.getLogger(__name__).warning("noroot_y: 99-root DB hatası — %s", _exc)
        await _get_messenger().send_text(sender, _t("noroot.db_error", lang))
        session.pop("_pending_parallel", None)
        return

    pending["params"]["project_id"] = project["id"]
    pending.pop("_needs_root_confirm", None)
    pending["_display_project"] = project.get("name") or project["id"]

    cmd_type: str = pending["cmd"]

    if cmd_type == "backlog":
        # noroot_y onaylandı → "Çalıştır" / "Durum" butonları göster
        # (root_project seçili iken /backlog ile aynı davranış)
        await _send_backlog_first_step(sender, lang, project["id"])
        # _pending_parallel'i temizle; "Çalıştır" butonuna tıklanınca
        # _hp_backlog_button → BacklogCommand.execute("run <pid>") yeni pending oluşturur
        session.pop("_pending_parallel", None)
    else:
        # scan / all_scans → üçüncü taraf sorusu
        await _get_messenger().send_buttons(
            sender,
            _t("scan.third_party_ask", lang),
            [
                {"id": "scan3p_n", "title": _t("scan.third_party_skip",    lang)},
                {"id": "scan3p_y", "title": _t("scan.third_party_include", lang)},
            ],
        )


async def _h_noroot_n(sender: str, session: dict) -> None:
    """noroot_n — 99-root onayı reddedildi; işlemi iptal et."""
    session.pop("_pending_parallel", None)
    lang = session.get("lang", "tr")
    await _get_messenger().send_text(sender, t("noroot.cancelled", lang))


async def _h_upload_done(sender: str, session: dict) -> None:
    """upload_done — Telegram dosya yükleme akışını sonlandır (UPLOAD-1)."""
    lang = session.get("lang", "tr")
    session.clear_upload_pending()
    await _get_messenger().send_text(sender, t("upload.done", lang))


# ── Exact-match dispatch table ────────────────────────────────────────────

_EXACT: dict[str, Callable] = {
    "noop":                  _h_noop,
    "menu_chat":             _h_menu_chat,
    "menu_plans":            _h_menu_plans,
    "menu_projects":         _h_menu_projects,
    "project_new":           _h_project_new,
    "wiz_auto_arch_yes":     _h_wiz_auto_arch_yes,
    "wiz_auto_arch_no":      _h_wiz_auto_arch_no,
    "wiz_arch_accept":       _h_wiz_arch_accept,
    "wiz_arch_edit":         _h_wiz_arch_edit,
    "wiz_arch_skip":         _h_wiz_arch_skip,
    "wiz_options_confirm":   _h_wiz_options_confirm,
    "wiz_path_keep":         _h_wiz_path_keep,
    "wiz_path_change":       _h_wiz_path_change,
    "wiz_service_more":      _h_wiz_service_more,
    "wiz_show_summary":      _h_wiz_show_summary,
    "wiz_confirm":           _h_wiz_confirm,
    "wiz_confirm_overwrite": _h_wiz_confirm_overwrite,
    "wiz_edit_options":      _h_wiz_edit_options,
    "wiz_cancel":            _h_wiz_cancel,
    "menu_calendar":         _h_menu_calendar,
    "menu_history":          _h_menu_history,
    "menu_tasks":            _h_menu_tasks,
    "menu_status":           _h_menu_status,
    "cmd_lang":              _h_cmd_lang,
    "lang_tr":               _h_lang_tr,
    "lang_en":               _h_lang_en,
    "noroot_y":              _h_noroot_y,
    "noroot_n":              _h_noroot_n,
    "upload_done":           _h_upload_done,
}


# ── Prefix handlers — signature: (sender, suffix, session) ───────────────

async def _hp_model_select(sender: str, alias: str, session: dict) -> None:
    from ..guards.commands.model_cmd import handle_model_select
    await handle_model_select(sender, alias, session)


async def _hp_effort_select(sender: str, level: str, session: dict) -> None:
    from ..guards.commands.effort_cmd import handle_effort_select
    await handle_effort_select(sender, level, session)


async def _hp_wiz_opt(sender: str, suffix: str, session: dict) -> None:
    from .project_wizard import handle_options_reply
    await handle_options_reply(sender, "wiz_opt_" + suffix, session)


async def _hp_pdf_scaffold(sender: str, level: str, session: dict) -> None:
    _VALID = {"full", "minimal", "none"}
    lang    = session.get("lang", "tr")
    if level not in _VALID:
        await _get_messenger().send_text(sender, t("menu.pdf_unknown_option", lang, option=level))
        return
    media_id = session.pop("pending_pdf", "")
    if not media_id:
        await _get_messenger().send_text(sender, t("menu.pdf_not_found", lang))
        return
    from .pdf_importer import import_from_whatsapp_media
    await import_from_whatsapp_media(media_id, sender, level=level, lang=lang)


async def _hp_cmd_button(sender: str, suffix: str, session: dict) -> None:
    """cmd_<suffix> button'larını registry'deki button_id ile eşleştirip çalıştırır.

    Yeni bir komuta button_id eklemek menü değişikliği gerektirmez (OCP).
    """
    from ..guards.commands.registry import registry
    button_id = "cmd_" + suffix
    cmd = registry.get_by_button_id(button_id)
    if cmd is None:
        lang = session.get("lang", "tr")
        await _get_messenger().send_text(sender, t("menu.unknown_reply", lang, id=button_id))
        return
    await cmd.execute(sender, "", session)


async def _hp_scan_button(sender: str, suffix: str, session: dict) -> None:
    """scan_<suffix> butonlarını ScanCommand.execute'a yönlendirir.

    Örnekler: scan_security → arg="security", scan_status → arg="status"
    """
    from ..guards.commands.scan_cmd import ScanCommand
    await ScanCommand().execute(sender, suffix, session)


async def _hp_backlog_button(sender: str, suffix: str, session: dict) -> None:
    """backlog_<suffix> butonlarını işler.

    backlog_run_<pid>  → proje BACKLOG dosyaları taranır:
                         0 dosya → hata mesajı
                         1 dosya → doğrudan paralel seçimine geç (backlog_path set edilir)
                         N dosya → dosya seçim ekranı
    backlog_cancel     → aktif executor'ı durdurmadan önce onay sorar (EXEC-STOP-CONFIRM-1)
    diğerleri          → BacklogCommand.execute'a yönlendirilir
    """
    from ..guards.commands.backlog_cmd import BacklogCommand
    from pathlib import Path as _Path

    lang = session.get("lang", "tr")

    if suffix.startswith("run_"):
        pid = suffix[4:]
        backlog_files = await _scan_backlog_files(pid)

        if len(backlog_files) == 0:
            # Hiç BACKLOG dosyası bulunamadı
            await _get_messenger().send_text(sender, t("backlog.no_file_found", lang))
            return

        if len(backlog_files) == 1:
            # Tek dosya → pending oluştur, backlog_path set et (BACKLOG.md ise None bırak)
            fpath = backlog_files[0]
            params: dict = {"project_id": pid, "prefix": "", "max_items": 0, "dry_run": False}
            if _Path(fpath).name != "BACKLOG.md":
                params["backlog_path"] = fpath
            session["_pending_parallel"] = {"cmd": "backlog", "params": params}
            await send_backlog_parallel_picker(
                sender, lang, t("parallel.backlog_ask", lang, project=pid, prefix=""),
            )
            return

        # Birden fazla dosya → seçim ekranı
        session["_backlog_files"] = backlog_files
        session["_pending_parallel"] = {
            "cmd": "backlog",
            "params": {"project_id": pid, "prefix": "", "max_items": 0, "dry_run": False},
        }
        rows = [
            {"id": f"backlogfile_{i}", "title": _name_from_path(f)}
            for i, f in enumerate(backlog_files)
        ]
        rows.append({"id": "backlogfile_all", "title": t("backlog.file_all", lang)})
        await _get_messenger().send_list(
            sender,
            t("backlog.select_file", lang),
            [{"title": t("backlog.section_title", lang), "rows": rows}],
        )
        return

    # CONC-PROJ-1: cancel butonu iptal edilecek proje ID'sini taşır (backlog_cancel_<pid>).
    # EXEC-STOP-CONFIRM-1: düğme artık hemen durdurmaz, önce "owner misin?" sorar.
    if suffix == "cancel" or suffix.startswith("cancel_"):
        cancel_pid = suffix[len("cancel_"):] if suffix.startswith("cancel_") else ""
        if not cancel_pid:
            await _get_messenger().send_text(sender, t("backlog.cancel_needs_project", lang))
            return
        await ask_backlog_stop_confirm(sender, cancel_pid, session)
        return

    # Diğer backlog_ butonları → BacklogCommand.execute
    arg = suffix.replace("_", " ", 1)
    await BacklogCommand().execute(sender, arg, session)


async def _hp_backlog_file_select(sender: str, suffix: str, session: dict) -> None:
    """backlogfile_<idx> | backlogfile_all — BACKLOG dosya seçimini kaydeder, paralel seçimine geçer."""
    lang    = session.get("lang", "tr")
    files   = session.pop("_backlog_files", [])   # session'dan temizle
    pending = session.get("_pending_parallel")

    if pending is None:
        await _get_messenger().send_text(sender, t("parallel.no_pending", lang))
        return

    # Çift tıklama / bayat oturum koruması: dosya listesi ilk tıklamada pop
    # edildiği için ikinci tıklamada boş gelir. Guard olmadan "Tümü" seçimi
    # _all_backlog_files'ı [] ile EZER ve executor tüm dosyalar yerine yalnızca
    # varsayılan BACKLOG.md'yi çalıştırırdı. Pending'e dokunmadan çık — ilk
    # tıklamanın akışı bozulmaz.
    if not files:
        await _get_messenger().send_text(sender, t("backlog.no_file_found", lang))
        return

    if suffix == "all":
        pending["_all_backlog_files"] = files
        pending["params"].pop("backlog_path", None)
    else:
        try:
            idx = int(suffix)
            if 0 <= idx < len(files):
                from pathlib import Path as _Path
                fpath = files[idx]
                if _Path(fpath).name != "BACKLOG.md":
                    pending["params"]["backlog_path"] = fpath
                else:
                    pending["params"].pop("backlog_path", None)
            else:
                await _get_messenger().send_text(sender, t("backlog.no_file_found", lang))
                session.pop("_pending_parallel", None)
                return
        except ValueError:
            await _get_messenger().send_text(sender, t("backlog.no_file_found", lang))
            session.pop("_pending_parallel", None)
            return

    project_id = pending["params"]["project_id"]
    await send_backlog_parallel_picker(
        sender, lang, t("parallel.backlog_ask", lang, project=project_id, prefix=""),
    )


async def _hp_upload_project_select(sender: str, project_id: str, session: dict) -> None:
    """uploadproj_<id> — proje seçildi (UPLOAD-1); hızlı dizin butonlarını göster."""
    from ..store.repositories.project_repo import project_get
    from ..guards.commands._root_project_helpers import ensure_99root_in_db

    lang = session.get("lang", "tr")
    project = await project_get(project_id)
    if project is None and project_id == "99-root":
        project = await ensure_99root_in_db()
    if project is None:
        await _get_messenger().send_text(sender, t("upload.project_not_found", lang))
        return

    session.start_upload_target_selection(project["path"])
    await _get_messenger().send_buttons(
        sender,
        t("upload.select_dir", lang, project=project["name"]),
        [
            {"id": "uploaddir_reports",  "title": t("upload.btn_reports",  lang)},
            {"id": "uploaddir_research", "title": t("upload.btn_research", lang)},
            {"id": "uploaddir_gemini",   "title": t("upload.btn_gemini",   lang)},
            {"id": "uploaddir_root",     "title": t("upload.btn_root",     lang)},
            {"id": "uploaddir_custom",   "title": t("upload.btn_custom",   lang)},
        ],
    )


async def _hp_upload_dir_select(sender: str, kind: str, session: dict) -> None:
    """uploaddir_<kind> — hızlı dizin seçimi uygular veya özel yol girişini başlatır (UPLOAD-1)."""
    from ..features.file_upload import resolve_quick_dir, InvalidUploadPathError

    lang = session.get("lang", "tr")
    project_path = session.get("_upload_project_path", "")
    if not project_path:
        await _get_messenger().send_text(sender, t("upload.no_pending", lang))
        return

    if kind == "custom":
        session.start_upload_path_input()
        await _get_messenger().send_text(sender, t("upload.ask_custom_path", lang, base=project_path))
        return

    try:
        target = resolve_quick_dir(project_path, kind)
    except InvalidUploadPathError:
        await _get_messenger().send_text(sender, t("upload.invalid_path", lang))
        return

    session.set_pending_upload_dir(str(target))
    await _get_messenger().send_buttons(
        sender,
        t("upload.base_dir_set", lang, path=str(target)),
        [{"id": "upload_done", "title": t("upload.btn_done", lang)}],
    )


def _name_from_path(path: str) -> str:
    """Dosya yolundan kısa isim üret (20 karakter sınır)."""
    from pathlib import Path as _Path
    name = _Path(path).name
    return name[:20] if len(name) > 20 else name


async def _scan_backlog_files(project_id: str) -> list[str]:
    """Proje dizinindeki *BACKLOG.md dosyalarını döndürür (sıralı, tam yollar)."""
    from pathlib import Path as _Path
    from ..store.repositories.project_repo import project_get as _pg
    import logging as _logging
    _log = _logging.getLogger(__name__)

    try:
        project = await _pg(project_id)
        if project is None:
            return []
        root = _Path(project["path"])
        files = sorted(root.glob("*BACKLOG.md"))
        return [str(f) for f in files if f.is_file()]
    except Exception as _err:
        _log.warning("_scan_backlog_files: %s — %s", project_id, _err)
        return []


async def _hp_scan3p(sender: str, choice: str, session: dict) -> None:
    """scan3p_y / scan3p_n — üçüncü taraf dahil etme tercihini kaydeder, paralel seçim gösterir."""
    from ..i18n import t as _t

    lang    = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return

    pending["params"]["include_third_party"] = (choice == "y")

    display_name    = pending.get("_display_name", "")
    display_project = pending.get("_display_project", "")
    dry_label       = _t("parallel.dry_label", lang) if pending["params"].get("dry_run") else ""

    # Paralel seçenekleri: 1/2/4/8/16/32/64 — 4 önerilen.
    # send_list kullanılıyor çünkü WhatsApp send_buttons max 3 buton kabul ediyor.
    rows = [
        {"id": f"parallel_{n}",
         "title": _t("parallel.btn_rec" if n == 4 else "parallel.btn", lang, n=n)}
        for n in (1, 2, 4, 8, 16, 32, 64)
    ]
    await _get_messenger().send_list(
        sender,
        _t("parallel.scan_ask", lang, name=display_name, project=display_project, dry=dry_label),
        [{"title": _t("parallel.section_title", lang), "rows": rows}],
    )



# ─── EXEC-AUTO-CONTINUE-1 — backlog "otomatik devam edilsin mi?" sorusu ────────

def _auto_continue_label(lang: str, n: int) -> str:
    """Seçimin okunur hâli: "kapalı" / "en çok N kez" (başlangıç mesajında gösterilir)."""
    if n <= 0:
        return t("auto_continue.off", lang)
    return t("auto_continue.times", lang, n=n)


async def send_backlog_auto_continue_picker(sender: str, lang: str, options: tuple[int, ...]) -> None:
    """Otomatik devam seçim listesi: Hayır · Evet, en çok 1 … tavan kez (★ = önerilen, tavan).

    send_list kullanılır: WhatsApp send_buttons en çok 3 buton kabul eder,
    seçenekler tavan 3 iken 4 tane (paralel seçimiyle aynı gerekçe).
    """
    recommended = max(options)
    rows = []
    for n in options:
        if n == 0:
            key = "auto_continue.btn_no"
        elif n == recommended:
            key = "auto_continue.btn_rec"
        else:
            key = "auto_continue.btn"
        rows.append({"id": f"backlogcont_{n}", "title": t(key, lang, n=n)})
    await _get_messenger().send_list(
        sender,
        t("auto_continue.ask_backlog", lang),
        [{"title": t("auto_continue.section_title", lang), "rows": rows}],
    )


async def _ask_backlog_auto_continue(sender: str, session: dict) -> None:
    """Sihirbazın son adımı: otomatik devam sorusu; sorulmayacaksa doğrudan başlat.

    Soru yalnız seçenek varken sorulur: `BACKLOG_AUTO_CONTINUE_MAX=0` (özellik kapalı)
    ya da kuru çalışma (hiç zincirlenmez) → seçim 0 yazılır ve koşu başlatılır.
    """
    from ..config import get_settings

    lang    = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None:
        await _get_messenger().send_text(sender, t("parallel.no_pending", lang))
        return
    options = auto_continue_options(get_settings())
    if not options or pending["params"].get("dry_run"):
        pending["params"]["auto_continue"] = 0
        await ask_notes_analysis(sender, session)  # EXEC-POSTRUN-NOTES-1: son soru
        return
    await send_backlog_auto_continue_picker(sender, lang, options)


async def _hp_backlog_auto_continue_select(sender: str, suffix: str, session: dict) -> None:
    """backlogcont_<N>: otomatik devam sayısı kaydedilir, backlog executor tetiklenir.

    Seçim koşunun başlangıç ayarıdır: zincirdeki otomatik koşular aynı ayarla
    yürür, yeniden sorulmaz (soru yalnız bu sihirbaz adımında vardır).
    """
    from ..config import get_settings

    lang    = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None or pending.get("cmd") != "backlog":
        await _get_messenger().send_text(sender, t("parallel.no_pending", lang))
        return
    try:
        n = int(suffix)
    except ValueError:
        await _get_messenger().send_text(sender, t("parallel.no_pending", lang))
        return
    pending["params"]["auto_continue"] = max(0, min(n, auto_continue_cap(get_settings())))
    await ask_notes_analysis(sender, session)  # EXEC-POSTRUN-NOTES-1: son soru


# ─── EXEC-PARALLEL-CAP-1 / -HW-1 — backlog paralel seçimi (1..max) + yüksek paralel onayı ──
# Sınırlar donanımdan hesaplanır (parallel_policy.current_limits()).

async def send_backlog_parallel_picker(sender: str, lang: str, ask_text: str) -> None:
    """Backlog paralel seçim listesi — seçenekler `parallel_policy`'den.

    send_list kullanılır: WhatsApp send_buttons en çok 3 buton kabul eder, liste
    en çok 10 satır (HARD_CAP). Onay eşiğinin üstü satırlarda ⚠️ — seçilince onay sorulur.
    """
    limits = current_limits()
    rows = []
    for n in limits.options:
        if n == limits.recommended:
            key = "parallel.btn_rec"
        elif limits.needs_confirm(n):
            key = "parallel.btn_high"
        else:
            key = "parallel.btn"
        rows.append({"id": f"parallel_{n}", "title": t(key, lang, n=n)})
    await _get_messenger().send_list(
        sender, ask_text, [{"title": t("parallel.section_title", lang), "rows": rows}],
    )


async def _send_high_parallel_confirm(sender: str, lang: str, n: int) -> None:
    """Onay eşiğinin üstü için "owner misin?" — Evet / eşikle devam / Vazgeç."""
    limits = current_limits()
    safe = limits.confirm_above
    await _get_messenger().send_buttons(
        sender,
        t("parallel.high_confirm", lang, n=n, safe=safe, ram=f"{limits.ram_gb:.0f}"),
        [
            {"id": f"parallelhi_ok_{n}", "title": t("parallel.high_yes", lang, n=n)},
            {"id": f"parallel_{safe}", "title": t("parallel.high_safe", lang, n=safe)},
            {"id": "parallelhi_no", "title": t("parallel.high_no", lang)},
        ],
    )


async def _hp_parallel_high_confirm(sender: str, suffix: str, session: dict) -> None:
    """parallelhi_ok_<N> | parallelhi_no — yüksek paralel onayının cevabı."""
    lang = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None or pending.get("cmd") != "backlog":
        await _get_messenger().send_text(sender, t("parallel.no_pending", lang))
        return
    if suffix == "no" or not suffix.startswith("ok_"):
        session.pop("_pending_parallel", None)
        await _get_messenger().send_text(sender, t("parallel.high_cancelled", lang))
        return
    try:
        n = current_limits().clamp(int(suffix[3:]))
    except ValueError:
        await _get_messenger().send_text(sender, t("parallel.no_pending", lang))
        return
    pending["params"]["parallel"] = n
    # EXEC-ITEM-MODEL-1: önce model kipi (Otomatik / Zorla), sonra motor / model adımı.
    await send_backlog_mode_step(sender, session, pending)


async def _hp_parallel_select(sender: str, n_str: str, session: dict) -> None:
    """parallel_<N> butonunu işler.

    Backlog: onay eşiğinin üstünde "owner misin?" sorar, sonra model seçimine geçer.
    Scan / all_scans: paralel sayısını pending'e kaydeder, model seçimi sorusuna geçer.
    """
    from ..i18n import t as _t

    lang    = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return

    try:
        n = int(n_str)
    except ValueError:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return

    cmd_type: str = pending["cmd"]

    if cmd_type == "backlog":
        # EXEC-PARALLEL-CAP-1 / -HW-1: en çok max; onay eşiğinin üstü onay ister.
        limits = current_limits()
        n = limits.clamp(n)
        if limits.needs_confirm(n):
            await _send_high_parallel_confirm(sender, lang, n)
            return
        # Backlog: paraleli kaydet, model sorusuna geç (scan akışı ile simetrik).
        # EXEC-ENGINE-PLUGGABLE-001: önce motor (birden çok motor sunuluyorsa).
        pending["params"]["parallel"] = n
        # EXEC-ITEM-MODEL-1: önce model kipi (Otomatik / Zorla), sonra motor / model adımı.
        await send_backlog_mode_step(sender, session, pending)
        return

    # scan / all_scans → paraleli kaydet, model sorusuna geç
    pending["params"]["parallel"] = n
    await _send_model_picker(sender, "scanmodel_", "scan_model.ask", lang)


def _localized_or(key: str, lang: str, fallback: str) -> str:
    """Çevirisi varsa onu, yoksa `fallback`'i döndürür.

    `t()` eksik key'de key'in kendisini döndürüyor; yeni bir model katalogda
    belirdiğinde elle locale key'i eklenmeden de düzgün bir başlık çıksın diye
    bu kontrol var (tek kaynak: katalogdaki display_name).
    """
    from ..i18n import t_or
    return t_or(key, fallback, lang)


async def _model_rows(prefix: str, lang: str, tier: str) -> list[dict]:
    """Bir kademenin picker satırları. Kaynak: ModelCatalog (tek kaynak).

    tier="current" → güncel modeller + sonunda "Diğer" satırı
    tier="other"   → güncel olmayan (ama erişilebilir) modeller
    """
    from ..adapters.llm.model_catalog import get_model_catalog, static_display_name

    current, other = await get_model_catalog().list_tiered_aliases()
    aliases = current if tier == "current" else other
    rows = [
        {
            "id": f"{prefix}{alias}",
            "title": _localized_or(f"scan_model.btn_{alias}", lang, static_display_name(mid)),
        }
        for alias, mid in aliases.items()
    ]
    if tier == "current" and other:
        rows.append({"id": f"{prefix}other", "title": t("scan_model.btn_other", lang)})
    return rows


async def _send_model_picker(
    sender: str, prefix: str, ask_key: str, lang: str, *, tier: str = "current", note: str = "",
) -> None:
    """İki kademeli model seçim listesi (send_list).

    prefix: "scanmodel_" | "reviewmodel_" | "backlogmodel_"
    Birinci kademede güncel modellerin HEPSİ görünür; eski nesiller
    "Diğer" satırına basılınca ikinci bir liste olarak gelir. Hesapta
    erişilemeyen modeller (Mythos 5/5.1 gibi) hiçbir kademede yer almaz.
    WhatsApp send_buttons en fazla 3 buton kabul ettiği için send_list kullanılır
    (liste satır sınırı 10; iki kademe de bunun altında kalır).
    """
    rows = await _model_rows(prefix, lang, tier)
    section_key = "scan_model.section_title" if tier == "current" else "scan_model.section_other"
    await _get_messenger().send_list(
        sender,
        t(ask_key, lang) + (f"\n\n{note}" if note else ""),
        [{"title": t(section_key, lang), "rows": rows}],
    )


def _effort_rows(prefix: str, lang: str, *, include_xhigh: bool = False) -> list[dict]:
    """Effort seviyesi seçim satırları.

    prefix: "scaneffort_" | "revieweffort_" | "backlogeffort_"
    Dört satır: low/medium/high/max. Model `xhigh`i GERÇEKTEN uyguluyorsa
    (bkz. `_model_alias_supports_xhigh`) high ile max arasına beşinci satır
    olarak xhigh girer — desteklemeyen modelde CLI onu sessizce 'high'a
    düşürdüğü için buton hiç gösterilmez. Thinking ayrı buton akışında sorulur.
    """
    rows = [
        {"id": f"{prefix}low",    "title": t("effort.btn_low",    lang)},
        {"id": f"{prefix}medium", "title": t("effort.btn_medium", lang)},
        {"id": f"{prefix}high",   "title": t("effort.btn_high",   lang)},
    ]
    if include_xhigh:
        rows.append({"id": f"{prefix}xhigh", "title": t("effort.btn_xhigh", lang)})
    rows.append({"id": f"{prefix}max", "title": t("effort.btn_max", lang)})
    return rows


async def _send_effort_picker(
    sender: str, prefix: str, lang: str, phase: str, *, include_xhigh: bool = False,
) -> None:
    """Effort seviyesi seçim listesi (send_list — 4 satır, xhigh varsa 5)."""
    await _get_messenger().send_list(
        sender,
        t(f"effort.ask_{phase}", lang),
        [{
            "title": t("effort.section_title", lang),
            "rows": _effort_rows(prefix, lang, include_xhigh=include_xhigh),
        }],
    )


async def _send_thinking_picker(sender: str, prefix: str, lang: str, phase: str) -> None:
    """Thinking on/off seçim butonları (send_buttons — 2 buton).

    prefix: "scanthinking_" | "reviewthinking_" | "backlogthinking_"
    """
    await _get_messenger().send_buttons(
        sender,
        t(f"thinking.ask_{phase}", lang),
        [
            {"id": f"{prefix}on",  "title": t("thinking.btn_on",  lang)},
            {"id": f"{prefix}off", "title": t("thinking.btn_off", lang)},
        ],
    )


# EXEC-EFFORT-XHIGH-1 (2026-09-02, CLI 2.1.258): scan/review ile backlog akışı
# ARTIK AYNI effort listesini kullanıyor. Eskiden `sonnet5` yalnızca backlog
# listesindeydi, çünkü `BridgeLLMProvider._supports_cli_effort` Sonnet 5'i
# "CLI sessizce düşürür" gerekçesiyle dışarıda bırakıyordu. 2.1.258 kataloğu +
# canlı test bunun aksini gösterdi (uygulanan $CLAUDE_EFFORT = xhigh), o yüzden
# whitelist düzeltildi ve iki liste doğal olarak aynılaştı. İki ayrı fonksiyon
# adı, çağrı yerleri ve testler bozulmasın diye korunuyor.
_EFFORT_CAPABLE_ALIASES: frozenset[str] = frozenset({
    "sonnet",    # claude-sonnet-4-6
    "sonnet5",   # claude-sonnet-5
    "sonnet55",  # claude-sonnet-5-5
    "opus",      # claude-opus-4-8
    "opus5",     # claude-opus-5
    "opus55",    # claude-opus-5-5
    "fable",     # claude-fable-5
    "fable51",   # claude-fable-5-1
    # EXEC-MODEL-TIER-1 — "Diğer" kademesinden seçilebilen eski nesiller.
    # Katalogda `effort` capability'si taşıyanlar (opus-4-6/4-7); Sonnet 4.5
    # ve Opus 4/4.1/4.5 taşımıyor, bu yüzden listede yok.
    "opus46",    # claude-opus-4-6
    "opus47",    # claude-opus-4-7
})

# Bunların hangisi `xhigh` seviyesini GERÇEKTEN uyguluyor (bkz.
# `model_catalog._XHIGH_EFFORT_PATTERNS` — binary katalog + canlı test).
# `sonnet` (4.6) listede YOK: CLI xhigh'i sessizce 'high'a düşürüyor.
_XHIGH_CAPABLE_ALIASES: frozenset[str] = frozenset({
    "sonnet5", "sonnet55", "opus", "opus5", "opus55", "fable", "fable51",
    # opus47 xhigh_effort taşır; opus46 taşımaz (CLI high'a düşürür).
    "opus47",
})


def _model_alias_supports_effort(alias: str) -> bool:
    """Scan/review buton akışındaki model alias'ı effort seviyesi seçimini destekliyor mu?

    Haiku 4.5 effort'u hiç uygulamaz (canlı test: `$CLAUDE_EFFORT` boş döner) —
    menü bu modelde effort adımını atlar, doğrudan thinking toggle'a geçer.
    Diğer tüm listelenen modeller `--effort` bayrağını uygular.
    """
    return (alias or "").strip().lower() in _EFFORT_CAPABLE_ALIASES


def _backlog_model_alias_supports_effort(alias: str) -> bool:
    """Backlog buton akışındaki model alias'ı effort seviyesi seçimini destekliyor mu?

    Backlog executor Bridge `/query` üzerinden CLI'ye doğrudan `--effort`
    gönderir (bkz. `backlog_executor/runner.py`, `server.js` runClaude).
    Artık scan/review akışıyla aynı seti kullanır — bkz. `_EFFORT_CAPABLE_ALIASES`.
    """
    return (alias or "").strip().lower() in _EFFORT_CAPABLE_ALIASES


def _model_alias_supports_xhigh(alias: str) -> bool:
    """Model alias'ı `xhigh` effort seviyesini gerçekten uyguluyor mu?

    False ise effort picker xhigh satırını hiç göstermez — CLI o modelde
    xhigh'i sessizce 'high'a düşürdüğü için, seçilebilir yapmak kullanıcıya
    çalışmayan bir seçenek sunmak olurdu.
    """
    return (alias or "").strip().lower() in _XHIGH_CAPABLE_ALIASES


async def _hp_scan_model_select(sender: str, alias: str, session: dict) -> None:
    """scanmodel_<alias> butonu: scan modeli kaydedilir, sonraki adım modele bağlı.

    - Sonnet/Opus/Opus5/Fable:  effort seviyesi → thinking toggle
    - Haiku:                    effort atlanır → doğrudan thinking toggle
    """
    from ..i18n import t as _t

    lang    = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return

    # EXEC-MODEL-TIER-1: "Diğer" satırı bir model değil, ikinci kademeyi açar.
    if (alias or "").strip().lower() == "other":
        await _send_model_picker(sender, "scanmodel_", "scan_model.ask", lang, tier="other")
        return

    pending["params"]["scan_model"] = alias  # "haiku" | "sonnet" | "opus" | "opus5" | "opus55" | "fable"

    if _model_alias_supports_effort(alias):
        await _send_effort_picker(
            sender, "scaneffort_", lang, phase="scanner",
            include_xhigh=_model_alias_supports_xhigh(alias),
        )
    else:
        # Haiku/Fable: effort seçimi yok; scan_effort None bırakılır, thinking toggle'a geç.
        pending["params"]["scan_effort"] = None
        await _send_thinking_picker(sender, "scanthinking_", lang, phase="scanner")


async def _hp_backlog_model_select(sender: str, alias: str, session: dict) -> None:
    """backlogmodel_<alias>: model kaydedilir, modele bağlı bir sonraki adım.

    - Sonnet/Sonnet5/Opus/Opus5/Fable:  effort seviyesi → thinking toggle
    - Haiku:                            effort atlanır → doğrudan thinking toggle (effort yok)

    EXEC-EFFORT-SONNET5-1 / EXEC-EFFORT-FABLE-1 / EXEC-EFFORT-OPUS5-1: Sonnet 5,
    Fable 5 ve Opus 5 de burada effort seçebiliyor — bkz.
    `_backlog_model_alias_supports_effort()` docstring'i.
    """
    from ..i18n import t as _t

    lang    = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return

    # EXEC-MODEL-TIER-1: "Diğer" satırı bir model değil, ikinci kademeyi açar.
    if (alias or "").strip().lower() == "other":
        await _send_model_picker(
            sender, "backlogmodel_", "scan_model.ask_backlog", lang, tier="other",
            note=model_note(pending, lang),
        )
        return

    pending["params"]["model"] = alias  # "haiku" | "sonnet" | "sonnet5" | "sonnet55" | "opus" | "opus5" | "opus55" | "fable"

    if _backlog_model_alias_supports_effort(alias):
        await _send_effort_picker(
            sender, "backlogeffort_", lang, phase="backlog",
            include_xhigh=_model_alias_supports_xhigh(alias),
        )
    else:
        pending["params"]["effort"] = None
        if is_force(pending):
            # EXEC-ITEM-MODEL-1: zorlamada thinking sorulmaz (effort yok → iletilecek bir şey yok).
            await _ask_backlog_auto_continue(sender, session)
            return
        await _send_thinking_picker(sender, "backlogthinking_", lang, phase="backlog")


async def _trigger_backlog_executor(sender: str, session: dict) -> bool:
    """_pending_parallel içindeki backlog params'ı kullanarak executor'ı başlat.

    Tek dosya: tek POST. "Tümü" seçildiyse her dosya için ayrı POST.
    Sihirbazın son adımından (otomatik devam sorusu) ya da son ayarlarla başlatmadan
    (`menu_backlog_last.py`) sonra çağrılır. Başlatıldıysa True; ayarlar yalnız o zaman
    "en son ayarlar" olarak yazılır (EXEC-LAST-SETTINGS-1).
    """
    import httpx as _httpx
    from ..i18n import t as _t

    lang    = session.get("lang", "tr")
    pending = session.pop("_pending_parallel", None)
    if pending is None:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return False

    # EXEC-ITEM-MODEL-1: "Zorla" kipinde model/effort → force_model/force_effort (tek nokta).
    params: dict  = apply_model_mode(pending)
    parallel: int = params.get("parallel", 2)
    all_files: list[str] = pending.get("_all_backlog_files", [])

    targets: list[dict] = []
    if all_files:
        for fpath in all_files:
            targets.append({**params, "parallel": parallel, "backlog_path": fpath})
    else:
        targets.append({**params, "parallel": parallel})

    try:
        any_failed = False
        async with _httpx.AsyncClient(timeout=5.0) as client:
            for body in targets:
                resp = await client.post("http://localhost:8010/internal/backlog/execute", json=body)
                if resp.status_code >= 400:
                    any_failed = True
                    import logging as _logging
                    _logging.getLogger(__name__).error(
                        "backlog_trigger HTTP %d — body=%s detail=%s",
                        resp.status_code, body, resp.text[:500],
                    )
                    await _get_messenger().send_text(
                        sender,
                        _t("parallel.trigger_failed", lang, status=resp.status_code,
                           detail=resp.text[:200]),
                    )
        if any_failed:
            return False
        _remember_backlog_launch(params, all_files=bool(all_files))
        count = len(targets)
        project_display = params.get("project_id", "?")
        msg = _t("parallel.backlog_launched_multi", lang, count=count, parallel=parallel, project=project_display) if count > 1 \
              else _t("parallel.backlog_launched", lang, parallel=parallel, project=project_display)
        # EXEC-ITEM-MODEL-1: model kipi (Otomatik + yedek / Zorla) başlangıç mesajında.
        msg += "\n" + _mode_summary_line(params, lang)
        # EXEC-AUTO-CONTINUE-1: seçim başlangıç mesajında görünsün (kuru çalışmada yok).
        if not params.get("dry_run"):
            msg += "\n" + _t(
                "auto_continue.launched_line", lang,
                value=_auto_continue_label(lang, int(params.get("auto_continue") or 0)),
            )
        # EXEC-POSTRUN-NOTES-1: koşu sonu not analizi seçimi.
        notes_line = _notes_launched_line(params, lang)
        if notes_line:
            msg += "\n" + notes_line
        await _get_messenger().send_text(sender, msg)
        return True
    except Exception as _exc:
        import logging as _logging
        _logging.getLogger(__name__).warning("backlog trigger başarısız — %s", _exc)
        await _get_messenger().send_text(
            sender, _t("parallel.trigger_failed", lang, status="—", detail=type(_exc).__name__),
        )
        return False


async def _hp_review_model_select(sender: str, alias: str, session: dict) -> None:
    """reviewmodel_<alias>: reviewer modeli kaydedilir, modele bağlı bir sonraki adım.

    - Sonnet/Opus/Opus5/Fable:  reviewer effort → reviewer thinking → trigger
    - Haiku:                    effort atlanır → reviewer thinking → trigger
    """
    from ..i18n import t as _t

    lang    = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return

    # EXEC-MODEL-TIER-1: "Diğer" satırı bir model değil, ikinci kademeyi açar.
    if (alias or "").strip().lower() == "other":
        await _send_model_picker(sender, "reviewmodel_", "scan_model.ask_review", lang, tier="other")
        return

    pending["params"]["review_model"] = alias  # "haiku" | "sonnet" | "opus" | "opus5" | "opus55" | "fable"

    if _model_alias_supports_effort(alias):
        await _send_effort_picker(
            sender, "revieweffort_", lang, phase="reviewer",
            include_xhigh=_model_alias_supports_xhigh(alias),
        )
    else:
        pending["params"]["review_effort"] = None
        await _send_thinking_picker(sender, "reviewthinking_", lang, phase="reviewer")


async def _trigger_scan_or_all_scans(sender: str, session: dict) -> None:
    """_pending_parallel içindeki scan params'ı kullanarak scan/all_scans'i başlat.

    Effort seçildikten sonra çağrılır.
    """
    import httpx as _httpx
    from ..i18n import t as _t

    lang    = session.get("lang", "tr")
    pending = session.pop("_pending_parallel", None)
    if pending is None:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return
    from .scan_feature_gate import notify_suspended, scan_enabled
    if not scan_enabled():  # SCAN-SUSPEND-1: askıdan önce açılmış bayat akış başlatmaz
        await notify_suspended(sender, lang)
        return

    cmd_type: str = pending["cmd"]
    params: dict  = pending["params"]
    parallel: int = params.get("parallel", 3)

    try:
        async with _httpx.AsyncClient(timeout=5.0) as client:
            if cmd_type == "scan":
                resp = await client.post(
                    "http://localhost:8010/internal/scanner/trigger",
                    json=params,
                )
            elif cmd_type == "all_scans":
                resp = await client.post(
                    "http://localhost:8010/internal/scanner/trigger-all",
                    json=params,
                )
            else:
                resp = None

        if resp is not None and resp.status_code == 409:
            await _get_messenger().send_text(sender, _t("scan.already_running", lang))
            return

        # Trigger 200/202 dışı bir status döndürdüyse — sessiz hataları görünür kıl.
        # (Önceden yalnızca 409 kontrol ediliyordu; 422/4xx/5xx silently swallow oluyordu
        # ve kullanıcı sahte "başlatıldı" mesajı görüyordu.)
        if resp is not None and resp.status_code >= 400:
            import logging as _logging
            _logging.getLogger(__name__).error(
                "scan_trigger HTTP %d — body=%s params=%s",
                resp.status_code, resp.text[:500], params,
            )
            await _get_messenger().send_text(
                sender,
                _t("parallel.trigger_failed", lang, status=resp.status_code,
                   detail=resp.text[:200]),
            )
            return

        await _get_messenger().send_text(
            sender, _t("parallel.scan_launched", lang, parallel=parallel)
        )
    except Exception as _exc:
        import logging as _logging
        _logging.getLogger(__name__).warning("scan trigger başarısız — %s", _exc)


# ── Effort + Thinking prefix handlers (VS Code'la birebir aynı UX) ─────
#
# Buton id örnekleri:
#   scaneffort_low / scaneffort_max         → 4 seviye (+xhigh destekleyen modelde 5)
#   scanthinking_on / scanthinking_off      → 2 toggle
# Akış: model → effort → thinking → (sonraki adım veya trigger)

_VALID_EFFORT_SUFFIXES = {"low", "medium", "high", "xhigh", "max"}


def _normalize_effort_suffix(suffix: str) -> str | None:
    """Buton suffix'ini effort string'ine çevirir; geçersiz → None."""
    s = (suffix or "").strip().lower()
    return s if s in _VALID_EFFORT_SUFFIXES else None


def _normalize_thinking_suffix(suffix: str) -> bool:
    """Buton suffix'ini bool'a çevirir: 'on'/'true'/'1' → True; diğeri False."""
    return (suffix or "").strip().lower() in {"on", "true", "1", "yes"}


async def _hp_scan_effort_select(sender: str, suffix: str, session: dict) -> None:
    """scaneffort_<level> butonu: scan_effort kaydedilir, sonraki adım scanner thinking."""
    pending = session.get("_pending_parallel")
    if pending is None:
        from ..i18n import t as _t
        await _get_messenger().send_text(sender, _t("parallel.no_pending", session.get("lang", "tr")))
        return
    pending["params"]["scan_effort"] = _normalize_effort_suffix(suffix)
    await _send_thinking_picker(sender, "scanthinking_", session.get("lang", "tr"), phase="scanner")


async def _hp_scan_thinking_select(sender: str, suffix: str, session: dict) -> None:
    """scanthinking_on|off butonu: scan_thinking kaydedilir, sonraki adım reviewer model."""
    from ..i18n import t as _t

    lang    = session.get("lang", "tr")
    pending = session.get("_pending_parallel")
    if pending is None:
        await _get_messenger().send_text(sender, _t("parallel.no_pending", lang))
        return

    pending["params"]["scan_thinking"] = _normalize_thinking_suffix(suffix)

    await _send_model_picker(sender, "reviewmodel_", "scan_model.ask_review", lang)


async def _hp_review_effort_select(sender: str, suffix: str, session: dict) -> None:
    """revieweffort_<level> butonu: review_effort kaydedilir, sonraki adım reviewer thinking."""
    pending = session.get("_pending_parallel")
    if pending is None:
        from ..i18n import t as _t
        await _get_messenger().send_text(sender, _t("parallel.no_pending", session.get("lang", "tr")))
        return
    pending["params"]["review_effort"] = _normalize_effort_suffix(suffix)
    await _send_thinking_picker(sender, "reviewthinking_", session.get("lang", "tr"), phase="reviewer")


async def _hp_review_thinking_select(sender: str, suffix: str, session: dict) -> None:
    """reviewthinking_on|off butonu: review_thinking kaydedilir, scan/all_scans tetiklenir."""
    pending = session.get("_pending_parallel")
    if pending is None:
        from ..i18n import t as _t
        await _get_messenger().send_text(sender, _t("parallel.no_pending", session.get("lang", "tr")))
        return
    pending["params"]["review_thinking"] = _normalize_thinking_suffix(suffix)
    await _trigger_scan_or_all_scans(sender, session)


async def _hp_backlog_effort_select(sender: str, suffix: str, session: dict) -> None:
    """backlogeffort_<level> butonu: effort kaydedilir, sonraki adım backlog thinking."""
    pending = session.get("_pending_parallel")
    if pending is None:
        from ..i18n import t as _t
        await _get_messenger().send_text(sender, _t("parallel.no_pending", session.get("lang", "tr")))
        return
    pending["params"]["effort"] = _normalize_effort_suffix(suffix)
    if is_force(pending):
        # EXEC-ITEM-MODEL-1: zorlanan effort her maddede thinking'i açar — soru gereksiz.
        await _ask_backlog_auto_continue(sender, session)
        return
    await _send_thinking_picker(sender, "backlogthinking_", session.get("lang", "tr"), phase="backlog")


async def _hp_backlog_thinking_select(sender: str, suffix: str, session: dict) -> None:
    """backlogthinking_on|off butonu: thinking kaydedilir, sonraki adım otomatik devam sorusu."""
    pending = session.get("_pending_parallel")
    if pending is None:
        from ..i18n import t as _t
        await _get_messenger().send_text(sender, _t("parallel.no_pending", session.get("lang", "tr")))
        return
    pending["params"]["thinking"] = _normalize_thinking_suffix(suffix)
    # EXEC-AUTO-CONTINUE-1: başlatmadan önce son soru.
    await _ask_backlog_auto_continue(sender, session)


async def _hp_global_thinking_button(sender: str, suffix: str, session: dict) -> None:
    """thinking_on / thinking_off butonu (ana sohbet `/thinking`) → komuta yönlendir."""
    from ..guards.commands.thinking_cmd import handle_thinking_button
    await handle_thinking_button(sender, suffix, session)


async def _hp_gitops_button(sender: str, suffix: str, session: dict) -> None:
    """gitops_* butonları (/worktree pull/push/branch) → komuta yönlendir."""
    from ..guards.commands.worktree_cmd import handle_gitops_button
    await handle_gitops_button(sender, suffix, session)


# ── Prefix dispatch table: (prefix, handler) — matched in order ──────────

_PREFIX: list[tuple[str, Callable]] = [
    ("model_select_", _hp_model_select),
    ("effort_select_", _hp_effort_select),
    ("thinking_",     _hp_global_thinking_button),  # thinking_on / thinking_off (global)
    ("wiz_opt_",      _hp_wiz_opt),
    ("pdf_scaffold_", _hp_pdf_scaffold),
    ("scan3p_",       _hp_scan3p),
    ("parallelhi_",   _hp_parallel_high_confirm),  # EXEC-PARALLEL-CAP-1
    ("parallel_",     _hp_parallel_select),
    ("scanmodel_",    _hp_scan_model_select),
    ("scaneffort_",   _hp_scan_effort_select),
    ("scanthinking_", _hp_scan_thinking_select),
    ("reviewmodel_",  _hp_review_model_select),
    ("revieweffort_", _hp_review_effort_select),
    ("reviewthinking_", _hp_review_thinking_select),
    ("backlogmodel_", _hp_backlog_model_select),
    ("backlogeffort_", _hp_backlog_effort_select),
    ("backlogthinking_", _hp_backlog_thinking_select),
    ("backlogcont_",  _hp_backlog_auto_continue_select),  # EXEC-AUTO-CONTINUE-1
    *_ENGINE_PREFIX_HANDLERS,                              # EXEC-ENGINE-PLUGGABLE-001
    *_MODE_PREFIX_HANDLERS,                                # EXEC-ITEM-MODEL-1
    *_LAST_PREFIX_HANDLERS,                                # EXEC-LAST-SETTINGS-1
    *_STOP_PREFIX_HANDLERS,                                # EXEC-STOP-CONFIRM-1
    *_NOTES_PREFIX_HANDLERS,                               # EXEC-POSTRUN-NOTES-1
    *_FORCE_CANCEL_PREFIX_HANDLERS,                        # EXEC-FORCE-CANCEL-1
    ("backlogfile_",  _hp_backlog_file_select),
    ("scan_",         _hp_scan_button),
    ("backlog_",      _hp_backlog_button),
    ("uploadproj_",   _hp_upload_project_select),
    ("uploaddir_",    _hp_upload_dir_select),
    ("gitops_",       _hp_gitops_button),
    ("cmd_",          _hp_cmd_button),
    *_PROJECT_PREFIX_HANDLERS,
]


# ── Public entry point ────────────────────────────────────────────────────

def is_handled_locally(reply_id: str) -> bool:
    """True if reply_id matches a known local (99-root) menu handler.

    Used by _dispatcher to decide whether to forward to beta project or handle locally.
    """
    if reply_id in _EXACT:
        return True
    for prefix, _ in _PREFIX:
        if reply_id.startswith(prefix):
            return True
    return False


async def handle_menu_reply(sender: str, reply_id: str, session: dict) -> None:
    """Buton/liste cevabını işle."""
    if reply_id in _EXACT:
        await _EXACT[reply_id](sender, session)
        return
    for prefix, handler in _PREFIX:
        if reply_id.startswith(prefix):
            await handler(sender, reply_id[len(prefix):], session)
            return
    await _get_messenger().send_text(sender, t("menu.unknown_reply", session.get("lang", "tr"), id=reply_id))
