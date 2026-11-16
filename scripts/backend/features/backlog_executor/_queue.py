"""EXEC-WT-1 — Madde kuyruğunun ana checkout'a uygulanması + runner'ın commit'leri.

Worktree'deki ajan ortak dosyalara (`BACKLOG.md`, `EXECUTORS_COMMENTS.md`,
projenin kendi ortak dosyaları) YAZMAZ; bunun yerine kendi dalında
`.executor/queue/<ITEM_ID>/` altına yazar. Dal ana checkout'a birleşince:

  1. `comments.md`  → ana `EXECUTORS_COMMENTS.md`'nin sonuna eklenir.
  2. `backlog.md`   → içindeki `- [ ] …` satırları ana `BACKLOG.md`'de ilgili
     bölümün ilk maddesinin önüne eklenir. Kuyruk dosyası `## <bölüm>` satırlarıyla
     gruplanabilir (ör. `## 🟡 Orta`); grup, adı eşleşen BACKLOG başlığının altına
     yazılır (emoji/büyük-küçük harf önemsiz). Başlıksız ya da eşleşmeyen grup
     "Kullanıcı Eylemi" bölümüne düşer (o da yoksa dosya sonuna, uyarıyla).
     EXEC-WT-QUEUE-SECTION-1: eskiden her şey Kullanıcı Eylemi'ne yazılıyordu ve
     parser o başlıkta durduğu için mekanik takip maddeleri executor'a görünmüyordu.
     Aynı ID zaten varsa eklenmez.
  3. `post-merge` kancası (projeye özel alt dizinler — ör. checklist/*.json).
  4. `git rm -r .executor/queue/<ITEM_ID>/` + TEK commit
     `chore(executor): <ITEM_ID> kuyruğu uygulandı` (BACKLOG işaretleri dahil).

Commit'e yalnızca runner'ın kendi dokunduğu yollar girer: BACKLOG dosyaları,
EXECUTORS_COMMENTS.md, kuyruk dizininin silinmesi ve post-merge kancasının
bu adımda değiştirdiği izlenen dosyalar (adım öncesi/sonrası `git status`
farkı). Ana checkout'ta önceden kirli olan yabancı bir dosya süpürülmez.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from pathlib import Path

from ._formats import _atomic_write, _find_id
from ._git import GitClient
from ._hooks import HookPhase, WorktreeHook
from ._worktrees import QUEUE_RELDIR

logger = logging.getLogger(__name__)

COMMENTS_FILENAME = "EXECUTORS_COMMENTS.md"
QUEUE_COMMENTS = "comments.md"
QUEUE_BACKLOG = "backlog.md"

# "## 🟡 Kullanıcı Eylemi Gereken" (emoji/renk/ek serbest)
# `##\s+[^\n]*` ile aynı dil: `[^\n]*` boşluğu da kapsar, tek `\s` yeter (S8786: iki örtüşen
# niceleyici uzun boşlukta karesel).
_USER_ACTION_HEADING_RE = re.compile(r"^##\s[^\n]*Kullan[ıi]c[ıi]\s+Eylem")
_QUEUE_ITEM_LINE_RE = re.compile(r"^- \[ \] ")


def append_comments(target: Path, text: str) -> bool:
    """`text`'i hedef dosyanın sonuna ekle (dosya yoksa oluşturur). Boşsa no-op."""
    body = text.strip("\n")
    if not body.strip():
        return False
    prefix = ""
    if target.exists():
        current = target.read_text(encoding="utf-8")
        if current and not current.endswith("\n"):
            prefix = "\n"
    with target.open("a", encoding="utf-8") as fh:
        fh.write(prefix + body + "\n")
    return True


def _heading_key(text: str) -> str:
    """Başlık karşılaştırma anahtarı: yalnız harfler, casefold (emoji/renk önemsiz)."""
    return "".join(ch for ch in text.casefold() if ch.isalpha())


