"""Remote login ban repository — remote_bans tablosu (REMOTE-CF-3 SRP).

`totp_repo.py` ile aynı kalıp: atomik UPSERT + escalating lockout.
Anahtar `ip:hesap` birleşimidir (IP-only veya hesap-only ban yapılmaz —
spec: "İlk yanlış girişte IP+hesap 15 dk ban").

Escalasyon: her başarısız giriş anında ban uygular (deneme hakkı yok).
1-2. ban → 15 dk. 3. ban ve sonrası → 24 saat. Restart sonrası kalıcı (SQLite).
"""
from __future__ import annotations

import time

from ._thread_runner import run_in_thread

from .._connection import _conn

_SHORT_BAN_SECONDS = 15 * 60      # 15 dk
_LONG_BAN_SECONDS = 24 * 60 * 60  # 24 saat
_ESCALATION_THRESHOLD = 3         # 3. ban'dan itibaren 24 saat


def _sync_remote_ban_get(ban_key: str) -> tuple[int, float]:
    """(ban_count, banned_until) döndür. Kayıt yoksa (0, 0.0)."""
    with _conn() as con:
        row = con.execute(
            "SELECT ban_count, banned_until FROM remote_bans WHERE ban_key = ?",
            (ban_key,),
        ).fetchone()
    return (row["ban_count"], row["banned_until"]) if row else (0, 0.0)


def _sync_remote_ban_record_failure(ban_key: str) -> tuple[int, float]:
    """Başarısız girişi kaydet, anında ban uygula (tek atomik SQL — TOCTOU önlenir).

    Returns: (yeni ban_count, banned_until).
    """
    now = time.time()
    short_until = now + _SHORT_BAN_SECONDS
    long_until = now + _LONG_BAN_SECONDS
    with _conn() as con:
        con.execute(
            """INSERT INTO remote_bans (ban_key, ban_count, banned_until, updated_at)
               VALUES (:ban_key, 1, :short_until, :now)
               ON CONFLICT(ban_key) DO UPDATE SET
                 ban_count = ban_count + 1,
                 banned_until = CASE
                     WHEN ban_count + 1 >= :threshold THEN :long_until
                     ELSE :short_until
                 END,
                 updated_at = :now""",
            {
                "ban_key": ban_key,
                "short_until": short_until,
                "long_until": long_until,
                "threshold": _ESCALATION_THRESHOLD,
                "now": now,
            },
        )
        row = con.execute(
            "SELECT ban_count, banned_until FROM remote_bans WHERE ban_key = ?",
            (ban_key,),
        ).fetchone()
    if row:
        return (row["ban_count"], row["banned_until"])
    return (1, short_until)


def _sync_remote_ban_reset(ban_key: str) -> None:
    """Başarılı tam giriş sonrası ban geçmişini sıfırla."""
    with _conn() as con:
        con.execute("DELETE FROM remote_bans WHERE ban_key = ?", (ban_key,))


# ── Async public API ──────────────────────────────────────────────

async def remote_ban_get(ban_key: str) -> tuple[int, float]:
    return await run_in_thread(_sync_remote_ban_get, ban_key)


async def remote_ban_record_failure(ban_key: str) -> tuple[int, float]:
    return await run_in_thread(_sync_remote_ban_record_failure, ban_key)


async def remote_ban_reset(ban_key: str) -> None:
    return await run_in_thread(_sync_remote_ban_reset, ban_key)
