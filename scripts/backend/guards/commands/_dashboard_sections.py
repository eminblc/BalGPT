"""Dashboard bölüm renderer'ları — saf metin üreticiler (SRP), I/O yok.

Her bölüm `DashboardSection` Protocol'ünü uygular: `render(data, lang) -> str`.
Yeni bölüm = yeni sınıf + `SECTIONS` demetine ekleme (OCP); `dashboard_cmd.py`
bölümleri sırayla çizer, hiçbir bölümün iç yapısını bilmez.

Ortak ilke: çalışan her süreç için "geçen · kalan (~ETA) · bitiş saati"
satırı gösterilir (`_timing_line`), boşta olan her kaynak için son sonuç
tek satırda özetlenir.
"""
from __future__ import annotations

from typing import Protocol

from ._backlog_history_report import DEFAULT_BACKLOG_FILE, BacklogRunView
from ._dashboard_data import DashboardData
from ._fmt import (
    eta_seconds,
    fmt_clock,
    fmt_duration,
    fmt_elapsed,
    fmt_when,
    md_code,
    md_label,
    md_plain,
    parse_iso_ts,
    progress_bar,
    short_id,
    truncate,
)

_TIP_ICONS = {
    "run_bridge":            "💬",
    "send_message":          "📢",
    "run_scan":              "🔍",
    "run_scanner":           "🔍",
    "run_backlog_executor":  "🛠",
}
_MAX_ROWS = 5
_MAX_CURRENT_ITEMS = 4
_KNOWN_STATUSES = ("completed", "failed", "cancelled", "running", "pending")


class DashboardSection(Protocol):
    def render(self, data: DashboardData, lang: str) -> str:
        """Bölüm metnini döndürür (çok satırlı olabilir; boş string → bölüm atlanır)."""
        ...


def _timing_line(
    started_at: float | None, done: int, total: int, lang: str, now: float
) -> str:
    """'⏱ geçen X · kalan ~Y · bitiş ~HH:MM' — ETA hesaplanamıyorsa kısa biçim."""
    from ...i18n import t

    elapsed = fmt_elapsed(started_at, lang, now=now)
    eta = eta_seconds(started_at, done, total, now=now)
    if eta is None:
        return t("dashboard.timing_line_no_eta", lang, elapsed=elapsed)
    return t(
        "dashboard.timing_line",
        lang,
        elapsed=elapsed,
        eta=fmt_duration(eta, lang, coarse=True),
        finish=fmt_clock(now + eta),
    )


def _status_label(status: str, lang: str) -> str:
    from ...i18n import t

    if status in _KNOWN_STATUSES:
        return t(f"backlog_history.status_{status}", lang)
    return status


# ── Bölümler ───────────────────────────────────────────────────────────


class ActiveProjectSection:
    def render(self, data: DashboardData, lang: str) -> str:
        from ...i18n import t

        if data.root_project:
            pid = data.root_project.get("name") or data.root_project.get("id") or "?"
            return t("dashboard.active_project", lang, project=md_label(pid))
        return t("dashboard.no_active_project", lang)


class ScannerSection:
    def render(self, data: DashboardData, lang: str) -> str:
        from ...features.scan_feature_gate import scan_enabled
        from ...i18n import t

        if not scan_enabled():
            return ""  # SCAN-SUSPEND-1: askıda — bölüm çizilmez
        s = data.scanner
        running = bool(s.get("running_agent_run"))
        paused = bool(s.get("pause_requested"))
        if not running and not paused:
            lines = [t("dashboard.scanner_idle", lang)]
            if data.last_scan:
                lines.append(self._last_line(data.last_scan, lang))
            return "\n".join(lines)

        phase = s.get("phase") or "scanner"
        stype = s.get("scan_type") or "?"
        run_obj = s.get("running_agent_run") or {}
        project = run_obj.get("project_id") or "?"
        started_at = run_obj.get("started_at") or s.get("started_at")
        run_id = short_id(run_obj.get("id") or s.get("active_run_id") or "")

        # Faz farkı: scanner → chunk, reviewer → batch (chunk ilerlemesi zaten %100).
        if phase == "reviewer":
            total = int(s.get("total_batches") or 0)
            done = int(s.get("completed_batches") or 0)
            unit = t("dashboard.scanner_batch_unit", lang)
        else:
            total = int(s.get("total_chunks") or 0)
            done = int(s.get("completed_chunks", s.get("findings_count", 0)) or 0)
            unit = t("dashboard.scanner_chunk_unit", lang)

        icon = "⏸" if paused else "▶️"
        lines = [
            t("dashboard.scanner_active", lang,
              icon=icon, scan_type=md_plain(stype), project=md_label(project), phase=md_plain(phase)),
            t("dashboard.progress_line", lang,
              bar=progress_bar(done, total), done=done, total=total, unit=unit),
            _timing_line(started_at, done, total, lang, data.now),
            t("dashboard.run_line", lang, run_id=md_code(run_id), started=fmt_clock(started_at)),
        ]
        if s.get("cancel_requested"):
            lines.append(t("dashboard.scanner_cancelling", lang))
        elif paused:
            lines.append(t("dashboard.scanner_paused", lang))
        return "\n".join(lines)

    @staticmethod
    def _last_line(meta: dict, lang: str) -> str:
        from ...i18n import t

        when = meta.get("reviewed_at") or meta.get("finished_at") or meta.get("started_at")
        return t(
            "dashboard.scanner_last",
            lang,
            project=md_label(meta.get("project_id") or "?"),
            scan_type=md_plain(meta.get("scan_type") or "?"),
            status=md_plain(meta.get("status") or "?"),
            accepted=int(meta.get("accepted") or 0),
            rejected=int(meta.get("rejected") or 0),
            when=fmt_when(when),
        )


