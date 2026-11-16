"""Süreç sahibine özel geçici dizin (SRP: yalnız geçici yol üretimi).

Herkesin yazabildiği `/tmp` altında öngörülebilir adla dosya açmak, aynı makinedeki başka bir
kullanıcının o ada önceden symlink ya da kendi dosyasını bırakmasına açıktır: servis ya kendi
dosyalarından birinin üzerine yazar ya da içeriği (yedek, DB kopyası, ekran görüntüsü) yabancı
dosyaya döker. Bu sınıf, sistem geçici kökü altında yalnız sahibinin girebildiği (0700) bir dizin
kurar ve dosyaları orada `mkstemp` ile (0600, benzersiz ad) açar.

Dizin önceden var ise yalnız gerçek dizinse ve sahibi bu süreçse kullanılır (izinleri 0700'e
çekilir). Symlink, sıradan dosya ya da başkasının dizini bulunursa ona dokunulmaz; rastgele adlı
yeni bir özel dizine (`mkdtemp`) geçilir — servis çalışmaya devam eder, tuzak izlenmez.

Bu modül `security` yaprak katmanındadır: `config`/`store`/`features`/`routers`'tan import almaz.
"""
from __future__ import annotations

import asyncio
import os
import stat
import tempfile
import threading
from functools import lru_cache
from pathlib import Path

_OWNER_ONLY = 0o700


class PrivateTempDir:
    """`base/name` altında sahibine özel geçici dizin; dosyalar 0600 ve benzersiz adla açılır."""

    def __init__(self, base: Path, name: str) -> None:
        self._base = Path(base)
        self._name = name
        self._root: Path | None = None
        self._lock = threading.Lock()

    @property
    def root(self) -> Path:
        """Hazır (0700, sahibi bu süreç) dizin; ilk erişimde kurulur."""
        with self._lock:
            if self._root is None or not self._is_private_dir(self._root):
                self._root = self._prepare()
            return self._root

    def new_file(self, *, prefix: str, suffix: str = "") -> Path:
        """Özel dizinde boş, 0600, benzersiz adlı bir dosya açar ve yolunu döndürür."""
        fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=self.root)
        os.close(fd)
        return Path(name)

    async def new_file_async(self, *, prefix: str, suffix: str = "") -> Path:
        """`new_file`'ın olay döngüsünü bloklamayan sürümü (async işlevler için)."""
        return await asyncio.to_thread(self.new_file, prefix=prefix, suffix=suffix)

    def contains(self, path: str | os.PathLike[str]) -> bool:
        """`path` (symlink'leri çözülmüş hâliyle) özel dizinin içindeyse True."""
        root = self.root.resolve()
        try:
            resolved = Path(path).resolve()
        except (OSError, RuntimeError):
            return False
        return root in resolved.parents

    # ── iç işler ──────────────────────────────────────────────────────

    def _prepare(self) -> Path:
        candidate = self._base / self._name
        try:
            os.mkdir(candidate, _OWNER_ONLY)
        except FileExistsError:
            pass
        except OSError:
            return Path(tempfile.mkdtemp(prefix=f"{self._name}-", dir=self._base))
        if self._is_own_dir(candidate):
            os.chmod(candidate, _OWNER_ONLY)
            return candidate
        return Path(tempfile.mkdtemp(prefix=f"{self._name}-", dir=self._base))

    @staticmethod
    def _is_own_dir(path: Path) -> bool:
        try:
            st = os.lstat(path)
        except OSError:
            return False
        return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()

    @classmethod
    def _is_private_dir(cls, path: Path) -> bool:
        if not cls._is_own_dir(path):
            return False
        return stat.S_IMODE(os.lstat(path).st_mode) & 0o077 == 0


@lru_cache(maxsize=1)
def get_private_tmp() -> PrivateTempDir:
    """Servisin ortak özel geçici dizini: `<sistem geçici kökü>/99root-<uid>`."""
    return PrivateTempDir(base=Path(tempfile.gettempdir()), name=f"99root-{os.getuid()}")
