"""EXEC-WT-1 — Bridge `/query` `project_path` izin kuralının Python aynası.

Bridge (`scripts/claude-code-bridge/server.js`, C2/G1) `project_path`'i yalnızca
şu köklerden birinin altındaysa kabul eder, aksi halde HTTP 400 döner:

  * `ROOT_DIR`      — env yoksa repo kökü (99-root)
  * `PROJECTS_DIR`  — yalnızca env'de AÇIKÇA ayarlıysa
  * `PROJECTS_DIRS` — EXEC-BRIDGE-ROOTS-1: ek kökler listesi (`:` ya da `,` ile ayrılır);
    `PROJECTS_DIR` ile birleşir (geriye uyumlu). Ayrıştırma `parse_project_roots()` —
    Bridge `_project_path.js` `parseProjectRoots()` ile aynı kural.

Karşılaştırma: kök `path.resolve()` ile (symlink takip ETMEZ, yalnız
normalleştirir), aday yol `realpathSync` ile (symlink'ler çözülür). Burada
aynısı `os.path.abspath` / `os.path.realpath` ile yapılır. Önemli: Python
tarafındaki `settings.resolved_projects_dir` env boşken `projects/`
varsayılanına düşer — Bridge düşmez. Ayna bu yüzden HAM `settings.projects_dir`
değerini okur; iki süreç de aynı `.env`'i yüklediği için değerler örtüşür.

Neden gerekli: executor Bridge'e reddedilecek bir yol gönderirse 400 döner ve
400 bir *item* hatası sayılır (sayaç artar). Kural önceden bilinirse runner ya
yolu hiç göndermez (eski davranış) ya da worktree modunu hiç açmaz.

İki giriş (EXEC-ENGINE-PATH-PARITY-1):

  * `check()` — Bridge `ProjectPathPolicy.resolve()`'un birebir aynası, ret
    nedeniyle birlikte (`PathRejection` ↔ Bridge `PathError`): boş → REQUIRED,
    `..` segmenti → INVALID, yok (kırık bağ, bağ döngüsü dahil) → NOT_FOUND,
    çözülemiyor → UNRESOLVABLE, gerçek yol kök dışı → OUTSIDE, gerçek yol dizin
    değil (dosya ya da dosyayı gösteren bağ) → NOT_DIRECTORY
    (EXEC-ENGINE-PATH-ISDIR-1); başarıda gerçek yol.
    Eşitlik `tests/fixtures/project_path_parity.json` tablosuyla iki tarafta da
    sınanır (`test_bridge_path_parity.py`, Bridge `test/project_path_parity.test.js`).
  * `allows()` — yalnız kök üyeliği, yol HENÜZ VAR OLMASA da (worktree planı:
    koşu dizini karar anında açılmamıştır). Bridge'e gidecek yol için `check()`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
import re
from pathlib import Path

# scripts/backend/features/backlog_executor/_bridge_paths.py → ×5 → repo kökü
_ROOT_DIR = Path(__file__).parent.parent.parent.parent.parent


_ROOT_LIST_SEP = re.compile(r"[:,]")


def parse_project_roots(projects_dir: str = "", projects_dirs: str = "") -> tuple[str, ...]:
    """EXEC-BRIDGE-ROOTS-1: `PROJECTS_DIR` + `PROJECTS_DIRS` → sıralı, tekrarsız ham kök listesi.

    `PROJECTS_DIRS` `:` ya da `,` ile ayrılır; boşluklar kırpılır, boş parça atlanır.
    Göreli parça yok sayılmaz (Bridge de `path.resolve` ile mutlak yapar). Dize dışı değer = boş.
    """
    raw: list[str] = []
    if isinstance(projects_dir, str) and projects_dir.strip():
        raw.append(projects_dir.strip())
    if isinstance(projects_dirs, str):
        raw.extend(part.strip() for part in _ROOT_LIST_SEP.split(projects_dirs) if part.strip())
    seen: dict[str, None] = {}
    for item in raw:
        seen.setdefault(item, None)
    return tuple(seen)


class PathRejection(str, Enum):
    """Bridge `PathError` karşılıkları (ret nedeni; değerler eşitlik tablosundaki adlar)."""

    REQUIRED = "required"
    INVALID = "invalid"
    NOT_FOUND = "not_found"
    UNRESOLVABLE = "unresolvable"
    OUTSIDE = "outside"
    NOT_DIRECTORY = "not_directory"


@dataclass(frozen=True)
class PathCheck:
    """`check()` sonucu: kabulde gerçek yol, retde neden."""

    path: str | None = None
    rejection: PathRejection | None = None

    @property
    def ok(self) -> bool:
        return self.path is not None


class BridgePathPolicy:
    """Bir yolun Bridge'e `project_path` olarak gönderilebilir olup olmadığı."""

    def __init__(self, root_dir: Path | str, projects_dir: str = "", projects_dirs: str = "") -> None:
        roots = [os.path.abspath(str(root_dir))]
        for extra in parse_project_roots(projects_dir, projects_dirs):
            resolved = os.path.abspath(extra)
            if resolved not in roots:
                roots.append(resolved)
        self._roots = tuple(roots)

    @classmethod
    def from_settings(cls, settings: object) -> "BridgePathPolicy":
        """`settings.projects_dir` + `settings.projects_dirs` ham değerlerinden kur (Bridge env'iyle aynı kaynak)."""
        raw = getattr(settings, "projects_dir", "")
        raw_list = getattr(settings, "projects_dirs", "")
        return cls(
            _ROOT_DIR,
            raw if isinstance(raw, str) else "",
            raw_list if isinstance(raw_list, str) else "",
        )

    def describe_roots(self) -> str:
        """Hata metinleri için kök listesi (`a, b`)."""
        return ", ".join(self._roots)

    @property
    def roots(self) -> tuple[str, ...]:
        return self._roots

    def allows(self, path: Path | str) -> bool:
        """Yol (henüz var olmasa bile) izinli köklerden birinin altında mı?"""
        return self._inside_roots(os.path.realpath(str(path)))

    def _inside_roots(self, real: str) -> bool:
        return any((real + os.sep).startswith(root.rstrip(os.sep) + os.sep) for root in self._roots)

    def check(self, path: Path | str | None) -> PathCheck:
        """Bridge `resolve()` kararı: aynı sırayla aynı denetimler (ilk ret nedeni döner)."""
        if not path:
            return PathCheck(rejection=PathRejection.REQUIRED)
        if not isinstance(path, (str, Path)):
            return PathCheck(rejection=PathRejection.INVALID)
        raw = str(path)
        if ".." in raw.split("/"):
            return PathCheck(rejection=PathRejection.INVALID)
        resolved = os.path.abspath(raw)
        if not os.path.exists(resolved):
            return PathCheck(rejection=PathRejection.NOT_FOUND)
        try:
            real = os.path.realpath(resolved, strict=True)
        except OSError:
            return PathCheck(rejection=PathRejection.UNRESOLVABLE)
        if not self._inside_roots(real):
            return PathCheck(rejection=PathRejection.OUTSIDE)
        # isdir bağı izler ve stat hatasında False döner (Bridge `_isDirectory` ile aynı).
        if not os.path.isdir(real):
            return PathCheck(rejection=PathRejection.NOT_DIRECTORY)
        return PathCheck(path=real)

    def bridge_path(self, path: Path | str) -> str | None:
        """Bridge'in kabul edeceği (gerçek) yol, değilse None."""
        return self.check(path).path


class ProjectOutsideRootsError(RuntimeError):
    """EXEC-BRIDGE-ROOTS-1: proje kökü Bridge'e gönderilemez — koşu başlatılmadı (maddelere dokunulmadı)."""


def project_root_refusal(policy: BridgePathPolicy, project_root: str) -> str:
    """Koşu başı denetimi: proje kökü Bridge'e gönderilebiliyorsa "", değilse ret nedeni (kökler adıyla)."""
    check = policy.check(project_root)
    if check.ok:
        return ""
    if check.rejection is PathRejection.OUTSIDE:
        return (
            f"proje kökü Bridge izinli köklerinin dışında: {project_root}; "
            f"kökler: {policy.describe_roots()} — kökü PROJECTS_DIRS'e ekleyip servisi yeniden başlatın"
        )
    return f"proje kökü Bridge kuralına uymuyor ({check.rejection.value}): {project_root or '(boş)'}"
