"""EXEC-AGENT-USER-TOOLCHAIN-PATH-1 — alt süreç PATH'ine kullanıcı araç zinciri.

systemd servisleri çıplak PATH ile başlar; kullanıcının nvm Node'u
(`~/.nvm/versions/node/vX/bin`), pnpm (`~/.local/share/pnpm`) ve uv
(`~/.local/bin`) yalnız etkileşimli kabukta `~/.bashrc` ile PATH'e girer.
Executor'ın doğurduğu git (→ husky gibi proje hook'ları) ve
`.executor/worktree-hook` bu yüzden `/usr/bin/node` (sistem, eski sürüm) bulur
ya da `pnpm`/`uv` için "command not found" alırdı.

Süreç doğarken cwd'den köke ilk `.nvmrc` nvm'in kurulu sürümlerine çözülür
(yoksa / kurulu değilse nvm `default` takma adı); o sürümün `bin`'i + pnpm +
`~/.local/bin` PATH'in ÖNÜNE konur. Yalnız var olan dizinler eklenir (Docker'da
davranış değişmez); nvm.sh çalıştırılmaz, yalnız dosya sistemi okunur.

Bridge aynası: `claude-code-bridge/_user_toolchain.js` (Claude CLI + motorlar).
Ortak tablo: `tests/fixtures/user_toolchain_parity.json`.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

# PATH hiç yoksa kullanılan taban (Bridge `SYSTEM_DEFAULT_PATH` ile aynı).
SYSTEM_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

_VERSION_DIR_RE = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
_NUMERIC_SPEC_RE = re.compile(r"v?([0-9]+)(?:\.([0-9]+))?(?:\.([0-9]+))?")
# `default`, `lts/*`, `lts/iron` — tek segment ya da `lts/<ad>`; `..` asla.
_ALIAS_RE = re.compile(r"(?:lts/)?[A-Za-z0-9_*][A-Za-z0-9_.*-]*")
_MAX_ALIAS_DEPTH = 5


def parse_nvmrc(text: str) -> str:
    """`.nvmrc` içeriğinden sürüm tanımı: ilk boş/yorum olmayan satır, `#` sonrası atılır."""
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            return line
    return ""


class NodeVersionResolver:
    """nvm sürüm tanımını (`26`, `v20.9`, `lts/*`, `node` …) kurulu bir sürüme çözer."""

    def __init__(self, nvm_dir: Path) -> None:
        self._nvm_dir = nvm_dir

    def installed(self) -> list[tuple[tuple[int, int, int], str]]:
        """Kurulu sürümler (`bin` dizini olanlar), artan sırada."""
        base = self._nvm_dir / "versions" / "node"
        try:
            names = os.listdir(base)
        except OSError:
            return []
        found = []
        for name in names:
            m = _VERSION_DIR_RE.fullmatch(name)
            if m and (base / name / "bin").is_dir():
                found.append(((int(m[1]), int(m[2]), int(m[3])), name))
        return sorted(found)

    def resolve(self, spec: str, depth: int = 0) -> str | None:
        """Sürüm dizini adı (`v26.13.1`) ya da None."""
        s = (spec or "").strip()
        if not s or s == "system" or depth > _MAX_ALIAS_DEPTH:
            return None
        versions = self.installed()
        if s in ("node", "stable"):
            return versions[-1][1] if versions else None
        num = _NUMERIC_SPEC_RE.fullmatch(s)
        if num:
            want = [None if p is None else int(p) for p in num.groups()]
            hits = [name for parts, name in versions if all(w is None or parts[i] == w for i, w in enumerate(want))]
            return hits[-1] if hits else None
        if not _ALIAS_RE.fullmatch(s) or ".." in s:
            return None
        try:
            target = (self._nvm_dir / "alias" / s).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        return self.resolve(target, depth + 1)

    def bin_dir(self, version: str) -> Path:
        return self._nvm_dir / "versions" / "node" / version / "bin"


@dataclass(frozen=True)
class ToolchainPlan:
    node_bin: str
    dirs: tuple[str, ...]


class UserToolchainPath:
    """Kullanıcı araç dizinlerini PATH'in önüne koyan ortam kurucusu."""

    def __init__(self, home: Path, nvm_dir: Path | None = None, pnpm_home: Path | None = None) -> None:
        self._nvm = NodeVersionResolver(nvm_dir or home / ".nvm")
        self._pnpm_home = str(pnpm_home or home / ".local" / "share" / "pnpm")
        self._local_bin = str(home / ".local" / "bin")

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "UserToolchainPath":
        """Ortamdaki HOME / NVM_DIR / PNPM_HOME'dan (yoksa süreç sahibinin evi)."""
        home = Path(env.get("HOME") or Path.home())
        nvm_dir = env.get("NVM_DIR")
        pnpm_home = env.get("PNPM_HOME")
        return cls(home, Path(nvm_dir) if nvm_dir else None, Path(pnpm_home) if pnpm_home else None)

    def nvmrc_spec(self, cwd: Path | str | None) -> str:
        """cwd'den köke doğru ilk `.nvmrc`'nin sürüm tanımı; yoksa ""."""
        if not cwd:
            return ""
        current = Path(os.path.abspath(cwd))
        for directory in (current, *current.parents):
            file = directory / ".nvmrc"
            if file.exists():
                try:
                    return parse_nvmrc(file.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError):
                    return ""
        return ""

    def node_version_for(self, cwd: Path | str | None) -> str | None:
        """Projenin Node sürümü: `.nvmrc` (kuruluysa) → nvm `default` → None (sistem node)."""
        return self._nvm.resolve(self.nvmrc_spec(cwd)) or self._nvm.resolve("default")

    def plan(self, cwd: Path | str | None) -> ToolchainPlan:
        version = self.node_version_for(cwd)
        node_bin = str(self._nvm.bin_dir(version)) if version else ""
        dirs = tuple(d for d in (node_bin, self._pnpm_home, self._local_bin) if d and os.path.isdir(d))
        return ToolchainPlan(node_bin if node_bin in dirs else "", dirs)

    def apply(self, env: dict[str, str], cwd: Path | str | None) -> dict[str, str]:
        """Ortamın kopyası: PATH = araç dizinleri + (önceki PATH'ten onlar çıkarılmış hali)."""
        out = dict(env)
        plan = self.plan(cwd)
        base = env.get("PATH") or SYSTEM_DEFAULT_PATH
        rest = [p for p in base.split(":") if p and p not in plan.dirs]
        out["PATH"] = ":".join([*plan.dirs, *rest])
        if plan.node_bin:
            out["NVM_BIN"] = plan.node_bin
        if not out.get("PNPM_HOME") and self._pnpm_home in plan.dirs:
            out["PNPM_HOME"] = self._pnpm_home
        return out
