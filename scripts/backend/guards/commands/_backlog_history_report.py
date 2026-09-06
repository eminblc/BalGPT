"""Backlog executor geçmişi — satır modeli + Markdown rapor üretici (SRP).

`BacklogRunView`   : `agent_runs` satırını (agent_type=backlog_executor) normalize
                     eder — `output="completed=.. failed=.. skipped=.. total=.."`
                     metnini ve `metadata` JSON'unu (prefix, dosya, model, dry_run,
                     progress run_id) sayılara/alanlara çevirir.
`BacklogHistoryReport` : run listesinden tam geçmişi `.md` rapor metni olarak
                     üretir (özet + projeye göre + tüm run'lar tablosu).

Komut modülü (`backlog_history_cmd.py`) yalnızca argüman ayrıştırma, sohbet
listesi ve dosya gönderimi yapar; DB erişimi `agent_run_repo` üzerindendir.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from ._fmt import fmt_datetime, fmt_duration, fmt_tokens, tz_name

_OUTPUT_COUNT_RE = re.compile(r"\b(completed|failed|skipped|total)=(\d+)")
_SESSION_RE = re.compile(r"^executor_(?P<project>.+)_(?P<prefix>[^_]*)$")

DEFAULT_BACKLOG_FILE = "BACKLOG.md"


@dataclass
class BacklogRunView:
    """Tek bir backlog executor run'ının okunabilir görünümü."""

    id: str
    project_id: str
    status: str
    started_at: float | None
    completed_at: float | None
    duration_s: float | None
    completed: int = 0
    failed: int = 0
    skipped: int = 0
    total: int = 0
    prefix: str = ""
    backlog_file: str = DEFAULT_BACKLOG_FILE
    model: str = ""
    dry_run: bool = False
    progress_run_id: str = ""
    error: str = ""
    tokens: int | None = None
    metadata: dict = field(default_factory=dict)

    # ── Türetilmiş alanlar ───────────────────────────────────────────

    @property
    def done(self) -> int:
        return self.completed + self.failed + self.skipped

    @property
    def is_active(self) -> bool:
        return self.status in ("pending", "running")

    @property
    def when(self) -> float | None:
        """Listeleme için referans zaman: bitiş, yoksa başlangıç."""
        return self.completed_at or self.started_at

    @property
    def icon(self) -> str:
        return {
            "completed": "✅",
            "failed":    "❌",
            "cancelled": "🛑",
            "running":   "▶️",
            "pending":   "⏳",
        }.get(self.status, "•")

    # ── Fabrika ─────────────────────────────────────────────────────

    @classmethod
    def from_row(cls, row: dict, *, now: float | None = None) -> "BacklogRunView":
        meta = _parse_metadata(row.get("metadata"))
        counts = {m.group(1): int(m.group(2)) for m in _OUTPUT_COUNT_RE.finditer(row.get("output") or "")}
        # Aborted koşuda özet error_msg'e yazılır ("aborted (...) — completed=…")
        if not counts:
            counts = {
                m.group(1): int(m.group(2))
                for m in _OUTPUT_COUNT_RE.finditer(row.get("error_msg") or "")
            }

        started_at = row.get("started_at") or row.get("created_at")
        completed_at = row.get("completed_at")
        status = row.get("status") or "?"

        duration_s: float | None
        if row.get("duration_ms") is not None:
            duration_s = float(row["duration_ms"]) / 1000.0
        elif started_at and completed_at:
            duration_s = float(completed_at) - float(started_at)
        elif started_at and status in ("running", "pending"):
            duration_s = (now if now is not None else time.time()) - float(started_at)
        else:
            duration_s = None

        prefix = str(meta.get("prefix") or "")
        if not prefix:
            m = _SESSION_RE.match(row.get("session_id") or "")
            if m and m.group("prefix") and m.group("prefix") != "all":
                prefix = m.group("prefix")

        error = (row.get("error_msg") or "").strip()
        if not error and status == "cancelled":
            error = ""

        return cls(
            id=row.get("id") or "",
            project_id=row.get("project_id") or "?",
            status=status,
            started_at=float(started_at) if started_at else None,
            completed_at=float(completed_at) if completed_at else None,
            duration_s=duration_s,
            completed=int(counts.get("completed", meta.get("completed", 0)) or 0),
            failed=int(counts.get("failed", meta.get("failed", 0)) or 0),
            skipped=int(counts.get("skipped", meta.get("skipped", 0)) or 0),
            total=int(counts.get("total", meta.get("total", 0)) or 0),
            prefix=prefix,
            backlog_file=str(meta.get("backlog_file") or DEFAULT_BACKLOG_FILE),
            model=str(meta.get("model") or ""),
            dry_run=bool(meta.get("dry_run", False)),
            progress_run_id=str(meta.get("run_id") or ""),
            error=error,
            metadata=meta,
        )


