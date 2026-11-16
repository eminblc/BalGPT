"""/backlog-history komutu — backlog executor run geçmişi.

Kullanım:
  /backlog-history                → son 5 run (sohbette)
  /backlog-history 20             → son 20 run (üst sınır 30 — mesaj boyu)
  /backlog-history <proje>        → yalnızca o projenin run'ları
  /backlog-history dosya [proje]  → TÜM geçmiş .md dosyası olarak (özet +
                                    projeye göre + tüm run'lar tablosu)

Buton ID'leri (`_dispatcher._BTN_PREFIX` → bu komuta yönlenir):
  backloghistory_file[:proje]  → dosya
  backloghistory_20[:proje]    → son 20

Kaynak: `agent_runs` tablosu (agent_type=backlog_executor) — runner her koşuyu
`AgentLifecycleManager` üzerinden kaydeder; DASH-2 ile birlikte metadata'ya
prefix/dosya/model/dry_run/progress run_id de yazılır (eski kayıtlar için
session_id ve output metninden türetilir). Token toplamları
`task_token_usage.run_id` üzerinden eşlenir (yalnızca metadata'lı run'lar).

Telegram tarafında `/backlog_history` da çalışır — telegram_command_sync
tireyi alt çizgiye çevirir ve router geri eşler.
"""
from __future__ import annotations

import logging

from ._backlog_history_report import BacklogHistoryReport, BacklogRunView
from ._dashboard_data import BACKLOG_AGENT_TYPE
from ._fmt import fmt_duration, fmt_elapsed, fmt_tokens, fmt_when, md_code, md_label, md_plain, truncate
from .registry import registry
from ..permission import Perm
from ...security import private_tmp

log = logging.getLogger(__name__)

DEFAULT_LIMIT = 5
MAX_CHAT_LIMIT = 30
MAX_FILE_RUNS = 5000
_FILE_WORDS = frozenset({"dosya", "file", "all", "tümü", "tumu", "full", "export"})


class HistoryQuery:
    """Ayrıştırılmış komut argümanları (SRP: yalnızca parse)."""

    __slots__ = ("limit", "project", "as_file")

    def __init__(self, limit: int = DEFAULT_LIMIT, project: str | None = None, as_file: bool = False) -> None:
        self.limit = limit
        self.project = project
        self.as_file = as_file

    @classmethod
    def parse(cls, arg: str) -> "HistoryQuery":
        q = cls()
        # Buton suffix'i "file:proje" biçiminde gelir; metin argümanı boşlukla ayrılır.
        tokens = [tok for part in (arg or "").split() for tok in part.split(":") if tok]
        for tok in tokens:
            low = tok.lower()
            if low in _FILE_WORDS:
                q.as_file = True
            elif low.isdigit():
                q.limit = max(1, min(int(low), MAX_CHAT_LIMIT))
            else:
                q.project = tok
        return q


