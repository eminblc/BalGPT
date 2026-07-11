"""Remote login ban repository — remote_bans tablosu (REMOTE-CF-3 SRP).

`totp_repo.py` ile aynı kalıp: atomik UPSERT + escalating lockout.
Login akışında anahtar `ip:hesap` birleşimidir (IP-only veya hesap-only ban
yapılmaz — spec: "İlk yanlış girişte IP+hesap 15 dk ban").

REMOTE-7: aynı tablo, IP-only anahtarla (yalnızca `ip`, hesap yok) da
kullanılır — rate-limit ihlali ve honeypot tetiklemesi hesaptan bağımsız,
tek başına IP'yi hedef alır. Böylece iki ayrı ban sayacı/tablosu yerine tek
mekanizma koordineli şekilde paylaşılır (çift sayaç yok).

Escalasyon: her başarısız giriş anında ban uygular (deneme hakkı yok).
1-2. ban → 15 dk. 3. ban ve sonrası → 24 saat. Restart sonrası kalıcı (SQLite).
Honeypot tetiklemesi escalasyonu atlayıp doğrudan 24 saat uygular (`remote_ban_force`).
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


def _sync_remote_ban_force(ban_key: str, seconds: float) -> float:
    """Escalasyonu atlayıp anında `seconds` süreliğine ban uygular (REMOTE-7 honeypot).

    Aynı `remote_bans` tablosunu kullanır (ayrı bir sayaç yok) — mevcut
    `ban_count`/`banned_until` değerleri yalnızca büyütülür (MAX), asla
    küçültülmez; böylece daha önce escalasyonla oluşmuş uzun bir ban
    kısaltılmaz. Returns: yeni banned_until (unix ts).
    """
    now = time.time()
    until = now + seconds
    with _conn() as con:
        con.execute(
            """INSERT INTO remote_bans (ban_key, ban_count, banned_until, updated_at)
               VALUES (:ban_key, :threshold, :until, :now)
               ON CONFLICT(ban_key) DO UPDATE SET
                 ban_count = MAX(ban_count, :threshold),
                 banned_until = MAX(banned_until, :until),
                 updated_at = :now""",
            {
                "ban_key": ban_key,
                "threshold": _ESCALATION_THRESHOLD,
                "until": until,
                "now": now,
            },
        )
    return until


# ── Async public API ──────────────────────────────────────────────

async def remote_ban_get(ban_key: str) -> tuple[int, float]:
    return await run_in_thread(_sync_remote_ban_get, ban_key)


async def remote_ban_record_failure(ban_key: str) -> tuple[int, float]:
    return await run_in_thread(_sync_remote_ban_record_failure, ban_key)


async def remote_ban_reset(ban_key: str) -> None:
    return await run_in_thread(_sync_remote_ban_reset, ban_key)


async def remote_ban_force(ban_key: str, seconds: float = _LONG_BAN_SECONDS) -> float:
    return await run_in_thread(_sync_remote_ban_force, ban_key, seconds)
