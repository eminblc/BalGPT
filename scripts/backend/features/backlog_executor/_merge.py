"""EXEC-WT-1 — Madde dallarının ana checkout'a birleştirilmesi.

Akış (sözleşme §Birleştirme):
  1. Madde başarılı + dalda commit var → birleştirme kilidi altında
     `git merge --no-ff --no-edit exec/<run>/<ITEM>` (token harcamaz).
  2. Çakışma → `git merge --abort`; dal "birleştirme bekliyor" olur.
  3. Koşu sonunda bekleyen dallar için TEK Bridge oturumu (birleştirme ajanı);
     dönüşte her dal `git merge-base --is-ancestor` ile doğrulanır.

SRP: Burada yalnızca git birleştirme/doğrulama/dal silme ve birleştirme
ajanının prompt'u var. BACKLOG işaretleri, kuyruk uygulaması ve Bridge
çağrısı çağıranın (`_worktree_run.py`) işidir.

Güvenlik: `delete_branch` ve `try_merge` yalnız `exec/` ad alanındaki dallara
dokunur; taban dal ve kullanıcı dalları asla silinmez/birleştirilmez.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ._git import GitClient
from ._worktrees import BRANCH_NAMESPACE, QUEUE_RELDIR

logger = logging.getLogger(__name__)

_MERGE_TIMEOUT = 600.0


class MergeStatus(str, Enum):
    MERGED = "merged"
    CONFLICT = "conflict"   # birleştirme ajanına kalır
    ERROR = "error"         # ör. ana checkout taban dalda değil — yine ajana kalır


@dataclass(frozen=True)
class MergeAttempt:
    status: MergeStatus
    detail: str = ""

    @property
    def merged(self) -> bool:
        return self.status is MergeStatus.MERGED


@dataclass(frozen=True)
class PendingMerge:
    """Temiz birleşmeyen, koşu sonundaki birleştirme ajanını bekleyen madde."""

    item_id: str
    item_text: str
    branch: str
    slot: int
    # EXEC-ORPHAN-1: önceki bir koşudan sahiplenilen dal (boş → bu koşunun dalı).
    # Birleştirme ajanı da başaramazsa madde `⚠️` yerine `[ ]` + notla geri verilir.
    recovered_sha: str = ""


def _is_exec_branch(branch: str) -> bool:
    return branch.startswith(f"{BRANCH_NAMESPACE}/") and ".." not in branch


class MergeCoordinator:
    """Ana checkout'taki birleştirmelerin tek yazarı.

    `lock` ana checkout'u değiştiren HER işlemi (birleştirme, kuyruk commit'i,
    dal kesme/silme) serileştirir — çağıranlar kilidi kendileri alır, çünkü
    birleştirme + BACKLOG işareti + kuyruk commit'i tek bir kritik bölgedir.
    """

    def __init__(self, git: GitClient, main_root: Path, base_branch: str) -> None:
        self._git = git
        self._root = main_root
        self._base = base_branch
        self.lock = asyncio.Lock()

    @property
    def base_branch(self) -> str:
        return self._base

    async def try_merge(self, branch: str) -> MergeAttempt:
        """Temiz birleştirme dene; çakışmada geri al. Çağıran `lock`'u tutmalı."""
        if not _is_exec_branch(branch):
            return MergeAttempt(MergeStatus.ERROR, f"{branch} exec/ ad alanında değil")
        current = await self._git.current_branch(self._root)
        if current != self._base:
            return MergeAttempt(
                MergeStatus.ERROR,
                f"ana checkout {self._base!r} yerine {current or 'detached HEAD'!r} üzerinde",
            )
        res = await self._git.run(
            self._root, "merge", "--no-ff", "--no-edit", branch, timeout=_MERGE_TIMEOUT,
        )
        if res.ok:
            logger.info("MergeCoordinator: %s → %s temiz birleşti", branch, self._base)
            return MergeAttempt(MergeStatus.MERGED)
        if await self._git.has_ref(self._root, "MERGE_HEAD"):
            abort = await self._git.run(self._root, "merge", "--abort")
            if not abort.ok:
                logger.error("MergeCoordinator: merge --abort başarısız (%s): %s", branch, abort.tail())
            logger.info("MergeCoordinator: %s çakıştı → birleştirme bekliyor", branch)
            return MergeAttempt(MergeStatus.CONFLICT, res.tail(300))
        # MERGE_HEAD yok: git birleştirmeyi hiç başlatmadı (ör. dal, ana checkout'ta
        # commit'lenmemiş bir dosyayı değiştiriyor). Ajan temiz checkout'ta yeniden dener.
        logger.warning("MergeCoordinator: %s birleştirilemedi (başlamadı): %s", branch, res.tail())
        return MergeAttempt(MergeStatus.CONFLICT, res.tail(300))

    async def is_merged(self, branch: str) -> bool:
        """Dalın ucu taban dalda mı? (`merge-base --is-ancestor`)."""
        if not await self._git.has_ref(self._root, f"refs/heads/{branch}"):
            return False
        res = await self._git.run(self._root, "merge-base", "--is-ancestor", branch, self._base)
        return res.returncode == 0

    async def delete_branch(self, branch: str) -> None:
        """Madde dalını sil (yalnız `exec/` ad alanı; yoksa sessiz)."""
        if not _is_exec_branch(branch):
            logger.error("MergeCoordinator: %s silinmedi — exec/ ad alanı dışında", branch)
            return
        if not await self._git.has_ref(self._root, f"refs/heads/{branch}"):
            return
        res = await self._git.run(self._root, "branch", "-D", branch)
        if not res.ok:
            logger.warning("MergeCoordinator: %s silinemedi: %s", branch, res.tail())

    async def settle_checkout(self) -> None:
        """Birleştirme ajanı yarım bir merge bıraktıysa geri al."""
        if await self._git.has_ref(self._root, "MERGE_HEAD"):
            res = await self._git.run(self._root, "merge", "--abort")
            logger.warning(
                "MergeCoordinator: birleştirme ajanı yarım merge bıraktı — abort (%s)",
                "ok" if res.ok else res.tail(),
            )
        current = await self._git.current_branch(self._root)
        if current != self._base:
            logger.error(
                "MergeCoordinator: ana checkout %r üzerinde (beklenen %r) — elle bakılmalı",
                current or "detached HEAD", self._base,
            )


