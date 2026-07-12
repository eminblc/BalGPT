"""Remote login ban repository — remote_bans tablosu (REMOTE-CF-3 SRP).

`totp_repo.py` ile aynı kalıp: atomik UPSERT + escalating lockout.
Login akışında anahtar `ip:hesap` birleşimidir (IP-only veya hesap-only ban
yapılmaz — spec: "3 art arda başarısız IP+hesap denemesinde 15 dk ban").

REMOTE-7: aynı tablo, IP-only anahtarla (yalnızca `ip`, hesap yok) da
kullanılır — rate-limit ihlali ve honeypot tetiklemesi hesaptan bağımsız,
tek başına IP'yi hedef alır. Böylece iki ayrı ban sayacı/tablosu yerine tek
mekanizma koordineli şekilde paylaşılır (çift sayaç yok).

Escalasyon: `totp_repo.py` ile aynı 3-deneme toleransı — art arda 3 başarısız
denemede (`fail_count`) ban tetiklenir (ban başına deneme hakkı var, ilk
yanlışta anında ban yok). Her tetiklenen ban `ban_count`'u artırır ve
`fail_count`'u sıfırlar. 1-2. ban → 15 dk. 3. ban ve sonrası → 24 saat.
Restart sonrası kalıcı (SQLite). Honeypot tetiklemesi escalasyonu atlayıp
doğrudan 24 saat uygular (`remote_ban_force`).
"""
from __future__ import annotations

import time

from ._thread_runner import run_in_thread

from .._connection import _conn

_SHORT_BAN_SECONDS = 15 * 60      # 15 dk
_LONG_BAN_SECONDS = 24 * 60 * 60  # 24 saat
_ATTEMPTS_BEFORE_BAN = 3          # art arda 3 başarısız denemede ban tetiklenir
_ESCALATION_THRESHOLD = 3         # 3. ban'dan itibaren 24 saat
_PERMANENT_BAN_SECONDS = 100 * 365 * 24 * 60 * 60  # ~100 yıl — pratikte kalıcı
_REJECT_ATTEMPTS_BEFORE_PERMANENT = 2  # REMOTE-CF-6: 2. açık "Hayır" → kalıcı ban


def _sync_remote_ban_get(ban_key: str) -> tuple[int, float]:
    """(ban_count, banned_until) döndür. Kayıt yoksa (0, 0.0)."""
    with _conn() as con:
        row = con.execute(
            "SELECT ban_count, banned_until FROM remote_bans WHERE ban_key = ?",
            (ban_key,),
        ).fetchone()
    return (row["ban_count"], row["banned_until"]) if row else (0, 0.0)


def _sync_remote_ban_record_failure(ban_key: str) -> tuple[int, float]:
    """Başarısız girişi kaydet — 3. art arda hatada ban tetiklenir (tek atomik SQL — TOCTOU önlenir).

    İlk 2 başarısız deneme yalnızca `fail_count`'u artırır, ban uygulanmaz.
    3. denemede `fail_count` sıfırlanır, `ban_count` artar ve ban uygulanır
    (1-2. ban → 15 dk, 3. ban ve sonrası → 24 saat).

    Returns: (yeni ban_count, banned_until) — banned_until=0 henüz ban yok demek.
    """
    now = time.time()
    short_until = now + _SHORT_BAN_SECONDS
    long_until = now + _LONG_BAN_SECONDS
    with _conn() as con:
        con.execute(
            """INSERT INTO remote_bans (ban_key, ban_count, banned_until, fail_count, updated_at)
               VALUES (:ban_key, 0, 0, 1, :now)
               ON CONFLICT(ban_key) DO UPDATE SET
                 fail_count = CASE
                     WHEN fail_count + 1 >= :attempts_threshold THEN 0
                     ELSE fail_count + 1
                 END,
                 ban_count = CASE
                     WHEN fail_count + 1 >= :attempts_threshold THEN ban_count + 1
                     ELSE ban_count
                 END,
                 banned_until = CASE
                     WHEN fail_count + 1 >= :attempts_threshold THEN
                         CASE WHEN ban_count + 1 >= :escalation_threshold THEN :long_until ELSE :short_until END
                     ELSE 0
                 END,
                 updated_at = :now""",
            {
                "ban_key": ban_key,
                "short_until": short_until,
                "long_until": long_until,
                "attempts_threshold": _ATTEMPTS_BEFORE_BAN,
                "escalation_threshold": _ESCALATION_THRESHOLD,
                "now": now,
            },
        )
        row = con.execute(
            "SELECT ban_count, banned_until FROM remote_bans WHERE ban_key = ?",
            (ban_key,),
        ).fetchone()
    if row:
        return (row["ban_count"], row["banned_until"])
    return (0, 0.0)


def _sync_remote_ban_reset(ban_key: str) -> None:
    """Başarılı tam giriş sonrası ban geçmişini sıfırla."""
    with _conn() as con:
        con.execute("DELETE FROM remote_bans WHERE ban_key = ?", (ban_key,))


