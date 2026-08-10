"""Remote CC client_credentials başarısız deneme kilidi — remote_cc_auth_lockouts (RCC-6, SRP).

`totp_repo.py` ile aynı atomik UPSERT deseni (tek SQL — TOCTOU önlenir):
art arda `_ATTEMPTS_BEFORE_LOCK` başarısız `POST /remote-cc/auth/token`
denemesinde anahtar (istemci IP'si) `_LOCK_SECONDS` süreyle kilitlenir.

`remote_ban_repo.py`'nin 15dk→24sa kademeli escalasyonundan BİLİNÇLİ olarak
farklı — research doc §4 katman 5 yalnızca "geçici kilit" istiyor, REMOTE-7'nin
tekrar-suçlu ağırlaştırması bu dar kapsam için gerekli değil ve `/remote/*`'ın
kendi ban tablosunu remote_cc ile paylaşmak iki ayrı bounded context'i
karıştırırdı (`/remote-unban` listesi remote_cc anahtarlarıyla kirlenir).

Anahtar IP'dir, client_id DEĞİL — doğrulama başarısız olduğunda hangi
client_id'nin denendiği güvenilir değildir (saldırgan rastgele id deneyebilir);
IP, `cf_guard` sayesinde zaten Cloudflare-doğrulamalı tek eksendir.
"""
from __future__ import annotations

import time

from ._thread_runner import run_in_thread
from .._connection import _conn

_ATTEMPTS_BEFORE_LOCK = 3
_LOCK_SECONDS = 15 * 60  # 15 dk — totp_repo.py'nin varsayılan lockout süresiyle aynı


def _sync_remote_cc_auth_get_lockout(ip: str) -> tuple[int, float]:
    """(fail_count, locked_until) döndür. Kayıt yoksa (0, 0.0)."""
    with _conn() as con:
        row = con.execute(
            "SELECT fail_count, locked_until FROM remote_cc_auth_lockouts WHERE ip=?",
            (ip,),
        ).fetchone()
    return (row["fail_count"], row["locked_until"]) if row else (0, 0.0)


def _sync_remote_cc_auth_record_failure(ip: str) -> tuple[int, float]:
    """Başarısız denemeyi kaydet. `_ATTEMPTS_BEFORE_LOCK`. denemede kilit uygulanır.

    Returns: (yeni fail_count, locked_until) — locked_until=0 henüz kilit yok demek.
    """
    now = time.time()
    locked_until = now + _LOCK_SECONDS
    with _conn() as con:
        con.execute(
            """INSERT INTO remote_cc_auth_lockouts (ip, fail_count, locked_until)
               VALUES (:ip, 1, 0)
               ON CONFLICT(ip) DO UPDATE SET
                 fail_count = fail_count + 1,
                 locked_until = CASE WHEN fail_count + 1 >= :threshold THEN :locked_until ELSE 0 END""",
            {"ip": ip, "threshold": _ATTEMPTS_BEFORE_LOCK, "locked_until": locked_until},
        )
        row = con.execute(
            "SELECT fail_count, locked_until FROM remote_cc_auth_lockouts WHERE ip=?",
            (ip,),
        ).fetchone()
    if row:
        return (row["fail_count"], row["locked_until"])
    return (1, 0.0)


def _sync_remote_cc_auth_reset_lockout(ip: str) -> None:
    """Başarılı doğrulama sonrası sayacı sıfırla."""
    with _conn() as con:
        con.execute("DELETE FROM remote_cc_auth_lockouts WHERE ip=?", (ip,))


# ── Async public API ──────────────────────────────────────────────

async def remote_cc_auth_get_lockout(ip: str) -> tuple[int, float]:
    return await run_in_thread(_sync_remote_cc_auth_get_lockout, ip)


async def remote_cc_auth_record_failure(ip: str) -> tuple[int, float]:
    return await run_in_thread(_sync_remote_cc_auth_record_failure, ip)


async def remote_cc_auth_reset_lockout(ip: str) -> None:
    return await run_in_thread(_sync_remote_cc_auth_reset_lockout, ip)