def _group_queue_lines(candidate_lines: list[str]) -> list[tuple[str | None, list[str]]]:
    """Kuyruk satırlarını `## <bölüm>` başlıklarına göre grupla (başlıksız → None)."""
    groups: list[tuple[str | None, list[str]]] = [(None, [])]
    for raw in candidate_lines:
        line = raw.rstrip("\n")
        if line.startswith("## "):
            groups.append((line[3:].strip(), []))
            continue
        groups[-1][1].append(line)
    return [(h, ls) for h, ls in groups if ls]


def _find_section(lines: list[str], heading: str | None) -> int | None:
    """Hedefteki bölüm başlığının indeksi; `heading` yoksa ya da eşleşmezse None."""
    if not heading:
        return None
    key = _heading_key(heading)
    if not key:
        return None
    for i, line in enumerate(lines):
        if line.startswith("## ") and key in _heading_key(line[3:]):
            return i
    return None


def _insert_under(lines: list[str], heading: int, to_add: list[str]) -> int:
    """`to_add`'i `heading` bölümünün ilk maddesinin önüne ekle; eklenen madde sayısı."""
    insert_at: int | None = None
    j = heading + 1
    while j < len(lines) and not lines[j].startswith("## "):
        if lines[j].startswith("- ["):
            insert_at = j
            break
        j += 1
    block = list(to_add)
    if insert_at is None:
        k = heading + 1
        while k < len(lines) and not lines[k].strip():
            k += 1
        insert_at = k
        if k == heading + 1:
            block = ["\n", *block]
        if k < len(lines):
            block = [*block, "\n"]
    lines[insert_at:insert_at] = block
    return len([ln for ln in to_add if ln.strip()])


def insert_backlog_items(target: Path, candidate_lines: list[str]) -> tuple[int, bool]:
    """Kuyruktaki `- [ ] …` satırlarını ilgili BACKLOG bölümlerine ekle.

    Returns:
        (eklenen satır sayısı, her grup bir başlık altına yerleşti mi — False ise
        en az bir grup dosya sonuna düştü)
    """
    lines = target.read_text(encoding="utf-8").splitlines(keepends=True) if target.exists() else []
    existing = {_find_id(line) for line in lines if line.startswith("- [")}
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    added = 0
    all_placed = True
    for heading_text, group in _group_queue_lines(candidate_lines):
        to_add: list[str] = []
        for line in group:
            item_id = _find_id(line)
            if not _QUEUE_ITEM_LINE_RE.match(line) or not item_id or item_id in existing:
                continue
            existing.add(item_id)
            to_add.append(line + "\n")
        if not to_add:
            continue
        heading = _find_section(lines, heading_text)
        if heading is None:
            if heading_text:
                logger.warning(
                    "insert_backlog_items: '%s' başlığı %s içinde yok — Kullanıcı Eylemi'ne yazılıyor",
                    heading_text, target.name,
                )
            heading = next((i for i, ln in enumerate(lines) if _USER_ACTION_HEADING_RE.match(ln)), None)
        if heading is None:
            lines.extend(to_add)
            added += len(to_add)
            all_placed = False
            continue
        added += _insert_under(lines, heading, to_add)
    if added:
        _atomic_write(target, lines)
    return added, all_placed