class BacklogSection:
    def render(self, data: DashboardData, lang: str) -> str:
        from ...i18n import t

        if not data.backlog_active:
            lines = [t("dashboard.backlog_idle", lang)]
            if data.last_backlog_run:
                view = BacklogRunView.from_row(data.last_backlog_run, now=data.now)
                lines.append(self._last_line(view, lang))
            return "\n".join(lines)
        return "\n".join(self._active_block(entry, lang, data.now) for entry in data.backlog_active)

    @staticmethod
    def _active_block(entry: dict, lang: str, now: float) -> str:
        from ...i18n import t

        pid = entry.get("project_id") or "?"
        total = int(entry.get("total_items") or 0)
        completed = int(entry.get("completed") or 0)
        failed = int(entry.get("failed") or 0)
        skipped = int(entry.get("skipped") or 0)
        # Sayaç iş birleşince artar; birleşme sırasındaki iş de bitmiştir.
        merging = [str(i) for i in (entry.get("pending_merge") or []) if i]
        done = completed + failed + skipped + len(merging)
        started_at = entry.get("started_at")

        label = md_code(entry.get("backlog_file") or DEFAULT_BACKLOG_FILE)
        if entry.get("prefix"):
            label += " · " + t("dashboard.prefix_tag", lang, prefix=md_code(entry["prefix"]))
        if entry.get("dry_run"):
            label += " · " + t("dashboard.dry_run_tag", lang)

        lines = [
            t("dashboard.backlog_active", lang, project=md_label(pid), file=label),
            t("dashboard.backlog_counts_merging" if merging else "dashboard.backlog_counts", lang,
              bar=progress_bar(done, total), done=done, total=total,
              completed=completed, merging=len(merging), failed=failed, skipped=skipped),
            _timing_line(started_at, done, total, lang, now),
        ]
        current = [str(i) for i in (entry.get("in_progress") or []) if i]
        if current:
            shown = ", ".join(md_code(i) for i in current[:_MAX_CURRENT_ITEMS])
            if len(current) > _MAX_CURRENT_ITEMS:
                shown += f" +{len(current) - _MAX_CURRENT_ITEMS}"
            lines.append(t("dashboard.backlog_current", lang, items=shown))
        # EXEC-MERGE-WORKER-1: ajanın üzerinde çalıştığı dal sıradakilerden ayrı görünür.
        merging_now = entry.get("merging")
        if merging_now:
            lines.append(t("dashboard.backlog_merging_now", lang, item=md_code(str(merging_now))))
        queued = [i for i in merging if i != merging_now]
        if queued:
            shown = ", ".join(md_code(i) for i in queued[:_MAX_CURRENT_ITEMS])
            if len(queued) > _MAX_CURRENT_ITEMS:
                shown += f" +{len(queued) - _MAX_CURRENT_ITEMS}"
            lines.append(t("dashboard.backlog_merging", lang, items=shown))
        waiting = len(entry.get("waiting_on") or {})
        if waiting:
            lines.append(t("dashboard.backlog_waiting", lang, n=waiting))
        blocked = len(entry.get("blocked_items") or [])
        if blocked:
            lines.append(t("dashboard.backlog_blocked", lang, n=blocked))
        lines.append(t(
            "dashboard.run_line", lang,
            run_id=md_code(short_id(entry.get("run_id") or "")),
            started=fmt_clock(started_at),
        ))
        queued = int(entry.get("queued_pending") or 0)
        if queued > 0:
            lines.append(t("dashboard.backlog_queue", lang, n=queued))
        return "\n".join(lines)

    @staticmethod
    def _last_line(view: BacklogRunView, lang: str) -> str:
        from ...i18n import t

        when = fmt_when(view.when)
        if view.status == "completed":
            return t(
                "dashboard.backlog_last", lang,
                project=md_label(view.project_id),
                completed=view.completed, total=view.total, failed=view.failed,
                duration=fmt_duration(view.duration_s, lang, coarse=True),
                when=when,
            )
        return t(
            "dashboard.backlog_last_failed", lang,
            project=md_label(view.project_id),
            status=_status_label(view.status, lang),
            reason=md_plain(truncate(view.error, 60)) or "—",
            when=when,
        )


