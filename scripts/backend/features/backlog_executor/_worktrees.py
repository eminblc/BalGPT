"""EXEC-WT-1 — Worktree modu: mod kararı + işçi worktree havuzu.

Tasarım notu: paralel > 1 iken her işçi slotu kendi git
worktree'sinde çalışır; her madde taban dalın o anki ucundan kesilen kendi
dalında (`exec/<run8>/<ITEM>`) yürür. Paralel = 1 eski yoldan hiç sapmaz.

Yerleşim: `<project_root>/../.exec-worktrees/<project_id>/<run8>/w<k>`.

Bu modülde iki sorumluluk var, ikisi de "worktree'nin kendisi" ile ilgili:
  * `WorktreeModeSelector` — koşu başında modu seçer (eski yol / worktree /
    açık hatayla ret). Ret, koşu hiç başlamadan verilir.
  * `WorktreePool` — slotları kurar, madde başına dalı hazırlar, madde sonrası
    worktree'yi bırakır, koşu sonunda söker. Birleştirme ve kuyruk burada
    DEĞİL (`_merge.py`, `_queue.py`).
"""
from __future__ import annotations

import logging
import os
import re
import shutil
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol

from ._bridge_paths import BridgePathPolicy
from ._git import GitClient
from .parallel_policy import current_limits
from ._hooks import HookPhase, HookState, WorktreeHook
from ._process_reaper import NO_REAP, ProcessReaperPort

logger = logging.getLogger(__name__)

EXEC_WORKTREES_DIRNAME = ".exec-worktrees"
BRANCH_NAMESPACE = "exec"
QUEUE_RELDIR = Path(".executor") / "queue"
# EXEC-MERGE-WORKER-1: slot sayısına EK birleştirme çalışma ağacı ve çözüm dalları.
MERGE_DIRNAME = "merge"
MERGE_BRANCH_SEGMENT = "_merge"
# Kanca slot numarasıyla kaynak adlandırır (slot DB'si); slotlarla çakışmasın diye HARD_CAP'ten büyük sabit.
MERGE_HOOK_SLOT = 99

_RUN_DIR_RE = re.compile(r"^[0-9a-f]{8}$")
# EXEC-FORCE-CANCEL-1: zorla kesilen koşunun dizini bu dosyayla işaretlenir; sonraki koşular SÖKMEZ.
PRESERVE_MARKER = "ZORLA-KESILDI.json"
_SLOT_DIR_RE = re.compile(r"^w(\d+)$")
_DIRTY_PREVIEW = 8


async def remove_worktree(git: GitClient, main_root: Path, path: Path) -> None:
    """`git worktree remove --force`; olmazsa dizini sil (`prune` kaydı sonra düşürür)."""
    res = await git.run(main_root, "worktree", "remove", "--force", str(path), timeout=600)
    if not res.ok and path.exists():
        logger.warning("Worktree: remove başarısız (%s) — dizin siliniyor: %s", path, res.tail())
        shutil.rmtree(path, ignore_errors=True)


def _hook_slot_of(dirname: str) -> int | None:
    """Koşu dizinindeki alt dizinin kanca slot numarası (slot ya da birleştirme ağacı değilse None)."""
    if dirname == MERGE_DIRNAME:
        return MERGE_HOOK_SLOT
    match = _SLOT_DIR_RE.match(dirname)
    return int(match.group(1)) if match else None


class WorktreeModeError(RuntimeError):
    """Worktree modu koşuyu başlatamadı — açık hata (kirli checkout, kanca, …)."""


class WorktreeSetupError(RuntimeError):
    """Slot kurulumu (worktree add / setup kancası) başarısız."""


class WorktreeInfraError(RuntimeError):
    """Madde için slot hazırlanamadı — altyapı hatası (deneme sayacına yazılmaz)."""


def run_short(run_id: str) -> str:
    """Dal/dizin adlarında kullanılan kısa koşu kimliği (`run_id[:8]`)."""
    return run_id[:8]


