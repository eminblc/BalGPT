"""Retention repository — büyüyen log tablolarının budanması (BUG-DATA-3, SRP).

`messages`, `bridge_calls`, `token_usage` ve `agent_runs` tabloları her mesaj /
Bridge çağrısı / LLM çağrısı başına satır ekler ve hiçbir zaman silinmezdi;
DB sınırsız büyüyordu. Bu modül yalnızca *veri erişimi* sağlar — ne zaman
çalışacağı `services/db_retention.py` sorumluluğundadır.

Tablo ve kolon adları yalnızca aşağıdaki `RETENTION_POLICIES` /
`REDACTION_POLICIES` sabitlerinden gelir (kullanıcı girdisi asla SQL'e
ulaşmaz); cutoff değeri her zaman parametreli bind edilir.

İki ayrı budama biçimi vardır:

* **Satır silme** (`RetentionPolicy`) — kaydın tamamı gider. Yeni bir tabloyu
  dahil etmek için demete yeni bir `RetentionPolicy` eklemek yeterlidir (OCP).
* **Kolon boşaltma** (`RedactionPolicy`, AUDIT-008) — satır kalır, ağır/duyarlı
  bir kolon NULL'lanır. `remote_cc_jobs.result` uzak Claude Code job'ının TAM
  cevap metnidir; aynı metin zaten `messages` tablosunda da durur, dolayısıyla
  satırın kendisinden çok daha kısa bir pencereyle temizlenebilir.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from ._thread_runner import run_in_thread
from .._connection import _conn
from ...config import settings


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
        max_age_days:  Bu tabloya özel saklama penceresi (gün). None →
                       genel `db_retention_days` kullanılır. Global budama
                       tümüyle kapalıysa (`retention_days < 1`) bu da çalışmaz.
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
    max_age_days: int | None = None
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


@dataclass(frozen=True)
class RedactionPolicy:
    """Satır korunurken tek bir kolonun boşaltılması kuralı (AUDIT-008).

    `RetentionPolicy`'den ayrı bir tiptir çünkü sorumluluğu farklıdır: kayıt
    (durum, zaman damgaları, sahiplik) yerinde kalır, yalnızca hacimli/duyarlı
    içerik silinir. Bu sayede kısa bir "içerik" penceresi ile daha uzun bir
    "kayıt" penceresi bir arada tanımlanabilir.

    Args:
        table:        Kolonu boşaltılacak tablo (yalnızca sabit registry'den).
        ts_column:    Kaydın yaşını belirleyen zaman kolonu.
        column:       NULL'lanacak kolon.
        max_age_days: Kolonun boşaltılacağı yaş (gün).
    """

    table: str
    ts_column: str
    column: str
    max_age_days: int

    def update_sql(self) -> str:
        """Boşaltma UPDATE'i — zaten NULL olan satırlar sayıma girmesin diye filtreli."""
        return (
            f"UPDATE {self.table} SET {self.column}=NULL "  # noqa: S608
            f"WHERE {self.ts_column} < ? AND {self.column} IS NOT NULL"
        )

    @property
    def key(self) -> str:
        """Rapor sözlüğündeki anahtar — silme sayımlarıyla karışmaması için `tablo.kolon`."""
        return f"{self.table}.{self.column}"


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
    # AUDIT-008: agent_runs budandığında remote_cc_jobs yalnızca detach ediliyordu;
    # satırın kendisi süresiz kalıyordu. Yalnızca terminal job'lar silinir —
    # `queued`/`running` bir job yaşına bakılmaksızın korunur (long-poll eden
    # istemci kaydı kaybetmesin). Terminal küme `remote_cc_job_repo`
    # `_TERMINAL_STATUSES` ile aynı olmalı.
    RetentionPolicy(
        "remote_cc_jobs", "created_at",
        extra_where="status IN ('done', 'failed', 'cancelled')",
        max_age_days=settings.remote_cc_job_retention_days,
    ),
)

# Satır silinmeden önce boşaltılan kolonlar (AUDIT-008).
REDACTION_POLICIES: tuple[RedactionPolicy, ...] = (
    RedactionPolicy(
        "remote_cc_jobs", "created_at", "result",
        max_age_days=settings.remote_cc_job_result_retention_days,
    ),
)


def _sync_prune_expired(retention_days: int, now: float | None = None) -> dict[str, int]:
    """Süresi dolmuş log satırlarını siler, süresi dolmuş kolonları boşaltır.

    Args:
        retention_days: Genel saklama penceresi (gün). 1'den küçükse hiçbir
                        budama yapılmaz — kendi `max_age_days`'i olan
                        politikalar da dahil (tek kill-switch).
        now:            Referans zaman (test için); None → `time.time()`.

    Returns:
        {tablo: silinen_satır_sayısı} + {`tablo.kolon`: boşaltılan_satır_sayısı}
        — yalnızca gerçekten etkilenen kayıtlar yer alır.
    """
    if retention_days < 1:
        return {}
    ref = time.time() if now is None else now
    report: dict[str, int] = {}
    with _conn() as con:
        for policy in RETENTION_POLICIES:
            days = retention_days if policy.max_age_days is None else policy.max_age_days
            if days < 1:
                continue
            encoded = policy.encode_cutoff(ref - days * 86400)
            for sql in policy.detach_sql():
                con.execute(sql, (encoded,))
            cur = con.execute(policy.delete_sql(), (encoded,))
            if cur.rowcount > 0:
                report[policy.table] = cur.rowcount
        for redaction in REDACTION_POLICIES:
            if redaction.max_age_days < 1:
                continue
            cur = con.execute(
                redaction.update_sql(), (ref - redaction.max_age_days * 86400,)
            )
            if cur.rowcount > 0:
                report[redaction.key] = cur.rowcount
    return report


# ── Async public API ──────────────────────────────────────────────


async def prune_expired(retention_days: int, now: float | None = None) -> dict[str, int]:
    """Süresi dolmuş satır/kolonları non-blocking olarak budar."""
    return await run_in_thread(_sync_prune_expired, retention_days, now)
