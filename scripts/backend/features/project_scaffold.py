"""Proje iskelet oluşturucu — klasör ve markdown dosyaları (SRP).

Sorumluluk: Proje dizini ile başlangıç dosyalarını oluşturmak.
Veri erişimi yok; dosya sistemi işlemleri bu modüle aittir.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from ..config import settings

logger = logging.getLogger(__name__)


def _ensure_writable(path: Path) -> None:
    """Bridge'in yeni proje dizinine yazabilmesini sağlar — izinleri genişletmeden (S2612).

    Docker: API root, Bridge `claude` (UID 1001) olarak çalışır; root'un açtığı dizin
    root:root 755'tir ve Bridge yazamaz. Önceki çözüm `chmod 777` idi: dizin makinedeki herkese
    yazılabilir oluyordu (ajanın sonradan çalıştıracağı projeye yabancı dosya bırakılabilirdi).
    Artık API root ise dizin Bridge kullanıcısına devredilir (`chown`); root değilse (sunucuda
    iki servis aynı kullanıcı) dizin zaten süreç sahibinindir, dokunulmaz.
    """
    if os.geteuid() != 0:
        return
    try:
        os.chown(path, settings.bridge_container_uid, settings.bridge_container_gid)
    except OSError as exc:
        logger.warning("Proje dizini Bridge kullanıcısına devredilemedi: %s (%s)", path, exc)


def _build_md_content(
    filename: str,
    name: str,
    description: str,
    project_dir: Path,
    ai_overrides: dict | None = None,
) -> str:
    if filename == "CLAUDE.md":
        base = f"# {name}\n\n{description}\n\n## Project Root Directory\n`{project_dir}`\n"
        if ai_overrides:
            stack = ai_overrides.get("stack") or []
            directories = ai_overrides.get("directories") or []
            architecture = ai_overrides.get("architecture") or ""
            extra = ""
            if stack:
                extra += "\n## Stack\n" + "".join(f"- {s}\n" for s in stack)
            if directories:
                extra += "\n## Klasör Yapısı\n" + "".join(f"- `{d}`\n" for d in directories)
            if architecture:
                extra += f"\n## Mimari\n{architecture}\n"
            base += extra
        return base
    if filename == "AGENT.md":
        return f"# {name} — Agent\n\n## Mission\n{description}\n"
    if filename == "BACKLOG.md":
        return (
            f"# Backlog — {name}\n\n"
            f"## 🔴 Kritik\n\n| # | Başlık | Tarih |\n|---|--------|-------|\n\n"
            f"## ✅ Tamamlanan\n"
        )
    if filename == "README.md":
        return f"# {name}\n\n{description}\n"
    return ""


def _scaffold_project(
    project_dir: Path,
    name: str,
    description: str,
    level: str = "full",
    mds: list[str] | None = None,
    ai_overrides: dict | None = None,
) -> None:
    """Klasör ve dosyaları seçilen seviyede oluştur.

    level:
      "full"    → src/ + tests/ + outputs/ + md dosyaları
      "minimal" → outputs/ + md dosyaları
      "none"    → sadece boş klasör

    mds=None → level'a göre varsayılan dosya seti.
    mds=[]   → hiçbir .md oluşturulmaz.
    mds=[…]  → yalnızca belirtilen dosyalar.
    """
    project_dir.mkdir(parents=True, exist_ok=True)
    _ensure_writable(project_dir)

    if level == "full":
        for sub in ("src", "tests", "outputs"):
            subdir = project_dir / sub
            subdir.mkdir(exist_ok=True)
            _ensure_writable(subdir)
        effective_mds = mds if mds is not None else ["CLAUDE.md", "AGENT.md", "BACKLOG.md", "README.md"]

    elif level == "minimal":
        outputs = project_dir / "outputs"
        outputs.mkdir(exist_ok=True)
        _ensure_writable(outputs)
        effective_mds = mds if mds is not None else ["README.md"]

    else:  # "none"
        effective_mds = mds if mds is not None else []

    if ai_overrides:
        for forced in ("CLAUDE.md", "README.md"):
            if forced not in effective_mds:
                effective_mds = list(effective_mds) + [forced]

    for filename in effective_mds:
        content = _build_md_content(filename, name, description, project_dir, ai_overrides)
        if content:
            (project_dir / filename).write_text(content, encoding="utf-8")
