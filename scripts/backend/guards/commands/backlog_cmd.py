"""/backlog komutu — BACKLOG executor'ı Telegram/WhatsApp'tan yönetir.

Alt komutlar:
  /backlog                           → proje seçim butonları göster
  /backlog run <proje> [prefix] [max] [parallel] [force=<model>[/<effort>]] → executor'ı başlat
                                     (EXEC-ITEM-MODEL-1: `force=opus/high` bütün maddeleri zorlar)
  /backlog durum                     → son executor run'larını göster
  /backlog kuru <proje> [prefix]     → dry_run (BACKLOG'a yazma)
  /backlog unlock <proje> <ITEM-ID>  → `- [!]` kilitli item'ı yeniden denenebilir yap
"""
from __future__ import annotations

import logging

from .registry import registry
from ..permission import Perm

log = logging.getLogger(__name__)

_FORCE_PREFIXES = ("force=", "zorla=")


def _split_force(parts: list[str]) -> tuple[list[str], dict | None]:
    """EXEC-ITEM-MODEL-1: `force=<model>[/<effort>]` belirtecini ayıkla.

    Returns: (kalan parçalar, {"force_model": …, "force_effort": …} | {} | None=bozuk).
    """
    from ...features.backlog_executor.engines.catalog import EFFORT_ORDER
    from ...features.backlog_executor.routing.vocabulary import normalize_force_model

    rest: list[str] = []
    force: dict = {}
    for part in parts:
        prefix = next((p for p in _FORCE_PREFIXES if part.lower().startswith(p)), None)
        if prefix is None:
            rest.append(part)
            continue
        model, _, effort = part[len(prefix):].partition("/")
        try:
            model = normalize_force_model(model)
        except ValueError:
            return parts, None
        effort = effort.strip().lower()
        if effort and effort not in EFFORT_ORDER:
            return parts, None
        if model:
            force["force_model"] = model
        if effort:
            force["force_effort"] = effort
    return rest, force