def _parse_metadata(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _md_cell(value: object) -> str:
    """Tablo hücresi: boru ve satır sonu karakterlerini etkisizleştir."""
    s = str(value if value is not None else "")
    return s.replace("|", "\\|").replace("\n", " ").strip() or "—"


class BacklogHistoryReport:
    """Run listesinden tam geçmiş raporu (.md) üretir — saf metin üretici."""

    def __init__(
        self,
        runs: list[BacklogRunView],
        *,
        lang: str = "tr",
        project_filter: str | None = None,
        total_count: int | None = None,
        generated_at: float | None = None,
    ) -> None:
        self._runs = runs
        self._lang = lang
        self._project_filter = project_filter
        self._total_count = total_count if total_count is not None else len(runs)
        self._generated_at = generated_at if generated_at is not None else time.time()

    def build(self) -> str:
        from ...i18n import t

        lang = self._lang
        lines: list[str] = [
            "# " + t("backlog_history.report_title", lang),
            "",
            t(
                "backlog_history.report_generated",
                lang,
                when=fmt_datetime(self._generated_at),
                tz=tz_name(),
                filter=self._project_filter or t("backlog_history.report_filter_none", lang),
                total=self._total_count,
            ),
            "",
        ]
        lines.extend(self._summary_section(t, lang))
        lines.append("")
        lines.extend(self._by_project_section(t, lang))
        lines.append("")
        lines.extend(self._runs_section(t, lang))
        lines.append("")
        return "\n".join(lines)

    # ── Bölümler ─────────────────────────────────────────────────────

    def _summary_section(self, t, lang: str) -> list[str]:
        runs = self._runs
        by_status = {"completed": 0, "failed": 0, "cancelled": 0, "active": 0}
        for r in runs:
            if r.is_active:
                by_status["active"] += 1
            elif r.status in by_status:
                by_status[r.status] += 1
        items_completed = sum(r.completed for r in runs)
        items_failed = sum(r.failed for r in runs)
        items_skipped = sum(r.skipped for r in runs)
        total_duration = sum(r.duration_s or 0.0 for r in runs)
        attempted = items_completed + items_failed
        rate = f"%{items_completed * 100 // attempted}" if attempted else "—"
        tokens_known = [r.tokens for r in runs if r.tokens]
        tokens_line = fmt_tokens(sum(tokens_known)) if tokens_known else "—"

        return [
            t("backlog_history.report_summary_title", lang),
            "",
            "| " + t("backlog_history.report_col_metric", lang) + " | " + t("backlog_history.report_col_value", lang) + " |",
            "|---|---|",
            f"| {t('backlog_history.report_total_runs', lang)} | {len(runs)} |",
            f"| {t('backlog_history.report_run_status', lang)} | "
            f"{by_status['completed']} / {by_status['failed']} / {by_status['cancelled']} / {by_status['active']} |",
            f"| {t('backlog_history.report_items', lang)} | {items_completed} / {items_failed} / {items_skipped} |",
            f"| {t('backlog_history.report_total_duration', lang)} | {fmt_duration(total_duration, lang, coarse=True)} |",
            f"| {t('backlog_history.report_success_rate', lang)} | {rate} |",
            f"| {t('backlog_history.report_total_tokens', lang)} | {tokens_line} |",
        ]

    def _by_project_section(self, t, lang: str) -> list[str]:
        groups: dict[str, list[BacklogRunView]] = {}
        for r in self._runs:
            groups.setdefault(r.project_id, []).append(r)

        lines = [
            t("backlog_history.report_by_project_title", lang),
            "",
            t("backlog_history.report_by_project_cols", lang),
            "|---|---|---|---|---|---|",
        ]
        for project, prs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            last = max((r.when or 0.0) for r in prs)
            lines.append(
                f"| {_md_cell(project)} | {len(prs)} | {sum(r.completed for r in prs)} | "
                f"{sum(r.failed for r in prs)} | "
                f"{fmt_duration(sum(r.duration_s or 0.0 for r in prs), lang, coarse=True)} | "
                f"{fmt_datetime(last) if last else '—'} |"
            )
        return lines

    def _runs_section(self, t, lang: str) -> list[str]:
        lines = [
            t("backlog_history.report_runs_title", lang),
            "",
            t("backlog_history.report_runs_cols", lang),
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for idx, r in enumerate(self._runs, start=1):
            status_label = t(f"backlog_history.status_{r.status}", lang) if r.status in (
                "completed", "failed", "cancelled", "running", "pending"
            ) else r.status
            note = r.error
            if r.dry_run:
                note = (t("backlog_history.dry_run_tag", lang) + (" · " + note if note else ""))
            lines.append(
                "| " + " | ".join([
                    str(idx),
                    fmt_datetime(r.when),
                    _md_cell(r.project_id),
                    _md_cell(r.backlog_file),
                    _md_cell(r.prefix),
                    f"{r.icon} {status_label}",
                    str(r.completed),
                    str(r.failed),
                    str(r.skipped),
                    str(r.total),
                    fmt_duration(r.duration_s, lang, coarse=True) if r.duration_s is not None else "—",
                    _md_cell(r.model),
                    fmt_tokens(r.tokens) if r.tokens else "—",
                    _md_cell(r.id[:8]),
                    _md_cell(note),
                ]) + " |"
            )
        return lines
