"""Retention repository — büyüyen log tablolarının budanması (BUG-DATA-3, SRP).

`messages`, `bridge_calls`, `token_usage` ve `agent_runs` tabloları her mesaj /
Bridge çağrısı / LLM çağrısı başına satır ekler ve hiçbir zaman silinmezdi;
DB sınırsız büyüyordu. Bu modül yalnızca *veri erişimi* sağlar — ne zaman
çalışacağı `services/db_retention.py` sorumluluğundadır.

Tablo ve kolon adları yalnızca aşağıdaki `RETENTION_POLICIES` sabitinden gelir
(kullanıcı girdisi asla SQL'e ulaşmaz); cutoff değeri her zaman parametreli
bind edilir.

Yeni bir tabloyu budamaya dahil etmek için: `RETENTION_POLICIES` demetine yeni
bir `RetentionPolicy` eklemek yeterlidir — budama mantığı değişmez (OCP).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from ._thread_runner import run_in_thread
from .._connection import _conn


def _epoch_cutoff(cutoff_ts: float) -> float:
    """REAL (Unix epoch) zaman kolonları için cutoff değeri."""
    return cutoff_ts


def _iso_cutoff(cutoff_ts: float) -> str:
    """ISO-8601 TEXT zaman kolonları için cutoff değeri (token_usage.timestamp)."""
    return datetime.fromtimestamp(cutoff_ts, tz=timezone.utc).isoformat()


@dataclass(frozen=True)
class RetentionPolicy:
    """Tek bir tablonun saklama kuralı.

    Args:
        table:         Budanacak tablo adı (yalnızca sabit registry'den gelir).
        ts_column:     Kaydın yaşını belirleyen zaman kolonu.
        encode_cutoff: Unix epoch cutoff'u kolonun saklama biçimine çevirir.
        extra_where:   Silinmekten korunacak satırlar için ek koşul (opsiyonel).
        detach:        BUG-DATA-4 — bu tabloya `REFERENCES` ile bağlı
                       (alt_tablo, kolon) çiftleri. Budamadan önce ilgili kolon
                       NULL'a çekilir; aksi halde `foreign_keys=ON` altında
                       DELETE bir bütünlük hatasıyla düşer ve budama hiç
                       çalışmaz (BUG-DATA-3 regresyonu).
    """

    table: str
    ts_column: str
    encode_cutoff: Callable[[float], float | str] = _epoch_cutoff
    extra_where: str = ""
    detach: tuple[tuple[str, str], ...] = ()

    def _where_sql(self) -> str:
        """Budanacak satırları seçen ortak WHERE gövdesi."""
        sql = f"{self.ts_column} < ?"
        if self.extra_where:
            sql += f" AND {self.extra_where}"
        return sql

    def delete_sql(self) -> str:
        """Bu politikanın DELETE ifadesi — tablo/kolon adları sabit registry'den."""
        return f"DELETE FROM {self.table} WHERE {self._where_sql()}"  # noqa: S608

    def detach_sql(self) -> list[str]:
        """Budanacak satırlara bağlı çocuk kayıtları koparan UPDATE'ler.

        DELETE ile birebir aynı WHERE gövdesini kullanır — yalnızca gerçekten
        silinecek satırların çocukları koparılır, korunan (`running`/`pending`)
        run'lara ait job'ların `run_id`'si el değmeden kalır.
        """
        return [
            f"UPDATE {child} SET {col}=NULL WHERE {col} IN "  # noqa: S608
            f"(SELECT id FROM {self.table} WHERE {self._where_sql()})"
            for child, col in self.detach
        ]


# Budanan tablolar. NULL zaman damgalı satırlar (`NULL < ?` → NULL) hiç silinmez.
RETENTION_POLICIES: tuple[RetentionPolicy, ...] = (
    RetentionPolicy("messages", "ts"),
    RetentionPolicy("bridge_calls", "ts"),
    RetentionPolicy("token_usage", "timestamp", encode_cutoff=_iso_cutoff),
    # Devam eden bir run'ın kaydı yaşına bakılmaksızın korunur — silinirse
    # `/agents active` ve AgentLifecycleManager kaydı kaybeder.
    RetentionPolicy(
        "agent_runs", "created_at",
        extra_where="status NOT IN ('running', 'pending')",
        # remote_cc_jobs.run_id → agent_runs(id); job kaydı run'dan uzun yaşar.
        detach=(("remote_cc_jobs", "run_id"),),
    ),
)


def _sync_prune_expired(retention_days: int, now: float | None = None) -> dict[str, int]:
    """`retention_days` günden eski log satırlarını siler.

    Args:
        retention_days: Saklama penceresi (gün). 1'den küçükse budama yapılmaz.
        now:            Referans zaman (test için); None → `time.time()`.

    Returns:
        {tablo: silinen_satır_sayısı} — yalnızca satır silinen tablolar yer alır.
    """
    if retention_days < 1:
        return {}
    cutoff = (time.time() if now is None else now) - retention_days * 86400
    deleted: dict[str, int] = {}
    with _conn() as con:
        for policy in RETENTION_POLICIES:
            encoded = policy.encode_cutoff(cutoff)
            for sql in policy.detach_sql():
                con.execute(sql, (encoded,))
            cur = con.execute(policy.delete_sql(), (encoded,))
            if cur.rowcount > 0:
                deleted[policy.table] = cur.rowcount
    return deleted


# ── Async public API ──────────────────────────────────────────────


async def prune_expired(retention_days: int, now: float | None = None) -> dict[str, int]:
    """Süresi dolmuş log satırlarını non-blocking olarak siler."""
    return await run_in_thread(_sync_prune_expired, retention_days, now)
