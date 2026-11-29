"""EXEC-MERGE-GENERATED-CONFLICT-1 — üretilmiş dosyalar birleştirmede elle birleştirilmez, yeniden üretilir.

Olay (2026-11-28): iki madde aynı üretilmiş dosyayı (içerik özeti satırı taşıyan TS sözleşmesi) değiştirdi;
birleştirme ajanı iki tarafın satırını birden tuttu, derlenmeyen ağaç taban dala girdi ve arıza ancak sonraki
worktree kurulumunda görüldü. Üretilmiş dosyanın doğru içeriği iki tarafın metninden değil, üreticisinden gelir.

Açma: proje `metadata.generated_files = [{"pattern": "packages/contracts/src/*.gen.ts",
"command": "pnpm --filter contracts gen"}]`. `pattern` depo köküne göre `fnmatch` deseni (`*` dizin ayırıcıyı
da kapsar); `command` shell'siz çalışır (`shlex.split` ya da argv listesi; `&&`/`|`/`>` için proje bir betik
yazar). Komut birleştirme çalışma ağacında (`setup` kancasından geçmiş, bağımlılıklar hazır) koşar.

Birleştirme çalışanındaki iki adım (`BranchMergeAgent`):

  1. `resolve` — geçici dalda `merge --no-commit`; çakışan yolların HEPSİ üretilmiş dosyaysa her biri dal
     tarafından alınır ve merge commit'i atılır (ajan çağrılmaz, token harcanmaz). Elle yazılmış bir dosya da
     çakışıyorsa birleştirme geri alınır, ajana kalır (istemi "üretilmiş dosyayı elle birleştirme" der).
  2. `regenerate` — dal geçici dala girdikten sonra (çözücü ya da ajan), birleştirmenin değiştirdiği
     dosyalardan bir desene uyanların komutları koşar; desene uyan değişiklikler ayrı bir commit olur.
     Komut düşerse dal birleşmemiş sayılır: elle birleştirilmiş üretilmiş dosya taban dala girmez.

SRP: kuralların okunması (`generated_file_rules`) + bu iki git/komut adımı. Ne zaman çağrılacakları ve
taban dala alma `_merge_worker.py`'nin işidir.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ._bounded_process import run_bounded
from ._git import GitClient
from ._subprocess_env import scrubbed_env

logger = logging.getLogger(__name__)

METADATA_KEY = "generated_files"
DEFAULT_COMMAND_TIMEOUT = 10 * 60.0


@dataclass(frozen=True)
class GeneratedFileRule:
    pattern: str
    command: tuple[str, ...]

    def matches(self, rel_path: str) -> bool:
        return fnmatch.fnmatchcase(rel_path, self.pattern)

    def describe(self) -> str:
        return f"`{self.pattern}` → `{shlex.join(self.command)}`"


def _parse_rule(raw: object) -> GeneratedFileRule | None:
    if not isinstance(raw, dict):
        return None
    pattern, command = raw.get("pattern"), raw.get("command")
    if not isinstance(pattern, str) or not pattern.strip():
        return None
    pattern = pattern.strip().removeprefix("./")
    if pattern.startswith("/") or ".." in Path(pattern).parts:
        return None
    if isinstance(command, str):
        try:
            argv = tuple(shlex.split(command))
        except ValueError:
            return None
    elif isinstance(command, list) and all(isinstance(a, str) for a in command):
        argv = tuple(command)
    else:
        return None
    return GeneratedFileRule(pattern, argv) if argv and argv[0] else None


def generated_file_rules(project: dict | None) -> tuple[GeneratedFileRule, ...]:
    """Proje metadata'sındaki üretilmiş dosya kuralları; bozuk girdi uyarıyla atlanır, yoksa boş."""
    if not project:
        return ()
    try:
        meta = json.loads(project.get("metadata") or "{}")
    except (TypeError, ValueError):
        return ()
    raw = meta.get(METADATA_KEY) if isinstance(meta, dict) else None
    if not isinstance(raw, list):
        return ()
    rules: list[GeneratedFileRule] = []
    for entry in raw:
        rule = _parse_rule(entry)
        if rule is None:
            logger.warning("%s: geçersiz girdi yok sayıldı: %r", METADATA_KEY, entry)
            continue
        rules.append(rule)
    return tuple(rules)


class GeneratedFilesPort(Protocol):
    """Birleştirme çalışanının üretilmiş dosyalardan istediği (`GeneratedFiles` / `NO_GENERATED_FILES`)."""

    @property
    def rules(self) -> tuple[GeneratedFileRule, ...]: ...

    async def resolve(self, cwd: Path, branch: str) -> bool: ...

    async def regenerate(self, cwd: Path, base_branch: str, item_id: str) -> bool: ...


class _NoGeneratedFiles:
    """Kural yok: çözücü hiç denemez, yeniden üretme her zaman başarılı (eski davranış)."""

    rules: tuple[GeneratedFileRule, ...] = ()

    async def resolve(self, cwd: Path, branch: str) -> bool:
        return False

    async def regenerate(self, cwd: Path, base_branch: str, item_id: str) -> bool:
        return True


