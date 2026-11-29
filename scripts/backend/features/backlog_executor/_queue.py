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
     EXEC-MERGE-GENERATED-CONFLICT-1: kanca bir kapıdır — rc≠0 ise bu adım geri alınır
     (`_queue_rollback.py`), madde `[x]` yapılmaz, commit atılmaz; birleştirmeyi çağıran geri alır.
  4. Madde `[x]` (`on_verified`), `git rm -r .executor/queue/<ITEM_ID>/` + TEK commit
     `chore(executor): <ITEM_ID> kuyruğu uygulandı` (BACKLOG işaretleri dahil).

EXEC-QUEUE-COMMIT-FAIL-1: commit reddedilirse (ör. projenin pre-commit kancası) bu adımın etkisi
geri alınır (`_queue_rollback.py`): index HEAD'e döner, kancanın değiştirdiği dosyalar ve
`.executor/queue/<ITEM_ID>/` HEAD'den geri gelir, kuyruktan eklenen not/madde satırları defter
dosyalarından çıkarılır. Birleştirme commit'i ve maddenin `[x]` işareti kalır. Eskiden değişiklikler
sahnede kalıyordu; git index'i HEAD'den farklı depoda birleştirmeyi başlatmadığı için ardından gelen
bütün dallar "birleştirilemedi" oluyordu (2026-11-28, koşu 3f4edfe8).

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
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ._formats import _atomic_write, _find_id
from ._git import GitClient
from ._hooks import HookPhase, WorktreeHook
from ._queue_rollback import QueueRollback, QueueUndo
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


def queue_item_ids(candidate_lines: list[str]) -> set[str]:
    """Kuyruk dosyasındaki `- [ ] [ID] …` satırlarının kimlikleri."""
    ids = {_find_id(line) for line in candidate_lines if _QUEUE_ITEM_LINE_RE.match(line)}
    return {i for i in ids if i}


def last_lines(text: str, count: int = 5, limit: int = 400) -> str:
    """Kanca/commit çıktısının son satırları tek satırda (` ⏎ ` ile) — bildirim ve BACKLOG notu için."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    joined = " ⏎ ".join(lines[-count:])
    return joined[-limit:]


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


@dataclass(frozen=True)
class CommitOutcome:
    """`CheckoutCommitter.try_commit` sonucu: commit atıldı mı, atılamadıysa git'in çıktısı."""

    committed: bool
    error: str = ""

    @property
    def rejected(self) -> bool:
        """Stage'de değişiklik vardı ama commit düştü (kanca reddi, kimlik yok …)."""
        return bool(self.error)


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

    async def unstage(self, rel_paths: set[str]) -> None:
        """Yolları index'ten HEAD'e döndür (çalışma ağacı kalır). Tek tek: eşleşmeyen yol ötekileri durdurmasın."""
        for rel in sorted(rel_paths):
            res = await self._git.run(self._root, "restore", "--staged", "--", rel)
            if not res.ok:
                logger.debug("CheckoutCommitter: %s index'ten alınamadı: %s", rel, res.tail(200))

    async def staged_paths(self) -> set[str] | None:
        """Index'te HEAD'den farklı yollar (git hatasında None)."""
        res = await self._git.run(self._root, "diff", "--cached", "--name-only", "-z")
        if not res.ok:
            return None
        return {p for p in res.stdout.split("\0") if p}

    async def try_commit(self, message: str) -> CommitOutcome:
        """Stage'de değişiklik varsa commit at; düşerse git'in (kancanın) çıktısını döndür."""
        diff = await self._git.run(self._root, "diff", "--cached", "--quiet")
        if diff.returncode == 0:
            return CommitOutcome(committed=False)
        res = await self._git.run(self._root, "commit", "-q", "-m", message)
        if not res.ok:
            detail = (res.stderr + "\n" + res.stdout).strip() or f"rc={res.returncode}"
            logger.error("CheckoutCommitter: commit başarısız (%s): %s", message, res.tail())
            return CommitOutcome(committed=False, error=detail)
        return CommitOutcome(committed=True)

    async def commit_staged(self, message: str) -> bool:
        """Stage'de değişiklik varsa commit at."""
        return (await self.try_commit(message)).committed

    async def commit_bookkeeping(self, message: str, extra: tuple[Path, ...] = ()) -> bool:
        """Defter dosyalarını (+ ekler) stage'le ve commit'le — checkout temiz kalsın.

        EXEC-QUEUE-COMMIT-FAIL-1: index'te bu yolların dışında sahnelenmiş bir şey varsa commit
        atılmaz (yabancı değişiklik defter commit'ine süpürülmez); commit düşerse stage'lenenler
        index'ten geri alınır — sahnede kalan değişiklik sonraki her `git merge`'ü başlamadan düşürür.
        """
        paths = self.own_paths() | {r for r in (self.rel(p) for p in extra) if r}
        foreign = (await self.staged_paths() or set()) - paths
        if foreign:
            logger.error(
                "CheckoutCommitter: index'te yabancı sahnelenmiş yollar var (%s) — defter commit'i atılmadı",
                ", ".join(sorted(foreign)[:10]),
            )
            return False
        await self.stage(paths)
        outcome = await self.try_commit(message)
        if outcome.rejected:
            await self.unstage(paths)
        return outcome.committed


