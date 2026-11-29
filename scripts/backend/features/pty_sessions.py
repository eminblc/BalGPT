"""PtySessionManager — kalıcı çoklu PTY tabanlı bash oturumları (RWEB-TERM-1).

Sorumluluk: `os.openpty()` + `asyncio` subprocess ile `bash -i` süreçleri açar,
master fd'den okuyan bir pompa task'ı çıktıyı ring buffer'a yazar ve bağlı tüm
dinleyicilere (WS bağlantıları — RWEB-TERM-2) yayınlar.

Tasarım notları (bkz. research/remote_web_app_plani_2026-07-12.md §4.A):
  - WS bağlantısı kopsa da süreç yaşamaya devam eder; yalnızca dinleyici
    kuyruğu (subscribe/unsubscribe) değişir. Servis restart'ında tüm süreçler
    ölür — bilinçli kabul edilen sınırlık (tmux tabanlı restart-safe backend
    RWEB-TERM-TMUX-1'e ertelendi).
  - Env scrubbing: çocuk sürece geçen env, `terminal_env.SecretEnvFilter`
    (/internal/terminal ile ortak tek kaynak) ile süzülür — servis env'i .env
    sırlarını taşıdığından PTY içindeki `env`/`printenv` komutları bunları
    sızdırmamalı (SEC-PTY-ENV-SCRUB-1).
  - stdin audit: satır-birleştirme (Enter'da flush) ile `remote_audit.log`'a
    yazılır (`term_id`, satır UZUNLUĞU, ts). Satır içeriği ASLA yazılmaz: sudo/ssh
    parolası ve export edilen sırlar da stdin'den geçer, desen tabanlı maske
    çıplak parolayı tanımaz ve `logs:read` bu dosyayı okuyabilir
    (SEC-SKILL-P16A-021). İçeriğin hash'i de yazılmaz — kısa parolalar sözlükle
    geri çözülür. Çıktı loglanmaz (gizlilik).
  - DIP: Router/feature katmanları `PtySessionManagerProtocol`'e bağımlı olur,
    concrete `PtySessionManager`'a değil — `get_pty_manager()` factory'si
    üzerinden erişilir (CLAUDE.md SOLID kuralı).
"""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import pty
import struct
import termios
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from .terminal_env import SecretEnvFilter, get_terminal_env_filter

logger = logging.getLogger(__name__)
# RWEB-TERM-1: stdin audit + oturum aç/kapa/kill olayları → outputs/logs/remote_audit.log
_audit_logger = logging.getLogger("backend.features.pty_sessions_audit")

# scripts/backend/features/pty_sessions.py → ../../../ → proje kökü
_PROJECT_ROOT = Path(__file__).parents[3]

# ── Env scrubbing ───────────────────────────────────────────────────────────
# Hangi değişkenin sır olduğu kararı tek kaynaktan gelir: `terminal_env.SecretEnvFilter`
# (Settings SecretStr alanları + ada dayalı desenler; SEC-PTY-ENV-SCRUB-1). PTY'nin kendi
# desen listesi yoktu → `TOTP_SECRET_ADMIN`, `NGROK_AUTHTOKEN`, `CREDENTIAL_*_PASS` sızıyordu.
def _scrub_env(
    source: Mapping[str, str],
    env_filter: SecretEnvFilter | None = None,
) -> dict[str, str]:
    """Sır env değişkenlerini süzer (ortak `SecretEnvFilter`), TERM'i ayarlar."""
    scrubbed = (env_filter or get_terminal_env_filter()).filter(source)
    scrubbed["TERM"] = "xterm-256color"
    return scrubbed


# ── Ring buffer (scrollback) ─────────────────────────────────────────────────

class _RingBuffer:
    """Sabit boyutlu byte ring buffer — attach anında gönderilen scrollback için."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(max_bytes, 1)
        self._data = bytearray()

    def append(self, chunk: bytes) -> None:
        self._data.extend(chunk)
        overflow = len(self._data) - self._max_bytes
        if overflow > 0:
            del self._data[:overflow]

    def snapshot(self) -> bytes:
        return bytes(self._data)


@dataclass(frozen=True)
class PtyExit:
    """Pump task'ın süreç sonlandığında dinleyici kuyruklarına yaydığı sentinel."""
    code: int


# ── Tek bir PTY oturumu ───────────────────────────────────────────────────────