def build_merge_agent_prompt(
    main_root: Path, base_branch: str, run8: str, pending: list[PendingMerge],
) -> str:
    """Koşu sonundaki tek birleştirme oturumunun prompt'u."""
    root = str(main_root)
    branches = "\n".join(
        f"- `{p.branch}` — {p.item_text.strip()[:400]}" for p in pending
    )
    return (
        f"Proje (ana checkout): `{root}` — taban dal `{base_branch}`.\n\n"
        f"Görev: Backlog executor koşusu `{run8}` bitti. Aşağıdaki madde dalları taban dala "
        f"temiz birleşemedi (çakışma). Bunları sırayla `{base_branch}` dalına birleştir:\n"
        f"{branches}\n\n"
        f"Kurallar:\n"
        f"- Tüm git komutları `git -C \"{root}\" ...` formatında; başka dizinde git ÇALIŞTIRMA. "
        f"`{base_branch}` dalında kal, başka dala geçme.\n"
        f"- Her dal için ayrı `git -C \"{root}\" merge --no-ff <dal>`; çakışmayı İKİ tarafın "
        f"niyetini de koruyarak çöz ve dal başına bir merge commit'i at.\n"
        f"- Birleştirdikten sonra projenin CLAUDE.md kurallarına göre ilgili kontrolleri "
        f"(tip kontrolü, ilgili testler) koş; kırılan bir şey varsa düzeltmeyi ayrı bir "
        f"commit olarak ekle.\n"
        f"- Bir dalı güvenle çözemiyorsan `git -C \"{root}\" merge --abort` ile geri al, "
        f"nedenini özetinde yaz ve sonraki dala geç. Yarım merge BIRAKMA.\n"
        f"- `{QUEUE_RELDIR}/` altındaki kuyruk dosyalarını UYGULAMA ve SİLME; `BACKLOG.md` ve "
        f"`EXECUTORS_COMMENTS.md`'ye YAZMA — bunları executor kendisi yapar.\n"
        f"- Dal SİLME, `git push` YAPMA, `git reset --hard`/rebase/force YAPMA.\n"
        f"- İş bitiminde her dal için birleşti/birleşmedi ve nedenini 1–3 cümleyle özetle.\n"
        f"- Mesajın SON SATIRI mutlaka `STATUS: ok` veya `STATUS: failed` olmalı. Hangi dalın "
        f"birleştiğini executor git geçmişinden kendisi doğrular."
    )
