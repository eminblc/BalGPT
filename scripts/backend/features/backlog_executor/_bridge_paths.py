"""EXEC-WT-1 — Bridge `/query` `project_path` izin kuralının Python aynası.

Bridge (`scripts/claude-code-bridge/server.js`, C2/G1) `project_path`'i yalnızca
şu köklerden birinin altındaysa kabul eder, aksi halde HTTP 400 döner:

  * `ROOT_DIR`      — env yoksa repo kökü (99-root)
  * `PROJECTS_DIR`  — yalnızca env'de AÇIKÇA ayarlıysa

Karşılaştırma: kök `path.resolve()` ile (symlink takip ETMEZ, yalnız
normalleştirir), aday yol `realpathSync` ile (symlink'ler çözülür). Burada
aynısı `os.path.abspath` / `os.path.realpath` ile yapılır. Önemli: Python
tarafındaki `settings.resolved_projects_dir` env boşken `projects/`
varsayılanına düşer — Bridge düşmez. Ayna bu yüzden HAM `settings.projects_dir`
değerini okur; iki süreç de aynı `.env`'i yüklediği için değerler örtüşür.

Neden gerekli: executor Bridge'e reddedilecek bir yol gönderirse 400 döner ve
400 bir *item* hatası sayılır (sayaç artar). Kural önceden bilinirse runner ya
yolu hiç göndermez (eski davranış) ya da worktree modunu hiç açmaz.
"""
from __future__ import annotations

import os
from pathlib import Path

# scripts/backend/features/backlog_executor/_bridge_paths.py → ×5 → repo kökü
_ROOT_DIR = Path(__file__).parent.parent.parent.parent.parent


class BridgePathPolicy:
    """Bir yolun Bridge'e `project_path` olarak gönderilebilir olup olmadığı."""

    def __init__(self, root_dir: Path | str, projects_dir: str = "") -> None:
        roots = [os.path.abspath(str(root_dir))]
        if projects_dir:
            roots.append(os.path.abspath(projects_dir))
        self._roots = tuple(roots)

    @classmethod
    def from_settings(cls, settings: object) -> "BridgePathPolicy":
        """`settings.projects_dir` ham değerinden kur (Bridge env'iyle aynı kaynak)."""
        raw = getattr(settings, "projects_dir", "")
        return cls(_ROOT_DIR, raw if isinstance(raw, str) else "")

    @property
    def roots(self) -> tuple[str, ...]:
        return self._roots

    def allows(self, path: Path | str) -> bool:
        """Yol (henüz var olmasa bile) izinli köklerden birinin altında mı?"""
        real = os.path.realpath(str(path))
        return any((real + os.sep).startswith(root.rstrip(os.sep) + os.sep) for root in self._roots)

    def bridge_path(self, path: Path | str) -> str | None:
        """İzinliyse Bridge'e gönderilecek (gerçek) yol, değilse None."""
        return os.path.realpath(str(path)) if self.allows(path) else None