def item_branch(run8: str, item_id: str) -> str:
    return f"{BRANCH_NAMESPACE}/{run8}/{item_id}"


@dataclass(frozen=True)
class WorktreeLayout:
    """Bir worktree koşusunun yol/dal adlandırması — saf veri."""

    main_root: Path
    base_branch: str
    project_id: str
    run_id: str
    parallel: int

    @property
    def run8(self) -> str:
        return run_short(self.run_id)

    @property
    def project_dir(self) -> Path:
        return self.main_root.parent / EXEC_WORKTREES_DIRNAME / self.project_id

    @property
    def run_dir(self) -> Path:
        return self.project_dir / self.run8

    def slot_path(self, index: int) -> Path:
        return self.run_dir / f"w{index}"

    def branch_for(self, item_id: str) -> str:
        return item_branch(self.run8, item_id)

    @property
    def merge_path(self) -> Path:
        """Birleştirme ajanının çalışma ağacı (slot değil, slot sayısına ektir)."""
        return self.run_dir / MERGE_DIRNAME

    def merge_branch_for(self, item_id: str) -> str:
        """Çakışmanın çözüldüğü geçici dal — sahipsiz dal taramasının kalıbına bilerek uymaz."""
        return f"{BRANCH_NAMESPACE}/{self.run8}/{MERGE_BRANCH_SEGMENT}/{item_id}"


class ModeKind(str, Enum):
    LEGACY = "legacy"
    WORKTREE = "worktree"
    REFUSED = "refused"


@dataclass(frozen=True)
class ModeDecision:
    kind: ModeKind
    reason: str = ""
    layout: WorktreeLayout | None = None


def default_max_slots() -> int:
    """Tavan verilmemişse seçilebilir üst sınır (EXEC-PARALLEL-HW-1, donanımdan)."""
    return current_limits().max


def slot_count(parallel: int, item_count: int, cap: int) -> int:
    """Slot = min(paralel, madde sayısı, tavan) — boşta worktree açılmaz, en az 1."""
    cap = cap if cap > 0 else default_max_slots()
    return max(1, min(parallel, item_count, cap))


class DirtySettler(Protocol):
    """EXEC-ITEM-MODEL-1: kirli ana checkout'u (yalnız executor dosyalarıysa) toparlar.

    Kalan kirli yolları döndürür (boş → temiz); git okunamazsa None.
    """

    async def settle(self, root: Path, base: str, dirty: set[str]) -> set[str] | None: ...


