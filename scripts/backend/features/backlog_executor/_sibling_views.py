"""EXEC-SIBLING-VIEW-1 — worktree koşusunda kardeş depoların salt-okunur görünümü.

Sorun (my-project, 2026-10-22): raporlar / TODO / DONE ana klonun KARDEŞİ olan özel `my-project-docs` deposuna
taşındı; maddeler onları `reports/done/…` diye anar ve projenin CLAUDE.md'si "`../my-project-docs`" der.
Worktree slotları `<proje>/../.exec-worktrees/<proje-id>/<run8>/w<k>` altında açıldığı için ajanın
`../my-project-docs`'u koşu dizinine (`<run8>/my-project-docs`) çözülür — orada bir şey yoktu.

Çözüm: koşu dizinine her kardeş için kardeşin O ANKİ ucundan ayrık (detached) bir git worktree açılır;
böylece bütün slotlarda `../<ad>` doğru içeriği gösterir. Görünüm kopya değil worktree'dir ama canlı
klondan ayrıdır: ajan yanlışlıkla yazarsa canlı kardeş etkilenmez, koşu sonunda görünüm silinir.
Açılamayan görünüm koşuyu durdurmaz (uyarı + atla) — rapor okuyamamak maddeyi düşürmez.

Açma: proje `metadata.executor_sibling_views = ["../my-project-docs"]` (yollar proje köküne göre,
`PROJECTS_DIR` dışına çıkan yok sayılır).
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from ._git import GitClient

logger = logging.getLogger(__name__)

METADATA_KEY = "executor_sibling_views"


def sibling_view_sources(project: dict, projects_dir: Path) -> tuple[Path, ...]:
    """Proje metadata'sındaki kardeş depolar (mutlak, doğrulanmış); yoksa boş."""
    try:
        meta = json.loads(project.get("metadata") or "{}")
    except (TypeError, ValueError):
        return ()
    raw = meta.get(METADATA_KEY) if isinstance(meta, dict) else None
    if not isinstance(raw, list) or not project.get("path"):
        return ()
    root = Path(project["path"]).resolve()
    base = projects_dir.resolve()
    sources: list[Path] = []
    for rel in raw:
        candidate = (root / str(rel)).resolve()
        if candidate != root and base in candidate.parents:
            sources.append(candidate)
        else:
            logger.warning("EXEC-SIBLING-VIEW: kardeş depo proje dizini dışında, yok sayıldı: %s", rel)
    return tuple(sources)


@dataclass
class SiblingView:
    source: Path
    path: Path
    opened: bool = False


class SiblingViews:
    """Koşu dizinindeki kardeş görünümleri: aç (kurulum sonrası) → kapat (söküm öncesi)."""

    def __init__(self, git: GitClient, run_dir: Path, sources: tuple[Path, ...]) -> None:
        self._git = git
        self._views = [SiblingView(source=src, path=run_dir / src.name) for src in sources]

    @property
    def names(self) -> tuple[str, ...]:
        """Açılan görünümlerin slottan göreli yolları (`../my-project-docs`)."""
        return tuple(f"../{v.path.name}" for v in self._views if v.opened)

    async def open(self) -> None:
        for view in self._views:
            if view.path.exists():
                logger.warning("EXEC-SIBLING-VIEW: %s zaten var — görünüm açılmadı", view.path)
                continue
            # Önceki koşudan kalmış ölü worktree kayıtları (koşu dizini topluca silinmiş olabilir).
            await self._git.run(view.source, "worktree", "prune")
            res = await self._git.run(view.source, "worktree", "add", "--detach", str(view.path), "HEAD", timeout=300)
            if res.ok:
                view.opened = True
                logger.info("EXEC-SIBLING-VIEW: %s → %s", view.source.name, view.path)
            else:
                logger.warning("EXEC-SIBLING-VIEW: %s görünümü açılamadı: %s", view.source, res.tail(300))

    async def close(self) -> None:
        for view in self._views:
            if not view.opened:
                continue
            res = await self._git.run(view.source, "worktree", "remove", "--force", str(view.path))
            if not res.ok:
                logger.warning("EXEC-SIBLING-VIEW: %s kaldırılamadı: %s", view.path, res.tail(300))
            await self._git.run(view.source, "worktree", "prune")
            view.opened = False
