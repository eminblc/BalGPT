"""Remote login — Telegram onayı bekleyen giriş istekleri (REMOTE-CF-6) — AUDIT-024.

Parola+TOTP doğru geçtikten sonra `/remote/login` isteği owner'ın Telegram'dan
Evet/Hayır demesini bekler. Bekleme `asyncio.Event` ile yapılır — request
handler `event.wait()` üzerinde bloklanır, Telegram callback_query handler'ı
(farklı bir coroutine) `resolve()` ile event'i tetikler. `threading.Lock`
burada da yeterli: dict mutasyonu kısa ve atomik; `asyncio.Event` nesnesinin
kendisi ayrı bir senkronizasyon primitifi, lock sadece dict erişimini korur.
"""
from __future__ import annotations

import asyncio
import secrets
import threading
import time


class PendingLoginApproval:
    """Tek bir bekleyen giriş isteği: onay event'i + istek meta verisi."""

    __slots__ = ("event", "approved", "ip", "user_agent", "created_at")

    def __init__(self, ip: str, user_agent: str) -> None:
        self.event = asyncio.Event()
        self.approved: bool | None = None
        self.ip = ip
        self.user_agent = user_agent
        self.created_at = time.time()


class LoginApprovalState:
    """pending-id → `PendingLoginApproval` kaydı ve yaşam döngüsü."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, PendingLoginApproval] = {}

    def create(self, ip: str, user_agent: str) -> str:
        """Yeni bir onay-bekleyen kayıt oluşturur, kısa bir pending-id döner.

        Telegram `callback_data` 64 byte sınırlıdır (`login_ok:`/`login_no:` +
        bu id ≤ 64 byte kalmalı) — 8 hex karakter yeterli entropi + kısalık.
        """
        pid = secrets.token_hex(4)
        with self._lock:
            self._pending[pid] = PendingLoginApproval(ip, user_agent)
        return pid

    def get(self, pid: str) -> PendingLoginApproval | None:
        with self._lock:
            return self._pending.get(pid)

    def resolve(self, pid: str, approved: bool) -> bool:
        """Telegram buton callback'i tarafından çağrılır — bekleyen isteği uyandırır.

        Kayıt bulunamazsa (zaten timeout ile temizlenmiş) False döner, no-op.
        """
        with self._lock:
            pending = self._pending.get(pid)
        if pending is None:
            return False
        pending.approved = approved
        pending.event.set()
        return True

    def pop(self, pid: str) -> None:
        """`/remote/login` handler'ı `finally` bloğunda çağırır — sızıntıyı önler."""
        with self._lock:
            self._pending.pop(pid, None)

    @property
    def pending(self) -> dict[str, PendingLoginApproval]:
        """Canlı kayıt tablosu — `runtime_state`'in geriye uyumlu alias'ı için."""
        return self._pending


login_approval_state = LoginApprovalState()