class PtySession:
    """Tek bir `bash -i` PTY oturumunu kapsüller.

    Master fd'den okuyan pompa task'ı çıktıyı ring buffer'a yazar ve bağlı
    tüm `asyncio.Queue` dinleyicilerine yayınlar (çoklu attach desteklenir).
    """

    def __init__(
        self,
        term_id: str,
        title: str,
        master_fd: int,
        process: asyncio.subprocess.Process,
        buffer_bytes: int,
        cols: int = 80,
        rows: int = 24,
    ) -> None:
        self.term_id = term_id
        self.title = title
        self.cols = cols
        self.rows = rows
        self.created_at = time.time()
        self.last_activity = self.created_at
        self.alive = True
        self.exit_code: int | None = None

        self._master_fd = master_fd
        self._process = process
        self._buffer = _RingBuffer(buffer_bytes)
        self._listeners: set[asyncio.Queue] = set()
        self._stdin_audit_buf = ""
        self._write_lock = asyncio.Lock()
        self._pump_task: asyncio.Task | None = None

    def start_pump(self) -> None:
        self._pump_task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        loop = asyncio.get_event_loop()
        try:
            while True:
                try:
                    chunk = await loop.run_in_executor(None, os.read, self._master_fd, 4096)
                except OSError:
                    # Slave uç kapandı (süreç sonlandı) → EIO
                    chunk = b""
                if not chunk:
                    break
                self.last_activity = time.time()
                self._buffer.append(chunk)
                self._broadcast(chunk)
        finally:
            if self.exit_code is None:
                # kill() zaten set etmediyse (doğal EOF ile sonlanma) burada belirle
                try:
                    self.exit_code = await asyncio.wait_for(self._process.wait(), timeout=5)
                except Exception:
                    self.exit_code = -1
            self.alive = False
            self._broadcast(PtyExit(self.exit_code if self.exit_code is not None else -1))
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            logger.info("pty_sessions: %r süreci sonlandı (exit=%s)", self.term_id, self.exit_code)

    def _broadcast(self, item: bytes | PtyExit) -> None:
        for q in list(self._listeners):
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                # Yavaş tüketici — en eski öğeyi at, yenisini koy (pump task'ı bloklamaz)
                try:
                    q.get_nowait()
                    q.put_nowait(item)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._listeners.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._listeners.discard(q)

    def scrollback(self) -> bytes:
        return self._buffer.snapshot()

    async def write_stdin(self, data: str) -> None:
        """Kullanıcı girdisini PTY master fd'sine yazar; satır-bazlı audit loglar."""
        if not self.alive:
            return
        raw = data.encode(errors="replace")
        async with self._write_lock:
            loop = asyncio.get_event_loop()
            try:
                await loop.run_in_executor(None, os.write, self._master_fd, raw)
            except OSError as exc:
                logger.warning("pty_sessions: %r stdin yazma hatası: %s", self.term_id, exc)
                return
        self.last_activity = time.time()
        self._audit_stdin(data)

    def _audit_stdin(self, data: str) -> None:
        """Enter'da (\\r veya \\n) satırı flush edip audit logger'a yazar.

        Yalnızca satır uzunluğu loglanır — içerik (parola olabilir) asla yazılmaz.
        """
        self._stdin_audit_buf += data
        while True:
            idx = next(
                (i for i, ch in enumerate(self._stdin_audit_buf) if ch in ("\r", "\n")),
                -1,
            )
            if idx < 0:
                break
            line = self._stdin_audit_buf[:idx]
            self._stdin_audit_buf = self._stdin_audit_buf[idx + 1:]
            if line.strip():
                _audit_logger.info("pty_stdin: term_id=%r len=%d", self.term_id, len(line))

    def resize(self, cols: int, rows: int) -> None:
        self.cols = cols
        self.rows = rows
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        try:
            fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ, winsize)
        except OSError as exc:
            logger.warning("pty_sessions: %r resize hatası: %s", self.term_id, exc)

    async def kill(self) -> None:
        if not self.alive:
            return
        self.alive = False
        try:
            self._process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(self._process.wait(), timeout=3)
        except asyncio.TimeoutError:
            try:
                self._process.kill()
                await self._process.wait()
            except ProcessLookupError:
                pass
        self.exit_code = self._process.returncode
        if self._pump_task is not None:
            self._pump_task.cancel()

    def to_summary(self) -> dict:
        return {
            "term_id": self.term_id,
            "title": self.title,
            "alive": self.alive,
            "cols": self.cols,
            "rows": self.rows,
            "created_at": self.created_at,
            "last_activity": self.last_activity,
        }


# ── DIP: consumer'ların bağlı olacağı Protocol ───────────────────────────────

@runtime_checkable
class PtySessionManagerProtocol(Protocol):
    async def create(self, title: str | None = None, cols: int = 80, rows: int = 24) -> PtySession: ...
    def get(self, term_id: str) -> PtySession | None: ...
    def list(self) -> list[dict]: ...
    async def resize(self, term_id: str, cols: int, rows: int) -> bool: ...
    async def kill(self, term_id: str) -> bool: ...
    async def rename(self, term_id: str, title: str) -> bool: ...
    async def write_stdin(self, term_id: str, data: str) -> bool: ...
    def attach(self, term_id: str) -> tuple[bytes, asyncio.Queue] | None: ...
    def detach(self, term_id: str, q: asyncio.Queue) -> None: ...
    async def shutdown_all(self) -> None: ...