class AgentsSection:
    def render(self, data: DashboardData, lang: str) -> str:
        from ...i18n import t

        runs = data.active_runs
        if not runs:
            return t("dashboard.agents_empty", lang)
        rows = [t("dashboard.agents_header", lang, count=len(runs))]
        for run in runs[:_MAX_ROWS]:
            status = run.get("status") or "running"
            icon = "⏳" if status == "pending" else "▶️"
            target = run.get("project_id") or run.get("session_id") or "?"
            ts = run.get("started_at") or run.get("created_at")
            elapsed = fmt_elapsed(ts, lang, now=data.now)
            if status == "pending":
                elapsed = t("dashboard.agents_pending", lang, elapsed=elapsed)
            rows.append(t(
                "dashboard.agents_row", lang,
                icon=icon,
                run_id=md_code(short_id(run.get("id") or "")),
                agent_type=md_code(run.get("agent_type") or "?"),
                target=md_code(target),
                elapsed=elapsed,
            ))
        if len(runs) > _MAX_ROWS:
            rows.append(t("dashboard.agents_more", lang, count=len(runs) - _MAX_ROWS))
        return "\n".join(rows)


class SchedulerSection:
    @staticmethod
    def _next_ts(job: dict) -> float | None:
        ts = parse_iso_ts(job.get("next_run_time"))
        if ts is None and not job.get("cron_expr"):
            raw = job.get("next_run")
            ts = float(raw) if raw else None
        return ts

    def render(self, data: DashboardData, lang: str) -> str:
        from ...i18n import t

        if data.jobs is None:
            return t("dashboard.scheduler_unavailable", lang)
        visible = [j for j in data.jobs if (j.get("status") or "") != "deleted"]
        if not visible:
            return t("dashboard.scheduler_empty", lang)

        active = [j for j in visible if j.get("active")]
        active.sort(key=lambda j: (self._next_ts(j) is None, self._next_ts(j) or 0.0))
        rows = [t("dashboard.scheduler_header", lang, active=len(active), total=len(visible))]
        if not active:
            rows.append(t("dashboard.scheduler_none_active", lang))
        for job in active[:_MAX_ROWS]:
            tip = _TIP_ICONS.get(job.get("action_type") or "", "⚙️")
            sid = md_code(short_id(job.get("id") or ""))
            desc = md_plain(truncate(job.get("description") or "", 34))
            # Cron ifadesi `*` içerir — Markdown v1 bold işareti sanılmasın diye kod span.
            cron = md_code(job["cron_expr"]) if job.get("cron_expr") else t("dashboard.one_time", lang)
            nts = self._next_ts(job)
            if nts:
                rows.append(t(
                    "dashboard.scheduler_row", lang,
                    tip=tip, id=sid, desc=desc, cron=cron,
                    until=fmt_duration(nts - data.now, lang, coarse=True),
                    clock=fmt_clock(nts),
                ))
            else:
                rows.append(t("dashboard.scheduler_row_no_next", lang,
                              tip=tip, id=sid, desc=desc, cron=cron))
        if len(active) > _MAX_ROWS:
            rows.append(t("dashboard.scheduler_more", lang, count=len(active) - _MAX_ROWS))
        return "\n".join(rows)


class GatesSection:
    def render(self, data: DashboardData, lang: str) -> str:
        from ...i18n import t

        lines: list[str] = []
        gates = data.gates
        if gates is None:
            lines.append(t("dashboard.gates_unavailable", lang))
        else:
            pub = gates.get("public") or {}
            cc = gates.get("remote_cc") or {}
            git = gates.get("git") or {}
            lines.append(t(
                "dashboard.gates_line", lang,
                public=self._state(bool(pub.get("open")), pub.get("remaining_seconds"), lang),
                remote_cc=self._state(bool(cc.get("open")), cc.get("auto_close_in_seconds"), lang),
                git=self._state(bool(git.get("open")), None, lang, timed=False),
            ))
        if data.app_locked:
            lines.append(t("dashboard.app_locked", lang))
        return "\n".join(lines)

    @staticmethod
    def _state(is_open: bool, remaining: float | None, lang: str, *, timed: bool = True) -> str:
        from ...i18n import t

        if not is_open:
            return t("dashboard.gate_closed", lang)
        if not timed:
            return t("dashboard.gate_open", lang)
        if remaining is None:
            return t("dashboard.gate_open_no_timeout", lang)
        return t("dashboard.gate_open_timed", lang, remaining=fmt_duration(remaining, lang, coarse=True))


# Çizim sırası — yeni bölüm buraya eklenir (OCP).
SECTIONS: tuple[DashboardSection, ...] = (
    ActiveProjectSection(),
    ScannerSection(),
    BacklogSection(),
    AgentsSection(),
    SchedulerSection(),
    GatesSection(),
)