class CheckoutCommitter:
    """Runner'ın ana checkout'taki kendi commit'leri (yalnız bildiği yollar)."""

    def __init__(self, git: GitClient, main_root: Path, backlog_path: Path) -> None:
        self._git = git
        self._root = main_root
        self._backlog = backlog_path

    @property
    def comments_path(self) -> Path:
        return self._root / COMMENTS_FILENAME

    @property
    def root_backlog_path(self) -> Path:
        """Kuyruktaki takip maddelerinin yazıldığı ANA BACKLOG.md."""
        root_backlog = self._root / "BACKLOG.md"
        return root_backlog if root_backlog.exists() else self._backlog

    def rel(self, path: Path) -> str | None:
        """Depo köküne göre yol; depo dışındaysa None."""
        rel = os.path.relpath(os.path.realpath(path), os.path.realpath(self._root))
        return None if rel.startswith("..") else rel

    def own_paths(self) -> set[str]:
        """Runner'ın her zaman yazdığı defter dosyaları (depo içindekiler)."""
        paths = {self.rel(p) for p in (self._backlog, self.root_backlog_path, self.comments_path)}
        return {p for p in paths if p}

    async def stage(self, rel_paths: set[str]) -> None:
        """Yolları tek tek stage'le — biri eşleşmese/ignore'lu olsa da diğerleri girer."""
        for rel in sorted(rel_paths):
            res = await self._git.run(self._root, "add", "-A", "--", rel)
            if not res.ok:
                logger.debug("CheckoutCommitter: %s stage'lenmedi: %s", rel, res.tail(200))

    async def commit_staged(self, message: str) -> bool:
        """Stage'de değişiklik varsa commit at."""
        diff = await self._git.run(self._root, "diff", "--cached", "--quiet")
        if diff.returncode == 0:
            return False
        res = await self._git.run(self._root, "commit", "-q", "-m", message)
        if not res.ok:
            logger.error("CheckoutCommitter: commit başarısız (%s): %s", message, res.tail())
            return False
        return True

    async def commit_bookkeeping(self, message: str, extra: tuple[Path, ...] = ()) -> bool:
        """Defter dosyalarını (+ ekler) stage'le ve commit'le — checkout temiz kalsın."""
        paths = self.own_paths() | {r for r in (self.rel(p) for p in extra) if r}
        await self.stage(paths)
        return await self.commit_staged(message)


class QueueApplier:
    """Birleşen maddenin kuyruğunu ana checkout'a uygular ve tek commit atar.

    Çağıran birleştirme kilidini tutmalı ve maddeyi `[x]` olarak işaretlemiş
    olmalıdır (işaret aynı commit'e girer).
    """

    def __init__(
        self,
        git: GitClient,
        committer: CheckoutCommitter,
        hook: WorktreeHook,
        file_lock: asyncio.Lock,
    ) -> None:
        self._git = git
        self._committer = committer
        self._hook = hook
        self._file_lock = file_lock

    async def apply(self, main_root: Path, item_id: str, slot: int) -> None:
        qdir = main_root / QUEUE_RELDIR / item_id
        qrel = self._committer.rel(qdir) or str(QUEUE_RELDIR / item_id)
        own = self._committer.own_paths()
        before = (await self._git.dirty_paths(main_root) or set()) - own

        async with self._file_lock:
            self._apply_files(qdir, item_id)

        hook_res = await self._hook.run(HookPhase.POST_MERGE, main_root, slot, item_id)
        if not hook_res.ok:
            async with self._file_lock:
                append_comments(
                    self._committer.comments_path,
                    f"- [{item_id}] post-merge kancası başarısız ({hook_res.describe(300)}) — "
                    f"kuyruğun projeye özel kısmı elle kontrol edilmeli",
                )

        await self._git.run(main_root, "rm", "-r", "-q", "--ignore-unmatch", "--", qrel)
        if qdir.exists():
            shutil.rmtree(qdir, ignore_errors=True)
        try:
            qdir.parent.rmdir()   # .executor/queue — boşsa kaldır (.executor kalır)
        except OSError:
            pass

        after = await self._git.dirty_paths(main_root) or set()
        changed = {p for p in after - before if not p.startswith(qrel.rstrip("/") + "/")}
        async with self._file_lock:
            await self._committer.stage(changed | own)
            committed = await self._committer.commit_staged(
                f"chore(executor): {item_id} kuyruğu uygulandı",
            )
        logger.info("QueueApplier: %s kuyruğu uygulandı (commit=%s)", item_id, committed)

    def _apply_files(self, qdir: Path, item_id: str) -> None:
        comments = qdir / QUEUE_COMMENTS
        if comments.is_file():
            append_comments(self._committer.comments_path, comments.read_text(encoding="utf-8"))
        backlog = qdir / QUEUE_BACKLOG
        if backlog.is_file():
            target = self._committer.root_backlog_path
            added, heading = insert_backlog_items(
                target, backlog.read_text(encoding="utf-8").splitlines(),
            )
            if added and not heading:
                logger.warning(
                    "QueueApplier: %s — %s içinde uygun başlık (ya da 'Kullanıcı Eylemi') yok; "
                    "%d madde dosya sonuna eklendi", item_id, target.name, added,
                )