NO_GENERATED_FILES: GeneratedFilesPort = _NoGeneratedFiles()


class GeneratedFiles:
    """Üretilmiş dosya kurallarını birleştirme çalışma ağacında uygular."""

    def __init__(
        self, git: GitClient, rules: tuple[GeneratedFileRule, ...], timeout: float = DEFAULT_COMMAND_TIMEOUT,
    ) -> None:
        self._git = git
        self._rules = rules
        self._timeout = timeout

    @property
    def rules(self) -> tuple[GeneratedFileRule, ...]:
        return self._rules

    def is_generated(self, rel_path: str) -> bool:
        return any(rule.matches(rel_path) for rule in self._rules)

    async def resolve(self, cwd: Path, branch: str) -> bool:
        """Yalnız üretilmiş dosyalarda çakışan dalı token harcamadan birleştir; olmazsa ağaç eski haline döner."""
        if not self._rules:
            return False
        await self._git.run(cwd, "merge", "--no-ff", "--no-commit", branch, timeout=600)
        if not await self._git.has_ref(cwd, "MERGE_HEAD"):
            return False   # birleştirme başlamadı (ör. zaten içeriyor) — kararı ajan yolu verir
        conflicted = await self._unmerged(cwd)
        if conflicted is None or not conflicted or not all(self.is_generated(p) for p in conflicted):
            # Çakışma yok (taban dal ilerlemiş) ya da elle yazılmış dosya da çakışıyor: ajanın işi.
            await self._git.run(cwd, "merge", "--abort")
            return False
        for rel in sorted(conflicted):
            taken = await self._git.run(cwd, "checkout", "--theirs", "--", rel)
            if not taken.ok:   # ör. bir taraf dosyayı sildi — bunu ajan karar versin
                logger.info("GeneratedFiles: %s için dal tarafı alınamadı: %s", rel, taken.tail(200))
                await self._git.run(cwd, "merge", "--abort")
                return False
            await self._git.run(cwd, "add", "--", rel)
        commit = await self._git.run(cwd, "commit", "-q", "--no-edit", timeout=600)
        if not commit.ok:
            logger.warning("GeneratedFiles: %s merge commit'i atılamadı: %s", branch, commit.tail(300))
            await self._git.run(cwd, "merge", "--abort")
            return False
        logger.info(
            "GeneratedFiles: %s yalnız üretilmiş dosyalarda çakıştı (%s) — dal tarafı alındı, yeniden üretilecek",
            branch, ", ".join(sorted(conflicted)),
        )
        return True

    async def regenerate(self, cwd: Path, base_branch: str, item_id: str) -> bool:
        """Birleştirmenin dokunduğu üretilmiş dosyaları komutlarıyla yeniden üret ve commit'le.

        Returns: False → komut düştü ya da sonuç commit'lenemedi (dal birleşmemiş sayılmalı).
        """
        if not self._rules:
            return True
        changed = await self._git.run(cwd, "diff", "--name-only", "-z", f"{base_branch}...HEAD")
        if not changed.ok:
            logger.error("GeneratedFiles: %s değişen dosyalar okunamadı: %s", item_id, changed.tail(300))
            return False
        paths = [p for p in changed.stdout.split("\0") if p]
        rules = [r for r in self._rules if any(r.matches(p) for p in paths)]
        commands = list(dict.fromkeys(r.command for r in rules))
        if not commands:
            return True
        env = scrubbed_env(cwd=cwd)
        for argv in commands:
            res = await run_bounded(argv, cwd=cwd, env=env, timeout=self._timeout)
            if res.returncode != 0:
                logger.error(
                    "GeneratedFiles: %s yeniden üretme komutu düştü (%s, rc=%d): %s",
                    item_id, shlex.join(argv), res.returncode, res.output.strip()[-800:],
                )
                return False
        return await self._commit_regenerated(cwd, item_id)

    async def _commit_regenerated(self, cwd: Path, item_id: str) -> bool:
        dirty = await self._git.dirty_paths(cwd)
        untracked = await self._git.run(cwd, "ls-files", "--others", "--exclude-standard", "-z")
        if dirty is None or not untracked.ok:
            return False
        candidates = dirty | {p for p in untracked.stdout.split("\0") if p}
        generated = sorted(p for p in candidates if self.is_generated(p))
        if not generated:
            return True   # birleşmiş içerik zaten üreticinin çıktısı
        for rel in generated:
            await self._git.run(cwd, "add", "-A", "--", rel)
        commit = await self._git.run(
            cwd, "commit", "-q", "-m", f"chore(executor): {item_id} üretilmiş dosyalar yeniden üretildi",
            timeout=600,
        )
        if not commit.ok:
            logger.error("GeneratedFiles: %s yeniden üretilen dosyalar commit'lenemedi: %s", item_id, commit.tail(300))
            return False
        logger.info("GeneratedFiles: %s yeniden üretildi: %s", item_id, ", ".join(generated))
        return True

    async def _unmerged(self, cwd: Path) -> set[str] | None:
        res = await self._git.run(cwd, "diff", "--name-only", "--diff-filter=U", "-z")
        if not res.ok:
            return None
        return {p for p in res.stdout.split("\0") if p}