@dataclass(frozen=True)
class QueueApplyResult:
    """Bir maddenin kuyruk adımının sonucu (EXEC-QUEUE-COMMIT-FAIL-1)."""

    item_id: str
    committed: bool = False
    # Commit reddedildiyse git'in/kancanın çıktısı; boş → reddedilmedi.
    error: str = ""
    # Reddedildiyse: ana klon bu adımın değişikliklerinden tamamen geri alındı mı.
    restored: bool = True
    # EXEC-MERGE-GENERATED-CONFLICT-1: `post-merge` kancası kırmızıysa çıktısı; adım geri alındı, commit yok.
    post_merge_error: str = ""

    @property
    def rejected(self) -> bool:
        return bool(self.error)

    @property
    def verified(self) -> bool:
        """`post-merge` kancası geçti (ya da yok) — birleştirme taban dalda kalabilir."""
        return not self.post_merge_error


class QueueApplier:
    """Birleşen maddenin kuyruğunu ana checkout'a uygular ve tek commit atar.

    Çağıran birleştirme kilidini tutmalı; maddenin `[x]` işaretini `on_verified` ile verir
    (`post-merge` kapısı geçince konur, aynı commit'e girer).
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

    async def apply(
        self, main_root: Path, item_id: str, slot: int, on_verified: Callable[[], object] = lambda: None,
    ) -> QueueApplyResult:
        """Kuyruğu uygula, `post-merge` kapısından geçir, commit'le.

        `on_verified`: kanca geçince dosya kilidi altında çağrılır (maddenin `[x]` işareti) — işaret
        aynı commit'e girer; kanca kırmızıysa hiç çağrılmaz.
        """
        qdir = main_root / QUEUE_RELDIR / item_id
        qrel = self._committer.rel(qdir) or str(QUEUE_RELDIR / item_id)
        own = self._committer.own_paths()
        before = (await self._git.dirty_paths(main_root) or set()) - own

        async with self._file_lock:
            undo = self._apply_files(qdir, item_id)

        hook_res = await self._hook.run(HookPhase.POST_MERGE, main_root, slot, item_id)
        if not hook_res.ok:
            hook_changed = (await self._git.dirty_paths(main_root) or set()) - before
            restored = await QueueRollback(self._git, self._committer, self._file_lock).restore(
                main_root, qrel, hook_changed, before, undo,
            )
            logger.error(
                "QueueApplier: %s post-merge kancası kırmızı (%s) — kuyruk adımı geri alındı=%s",
                item_id, hook_res.describe(300), restored,
            )
            return QueueApplyResult(
                item_id, restored=restored, post_merge_error=hook_res.output.strip() or hook_res.describe(),
            )
        async with self._file_lock:
            on_verified()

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
            outcome = await self._committer.try_commit(f"chore(executor): {item_id} kuyruğu uygulandı")
        if outcome.rejected:
            restored = await QueueRollback(self._git, self._committer, self._file_lock).restore(
                main_root, qrel, changed, before, undo,
            )
            logger.error(
                "QueueApplier: %s kuyruk commit'i reddedildi — ana klon geri alındı=%s", item_id, restored,
            )
            return QueueApplyResult(item_id, error=outcome.error, restored=restored)
        logger.info("QueueApplier: %s kuyruğu uygulandı (commit=%s)", item_id, outcome.committed)
        return QueueApplyResult(item_id, committed=outcome.committed)

    def _apply_files(self, qdir: Path, item_id: str) -> QueueUndo:
        """Kuyruğu defter dosyalarına uygula; commit düşerse geri almak için ne eklendiğini döndür."""
        undo = QueueUndo(comments_path=self._committer.comments_path, backlog_path=self._committer.root_backlog_path)
        comments = qdir / QUEUE_COMMENTS
        if comments.is_file():
            text = comments.read_text(encoding="utf-8")
            if append_comments(self._committer.comments_path, text):
                undo.comments_chunk = text.strip("\n") + "\n"
        backlog = qdir / QUEUE_BACKLOG
        if backlog.is_file():
            target = self._committer.root_backlog_path
            candidates = backlog.read_text(encoding="utf-8").splitlines()
            undo.backlog_ids = queue_item_ids(candidates) - _present_ids(target)
            added, heading = insert_backlog_items(target, candidates)
            if added and not heading:
                logger.warning(
                    "QueueApplier: %s — %s içinde uygun başlık (ya da 'Kullanıcı Eylemi') yok; "
                    "%d madde dosya sonuna eklendi", item_id, target.name, added,
                )
        return undo


def _present_ids(target: Path) -> set[str]:
    """Hedef BACKLOG'da zaten madde satırı olan kimlikler."""
    if not target.exists():
        return set()
    lines = target.read_text(encoding="utf-8").splitlines()
    return {i for i in (_find_id(line) for line in lines if line.startswith("- [")) if i}