class WorktreeModeSelector:
    """Koşu başında worktree modunun açılıp açılmayacağına karar verir.

    Eski yola düşme (LEGACY) yapısal nedenler içindir — proje bir git deposu
    kökü değil ya da worktree dizini Bridge'in izinli köklerinin dışında
    (ör. 99-root'un kendisi). Ret (REFUSED) durum nedenleri içindir — kirli
    checkout, detached HEAD, çalıştırılamayan kanca: bunlarda sessizce eski
    yola dönmek, paralel koşunun ortak çalışma ağacında çakışmasını geri
    getirirdi.
    """

    def __init__(self, git: GitClient, path_policy: BridgePathPolicy, enabled: bool = True) -> None:
        self._git = git
        self._policy = path_policy
        self._enabled = enabled

    @classmethod
    def from_settings(cls, settings: object, git: GitClient) -> "WorktreeModeSelector":
        """`BACKLOG_WORKTREE_ENABLED` + Bridge yol kuralı ayarlardan (bool olmayan → açık)."""
        enabled = getattr(settings, "backlog_worktree_enabled", True)
        return cls(
            git,
            BridgePathPolicy.from_settings(settings),
            enabled=enabled if isinstance(enabled, bool) else True,
        )

    async def decide(
        self,
        project_root: str,
        project_id: str,
        run_id: str,
        parallel: int,
        dry_run: bool,
        settler: DirtySettler | None = None,
    ) -> ModeDecision:
        if parallel <= 1 or dry_run:
            return ModeDecision(ModeKind.LEGACY)
        if not self._enabled:
            return ModeDecision(ModeKind.LEGACY, "BACKLOG_WORKTREE_ENABLED=false")

        root = Path(os.path.realpath(project_root))
        toplevel = await self._git.toplevel(root)
        if toplevel is None or Path(os.path.realpath(toplevel)) != root:
            return ModeDecision(ModeKind.LEGACY, "proje kökü bir git deposunun kökü değil")

        layout_probe = WorktreeLayout(root, "", project_id, run_id, parallel)
        for candidate in (root, layout_probe.run_dir):
            if not self._policy.allows(candidate):
                return ModeDecision(
                    ModeKind.LEGACY,
                    f"{candidate} Bridge'in izinli köklerinin dışında "
                    f"(PROJECTS_DIR ayarlı mı? kökler: {', '.join(self._policy.roots)})",
                )

        hook = WorktreeHook(root, run_id, parallel)
        if hook.state() is HookState.NOT_EXECUTABLE:
            return ModeDecision(ModeKind.REFUSED, f"{hook.path} var ama çalıştırılabilir değil (chmod +x)")

        base = await self._git.current_branch(root)
        if not base:
            return ModeDecision(ModeKind.REFUSED, "ana checkout detached HEAD — taban dal belirlenemedi")

        dirty = await self._git.dirty_paths(root)
        if dirty and settler is not None:
            # EXEC-ITEM-MODEL-1: yalnız executor'ın kendi dosyaları kirliyse commit'lenir.
            dirty = await settler.settle(root, base, dirty)
        if dirty is None:
            return ModeDecision(ModeKind.REFUSED, "ana checkout'un durumu okunamadı (git status başarısız)")
        if dirty:
            preview = ", ".join(sorted(dirty)[:_DIRTY_PREVIEW])
            more = f" (+{len(dirty) - _DIRTY_PREVIEW})" if len(dirty) > _DIRTY_PREVIEW else ""
            return ModeDecision(
                ModeKind.REFUSED,
                f"ana checkout temiz değil ({base}): {preview}{more} — commit'le ya da geri al",
            )

        return ModeDecision(
            ModeKind.WORKTREE,
            layout=WorktreeLayout(root, base, project_id, run_id, parallel),
        )


@dataclass
class WorktreeSlot:
    index: int
    path: Path
    created: bool = False
    item_id: str | None = None


