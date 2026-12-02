"""EXEC-TOKEN-RECORD-1 — Bridge yanıtından `task_token_usage` satırlarının kurulması.

Eskiden yalnız başarılı madde denemesi, yalnız ana döngü token'larıyla yazılıyordu: başarısız
deneme, alt ajan ve koşu sonu not analizi hiç görünmüyordu; satırda deneme sırası, sonuç, tur
sayısı, bağlam boyu ve maliyet yoktu. Bu modül tek bir denemenin satırlarını kurar (saf) ve
yazdırır (DIP: yazıcı enjekte edilir).

Satırlar:
  * ana satır — `task_type` çağıranın türü (madde / birleştirme / not analizi); token'lar
    Bridge'in topladığı `usage` (ana döngü), ölçüm `usage_stats`'tan (Bridge
    EXEC-TOKEN-USAGE-SUM-1). Başarısız denemede usage yoksa da sıfır token'lı satır yazılır
    ki deneme sayısı görünsün.
  * alt ajan satırı(ları) — `task_type="subagent"`: CLI'nin biriken `modelUsage`'ından ana
    döngü düşülünce kalan (Agent aracıyla açılan alt ajanlar + CLI'nin yardımcı çağrıları),
    model başına bir satır.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

from ._failures import BridgeOutcome

logger = logging.getLogger(__name__)

TASK_TYPE_ITEM = "backlog_item"
TASK_TYPE_MERGE = "merge_agent"
TASK_TYPE_NOTES = "notes_analysis"
TASK_TYPE_SUBAGENT = "subagent"

OUTCOME_OK = "ok"

# modelUsage (CLI, camelCase) → task_token_usage kolonu
_MODEL_USAGE_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("inputTokens", "input_tokens", "input_tokens"),
    ("outputTokens", "output_tokens", "output_tokens"),
    ("cacheReadInputTokens", "cache_read_input_tokens", "cache_read"),
    ("cacheCreationInputTokens", "cache_creation_input_tokens", "cache_write"),
)


def outcome_label(outcome: BridgeOutcome) -> str:
    """Denemenin sonucu tek kelimeyle: "ok" | "blocked" | "failed:<tür>[:<neden>]"."""
    verdict = outcome.verdict
    if verdict is None:
        return OUTCOME_OK
    if verdict.blocked:
        return "blocked"
    cause = getattr(verdict.cause, "value", "")
    label = f"failed:{verdict.kind.value}"
    return f"{label}:{cause}" if cause and cause != "unspecified" else label


@dataclass(frozen=True)
class AttemptInfo:
    """Bir denemenin kimliği ve zamanı (çağıran bilir; Bridge bilmez)."""

    task_id: str
    run_id: str
    task_type: str = TASK_TYPE_ITEM
    attempt: int = 1
    outcome: str = OUTCOME_OK
    started_at: float | None = None
    finished_at: float | None = None


def _int(value: object) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _opt_int(value: object) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class TokenRowBuilder:
    """Bridge yükü + deneme bilgisi → `record_task_usage` kwargs listesi (saf)."""

    def rows(self, info: AttemptInfo, payload: dict) -> list[dict]:
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        stats = payload.get("usage_stats") if isinstance(payload.get("usage_stats"), dict) else {}
        has_usage = any(_int(usage.get(key)) for _, key, _ in _MODEL_USAGE_FIELDS)
        if not has_usage and info.outcome == OUTCOME_OK:
            return []  # eski Bridge / kuru koşu: yazılacak ölçüm yok
        model_id = payload.get("model_id") or "(unknown)"
        main = self._row(info, info.task_type, model_id, {col: _int(usage.get(key)) for _, key, col in _MODEL_USAGE_FIELDS})
        main.update(
            num_turns=_opt_int(stats.get("num_turns")),
            ctx_first=_opt_int(stats.get("ctx_first")),
            ctx_last=_opt_int(stats.get("ctx_last")),
            cost_usd=float(stats["cost_usd"]) if isinstance(stats.get("cost_usd"), (int, float)) else None,
        )
        rows = [main, *self._subagent_rows(info, model_id, main, stats.get("model_usage"))]
        flags = payload.get("context_flags") or None  # K3/D1 A/B kolu (taşıma yazar)
        for row in rows:
            row["context_flags"] = flags
        return rows

    def _row(self, info: AttemptInfo, task_type: str, model_id: str, tokens: dict) -> dict:
        return {
            "task_id": info.task_id,
            "task_type": task_type,
            "run_id": info.run_id or None,
            "model_id": model_id,
            "model_name": model_id,
            "backend": "bridge",
            **tokens,
            "started_at": info.started_at,
            "finished_at": info.finished_at,
            "attempt": info.attempt,
            "outcome": info.outcome,
            "num_turns": None,
            "ctx_first": None,
            "ctx_last": None,
            "cost_usd": None,
            "context_flags": None,
        }

    def _subagent_rows(self, info: AttemptInfo, model_id: str, main: dict, model_usage: object) -> list[dict]:
        if not isinstance(model_usage, dict) or not model_usage:
            return []
        # Ana döngü hangi modelin kaydında? Kimlik eşleşmezse ve tek model varsa o.
        main_key = model_id if model_id in model_usage else (next(iter(model_usage)) if len(model_usage) == 1 else None)
        rows = []
        for model, entry in model_usage.items():
            if not isinstance(entry, dict):
                continue
            residual = {
                col: max(0, _int(entry.get(camel)) - (main[col] if model == main_key else 0))
                for camel, _, col in _MODEL_USAGE_FIELDS
            }
            if any(residual.values()):
                rows.append(self._row(info, TASK_TYPE_SUBAGENT, str(model), residual))
        return rows


TaskUsageWriter = Callable[..., Awaitable[None]]


async def _default_writer(**row: object) -> None:
    from ...store.repositories import token_stat_repo

    await token_stat_repo.record_task_usage(**row)  # type: ignore[arg-type]


class TokenUsageRecorder:
    """Bir denemenin satırlarını yazar; token kaydı kritik değildir, hata koşuyu etkilemez."""

    def __init__(self, writer: TaskUsageWriter | None = None, builder: TokenRowBuilder | None = None) -> None:
        self._writer = writer or _default_writer
        self._builder = builder or TokenRowBuilder()

    async def record(self, info: AttemptInfo, payload: dict | None) -> None:
        try:
            data = payload or {}
            for row in self._builder.rows(info, data):
                await self._writer(**row)
        except Exception as exc:  # noqa: BLE001 — TOKEN-PER-ITEM-1: kayıt kritik değil
            logger.warning("TokenUsageRecorder: %s token kaydı başarısız: %s", info.task_id, exc)
