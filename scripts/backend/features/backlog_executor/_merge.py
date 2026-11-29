"""EXEC-WT-1 — Madde dallarının ana checkout'a birleştirilmesi.

Akış (sözleşme §Birleştirme):
  1. Madde başarılı + dalda commit var → birleştirme kilidi altında
     `git merge --no-ff --no-edit exec/<run>/<ITEM>` (token harcamaz).
  2. Çakışma → `git merge --abort`; dal "birleştirme bekliyor" olur.
     EXEC-QUEUE-COMMIT-FAIL-1: her denemeden önce ana klonun temizliği denetlenir
     (`_checkout_gate.py`); kirliyse git çağrılmaz, sonuç `DIRTY` — dal bekler, koşu durur.
  3. EXEC-MERGE-WORKER-1: bekleyen dal, işçilerden bağımsız arka plandaki birleştirme
     çalışanına gider (`_merge_worker.py`); ajan ayrı çalışma ağacında geçici dalda çözer,
     o dal kısa kilit altında taban dala alınır.
  4. EXEC-MERGE-GENERATED-CONFLICT-1: birleştirmeden sonra `post-merge` kancası kırmızıysa
     birleştirme commit'i geri alınır (`undo_merge`, `reset --keep` birleştirme öncesi uca) —
     derlenmeyen ağaç taban dalda kalmaz; sonuç `BROKEN`, dal korunur.

SRP: Burada yalnızca git birleştirme/doğrulama/dal silme ve birleştirme
ajanının prompt'u var. BACKLOG işaretleri, kuyruk uygulaması ve Bridge
çağrısı çağıranın (`_worktree_run.py`, `_merge_worker.py`) işidir.

Güvenlik: `delete_branch` ve `try_merge` yalnız `exec/` ad alanındaki dallara
dokunur; taban dal ve kullanıcı dalları asla silinmez/birleştirilmez.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol

from ._generated_files import GeneratedFileRule
from ._git import GitClient
from ._worktrees import BRANCH_NAMESPACE, QUEUE_RELDIR

logger = logging.getLogger(__name__)

_MERGE_TIMEOUT = 600.0


class MergeStatus(str, Enum):
    MERGED = "merged"
    CONFLICT = "conflict"   # birleştirme ajanına kalır
    ERROR = "error"         # ör. ana checkout taban dalda değil — yine ajana kalır
    # EXEC-QUEUE-COMMIT-FAIL-1: ana klon kirli — birleştirme denenmedi; dal bekler, "birleştirilemedi" sayılmaz.
    DIRTY = "dirty"
    # EXEC-MERGE-GENERATED-CONFLICT-1: birleşti ama `post-merge` kancası kırmızı — birleştirme geri alındı,
    # dal korunur, madde birleşmemiş sayılır (ajan da çağrılmaz).
    BROKEN = "broken"


@dataclass(frozen=True)
class MergeAttempt:
    status: MergeStatus
    detail: str = ""
    # False: git birleştirmeyi hiç başlatmadı (ör. dal, ana checkout'taki kirli bir dosyayı değiştiriyor).
    started: bool = True
    # Birleştirmeden önceki taban dal ucu — `post-merge` kırmızıysa buraya geri dönülür.
    pre_head: str = ""

    @property
    def merged(self) -> bool:
        return self.status is MergeStatus.MERGED

    @property
    def deferred(self) -> bool:
        """Dalın suçu değil: ana klon birleştirmeye hazır değildi (ajan çağrılmaz)."""
        return self.status is MergeStatus.DIRTY


class CheckoutGatePort(Protocol):
    """Birleştirme öncesi ana klon denetimi (`CleanCheckoutGate`)."""

    @property
    def blocked(self) -> bool: ...

    async def blocking_reason(self) -> str: ...


@dataclass(frozen=True)
class PendingMerge:
    """Temiz birleşmeyen, birleştirme çalışanını bekleyen madde."""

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

    def __init__(
        self, git: GitClient, main_root: Path, base_branch: str, gate: CheckoutGatePort | None = None,
    ) -> None:
        self._git = git
        self._root = main_root
        self._base = base_branch
        self._gate = gate
        self.lock = asyncio.Lock()

    @property
    def base_branch(self) -> str:
        return self._base

    @property
    def checkout_blocked(self) -> bool:
        """EXEC-QUEUE-COMMIT-FAIL-1: koşu, kirli ana klon yüzünden durdu mu (bekleyen dallar denenmez)."""
        return self._gate is not None and self._gate.blocked

    async def try_merge(self, branch: str, *, fast_forward: bool = False) -> MergeAttempt:
        """Temiz birleştirme dene; çakışmada geri al. Çağıran `lock`'u tutmalı.

        `fast_forward`: çözüm dalı için — taban dal ilerlemediyse fazladan merge commit'i açılmaz.
        """
        if not _is_exec_branch(branch):
            return MergeAttempt(MergeStatus.ERROR, f"{branch} exec/ ad alanında değil")
        if self._gate is not None and (reason := await self._gate.blocking_reason()):
            logger.warning("MergeCoordinator: %s birleştirilmedi — %s", branch, reason)
            return MergeAttempt(MergeStatus.DIRTY, reason, started=False)
        current = await self._git.current_branch(self._root)
        if current != self._base:
            return MergeAttempt(
                MergeStatus.ERROR,
                f"ana checkout {self._base!r} yerine {current or 'detached HEAD'!r} üzerinde",
            )
        pre_head = await self._head()
        res = await self._git.run(
            self._root, "merge", "--ff" if fast_forward else "--no-ff", "--no-edit", branch,
            timeout=_MERGE_TIMEOUT,
        )
        if res.ok:
            logger.info("MergeCoordinator: %s → %s temiz birleşti", branch, self._base)
            return MergeAttempt(MergeStatus.MERGED, pre_head=pre_head)
        if await self._git.has_ref(self._root, "MERGE_HEAD"):
            abort = await self._git.run(self._root, "merge", "--abort")
            if not abort.ok:
                logger.error("MergeCoordinator: merge --abort başarısız (%s): %s", branch, abort.tail())
            logger.info("MergeCoordinator: %s çakıştı → birleştirme bekliyor", branch)
            return MergeAttempt(MergeStatus.CONFLICT, res.tail(300))
        # MERGE_HEAD yok: git birleştirmeyi hiç başlatmadı (ör. dal, ana checkout'ta
        # commit'lenmemiş bir dosyayı değiştiriyor). Defter commit'lenince yeniden denenir.
        logger.warning("MergeCoordinator: %s birleştirilemedi (başlamadı): %s", branch, res.tail())
        return MergeAttempt(MergeStatus.CONFLICT, res.tail(300), started=False)

    async def undo_merge(self, attempt: MergeAttempt) -> bool:
        """Az önceki birleştirmeyi geri al: taban dal birleştirme öncesi uca döner. Çağıran `lock`'u tutmalı.

        `reset --keep`: commit'lenmemiş defter işaretleri (`[~]`/⏸) korunur; geri alınacak commit'lerin
        dokunduğu bir dosya yerelde değişmişse git reddeder (hiçbir şey silinmez) → False.
        """
        if not attempt.merged or not attempt.pre_head:
            return False
        if await self._git.current_branch(self._root) != self._base:
            logger.error("MergeCoordinator: birleştirme geri alınamadı — ana checkout %r üzerinde değil", self._base)
            return False
        if await self._head() == attempt.pre_head:
            return True
        ancestor = await self._git.run(self._root, "merge-base", "--is-ancestor", attempt.pre_head, "HEAD")
        if ancestor.returncode != 0:
            logger.error("MergeCoordinator: %s HEAD'in atası değil — birleştirme geri alınmadı", attempt.pre_head)
            return False
        res = await self._git.run(self._root, "reset", "-q", "--keep", attempt.pre_head)
        if not res.ok:
            logger.error("MergeCoordinator: birleştirme geri alınamadı (%s): %s", attempt.pre_head[:12], res.tail())
            return False
        logger.warning("MergeCoordinator: birleştirme geri alındı — %s ucu %s", self._base, attempt.pre_head[:12])
        return True

    async def _head(self) -> str:
        res = await self._git.run(self._root, "rev-parse", "--verify", "HEAD")
        return res.stdout.strip() if res.ok else ""

    async def is_merged(self, branch: str, into: str = "") -> bool:
        """Dalın ucu `into`'da (varsayılan taban dal) mı? (`merge-base --is-ancestor`)."""
        if not await self._git.has_ref(self._root, f"refs/heads/{branch}"):
            return False
        res = await self._git.run(self._root, "merge-base", "--is-ancestor", branch, into or self._base)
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