def _sync_remote_ban_force(ban_key: str, seconds: float) -> float:
    """Escalasyonu atlayıp anında `seconds` süreliğine ban uygular (REMOTE-7 honeypot).

    Aynı `remote_bans` tablosunu kullanır (ayrı bir sayaç yok) — mevcut
    `ban_count`/`banned_until` değerleri yalnızca büyütülür (MAX), asla
    küçültülmez; böylece daha önce escalasyonla oluşmuş uzun bir ban
    kısaltılmaz. `fail_count` sıfırlanır (ban süresi bitince yeniden 3
    deneme hakkıyla başlar). Returns: yeni banned_until (unix ts).
    """
    now = time.time()
    until = now + seconds
    with _conn() as con:
        con.execute(
            """INSERT INTO remote_bans (ban_key, ban_count, banned_until, fail_count, updated_at)
               VALUES (:ban_key, :threshold, :until, 0, :now)
               ON CONFLICT(ban_key) DO UPDATE SET
                 ban_count = MAX(ban_count, :threshold),
                 banned_until = MAX(banned_until, :until),
                 fail_count = 0,
                 updated_at = :now""",
            {
                "ban_key": ban_key,
                "threshold": _ESCALATION_THRESHOLD,
                "until": until,
                "now": now,
            },
        )
    return until


def _sync_remote_ban_is_permanent(ban_key: str) -> bool:
    """Bu ban_key kalıcı olarak mı banlı (REMOTE-CF-6, `/remote-unban` gerektirir)?"""
    with _conn() as con:
        row = con.execute(
            "SELECT permanent FROM remote_bans WHERE ban_key = ?", (ban_key,),
        ).fetchone()
    return bool(row["permanent"]) if row else False


def _sync_remote_ban_list_active() -> list[dict]:
    """`/remote-unban` komutu için şu an banlı olan tüm kayıtları döndürür (kalıcı dahil)."""
    now = time.time()
    with _conn() as con:
        rows = con.execute(
            "SELECT ban_key, banned_until, permanent FROM remote_bans WHERE banned_until > ? ORDER BY banned_until DESC",
            (now,),
        ).fetchall()
    return [
        {"ban_key": row["ban_key"], "banned_until": row["banned_until"], "permanent": bool(row["permanent"])}
        for row in rows
    ]


def _sync_remote_ban_reject(ban_key: str) -> tuple[int, float, bool]:
    """Parola+TOTP doğru geçip Telegram'dan açıkça 'Hayır' denince çağrılır (REMOTE-CF-6).

    `fail_count`'tan tamamen ayrı bir sayaç (`reject_count`) — kimlik
    bilgileri zaten doğru geçtiği için bu, normal yanlış-parola denemesinden
    çok daha ciddi bir sinyaldir (hesap ele geçirilmiş olabilir):
    1. red → anında 24 saatlik force-ban (`_sync_remote_ban_force` ile aynı
       mantık, escalasyonu atlar). 2. red → kalıcı ban (`permanent=1`,
       `banned_until` ~100 yıl ileri) — yalnızca `/remote-unban` (owner TOTP)
       ile açılır.

    Returns: (yeni ban_count, banned_until, permanent).
    """
    now = time.time()
    with _conn() as con:
        con.execute(
            """INSERT INTO remote_bans (ban_key, ban_count, banned_until, fail_count, reject_count, permanent, updated_at)
               VALUES (:ban_key, :threshold, :short_reject_until, 0, 1, 0, :now)
               ON CONFLICT(ban_key) DO UPDATE SET
                 reject_count = reject_count + 1,
                 ban_count = MAX(ban_count, :threshold),
                 fail_count = 0,
                 permanent = CASE
                     WHEN reject_count + 1 >= :permanent_threshold THEN 1
                     ELSE permanent
                 END,
                 banned_until = CASE
                     WHEN reject_count + 1 >= :permanent_threshold THEN :permanent_until
                     ELSE MAX(banned_until, :long_reject_until)
                 END,
                 updated_at = :now""",
            {
                "ban_key": ban_key,
                "threshold": _ESCALATION_THRESHOLD,
                "short_reject_until": now + _LONG_BAN_SECONDS,
                "long_reject_until": now + _LONG_BAN_SECONDS,
                "permanent_until": now + _PERMANENT_BAN_SECONDS,
                "permanent_threshold": _REJECT_ATTEMPTS_BEFORE_PERMANENT,
                "now": now,
            },
        )
        row = con.execute(
            "SELECT ban_count, banned_until, permanent FROM remote_bans WHERE ban_key = ?",
            (ban_key,),
        ).fetchone()
    if row:
        return (row["ban_count"], row["banned_until"], bool(row["permanent"]))
    return (_ESCALATION_THRESHOLD, now + _LONG_BAN_SECONDS, False)


# ── Async public API ──────────────────────────────────────────────

async def remote_ban_get(ban_key: str) -> tuple[int, float]:
    return await run_in_thread(_sync_remote_ban_get, ban_key)


async def remote_ban_record_failure(ban_key: str) -> tuple[int, float]:
    return await run_in_thread(_sync_remote_ban_record_failure, ban_key)


async def remote_ban_reset(ban_key: str) -> None:
    return await run_in_thread(_sync_remote_ban_reset, ban_key)


async def remote_ban_force(ban_key: str, seconds: float = _LONG_BAN_SECONDS) -> float:
    return await run_in_thread(_sync_remote_ban_force, ban_key, seconds)


async def remote_ban_reject(ban_key: str) -> tuple[int, float, bool]:
    """Açık 'Hayır' (login approval reddi) — 1. red 24h, 2. red kalıcı ban."""
    return await run_in_thread(_sync_remote_ban_reject, ban_key)


async def remote_ban_list_active() -> list[dict]:
    """`/remote-unban` komutu için şu an banlı olan tüm kayıtları döndürür."""
    return await run_in_thread(_sync_remote_ban_list_active)


async def remote_ban_is_permanent(ban_key: str) -> bool:
    """Bu ban_key kalıcı olarak mı banlı? Bildirim metni seçimi için (`RemoteAuthGuard`)."""
    return await run_in_thread(_sync_remote_ban_is_permanent, ban_key)