# ── Manager (singleton, modül-içi state) ─────────────────────────────────────

class PtySessionManager:
    """Aktif `PtySession`'ları tutan, create/attach/resize/kill sağlayan sınıf.

    `guards/runtime_state` yerine kendi modül state'i kullanır — PTY oturumları
    yalnızca bu feature'a özgü, cross-cutting bir kavram değil.
    """

    def __init__(self, env_filter: SecretEnvFilter | None = None) -> None:
        self._sessions: dict[str, PtySession] = {}
        self._lock = asyncio.Lock()
        self._env_filter = env_filter

    async def create(self, title: str | None = None, cols: int = 80, rows: int = 24) -> PtySession:
        from ..config import settings

        async with self._lock:
            max_sessions = settings.remote_term_max_sessions
            if len(self._sessions) >= max_sessions:
                raise RuntimeError(
                    f"Maksimum PTY terminal oturumu sayısına ulaşıldı ({max_sessions}). "
                    f"Mevcut oturumlardan birini kapatın."
                )

            term_id = uuid.uuid4().hex[:12]
            master_fd, slave_fd = pty.openpty()
            winsize = struct.pack("HHHH", rows, cols, 0, 0)
            try:
                fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)
            except OSError:
                pass

            env = _scrub_env(os.environ, self._env_filter)
            try:
                process = await asyncio.create_subprocess_exec(
                    "bash", "-i",
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    cwd=str(_PROJECT_ROOT),
                    env=env,
                    start_new_session=True,
                )
            except BaseException:
                # Spawn başarısızsa (ya da iptal edildiyse) master_fd'yi devralacak
                # bir PtySession oluşmaz; fd sızmasın diye burada kapatılır.
                os.close(master_fd)
                raise
            finally:
                os.close(slave_fd)  # Child kendi kopyasını tuttuğu için parent'ta kapatılır

            buffer_bytes = settings.remote_term_buffer_kb * 1024
            session = PtySession(
                term_id=term_id,
                title=title or f"term-{term_id}",
                master_fd=master_fd,
                process=process,
                buffer_bytes=buffer_bytes,
                cols=cols,
                rows=rows,
            )
            session.start_pump()
            self._sessions[term_id] = session
            _audit_logger.info("pty_open: term_id=%r title=%r cols=%d rows=%d", term_id, session.title, cols, rows)
            return session

    def get(self, term_id: str) -> PtySession | None:
        return self._sessions.get(term_id)

    def list(self) -> list[dict]:
        return [s.to_summary() for s in self._sessions.values()]

    async def resize(self, term_id: str, cols: int, rows: int) -> bool:
        session = self._sessions.get(term_id)
        if session is None:
            return False
        session.resize(cols, rows)
        return True

    async def rename(self, term_id: str, title: str) -> bool:
        session = self._sessions.get(term_id)
        if session is None:
            return False
        session.title = title
        return True

    async def write_stdin(self, term_id: str, data: str) -> bool:
        session = self._sessions.get(term_id)
        if session is None:
            return False
        await session.write_stdin(data)
        return True

    async def kill(self, term_id: str) -> bool:
        async with self._lock:
            session = self._sessions.pop(term_id, None)
        if session is None:
            return False
        await session.kill()
        _audit_logger.info("pty_kill: term_id=%r exit_code=%s", term_id, session.exit_code)
        return True

    def attach(self, term_id: str) -> tuple[bytes, asyncio.Queue] | None:
        session = self._sessions.get(term_id)
        if session is None:
            return None
        q = session.subscribe()
        _audit_logger.info("pty_attach: term_id=%r", term_id)
        return session.scrollback(), q

    def detach(self, term_id: str, q: asyncio.Queue) -> None:
        session = self._sessions.get(term_id)
        if session is None:
            return
        session.unsubscribe(q)
        _audit_logger.info("pty_detach: term_id=%r", term_id)

    async def shutdown_all(self) -> None:
        """Servis kapanışında tüm PTY oturumlarını sonlandırır (registry shutdown hook — RWEB-TERM-2)."""
        async with self._lock:
            term_ids = list(self._sessions.keys())
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            await session.kill()
        if term_ids:
            logger.info("pty_sessions: shutdown_all — %d oturum kapatıldı", len(term_ids))


# ── Factory (DIP — direct instantiation yasak, CLAUDE.md SOLID kuralı) ──────

_manager_instance: PtySessionManager | None = None


def get_pty_manager() -> PtySessionManagerProtocol:
    """Singleton `PtySessionManager` döndürür — router/feature katmanı bunu kullanır."""
    global _manager_instance
    if _manager_instance is None:
        _manager_instance = PtySessionManager()
    return _manager_instance