class WorktreePool:
    """Koşunun işçi worktree'leri: kur → madde başına dal → bırak → sök.

    EXEC-WORKTREE-PROC-REAP-001: slot bırakılırken, koşu sökülürken ve önceki koşuların artıkları
    temizlenirken ağaçta cwd'si / açık dosyası olan süreçler `reaper` ile öldürülür (ajanın arka
    planda bıraktığı geliştirme sunucusu worktree silindikten sonra yaşamasın).
    """

    def __init__(
        self, git: GitClient, layout: WorktreeLayout, hook: WorktreeHook,
        reaper: ProcessReaperPort = NO_REAP,
    ) -> None:
        self._git = git
        self._layout = layout
        self._hook = hook
        self._reaper = reaper
        self.slots = [
            WorktreeSlot(index=k, path=layout.slot_path(k))
            for k in range(1, layout.parallel + 1)
        ]

    @property
    def layout(self) -> WorktreeLayout:
        return self._layout

    # ── Kurulum ─────────────────────────────────────────────────────────

    async def setup(self) -> None:
        """Stale worktree'leri temizle, N slot aç, her birinde `setup` kancası.

        Slotlar SIRAYLA kurulur: kanca DB şablon kopyası gibi eşzamanlı
        çalışamayan işler yapabilir (Postgres `CREATE DATABASE … TEMPLATE`
        şablona başka bağlantı varken reddeder) ve sunucu RAM'i sınırlıdır.

        Raises:
            WorktreeSetupError: herhangi bir slot kurulamazsa. Açılmış slotlar
                kaldırılmaz — çağıran `teardown()`'u çağırmalıdır.
        """
        await self.cleanup_stale()
        root = self._layout.main_root
        self._layout.run_dir.mkdir(parents=True, exist_ok=True)
        for slot in self.slots:
            res = await self._git.run(
                root, "worktree", "add", "--detach", str(slot.path), self._layout.base_branch,
                timeout=600,
            )
            if not res.ok:
                raise WorktreeSetupError(f"git worktree add w{slot.index}: {res.tail(300)}")
            slot.created = True
            hook_res = await self._hook.run(HookPhase.SETUP, slot.path, slot.index)
            if not hook_res.ok:
                raise WorktreeSetupError(f"setup kancası w{slot.index} {hook_res.describe()}")
        logger.info(
            "WorktreePool: %d slot hazır (%s, taban=%s)",
            len(self.slots), self._layout.run_dir, self._layout.base_branch,
        )

    async def cleanup_stale(self) -> None:
        """Bu projenin ÖNCEKİ koşularından kalan worktree'leri sök (owner: birikme yok).

        Aynı projenin iki koşusu asla eşzamanlı değildir (runner'ın proje
        kilidi), bu yüzden `<project_dir>` altında bu koşuya ait olmayan her
        slot bir çökmenin artığıdır (node_modules, slot DB'leri …). Slot
        bilgisi dizin adından (`w<k>`) kurtarılabiliyorsa önce `teardown`
        kancası çağrılır (ör. slot DB'si düşürülür), sonra worktree kaldırılır.
        Dallar SİLİNMEZ — içlerinde birleşmemiş iş olabilir. Yalnızca adı koşu
        kimliği kalıbına uyan dizinlere dokunulur; ad alanı dışına çıkılmaz.

        Returns yok; temizlenen dizinler loglanır.
        """
        project_dir = self._layout.project_dir
        await self._reap_stale_processes()
        if project_dir.is_dir():
            stale_runs = [
                d for d in project_dir.iterdir()
                if d.is_dir() and _RUN_DIR_RE.match(d.name) and d.name != self._layout.run8
                and not (d / PRESERVE_MARKER).exists()
            ]
            for kept in (d for d in project_dir.iterdir() if (d / PRESERVE_MARKER).exists()):
                logger.warning("WorktreePool: zorla kesilen koşunun ağaçları korunuyor: %s (elle incele / sil)", kept)
            for run_dir in stale_runs:
                for slot_dir in sorted(run_dir.iterdir()):
                    if not slot_dir.is_dir():
                        continue
                    hook_slot = _hook_slot_of(slot_dir.name)
                    if hook_slot is not None:
                        res = await self._hook.run(HookPhase.TEARDOWN, slot_dir, hook_slot)
                        if not res.ok:
                            logger.warning(
                                "WorktreePool: eski slot %s teardown kancası %s", slot_dir, res.describe(),
                            )
                    await remove_worktree(self._git, self._layout.main_root, slot_dir)
                shutil.rmtree(run_dir, ignore_errors=True)
                logger.warning("WorktreePool: önceki koşudan kalan %s temizlendi", run_dir)
        # Dizini elle silinmiş ama git kaydında kalmış worktree'ler de düşsün.
        await self._git.run(self._layout.main_root, "worktree", "prune")
        await self._sweep_merge_branches()

    async def _reap_stale_processes(self) -> None:
        """Önceki koşuların ağaçlarında (silinmiş olanlar dahil) kalan süreçler — bu koşu ve korunanlar hariç.

        Proje kilidi aynı projenin iki koşusunu eşzamanlı yürütmez: `<project_dir>` altında bu koşuya
        ait olmayan süreç bir çökmenin ya da silinmiş worktree'nin artığıdır.
        """
        project_dir = self._layout.project_dir
        kept = tuple(d for d in project_dir.iterdir() if (d / PRESERVE_MARKER).exists()) if project_dir.is_dir() else ()
        await self._reaper.reap(project_dir, exclude=(self._layout.run_dir, *kept))

    async def _sweep_merge_branches(self) -> None:
        """Çökmüş koşuların geçici çözüm dallarını sil (madde dalı durduğu için iş kaybı yok).

        Bu koşunun ve zorla iptalle korunan koşuların dallarına dokunulmaz.
        """
        root = self._layout.main_root
        res = await self._git.run(
            root, "for-each-ref", "--format=%(refname:short)",
            f"refs/heads/{BRANCH_NAMESPACE}/*/{MERGE_BRANCH_SEGMENT}/*",
        )
        if not res.ok:
            return
        for branch in res.stdout.splitlines():
            parts = branch.strip().split("/")
            if len(parts) < 4 or parts[1] == self._layout.run8:
                continue
            if (self._layout.project_dir / parts[1] / PRESERVE_MARKER).exists():
                continue
            removed = await self._git.run(root, "branch", "-D", branch.strip())
            logger.warning(
                "WorktreePool: önceki koşunun çözüm dalı silindi: %s (%s)",
                branch.strip(), "ok" if removed.ok else removed.tail(200),
            )

    # ── Madde başına ────────────────────────────────────────────────────

    async def switch_to_item_branch(self, slot: WorktreeSlot, item_id: str) -> str:
        """Slotu taban dalın o anki ucundan kesilen madde dalına geçir.

        Returns:
            Dalın kesildiği commit (sonradan "dalda commit var mı" sayımı için).

        Raises:
            WorktreeInfraError: git işlemlerinden biri başarısızsa.
        """
        branch = self._layout.branch_for(item_id)
        if await self._git.has_ref(self._layout.main_root, f"refs/heads/{branch}"):
            # Dal adı koşu + madde başına tekildir; var olması aynı maddenin iki
            # kez dağıtıldığı anlamına gelir — sessizce ezmek yerine yüksek sesle dur.
            logger.error("WorktreePool: %s zaten var — madde iki kez dağıtılmış olamaz", branch)
            raise WorktreeInfraError(f"w{slot.index}: {branch} zaten var (çift dağıtım?)")
        await self._git.run(slot.path, "reset", "--hard", "-q")
        await self._git.run(slot.path, "clean", "-fdq")
        res = await self._git.run(
            slot.path, "switch", "-q", "--no-guess", "-c", branch, self._layout.base_branch,
        )
        if not res.ok:
            raise WorktreeInfraError(f"w{slot.index}: dal açılamadı ({branch}): {res.tail(300)}")
        head = await self._git.run(slot.path, "rev-parse", "HEAD")
        if not head.ok:
            raise WorktreeInfraError(f"w{slot.index}: HEAD okunamadı: {head.tail(200)}")
        slot.item_id = item_id
        return head.stdout.strip()

    async def refresh(self, slot: WorktreeSlot, item_id: str) -> None:
        """`refresh` kancası (dal değişti → DB göçü, codegen …).

        Raises:
            WorktreeInfraError: kanca başarısızsa (madde altyapı hatası sayılır).
        """
        res = await self._hook.run(HookPhase.REFRESH, slot.path, slot.index, item_id)
        if not res.ok:
            raise WorktreeInfraError(f"w{slot.index}: refresh kancası {res.describe(300)}")

    async def commit_queue_leftovers(self, slot: WorktreeSlot, item_id: str) -> bool:
        """Ajanın commit'lemeden bıraktığı `.executor/queue/<ITEM>/` dosyalarını dala işle.

        Kod değişikliği olmayan maddelerde (ör. yalnız bir HALÜSİNASYON notu)
        ajan kuyruk dosyasını commit'lemeyi atlayabilir; worktree bırakılırken
        temizlenirse not kaybolurdu. Yalnızca kuyruk dizinine dokunulur ve
        yalnızca slot hâlâ madde dalındaysa.
        """
        branch = self._layout.branch_for(item_id)
        if await self._git.current_branch(slot.path) != branch:
            logger.warning(
                "WorktreePool: w%d artık %s dalında değil — kuyruk artıkları commit'lenmedi",
                slot.index, branch,
            )
            return False
        rel = str(QUEUE_RELDIR / item_id)
        status = await self._git.run(slot.path, "status", "--porcelain", "--", rel)
        if not status.ok or not status.stdout.strip():
            return False
        await self._git.run(slot.path, "add", "-A", "--", rel)
        res = await self._git.run(
            slot.path, "commit", "-q", "-m", f"chore(executor): {item_id} kuyruk dosyaları",
        )
        if not res.ok:
            logger.warning("WorktreePool: %s kuyruk artıkları commit'lenemedi: %s", item_id, res.tail())
        return res.ok

    def read_queue_file(self, slot: WorktreeSlot, item_id: str, name: str) -> str | None:
        """Slottaki `.executor/queue/<ITEM>/<name>` içeriği (yoksa None)."""
        path = slot.path / QUEUE_RELDIR / item_id / name
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None

    async def commit_count(self, fork: str, branch: str) -> int:
        """Dalın kesildiği commit'ten bu yana dalda kaç commit var (hata → -1)."""
        res = await self._git.run(self._layout.main_root, "rev-list", "--count", f"{fork}..{branch}")
        try:
            return int(res.stdout.strip()) if res.ok else -1
        except ValueError:
            return -1

    async def release(self, slot: WorktreeSlot) -> None:
        """Slotun süreçlerini öldür, slotu temizle ve dalı serbest bırak (detach) — dal silinebilir hale gelir."""
        await self._reaper.reap(slot.path)
        await self._git.run(slot.path, "reset", "--hard", "-q")
        await self._git.run(slot.path, "clean", "-fdq")
        await self._git.run(slot.path, "switch", "-q", "--detach")
        slot.item_id = None

    # ── Söküm ───────────────────────────────────────────────────────────

    async def preserve(self, reason: str) -> None:
        """EXEC-FORCE-CANCEL-1: ağaçları silmeden işaretle (sonraki koşu sökmesin, rapor görsün)."""
        import json as _json
        import time as _time

        run_dir = self._layout.run_dir
        if not run_dir.is_dir():
            return
        # Dosyalar korunur, süreçler korunmaz: korunan ağaçlar sonraki koşuların temizliğinin dışındadır.
        await self._reaper.reap(run_dir)
        paths = [*(slot.path for slot in self.slots), self._layout.merge_path]
        slots = [str(path) for path in paths if path.exists()]
        (run_dir / PRESERVE_MARKER).write_text(
            _json.dumps({"reason": reason, "at": _time.time(), "slots": slots}, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.warning("WorktreePool: %s — %d ağaç korundu (%s)", reason, len(slots), run_dir)

    async def teardown(self) -> None:
        """Koşunun açtığı her şeyi kaldır (her çıkış yolunda çağrılır; idempotent).

        Her slotta `teardown` kancası → `git worktree remove --force` → koşu
        dizini (`<run8>/`) tamamen silinir → `git worktree prune` → boş kalan
        `<project_id>/` ve `.exec-worktrees/` dizinleri silinir. Dallara
        dokunulmaz (birleşmiş dalları çağıran siler; birleşmemişler kalır). Önce koşu dizininde
        kalan süreçler öldürülür (kanca DB düşürürken açık bağlantı da kalmaz).
        """
        await self._reaper.reap(self._layout.run_dir)
        for slot in self.slots:
            if slot.path.exists():
                res = await self._hook.run(HookPhase.TEARDOWN, slot.path, slot.index)
                if not res.ok:
                    logger.warning("WorktreePool: teardown kancası w%d %s", slot.index, res.describe())
            if slot.created or slot.path.exists():
                await remove_worktree(self._git, self._layout.main_root, slot.path)
            slot.created = False
        if self._layout.run_dir.exists():
            shutil.rmtree(self._layout.run_dir, ignore_errors=True)
        await self._git.run(self._layout.main_root, "worktree", "prune")
        for directory in (self._layout.project_dir, self._layout.project_dir.parent):
            try:
                directory.rmdir()
            except OSError:
                break