class BacklogHistoryCommand:
    """Backlog executor geçmişini listeler; tamamını .md dosyası olarak gönderir."""

    cmd_id      = "/backlog-history"
    perm        = Perm.OWNER
    button_id   = "cmd_backlog_history"
    label       = "Backlog Geçmişi"
    description = "Backlog executor run geçmişi — son 5 (veya N) run; 'dosya' ile tamamı .md olarak."
    usage       = "/backlog-history [n|dosya] [proje]"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger

        lang = session.get("lang", "tr")
        messenger = get_messenger()
        query = HistoryQuery.parse(arg)

        if query.as_file:
            await self._send_file(sender, query, lang, messenger)
        else:
            await self._send_list(sender, query, lang, messenger)

    # ── Veri ─────────────────────────────────────────────────────────

    @staticmethod
    async def _load(project: str | None, limit: int) -> tuple[list[BacklogRunView], int]:
        """(run görünümleri, toplam kayıt sayısı) — token toplamları eklenmiş halde."""
        from ...store.repositories import agent_run_repo

        rows = await agent_run_repo.agent_run_list_by_type(
            BACKLOG_AGENT_TYPE, project_id=project, limit=limit,
        )
        total = await agent_run_repo.agent_run_count_by_type(BACKLOG_AGENT_TYPE, project_id=project)
        views = [BacklogRunView.from_row(r) for r in rows]
        await BacklogHistoryCommand._attach_tokens(views)
        return views, total

    @staticmethod
    async def _attach_tokens(views: list[BacklogRunView]) -> None:
        run_ids = [v.progress_run_id for v in views if v.progress_run_id]
        if not run_ids:
            return
        try:
            from ...store.repositories import token_stat_repo

            totals = await token_stat_repo.get_totals_by_run_ids(run_ids)
        except Exception as exc:  # noqa: BLE001 — token bilgisi süs, geçmişi bloklamasın
            log.warning("backlog_history: token toplamları okunamadı — %s", exc)
            return
        for v in views:
            row = totals.get(v.progress_run_id)
            if row:
                v.tokens = int(row.get("input_tokens") or 0) + int(row.get("output_tokens") or 0)

    # ── Sohbet listesi ───────────────────────────────────────────────

    async def _send_list(self, sender: str, query: HistoryQuery, lang: str, messenger) -> None:
        from ...i18n import t

        views, total = await self._load(query.project, query.limit)
        filter_txt = t("backlog_history.filter_project", lang, project=md_label(query.project)) if query.project else ""
        if not views:
            await messenger.send_text(sender, t("backlog_history.empty", lang, filter=filter_txt))
            return

        lines = [t("backlog_history.header", lang, shown=len(views), total=total, filter=filter_txt), ""]
        for idx, view in enumerate(views, start=1):
            lines.append(self.format_row(idx, view, lang))
        lines.append("")
        lines.append(t("backlog_history.footer", lang))

        suffix = f":{query.project}" if query.project else ""
        buttons = [
            {"id": f"backloghistory_file{suffix}", "title": t("backlog_history.btn_file", lang)},
            {"id": f"backloghistory_20{suffix}",   "title": t("backlog_history.btn_20", lang)},
            {"id": "backlog_status",                "title": t("backlog_history.btn_status", lang)},
        ]
        await messenger.send_buttons(sender, "\n".join(lines), buttons)

    @staticmethod
    def format_row(idx: int, view: BacklogRunView, lang: str) -> str:
        from ...i18n import t

        project = md_label(view.project_id)
        when = fmt_when(view.when)
        if view.is_active:
            return t(
                "backlog_history.row_running", lang,
                n=idx, when=when, project=project, done=view.done, total=view.total,
                elapsed=fmt_elapsed(view.started_at, lang),
            )
        row = t(
            "backlog_history.row", lang,
            n=idx, icon=view.icon, when=when, project=project,
            completed=view.completed, total=view.total, failed=view.failed,
            duration=fmt_duration(view.duration_s, lang, coarse=True) if view.duration_s is not None else "?",
        )
        if view.skipped:
            row += t("backlog_history.row_skipped", lang, skipped=view.skipped)
        if view.prefix:
            row += t("backlog_history.row_prefix", lang, prefix=md_code(view.prefix))
        if view.backlog_file and view.backlog_file != "BACKLOG.md":
            row += t("backlog_history.row_file", lang, file=md_code(view.backlog_file))
        if view.dry_run:
            row += " · " + t("backlog_history.dry_run_tag", lang)
        if view.tokens:
            row += t("backlog_history.row_tokens", lang, tokens=fmt_tokens(view.tokens))
        if view.status != "completed" and view.error:
            row += t("backlog_history.row_error", lang, error=md_plain(truncate(view.error, 80)))
        return row

    # ── Dosya ────────────────────────────────────────────────────────

    @staticmethod
    def _can_send_document(messenger) -> bool:
        """MediaMessenger sözleşmesi: `supports_media=True` + `send_document` var.

        `isinstance(..., MediaMessenger)` yerine duck-typing: runtime_checkable
        Protocol kontrolü `__getattr__` ile üretilen üyeleri (mock, proxy)
        görmez; sözleşmenin kendisi zaten `supports_media` bayrağına dayanır.
        """
        return bool(getattr(messenger, "supports_media", False)) and callable(
            getattr(messenger, "send_document", None)
        )

    async def _send_file(self, sender: str, query: HistoryQuery, lang: str, messenger) -> None:
        from ...i18n import t

        views, total = await self._load(query.project, MAX_FILE_RUNS)
        filter_txt = t("backlog_history.filter_project", lang, project=md_label(query.project)) if query.project else ""
        if not views:
            await messenger.send_text(sender, t("backlog_history.empty", lang, filter=filter_txt))
            return

        if not self._can_send_document(messenger):
            # Medya desteği yok (CLI vb.) — en azından son kayıtları metin olarak ver.
            lines = [t("backlog_history.file_unsupported", lang, count=min(len(views), MAX_CHAT_LIMIT))]
            for idx, view in enumerate(views[:MAX_CHAT_LIMIT], start=1):
                lines.append(self.format_row(idx, view, lang))
            await messenger.send_text(sender, "\n".join(lines))
            return

        report = BacklogHistoryReport(views, lang=lang, project_filter=query.project, total_count=total).build()
        from datetime import datetime, timezone

        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
        scope = (query.project or "all").replace("/", "_")
        filename = f"backlog_history_{scope}_{ts}.md"
        tmp_path = await private_tmp.get_private_tmp().new_file_async(prefix="backlog_history_", suffix=".md")
        try:
            tmp_path.write_text(report, encoding="utf-8")
        except OSError:
            log.exception("backlog_history: rapor dosyası yazılamadı: %s", tmp_path)
            await messenger.send_text(sender, t("backlog_history.file_error", lang))
            return

        caption = t("backlog_history.file_caption", lang, count=len(views), filter=filter_txt)
        try:
            await messenger.send_document(sender, str(tmp_path), filename, caption)
        except Exception:  # noqa: BLE001
            log.exception("backlog_history: rapor dosyası gönderilemedi: %s", tmp_path)
            await messenger.send_text(sender, t("backlog_history.file_send_error", lang))
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                log.warning("backlog_history: geçici dosya silinemedi: %s", tmp_path)


registry.register(BacklogHistoryCommand())
