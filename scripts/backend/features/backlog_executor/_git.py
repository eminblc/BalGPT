"""EXEC-WT-1 — Worktree modu için asenkron git çalıştırıcısı.

SRP: Yalnızca `git -C <yol> …` alt sürecini güvenli biçimde çalıştırıp
sonucunu döndürür; hangi komutun ne zaman çalışacağı (dal, birleştirme,
kuyruk) çağıranın işidir.

Güvenlik:
  - `create_subprocess_exec` (shell yok) + her çağrıda açık `-C <yol>` —
    süreç cwd'sine güvenilmez.
  - Ortam `_subprocess_env.scrubbed_env()` beyaz listesidir: git'in
    çalıştırdığı proje hook'ları backend'in sırlarını görmez.
  - Editör/parola istemi kapalı (`GIT_TERMINAL_PROMPT=0`, `GIT_EDITOR=true`,
    `GIT_MERGE_AUTOEDIT=no`) — arka planda asla etkileşim beklenmez.
  - `push` yalnız koşu sonu kapanışında (`_closing.py`, EXEC-CLOSING-1) ve yalnız ileri sarma ile:
    force / `--no-verify` yok, `github` remote'u reddedilir, push kilidi okunur.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from ._subprocess_env import scrubbed_env

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 120.0
# Log satırına eklenecek stderr kuyruğu — tam çıktı gerekmez, teşhis yeter.
_LOG_TAIL = 800

_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_EDITOR": "true",
    "GIT_MERGE_AUTOEDIT": "no",
}


@dataclass(frozen=True)
class GitResult:
    """Tek bir git komutunun sonucu."""

    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def tail(self, limit: int = _LOG_TAIL) -> str:
        """Teşhis için stderr (yoksa stdout) kuyruğu."""
        text = (self.stderr or self.stdout).strip()
        return text[-limit:]


class GitCommandError(RuntimeError):
    """`GitClient.check` — sıfırdan farklı çıkış kodu."""

    def __init__(self, args: tuple[str, ...], result: GitResult) -> None:
        self.args_ = args
        self.result = result
        super().__init__(f"git {' '.join(args)} → rc={result.returncode}: {result.tail(300)}")


class GitClient:
    """`git -C <repo> <args>` çalıştırıcısı (asenkron, shell'siz)."""

    def __init__(self, git_bin: str = "git") -> None:
        self._git_bin = git_bin

    async def run(
        self, repo: Path | str, *args: str, timeout: float = _DEFAULT_TIMEOUT,
    ) -> GitResult:
        """Komutu çalıştır; hiçbir durumda istisna fırlatmaz (rc=-1 → başlatılamadı/zaman aşımı)."""
        cmd = [self._git_bin, "-C", str(repo), *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=scrubbed_env(_GIT_ENV, cwd=repo),
            )
        except (OSError, ValueError) as exc:
            logger.warning("git başlatılamadı (%s): %s", " ".join(args[:2]), exc)
            return GitResult(-1, "", str(exc))
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            logger.warning("git zaman aşımı (%.0fs): git %s", timeout, " ".join(args[:3]))
            return GitResult(-1, "", f"timeout after {timeout:.0f}s")
        result = GitResult(
            proc.returncode if proc.returncode is not None else -1,
            (out or b"").decode(errors="replace"),
            (err or b"").decode(errors="replace"),
        )
        if not result.ok:
            logger.debug(
                "git %s (%s) rc=%d: %s", " ".join(args[:3]), repo, result.returncode, result.tail(),
            )
        return result

    async def check(
        self, repo: Path | str, *args: str, timeout: float = _DEFAULT_TIMEOUT,
    ) -> GitResult:
        """`run` + başarısızlıkta `GitCommandError`."""
        result = await self.run(repo, *args, timeout=timeout)
        if not result.ok:
            raise GitCommandError(args, result)
        return result

    # ── Sorgular ─────────────────────────────────────────────────────────

    async def toplevel(self, repo: Path | str) -> Path | None:
        """Çalışma ağacının kökü; depo değilse (ya da git yoksa) None."""
        result = await self.run(repo, "rev-parse", "--show-toplevel")
        if not result.ok or not result.stdout.strip():
            return None
        return Path(result.stdout.strip())

    async def current_branch(self, repo: Path | str) -> str:
        """Checkout'taki dalın kısa adı; detached HEAD → boş string."""
        result = await self.run(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
        return result.stdout.strip() if result.ok else ""

    async def dirty_paths(self, repo: Path | str) -> set[str] | None:
        """İzlenen dosyalardaki değişiklikler (staged + unstaged + unmerged).

        İzlenmeyen dosyalar sayılmaz. Git hatasında None (çağıran "temiz"
        varsaymamalı). Yeniden adlandırmada hem yeni hem eski yol döner.
        """
        result = await self.run(repo, "status", "--porcelain=v1", "-z", "--untracked-files=no")
        if not result.ok:
            return None
        paths: set[str] = set()
        entries = result.stdout.split("\0")
        i = 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if len(entry) < 4:
                continue
            status, path = entry[:2], entry[3:]
            paths.add(path)
            if "R" in status or "C" in status:
                # -z biçiminde kaynak yol ayrı bir girdi olarak gelir.
                if i < len(entries) and entries[i]:
                    paths.add(entries[i])
                i += 1
        return paths

    async def has_ref(self, repo: Path | str, ref: str) -> bool:
        result = await self.run(repo, "rev-parse", "--quiet", "--verify", ref)
        return result.ok