def _generated_files_rule(root: str, generated: tuple[GeneratedFileRule, ...]) -> str:
    """EXEC-MERGE-GENERATED-CONFLICT-1: üretilmiş dosya elle birleştirilmez, üreticisinden yeniden üretilir."""
    rule = (
        "- Üretilmiş dosyayı (başında \"generated / do not edit\" notu, içerik özeti/hash satırı olan) ELLE "
        "BİRLEŞTİRME, iki tarafın satırını birden tutma: üretilmiş içerik iki metnin birleşimi değildir. "
        "Üreticisini bulup çalıştır ve çıktıyı commit'le; üretemiyorsan birleştirmeyi geri al.\n"
    )
    if not generated:
        return rule
    listed = "; ".join(r.describe() for r in generated)
    return rule + (
        f"- Bu projenin üretilmiş dosyaları (desen → komut): {listed}. Bunlarda çakışma varsa dosyayı "
        f"`git -C \"{root}\" checkout --theirs -- <dosya>` ile al, `git add` et, kalan çakışmaları çöz ve "
        f"merge commit'ini at — executor birleştirmeden sonra komutu kendisi çalıştırıp sonucu commit'ler.\n"
    )


def build_merge_agent_prompt(
    worktree: Path, main_root: Path, base_branch: str, run8: str, pending: PendingMerge, temp_branch: str,
    generated: tuple[GeneratedFileRule, ...] = (),
) -> str:
    """Birleştirme oturumunun prompt'u: ajan ayrı çalışma ağacında, geçici dalda çözer."""
    root = str(worktree)
    return (
        f"Birleştirme çalışma ağacı: `{root}` — geçici dal `{temp_branch}`, taban dal `{base_branch}`'in "
        f"güncel ucundan kesildi.\n\n"
        f"Görev: Backlog executor koşusu `{run8}` sürüyor. Aşağıdaki madde dalı taban dala temiz "
        f"birleşemedi (çakışma). Bu dalı geçici dala birleştir:\n"
        f"- `{pending.branch}` — {pending.item_text.strip()[:400]}\n\n"
        f"Kurallar:\n"
        f"- Bu bir birleştirme oturumudur: projenin \"worktree'de merge yapma\" kuralı madde ajanları "
        f"içindir, burada merge görevin.\n"
        f"- Tüm git komutları `git -C \"{root}\" ...` formatında; başka dizinde git ÇALIŞTIRMA. "
        f"`{temp_branch}` dalında kal, başka dala geçme.\n"
        f"- Ana checkout'a (`{main_root}`) ve `{base_branch}` dalına DOKUNMA: geçici dalı taban dala "
        f"executor alır.\n"
        f"- `git -C \"{root}\" merge --no-ff {pending.branch}`; çakışmayı İKİ tarafın niyetini de "
        f"koruyarak çöz ve bir merge commit'i at.\n"
        f"{_generated_files_rule(root, generated)}"
        f"- Birleştirdikten sonra projenin CLAUDE.md kurallarına göre ilgili kontrolleri "
        f"(tip kontrolü, ilgili testler) koş; kırılan bir şey varsa düzeltmeyi ayrı bir "
        f"commit olarak ekle.\n"
        f"- Dalı güvenle çözemiyorsan `git -C \"{root}\" merge --abort` ile geri al ve nedenini "
        f"özetinde yaz. Yarım merge BIRAKMA.\n"
        f"- `{QUEUE_RELDIR}/` altındaki kuyruk dosyalarını UYGULAMA ve SİLME; `BACKLOG.md` ve "
        f"`EXECUTORS_COMMENTS.md`'ye YAZMA — bunları executor kendisi yapar.\n"
        f"- Dal SİLME, `git push` YAPMA, `git reset --hard`/rebase/force YAPMA.\n"
        f"- İş bitiminde birleşti/birleşmedi ve nedenini 1–3 cümleyle özetle.\n"
        f"- Mesajın SON SATIRI mutlaka `STATUS: ok` veya `STATUS: failed` olmalı. Dalın birleşip "
        f"birleşmediğini executor git geçmişinden kendisi doğrular."
    )
