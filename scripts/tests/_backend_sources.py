"""Kaynak tarayan testler için ortak dosya listesi (TEST-BACKEND-SCAN-IGNORED-DIRS-1).

`backend/**/*.py`'yi `rglob` ile tarayan testler git dışı dizinleri de okuyordu: sunucuda
`scripts/backend/xtts_venv/` (`.gitignore`'da, ~5.5 GB torch+coqui-tts venv'i) içindeki
UTF-8 olmayan ya da özyinelemeli yapıdaki üçüncü taraf dosyalar testleri düşürüyordu.
Tarama yalnız depoya ait kaynağı görmeli: önce `git ls-files` (izlenen + henüz eklenmemiş
ama `.gitignore` dışı dosyalar), git yoksa (Docker imajı, arşiv) venv/derleme dizinlerini
budayan yürüyüş.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"

# git yokken budanan dizin adları (`.gitignore` ile aynı sınıf: venv'ler, önbellek, derleme).
_PRUNED_DIR_NAMES = frozenset({"__pycache__", "node_modules", "site-packages", ".git", "build", "dist"})


def _is_venv_dir(directory: Path) -> bool:
    return directory.name.endswith("venv") or (directory / "pyvenv.cfg").is_file()


def _git_listed(backend: Path, pattern: str) -> list[Path] | None:
    """`git ls-files` çıktısı; git yoksa / depo değilse / boş dönerse `None` (yedek yola düş)."""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", pattern],
            cwd=backend, capture_output=True, check=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    names = [n for n in proc.stdout.decode("utf-8", "surrogateescape").split("\0") if n]
    files = [(backend / n) for n in names]
    # `ls-files` silinmiş ama dizinde duran (henüz commit'lenmemiş) yolları da verebilir.
    files = [p for p in files if p.is_file()]
    return files or None


def _walked(backend: Path) -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(backend):
        here = Path(root)
        dirs[:] = [d for d in dirs if d not in _PRUNED_DIR_NAMES and not _is_venv_dir(here / d)]
        found.extend(here / f for f in files if f.endswith(".py"))
    return found


def tracked_backend_sources(*, exclude_prefixes: tuple[str, ...] = (), backend: Path = BACKEND_DIR) -> list[Path]:
    """`backend/` altındaki depoya ait `.py` dosyaları (sıralı, mutlak yol).

    `exclude_prefixes`: `backend`'e göre POSIX yol önekleri (ör. `("static/",)`) — atlanır.
    """
    files = _git_listed(backend, "*.py")
    if files is None:
        files = _walked(backend)
    kept = [p for p in files if not p.relative_to(backend).as_posix().startswith(exclude_prefixes)]
    return sorted(kept)