class BacklogCommand:
    """BACKLOG executor'ı başlatır ve durumunu gösterir."""

    cmd_id      = "/backlog"
    perm        = Perm.OWNER
    button_id   = "cmd_backlog"
    label       = "Backlog Executor"
    description = "BACKLOG item'larını otomatik implement eder."
    usage       = (
        "/backlog [run <proje> [prefix] [max] [parallel] | durum | kuru <proje> "
        "| unlock <proje> <ITEM-ID>]"
    )

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...i18n import t

        lang      = session.get("lang", "tr")
        messenger = get_messenger()
        parts     = arg.strip().split() if arg.strip() else []
        sub       = parts[0].lower() if parts else ""

        # /backlog → buton menüsü
        if not sub:
            from ._root_project_helpers import get_active_root_project
            root_project = get_active_root_project()

            if root_project:
                pid = root_project.get("id", "")
                buttons = [
                    {"id": f"backlog_run_{pid}", "title": t("backlog.btn_run", lang)},
                    {"id": "backlog_status",     "title": t("backlog.btn_status", lang)},
                ]
                await messenger.send_buttons(sender, t("backlog.select_action", lang), buttons)
            else:
                # Root project yok → 99-root onayı sor
                session["_pending_parallel"] = {
                    "cmd":              "backlog",
                    "_display_project": "99-root",
                    "_needs_root_confirm": True,
                    "params": {
                        "project_id": "",
                        "prefix":     "",
                        "max_items":  0,
                        "dry_run":    False,
                    },
                }
                await messenger.send_buttons(
                    sender,
                    t("noroot.confirm_ask", lang),
                    [
                        {"id": "noroot_y", "title": t("noroot.yes_btn", lang)},
                        {"id": "noroot_n", "title": t("noroot.no_btn",  lang)},
                    ],
                )
            return

        # /backlog run <proje> [prefix] [max]
        if sub in ("çalıştır", "run"):
            parts, force = _split_force(parts)
            if len(parts) < 2 or force is None:
                await messenger.send_text(sender, t("backlog.run_usage", lang))
                return
            project_id = parts[1]
            prefix     = parts[2] if len(parts) > 2 else ""
            max_items  = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0

            await self._run_with_file_select(
                sender, session, lang, messenger,
                project_id=project_id, prefix=prefix,
                max_items=max_items, dry_run=False, force=force,
            )
            return

        # /backlog kuru <proje> [prefix]
        if sub in ("kuru", "dry"):
            if len(parts) < 2:
                await messenger.send_text(sender, t("backlog.dry_usage", lang))
                return
            project_id = parts[1]
            prefix     = parts[2] if len(parts) > 2 else ""

            await self._run_with_file_select(
                sender, session, lang, messenger,
                project_id=project_id, prefix=prefix,
                max_items=0, dry_run=True,
            )
            return

        # /backlog unlock <proje> <ITEM-ID> — AUDIT-004
        if sub in ("unlock", "kilit"):
            if len(parts) < 3:
                await messenger.send_text(sender, t("backlog.unlock_usage", lang))
                return
            await self._unlock_item(
                sender, lang, messenger,
                project_id=parts[1], item_id=parts[2].upper(),
            )
            return

        # /backlog durum
        if sub in ("durum", "status"):
            await self._show_status(sender, lang, messenger)
            return

        await messenger.send_text(sender, t("backlog.usage", lang))

    @staticmethod
    async def _run_with_file_select(
        sender: str,
        session: dict,
        lang: str,
        messenger,
        *,
        project_id: str,
        prefix: str,
        max_items: int,
        dry_run: bool,
        force: dict | None = None,
    ) -> None:
        """BACKLOG dosyalarını tarar; birden fazlaysa dosya seçim ekranı gösterir.

        Tek dosyada doğrudan paralel seçimine, sıfır dosyada hata mesajına geçer.
        Buton akışındaki _hp_backlog_button ile simetrik davranış sağlar.
        """
        from pathlib import Path as _Path
        from ...features.menu import _scan_backlog_files, _name_from_path, send_backlog_parallel_picker
        from ...i18n import t

        backlog_files = await _scan_backlog_files(project_id)

        if len(backlog_files) == 0:
            await messenger.send_text(sender, t("backlog.no_file_found", lang))
            return

        base_params: dict = {
            "project_id": project_id,
            "prefix":     prefix,
            "max_items":  max_items,
            "dry_run":    dry_run,
            # EXEC-ITEM-MODEL-1: `force_model` / `force_effort` → iç uç gövdesine aynen gider.
            **(force or {}),
        }

        if len(backlog_files) == 1:
            fpath = backlog_files[0]
            if _Path(fpath).name != "BACKLOG.md":
                base_params["backlog_path"] = fpath
            session["_pending_parallel"] = {"cmd": "backlog", "params": base_params}
            prefix_label = f" · prefix: {prefix}" if prefix else ""
            display_proj = f"{project_id}{t('parallel.dry_label', lang)}" if dry_run else project_id
            await send_backlog_parallel_picker(
                sender, lang,
                t("parallel.backlog_ask", lang, project=display_proj, prefix=prefix_label),
            )
            return

        # Birden fazla dosya → dosya seçim ekranı.
        # send_list kullanılır (WhatsApp send_buttons max 3 buton kabul eder;
        # buton yolu hem 4. butonda hata veriyor hem dosya listesini kırpıyordu).
        # _hp_backlog_button (menu.py) ile birebir simetrik davranış.
        session["_backlog_files"]   = backlog_files
        session["_pending_parallel"] = {"cmd": "backlog", "params": base_params}
        rows = [
            {"id": f"backlogfile_{i}", "title": _name_from_path(f)}
            for i, f in enumerate(backlog_files)
        ]
        rows.append({"id": "backlogfile_all", "title": t("backlog.file_all", lang)})
        await messenger.send_list(
            sender,
            t("backlog.select_file", lang),
            [{"title": t("backlog.section_title", lang), "rows": rows}],
        )

    @staticmethod
    async def _unlock_item(
        sender: str,
        lang: str,
        messenger,
        *,
        project_id: str,
        item_id: str,
    ) -> None:
        """AUDIT-004: `- [!]` ile kilitlenmiş bir item'ı tekrar pending yapar.

        Projedeki tüm *BACKLOG.md dosyaları taranır; kilidi açılan ilk dosyada
        durulur (item ID'leri proje genelinde tekildir).
        """
        from pathlib import Path as _Path
        from ...features.backlog_executor.parser import BacklogParser
        from ...features.menu import _scan_backlog_files
        from ...i18n import t

        backlog_files = await _scan_backlog_files(project_id)
        if not backlog_files:
            await messenger.send_text(sender, t("backlog.no_file_found", lang))
            return

        parser = BacklogParser()
        for fpath in backlog_files:
            try:
                if parser.unlock_item(_Path(fpath), item_id):
                    await messenger.send_text(
                        sender,
                        t("backlog.unlock_ok", lang, item=item_id, file=_Path(fpath).name),
                    )
                    return
            except OSError as _err:
                log.warning("backlog_cmd: %s okunamadı — %s", fpath, _err)

        await messenger.send_text(
            sender, t("backlog.unlock_not_found", lang, item=item_id)
        )

    @staticmethod
    def _render_running_block(lang, entry: dict) -> list[str]:
        """Tek bir aktif (running) proje için ilerleme satırlarını oluşturur (CONC-PROJ-1)."""
        import time
        from ...i18n import t

        total          = entry.get("total_items", 0)
        # Sayaç iş birleşince artar; birleşme sırasındaki iş de bitmiştir.
        completed      = entry.get("completed", 0) + len(entry.get("pending_merge") or [])
        started_at     = entry.get("started_at")
        project_id     = entry.get("project_id", "?")
        backlog_file   = entry.get("backlog_file", "")
        queued_pending = int(entry.get("queued_pending", 0))

        pct    = int(completed / total * 100) if total else 0
        filled = min(pct // 10, 10)
        bar    = "▓" * filled + "░" * (10 - filled)
        elapsed = int((time.time() - started_at) / 60) if started_at else 0
        eta_str = ""
        if completed and started_at:
            rate    = (time.time() - started_at) / completed
            eta_sec = int(rate * (total - completed))
            eta_str = t("backlog.status_eta", lang, minutes=max(1, eta_sec // 60))
        file_line = f"\n📄 {backlog_file}" if backlog_file and backlog_file != "BACKLOG.md" else ""
        lines = [
            t("backlog.status_running_header", lang, project=project_id) + file_line,
            f"[{bar}] {completed}/{total} item (%{pct})",
            t("backlog.status_elapsed", lang, minutes=elapsed) + eta_str,
        ]
        if queued_pending > 0:
            lines.append(t("backlog.status_queue", lang, n=queued_pending))
        chain_line = BacklogCommand._chain_line(lang, entry)
        if chain_line:
            lines.append(chain_line)
        waiting_line = BacklogCommand._waiting_line(lang, entry)
        if waiting_line:
            lines.append(waiting_line)
        fault_wait_line = BacklogCommand._fault_wait_line(lang, entry)
        if fault_wait_line:
            lines.append(fault_wait_line)
        engine_line = BacklogCommand._engine_line(lang, entry)
        if engine_line:
            lines.append(engine_line)
        return lines

    @staticmethod
    def _engine_line(lang: str, entry: dict) -> str:
        """EXEC-ENGINE-PLUGGABLE-001: varsayılan dışı kodlama motoru durum ekranında görünsün."""
        from ...features.backlog_executor.engines import DEFAULT_ENGINE_ID
        from ...i18n import t

        engine = entry.get("engine")
        if not isinstance(engine, str) or not engine or engine == DEFAULT_ENGINE_ID:
            return ""
        return t("backlog.engine_line", lang, engine=engine)

    @classmethod
    async def _show_status(cls, sender: str, lang: str, messenger) -> None:
        """Backlog executor durumunu gösterir: aktifse canlı ilerleme, değilse son run özeti.

        CONC-PROJ-1: Artık birden çok proje paralel çalışabildiği için endpoint
        `{"active": [...], "last": ...}` şeklinde döner — bu metod hem tek hem
        çoklu aktif proje durumunu işler.
        """
        import httpx as _httpx
        from ...i18n import t

        data: dict = {}
        try:
            async with _httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get("http://localhost:8010/internal/backlog/status")
                if resp.status_code == 200:
                    data = resp.json()
        except Exception as _exc:
            log.warning("backlog_cmd: status endpoint erişilemedi — %s", _exc)

        active: list[dict] = data.get("active") or []

        if active:
            # Tek aktif proje → eski davranışla birebir aynı (tek "Durdur" butonu).
            if len(active) == 1:
                entry = active[0]
                lines = cls._render_running_block(lang, entry)
                await messenger.send_buttons(
                    sender,
                    "\n".join(lines),
                    [{
                        "id": f"backlog_cancel_{entry.get('project_id', '')}",
                        "title": t("backlog.btn_stop", lang),
                    }],
                )
                return

            # Birden fazla proje aynı anda çalışıyor → hepsini listele, her biri
            # için ayrı "Durdur" butonu (WhatsApp buton limiti: 3).
            blocks = [cls._render_running_block(lang, entry) for entry in active]
            text = "\n\n".join("\n".join(block) for block in blocks)
            buttons = [
                {
                    "id": f"backlog_cancel_{entry.get('project_id', '')}",
                    "title": t("backlog.btn_stop_project", lang, project=entry.get("project_id", "?")),
                }
                for entry in active[:3]
            ]
            await messenger.send_buttons(sender, text, buttons)
            return

        last = data.get("last")
        orphan_line = cls._orphan_line(lang, last)
        if last and last.get("status") in ("completed", "cancelled"):
            lines = [
                t("backlog.status_header", lang),
                t(
                    "backlog.status_done_row",
                    lang,
                    project=last.get("project_id", "?"),
                    completed=last.get("completed", 0),
                    total=last.get("total_items", 0),
                    failed=last.get("failed", 0),
                ),
            ]
            # EXEC-RUN-CANCELLED-1: kullanıcının durdurduğu koşu ayrıca söylenir.
            if last.get("status") == "cancelled":
                lines.append(t("backlog.status_cancelled_note", lang))
            chain_line = cls._chain_line(lang, last)
            if chain_line:
                lines.append(chain_line)
            if orphan_line:
                lines.append(orphan_line)
            await messenger.send_text(sender, "\n".join(lines))
            return

        text = t("backlog.status_empty", lang)
        await messenger.send_text(sender, f"{text}\n{orphan_line}" if orphan_line else text)

    @staticmethod
    def _chain_line(lang: str, status: dict | None) -> str:
        """EXEC-AUTO-CONTINUE-1: koşu bir otomatik devam zincirinin parçasıysa tek satır.

        Yalnız en az bir otomatik devam yapıldıysa gösterilir (tek koşuluk zincir
        sıradan koşudur). Toplamlar zincirin BİTEN koşularına aittir.
        """
        from ...i18n import t

        chain = (status or {}).get("chain") or {}
        if not chain.get("auto_continues"):
            return ""
        totals = chain.get("totals") or {}
        return t(
            "backlog.status_chain", lang,
            n=chain.get("auto_continues", 0), max=chain.get("max_auto_continues", 0),
            completed=totals.get("completed", 0), total=totals.get("total", 0),
            failed=totals.get("failed", 0),
        )

    @staticmethod
    def _waiting_line(lang: str, status: dict | None) -> str:
        """EXEC-ITEM-DEPS-1: bağımlılığının birleşmesini bekleyen maddeler (en çok 5'i yazılır)."""
        from ...i18n import t

        waiting = (status or {}).get("waiting_on") or {}
        if not waiting:
            return ""
        shown = [f"{item} ← {'+'.join(deps)}" for item, deps in list(waiting.items())[:5]]
        items = ", ".join(shown) + (" …" if len(waiting) > len(shown) else "")
        return t("backlog.status_waiting", lang, n=len(waiting), items=items)

    @staticmethod
    def _fault_wait_line(lang: str, status: dict | None) -> str:
        """EXEC-NET-RESILIENCE-1: koşu şu an bağlantı bekliyorsa tek satır."""
        from ...i18n import t

        wait = (status or {}).get("fault_wait") or {}
        if not wait.get("waiting"):
            return ""
        return t(
            "backlog.status_fault_wait", lang,
            minutes=int(wait.get("waited_seconds", 0)) // 60,
            budget=max(1, int(wait.get("budget_seconds", 0)) // 60),
            n=wait.get("waits", 1),
            reason=wait.get("reason", "?"),
        )

    @staticmethod
    def _orphan_line(lang: str, status: dict | None) -> str:
        """EXEC-ORPHAN-1: son koşunun projesinde sahipsiz dal / takılı [~] varsa tek satır."""
        from ...i18n import t

        orphans = (status or {}).get("orphans") or {}
        branches = orphans.get("orphan_branches", 0)
        stuck = orphans.get("stuck_items", 0)
        if not branches and not stuck:
            return ""
        return t(
            "backlog.status_orphans", lang,
            project=(status or {}).get("project_id", "?"), branches=branches, stuck=stuck,
            mode=orphans.get("mode", "?"),
        )


registry.register(BacklogCommand())
