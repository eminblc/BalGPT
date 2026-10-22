"""BacklogExecutorAgent — BACKLOG item'larını Bridge üzerinden implement eder.

Her item için Bridge /query endpoint'ine implementation promptu gönderir.

İki yürütme yolu (EXEC-WT-1, Tasarım notu:
  * Eski yol — paralel = 1 (ya da kuru çalışma / git deposu olmayan proje /
    worktree dizini Bridge'in izinli kökleri dışında): tüm item'lar projenin
    ana checkout'unda, asyncio.Semaphore ile sınırlı eşzamanlılıkla koşar.
    Paralel = 1 davranışı bu değişiklikle HİÇ değişmedi.
  * Worktree modu — paralel > 1: her işçi slotu kendi git worktree'sinde,
    her item kendi dalında çalışır; temiz birleşmeyenler koşu sonunda tek bir
    birleştirme ajanı oturumuna kalır. Orkestrasyon `_worktree_run.py`'de.

Otomatik devam (EXEC-AUTO-CONTINUE-1, Tasarım notu: koşu bitince açık madde
kaldıysa aynı ayarlarla yeni koşu başlar; kaç kez devam edileceği başlatırken seçilir
(`auto_continue`; verilmezse — ve en çok — `BACKLOG_AUTO_CONTINUE_MAX`). Karar ve döngü
`_auto_continue.py`'de; burada yalnız `run()` içindeki tek çağrı noktası
(`_auto_continue_chain`) ve koşu gövdesine verilen `ChainRound` bağlamı vardır.

Bağlantı kopması (EXEC-NET-RESILIENCE-1): Bridge çağrısı geçici bir altyapı
hatasıyla dönünce koşu iptal olmaz, bağlantı dönene dek bekler ve hatayı alan
maddeyi yeniden dener (bütçe `BACKLOG_FAULT_WAIT_SECONDS`). Karar ve bekleme
`_fault_wait.py`'de; burada kapı koşu başına bir kez kurulur (`_create_fault_gate`)
ve üç Bridge çağrı yoluna (eski yol, worktree, birleştirme ajanı) verilir.

SRP: Yalnızca orchestration ve Bridge iletişimi — parse/güncelleme parser.py'de,
worktree/birleştirme/kuyruk/zincir/bekleme ayrıntıları kendi modüllerinde.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import uuid
from functools import partial
from pathlib import Path
from typing import NotRequired, TypedDict

import httpx

from ...config import get_settings
from ...store.repositories.project_repo import project_get
from ..orchestrator.core import AgentLifecycleManager
from ._auto_continue import STANDALONE_ROUND, AutoContinueChain, AutoContinueConfig, ChainRound
from ._auto_continue_report import ChainMessenger, RunSettingsLabel
from ._bridge_paths import BridgePathPolicy
from ._failures import (
    LIMIT_MESSAGE_RE,
    BridgeOutcome,
    FailureClassifier,
    FailureKind,
    FailureVerdict,
    RunAbort,
)
from ._fault_probe import build_connectivity_probe
from ._fault_wait import (
    NO_FAULT_WAIT,
    FaultGate,
    FaultGatePort,
    FaultWaitConfig,
    FaultWaitPolicy,
    WaitClock,
)
from ._fault_wait_report import FaultWaitMessenger
from ._quota_wait import QuotaWaitConfig, QuotaWaitPolicy
from ._sibling_views import sibling_view_sources
from ._git import GitClient
from ._orphans import (
    OrphanMode,
    OrphanReport,
    RecoveryCandidate,
    claim_recovery,
    orphan_mode_from_settings,
    orphan_summary_lines,
    plan_recovery,
    scan_orphans,
)
from ._progress import ProgressStore
from ._queue import CheckoutCommitter
from ._work_queue import (
    dedupe_items,
    order_by_predecessors,
    predecessor_done,
    required_predecessors,
)
from ._worktree_run import (
    ItemResult,
    ItemServices,
    WorktreePromptContext,
    WorktreeRun,
    WorktreeRunSummary,
    create_worktree_run,
    summary_lines,
)
from ._worktrees import (
    DEFAULT_MAX_SLOTS,
    QUEUE_RELDIR,
    ModeDecision,
    ModeKind,
    WorktreeLayout,
    WorktreeModeError,
    WorktreeModeSelector,
    WorktreeSetupError,
    slot_count,
)
from .parallel_policy import BACKLOG_MAX_PARALLEL, clamp_backlog_parallel
from .parser import BacklogItem, BacklogParser

logger = logging.getLogger(__name__)

# Bridge'in HTTP 200 + boş `answer` ile sahte tamamlama döndürmesini engellemek
# için minimum kabul edilebilir cevap uzunluğu. Claude Code gerçek iş yaptığında
# en azından bir özet cümle (>= ~40 karakter) döner; bunun altı sessiz exit kabul
# edilir ve item failed olarak işaretlenir.
_MIN_ANSWER_LEN = 40

# EXEC-TIMEOUT-1 → EXEC-TIMEOUT-2 (Tasarım notu: tek bir backlog item'ının
# Bridge üzerinde çalışabileceği azami süre artık ayardır
# (`BACKLOG_ITEM_TIMEOUT_SECONDS`, varsayılan 3 sa; eskiden sabit 60 dk). Koşu sonundaki
# birleştirme ajanı da aynı süreyi alır. httpx client timeout'u Bridge'e gönderilen
# timeout_ms + 60 sn — client Bridge'den önce kesmesin. Bridge `timeout_ms`'i
# CLAUDE_CODE_MAX_QUERY_TIMEOUT_MS'in üstündeyse KIRPMAZ, sessizce global
# CLAUDE_CODE_TIMEOUT_MS'e düşer; runner bu yüzden süreyi o tavana kendisi kırpar.
_DEFAULT_ITEM_TIMEOUT_SECONDS = 10800


def _item_timeout_seconds(settings: object) -> int:
    """Item başına Bridge süresi: ayar (yoksa 3 sa), Bridge'in /query tavanına kırpılmış."""
    raw = getattr(settings, "backlog_item_timeout_seconds", None)
    timeout = raw if isinstance(raw, int) and raw > 0 else _DEFAULT_ITEM_TIMEOUT_SECONDS
    cap_ms = getattr(settings, "claude_code_max_query_timeout_ms", None)
    if isinstance(cap_ms, int) and cap_ms > 0 and timeout * 1000 > cap_ms:
        logger.warning(
            "BacklogExecutorAgent: BACKLOG_ITEM_TIMEOUT_SECONDS=%d Bridge tavanını "
            "(CLAUDE_CODE_MAX_QUERY_TIMEOUT_MS=%d) aşıyor — %d sn kullanılacak",
            timeout, cap_ms, cap_ms // 1000,
        )
        timeout = cap_ms // 1000
    return timeout


# CONC-PROJ-1: Proje bazlı serialization. Eskiden tek process-wide asyncio.Lock
# vardı — bu, farklı projeler için başlatılan executor'ları da birbirinin
# ardına kuyruklu yordu (99-root çalışırken başka bir proje başlatılamıyordu).
# Artık her proje kendi Lock'unu alır: aynı projenin run()'ları hâlâ seri
# çalışır (aynı BACKLOG.md/progress dosyasına yazma race'i engellenir — bkz.
# "Tümü" dosya seçiminde menu.py'nin attığı ardışık POST'lar), ama farklı
# projelerin run()'ları birbirini beklemeden paralel ilerleyebilir.
_RUN_LOCKS: dict[str, asyncio.Lock] = {}


def _get_run_lock(project_id: str) -> asyncio.Lock:
    """Proje için asyncio.Lock döndürür; yoksa oluşturur.

    dict.setdefault + get, aralarında await olmadan çalıştığı için CPython
    GIL altında atomik — eşzamanlı coroutine'ler arasında race oluşmaz.
    """
    lock = _RUN_LOCKS.get(project_id)
    if lock is None:
        lock = asyncio.Lock()
        _RUN_LOCKS[project_id] = lock
    return lock


def _progress_file_path(project_id: str) -> Path:
    """Projeye özel ilerleme dosyasının yolunu döndürür.

    CONC-PROJ-1: Eskiden tek global data/backlog_progress.json vardı — iki
    proje paralel çalışınca aynı dosyaya yazıp birbirini eziyordu. project_id
    zaten DB'de slugify_project_name() ile üretilmiş dosya-sistemi-güvenli bir
    slug olduğu için doğrudan dosya adına gömülebilir.
    """
    data_dir = Path(__file__).parent.parent.parent.parent.parent / "data"
    return data_dir / f"backlog_progress_{project_id}.json"


def _resolve_model(model: str | None) -> str:
    """Alias'ı ("haiku"|"sonnet"|"sonnet5"|"sonnet55"|"opus"|"opus5"|"opus55"|"fable") tam model ID'sine çevir.

    Tek doğruluk kaynağı llm_factory.resolve_model_alias — alias listesi
    iki yerde ayrı ayrı bakım gerektirmez.
    """
    from ...adapters.llm.llm_factory import resolve_model_alias
    return resolve_model_alias(model)


# EXEC-LIMIT-GUARD-1: kota/limit duyurusu kalıpları `_failures.LIMIT_MESSAGE_RE`'de
# (EXEC-NET-RESILIENCE-1: aynı kalıplar Bridge'in 5xx hata metninde de aranır).
_LIMIT_MESSAGE_RE = LIMIT_MESSAGE_RE

# Gerçek bir iş özetinin içinde 'limit reached' geçme ihtimaline karşı yalnızca
# kısa yanıtlar taranır: kota duyuruları tek-iki satırlık kısa metinlerdir.
_LIMIT_MESSAGE_MAX_LEN = 400


def _looks_like_limit_message(answer: str) -> bool:
    """Yanıt, iş özeti değil bilinen bir kota/limit duyurusu gibi mi görünüyor?"""
    return len(answer) <= _LIMIT_MESSAGE_MAX_LEN and bool(_LIMIT_MESSAGE_RE.search(answer))


def _extract_status(answer: str) -> str:
    """Cevabın son boş olmayan satırındaki STATUS sözleşme değerini döndürür.

    Dönüş: "ok" | "failed" | "" (STATUS satırı yok/uyumsuz).
    Model satırı `**STATUS: ok**` gibi markdown ile sarabildiği için
    baş/son süsleme karakterleri toleranslı soyulur.
    """
    for line in reversed(answer.splitlines()):
        stripped = line.strip().strip("*_`").strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "STATUS: OK":
            return "ok"
        if upper == "STATUS: FAILED":
            return "failed"
        return ""
    return ""


class ExecutorResult(TypedDict):
    project_id: str
    prefix: str
    total: int
    completed: int
    failed: int
    skipped: int
    run_id: str
    # RCC-BACKLOG-FK-1: lifecycle'ın ürettiği `agent_runs.id`. `run_id` yalnızca
    # progress-dosyası UUID'sidir ve agent_runs'ta YOKTUR — remote_cc_jobs.run_id
    # (REFERENCES agent_runs(id)) sütununa yazılacak değer BUDUR.
    agent_run_id: str
    # EXEC-WT-1: yalnız worktree modunda dolu — koşu sonunda birleştirilemeyen
    # (dalı korunan, BACKLOG satırı "⚠️ birleştirilemedi" işaretli) maddelerin dalları.
    worktree_mode: NotRequired[bool]
    unmerged_branches: NotRequired[list[str]]
    # EXEC-ORPHAN-1: koşu başında görülen sahipsiz dal / takılı [~] özeti
    # (`OrphanReport.to_dict()`; kip `off` ya da tarama hatasında yok).
    orphans: NotRequired[dict]
    # EXEC-AUTO-CONTINUE-1: yalnız otomatik devam seçiliyken (> 0) dolu — zincir özeti
    # (`ChainSummary.to_dict()`: koşu sayısı, otomatik devam n/tavan, durma nedeni).
    # Zincirde sayaçlar (total/completed/failed/skipped) bütün koşuların toplamıdır;
    # `run_id` / `agent_run_id` son koşuya aittir.
    chain: NotRequired[dict]
    # Koşunun zincire bıraktığı iç rapor; zincir okuyup siler (çağırana dönmez).
    round_report: NotRequired[dict]
    # EXEC-CLOSING-1: koşuyu iptal eden altyapı arızasının nedeni ("" = yok); zincirde son koşununki.
    fault: NotRequired[str]
    # EXEC-CLOSING-1: koşu sonu kapanış raporu (`ClosingReport.to_dict()`; kapanış açık ve koşu temizse).
    closing: NotRequired[dict]


class BacklogExecutorAgent:
    """BACKLOG item'larını sırayla veya paralel olarak Bridge'e gönderir.

    DIP: settings ve repo bağımlılıkları factory/accessor üzerinden alınır;
    concrete sınıflara doğrudan bağımlılık yoktur.
    """

    async def run(
        self,
        project_id: str,
        prefix: str = "",
        max_items: int = 0,
        parallel: int = 2,
        dry_run: bool = False,
        model: str | None = None,
        backlog_path: str | None = None,
        effort: str | None = None,
        thinking: bool = False,
        auto_continue: int | None = None,
    ) -> ExecutorResult:
        """BACKLOG item'larını çalıştır.

        Args:
            project_id:   DB'deki proje ID'si.
            prefix:       Yalnızca bu prefix'li item'ları işle (boşsa tümü).
            max_items:    Tek çalışmada işlenecek maksimum item sayısı (0 = tümü).
            parallel:     Eşzamanlı Bridge istekleri (Semaphore büyüklüğü).
            dry_run:      True ise Bridge'e istek atmadan item'ları done olarak işaretle.
            model:        Opsiyonel model alias ("haiku" | "sonnet" | "sonnet5" | "sonnet55" | "opus" | "opus5" | "opus55" | "fable")
                          veya tam ad. Verilmezse Claude Code CLI varsayılan modeli kullanır.
            backlog_path: Belirli BACKLOG.md dosyasının tam yolu. None → proje kökündeki BACKLOG.md.
            effort:       Opsiyonel Claude Code CLI effort seviyesi
                          ("low" | "medium" | "high" | "xhigh" | "max").
                          "xhigh" yalnız modeli gerçekten uyguluyorsa anlamlıdır
                          (opus-5 / opus-4-7 / opus-4-8 / sonnet-5 / fable-5;
                          bkz. model_catalog.supports_xhigh_effort).
            thinking:     Extended Thinking on/off toggle. False (varsayılan) iken
                          effort seviyesi seçili olsa bile Bridge'e gönderilmez
                          (VS Code UX'iyle birebir aynı davranış).
            auto_continue: EXEC-AUTO-CONTINUE-1 — koşu bitince açık madde kaldıysa
                          aynı ayarlarla en çok kaç koşu daha başlasın (0–3; 0 = devam
                          yok). Başlatırken seçilir, zincir boyunca yeniden sorulmaz.
                          None (varsayılan) → `BACKLOG_AUTO_CONTINUE_MAX` ayarı; ayarı
                          aşan değer ayara çekilir. Kuru çalışma hiçbir zaman zincirlenmez.

        Returns:
            ExecutorResult — tamamlama istatistikleri (otomatik devam yapıldıysa
            zincirin toplamı + `chain` özeti).

        Raises:
            ValueError: Proje DB'de bulunamazsa.
            FileNotFoundError: Projede BACKLOG.md yoksa.
        """
        from ...guards.runtime_state import (
            clear_backlog_cancel,
            enter_backlog_run,
            exit_backlog_run,
            is_backlog_cancel_requested,
        )

        # Kuyruk sayacı + cancel-all-queued semantiği (proje bazlı, CONC-PROJ-1):
        #  - enter_backlog_run(project_id) True döndürdüyse bu run, BU PROJENİN
        #    kuyruğuna giren ilk run'dır → cancel flag'ini temizleyebilir (taze başlangıç).
        #  - False döndürdüyse aynı projenin kuyruğunda bekleyen başka run(lar) var;
        #    cancel state'ini miras alır → flag set ise hemen atlayacak.
        # EXEC-PARALLEL-CAP-1: hangi yüzeyden gelirse gelsin (menü, rcc, iç uç)
        # paralel [1, BACKLOG_MAX_PARALLEL] aralığında koşar — güvenlik tavanı.
        requested_parallel = parallel
        parallel = clamp_backlog_parallel(parallel)
        if parallel != requested_parallel:
            logger.warning(
                "BacklogExecutorAgent.run: paralel=%s tavan dışı — %d ile koşulacak (tavan %d)",
                requested_parallel, parallel, BACKLOG_MAX_PARALLEL,
            )

        is_first = enter_backlog_run(project_id)
        try:
            # Proje bazlı serialization: aynı proje için birden çok eşzamanlı
            # run() (örn. "Tümü" dosya seçimi aynı projede N paralel
            # BackgroundTask başlatır) burada kuyruğa girer — progress.json +
            # cancel race böylece elenir. Farklı bir projenin run()'ı ayrı bir
            # Lock kullandığı için bunu beklemez.
            async with _get_run_lock(project_id):
                if is_first:
                    clear_backlog_cancel(project_id)
                # Eğer bu run kuyrukta beklerken bir önceki run cancel
                # alıp flag'i set ettiyse, hiç başlamadan dön.
                if is_backlog_cancel_requested(project_id):
                    logger.info(
                        "BacklogExecutorAgent.run: %s — kuyrukta iken cancel "
                        "görüldü, run atlandı (backlog_path=%s).",
                        project_id, backlog_path or "BACKLOG.md",
                    )
                    return ExecutorResult(
                        project_id=project_id,
                        prefix=prefix,
                        total=0,
                        completed=0,
                        failed=0,
                        skipped=0,
                        run_id="",
                        agent_run_id="",
                    )
                # EXEC-AUTO-CONTINUE-1: tek çağrı noktası. Otomatik devam 0 iken
                # zincir `_run_locked`'ı bir kez, zincir bağlamı olmadan çağırır.
                result = await self._auto_continue_chain(
                    project_id, prefix, max_items, parallel, dry_run, model,
                    backlog_path, effort, thinking, auto_continue,
                ).run()
                # EXEC-CLOSING-1: zincir başına bir kez, proje kilidi hâlâ tutulurken.
                await self._close_run(project_id, result, dry_run, is_backlog_cancel_requested(project_id))
                return result
        finally:
            exit_backlog_run(project_id)

    # ── EXEC-CLOSING-1: koşu sonu kapanışı ───────────────────────────────

    async def _close_run(self, project_id: str, result: ExecutorResult, dry_run: bool, cancel_requested: bool) -> None:
        """Temiz bitişte ana klonu commit'le + ileri sar, kardeş depoları eşitle; asla koşuyu düşürmez."""
        from ._closing import ClosingConfig, create_run_closer, is_clean_finish

        try:
            settings = get_settings()
            # Ayarı taşımayan (eski / sahte) ayar nesnesinde kapanış kapalı sayılır.
            if not getattr(settings, "backlog_closing_enabled", False):
                return
            if not is_clean_finish(dict(result), dry_run=dry_run, cancel_requested=cancel_requested):
                return
            project = await project_get(project_id)
            cfg = ClosingConfig.from_project(project or {}, settings.resolved_projects_dir)
            if cfg is None:
                return
            report = await create_run_closer().close(
                cfg, label=(result.get("run_id") or "")[:8], project_name=(project or {}).get("name") or project_id,
            )
            result["closing"] = report.to_dict()
        except Exception:  # noqa: BLE001
            logger.exception("EXEC-CLOSING %s: kapanış adımı düştü — koşu sonucu etkilenmedi", project_id)

    # ── EXEC-AUTO-CONTINUE-1: otomatik devam ─────────────────────────────

    def _auto_continue_chain(
        self,
        project_id: str,
        prefix: str,
        max_items: int,
        parallel: int,
        dry_run: bool,
        model: str | None,
        backlog_path: str | None,
        effort: str | None,
        thinking: bool,
        auto_continue: int | None,
    ) -> AutoContinueChain:
        """Zinciri kur: her koşu AYNI başlangıç ayarlarıyla `_run_locked`'a gider.

        Ayarlar burada bir kez `partial`'a bağlanır; zincir yalnız koşu bağlamını
        (`ChainRound`) değiştirir — sonraki koşunun ayarı ilkinden sapamaz.
        """
        from ...guards.runtime_state import is_backlog_cancel_requested

        async def project_name() -> str:
            project = await project_get(project_id)
            return (project or {}).get("name") or project_id

        return AutoContinueChain(
            config=AutoContinueConfig.resolve(get_settings(), requested=auto_continue, dry_run=dry_run),
            run_round=partial(
                self._run_locked, project_id, prefix, max_items, parallel, dry_run, model,
                backlog_path, effort, thinking,
            ),
            open_item_ids=partial(self._open_item_ids, project_id, backlog_path, prefix, parallel),
            cancel_requested=partial(is_backlog_cancel_requested, project_id),
            reporter=ChainMessenger(
                progress_path=_progress_file_path(project_id),
                project_name=project_name,
                label=RunSettingsLabel(
                    parallel=parallel, model=model or "", effort=(effort or "") if thinking else "",
                    prefix=prefix, max_items=max_items,
                ),
            ),
        )

    @staticmethod
    def _resolve_backlog(project_root: str, backlog_path: str | None) -> Path:
        """Belirtilen dosya; yoksa proje kökündeki BACKLOG.md."""
        return Path(backlog_path) if backlog_path else Path(project_root) / "BACKLOG.md"

    @staticmethod
    def _select_items(
        parser: BacklogParser,
        backlog: Path,
        prefix: str,
        parallel: int,
        max_items: int = 0,
        exclude: frozenset[str] = frozenset(),
    ) -> list[BacklogItem]:
        """Koşunun işleyeceği maddeler — executor'ın TEK seçim kuralı.

        Hem koşu gövdesi hem otomatik devam kararı (koşu sonrası "açık madde var
        mı?") bu işlevi kullanır; ikinci bir seçim mantığı yoktur.

        Args:
            exclude: EXEC-AUTO-CONTINUE-1 — zincirde denenip bitmeyen maddeler;
                adet sınırından ÖNCE düşülür ki sınır taze maddelerle dolsun.
        """
        items = parser.get_pending_items(backlog, prefix)
        if exclude:
            items = [item for item in items if item["item_id"] not in exclude]
        if parallel > 1:
            # EXEC-WT-1: aynı ID iki satırda geçiyorsa paralel koşuda iki işçiye
            # dağıtılmasın — yalnız ilk satır (uyarıyla). Paralel = 1 değişmez.
            items = dedupe_items(items)
        # EXEC-DEP-PHRASE-1: aynı koşudaki öncül (⛔) bağımlısından önce gelsin.
        items = order_by_predecessors(items)
        if max_items and max_items > 0:
            items = items[:max_items]
        return items

    async def _open_item_ids(
        self, project_id: str, backlog_path: str | None, prefix: str, parallel: int,
    ) -> list[str]:
        """Koşu sonrası açık madde ID'leri (adet sınırı uygulanmadan).

        Dosya yoksa boş liste: BACKLOG.md dışındaki bir dosya tamamen bitince
        `backlog_dones/`'a taşınır — zincir için "madde kalmadı" demektir.
        """
        project = await project_get(project_id)
        if project is None:
            return []
        backlog = self._resolve_backlog(project["path"], backlog_path)
        if not backlog.exists():
            return []
        return [item["item_id"] for item in self._select_items(BacklogParser(), backlog, prefix, parallel)]

    async def _run_locked(
        self,
        project_id: str,
        prefix: str,
        max_items: int,
        parallel: int,
        dry_run: bool,
        model: str | None,
        backlog_path: str | None,
        effort: str | None,
        thinking: bool,
        chain: ChainRound = STANDALONE_ROUND,
    ) -> ExecutorResult:
        """Tek koşunun gövdesi — proje kilidi altında, zincirde koşu başına bir kez.

        Cancel flag'i artık run() tarafından (kuyruk semantiğine uygun şekilde)
        yönetiliyor; bu metot içeride flag'e dokunmaz, sadece okur.

        Args:
            chain: EXEC-AUTO-CONTINUE-1 — koşunun zincir bağlamı. Varsayılan
                `STANDALONE_ROUND` hiçbir şey dışlamaz/eklemez (özellikten önceki
                davranış); zincirde bitmeyen maddeler seçimden düşer ve kayıt,
                ilerleme dosyası, sonuç zincir bilgisini taşır.

        Raises:
            WorktreeModeError: EXEC-WT-1 — worktree modu koşuyu başlatamadı
                (kirli ana checkout, detached HEAD, setup kancası hatası …).
                Koşu kaydı 'failed' kapanır, progress dosyası ve Telegram
                bildirimi nedeni taşır; BACKLOG'daki item'lara dokunulmaz.
        """
        started_at = time.time()

        # 1. Proje kontrolü
        project = await project_get(project_id)
        if project is None:
            raise ValueError(f"Proje bulunamadı: {project_id!r}")

        project_root: str = project["path"]

        # 2. BACKLOG.md kontrolü — belirtilen yol varsa kullan, yoksa varsayılan
        resolved_backlog = self._resolve_backlog(project_root, backlog_path)
        if not resolved_backlog.exists():
            raise FileNotFoundError(
                f"BACKLOG.md bulunamadı: {resolved_backlog}"
            )

        run_id = str(uuid.uuid4())
        run_metadata = {
            "run_id":       run_id,
            "prefix":       prefix,
            "backlog_file": resolved_backlog.name,
            "model":        model or "",
            "effort":       effort or "",
            "thinking":     bool(thinking),
            "dry_run":      bool(dry_run),
            "parallel":     parallel,
            "max_items":    max_items,
            **chain.metadata(),
        }

        # 2a. EXEC-WT-1: worktree modu kararı — stranded reset'ten ÖNCE: ret
        # nedenlerinden biri "ana checkout temiz değil"dir ve reset BACKLOG.md'yi
        # değiştirebilir. Paralel = 1 bu adımı hiç çalıştırmaz (git'e bile gitmez).
        decision = await self._decide_mode(project_root, project_id, run_id, parallel, dry_run)
        if decision.kind is ModeKind.REFUSED:
            await self._record_refused_run(
                project, project_id, run_id, resolved_backlog, prefix, decision.reason,
                started_at, run_metadata,
            )
            raise WorktreeModeError(decision.reason)
        worktree_mode = decision.kind is ModeKind.WORKTREE

        # 2a'. EXEC-ORPHAN-1: önceki koşuların sahipsiz `exec/` dalları + takılı `[~]`
        # satırları — stranded reset'ten ÖNCE: reset işaretsiz `[~]`'ı `[ ]`'e çevirip
        # maddeyi yeniden dağıtırdı, dalındaki iş sahipsiz kalırdı. `recover` kipinde
        # adaylar burada `[~] ⏸` yapılır (ne reset'e ne dağıtıma girer).
        orphan_report, recovery = await self._scan_orphans(project_root, resolved_backlog, decision)

        # 2b. Önceki run'dan kalan in_progress orphan'ları pending'e geri çevir.
        # Çökme/iptal sonucu `- [~]` veya 🔄 prefix'li satırlar kalıyorsa,
        # `get_pending_items` onları görmüyordu (sadece `- [ ]` döndürüyor).
        # EXEC-WT-1: "⏸ birleştirme bekliyor" / "⚠️ birleştirilemedi" satırları hariç.
        try:
            BacklogParser().reset_stranded_items(resolved_backlog)
        except Exception as _reset_err:  # noqa: BLE001
            logger.warning(
                "BacklogExecutorAgent.run: stranded item recovery başarısız (%s) — %s",
                resolved_backlog.name, _reset_err,
            )

        # 3. Run kaydı oluştur
        lifecycle = AgentLifecycleManager()
        agent_run_id = await lifecycle.start_run(
            agent_type="backlog_executor",
            session_id=f"executor_{project_id}_{prefix or 'all'}",
            project_id=project_id,
            source="internal",
            # DASH-2: /backlog-history bu alanları okur; `run_id` progress-dosyası
            # UUID'sidir ve task_token_usage.run_id ile eşleşir (token toplamı).
            metadata={**run_metadata, "worktree_mode": worktree_mode},
        )
        await lifecycle.mark_running(agent_run_id)

        # 4. Pending item'ları al
        parser = BacklogParser()
        items = self._select_items(
            parser, resolved_backlog, prefix, parallel, max_items, chain.exclude,
        )

        # İlerleme takibi — projeye özel progress dosyasına yaz (status endpoint okur)
        # AUDIT-025: tüm yazımlar tek ProgressStore üzerinden (atomik + tek kilit).
        progress = ProgressStore(_progress_file_path(project_id), {
            "run_id":        run_id,
            "project_id":    project_id,
            "backlog_file":  resolved_backlog.name,
            "total_items":   len(items),
            "completed":     0,
            "failed":        0,
            # AUDIT-004: altyapı hatası nedeniyle hiç denenmeden atlanan item'lar.
            "skipped":       0,
            "started_at":    started_at,
            "status":        "running",
            # DASH-2: dashboard/durum ekranı için koşu parametreleri + canlı item listesi.
            "prefix":        prefix,
            "parallel":      parallel,
            "dry_run":       bool(dry_run),
            "model":         model or "",
            "in_progress":   [],
            # EXEC-WT-1: worktree modu açık mı; kapalıysa (paralel > 1 iken) nedeni.
            "worktree_mode": worktree_mode,
            "worktree_note": decision.reason,
            "orphans":       orphan_report.to_dict() if orphan_report is not None else None,
            # EXEC-AUTO-CONTINUE-1: zincirdeki sıra + biten koşuların toplamı.
            **chain.progress_fields(),
        })
        await progress.update()

        if not items and not recovery:
            await lifecycle.mark_completed(agent_run_id, output="0 item — işlenecek görev yok")
            logger.info(
                "BacklogExecutorAgent: %r için pending item bulunamadı (prefix=%r).",
                project_id, prefix,
            )
            # Progress dosyası 'running'de kalmasın — status endpoint'i sonsuza
            # dek koşuyor gösteriyordu (2026-08-16 my-project, prefix='STRUCT-').
            await progress.update(status="completed")
            if decision.layout is not None:
                # Stranded reset BACKLOG'u değiştirdiyse checkout temiz kalsın.
                await CheckoutCommitter(
                    GitClient(), decision.layout.main_root, resolved_backlog,
                ).commit_bookkeeping(f"chore(executor): {decision.layout.run8} koşusu backlog işaretleri")
            empty = ExecutorResult(
                project_id=project_id,
                prefix=prefix,
                total=0,
                completed=0,
                failed=0,
                skipped=0,
                run_id=run_id,
                agent_run_id=agent_run_id,
            )
            chain.stamp(empty, [])
            return empty

        # 5. Paralel çalıştır
        file_lock = asyncio.Lock()  # BACKLOG.md concurrent yazma koruması
        resolved_model = _resolve_model(model)
        # Effort whitelist — geçersiz/None → "" (Bridge body'ye eklenmez).
        # EXEC-EFFORT-XHIGH-2 (2026-09-12): "xhigh" eklendi. Bridge server.js
        # (VALID_EFFORTS), bridge_provider._VALID_EFFORTS, remote_cc/_tools.py ve
        # _chat_validation.py 2026-09-02'den beri xhigh'i kabul ediyordu; yalnız bu
        # satır eski set'te kalmıştı ve xhigh'i sessizce ""e düşürüyordu — yani
        # `backlog_run` çağrısı xhigh isterse effort HİÇ gönderilmiyordu.
        # Canlı doğrulama (CLI 2.1.258, 2026-09-12): `--model claude-opus-5
        # --effort xhigh` → $CLAUDE_EFFORT = "xhigh" (düşürme yok).
        resolved_effort = effort if effort in {"low", "medium", "high", "xhigh", "max"} else ""
        # Thinking off iken effort gönderilmez (VS Code UX'iyle birebir aynı)
        effective_effort = resolved_effort if thinking else ""
        # AUDIT-004: ilk altyapı hatasında set edilir; kuyrukta bekleyen item'lar
        # BACKLOG.md'ye hiç dokunmadan atlanır.
        abort = RunAbort()
        # EXEC-NET-RESILIENCE-1: geçici altyapı hatasında koşu iptal olmaz, bekler.
        fault_gate = self._create_fault_gate(project, project_id, progress, abort)
        wt_summary: WorktreeRunSummary | None = None
        unmerged = 0
        slots = parallel
        if decision.layout is not None:
            slots = self._worktree_slot_count(parallel, len(items))
            layout = dataclasses.replace(decision.layout, parallel=slots)
            wt_run = self._create_worktree_run(
                layout, project_id, resolved_backlog, file_lock, progress, abort,
                resolved_model, effective_effort, bool(thinking), fault_gate,
                sibling_sources=self._sibling_sources(project),
            )
            try:
                wt_summary = await self._drive_worktree_run(
                    wt_run, items, resolved_backlog, project_root, parser, abort, recovery,
                )
            except Exception as exc:
                reason = (
                    f"worktree kurulumu başarısız: {exc}"
                    if isinstance(exc, WorktreeSetupError)
                    else f"worktree koşusu beklenmedik hata: {type(exc).__name__}: {exc}"
                )
                logger.exception("BacklogExecutorAgent.run: %s — %s", project_id, reason)
                await progress.update(status="failed", error=reason, in_progress=[])
                await lifecycle.mark_failed(agent_run_id, error_msg=reason)
                await self._notify_worktree_refused(project, project_id, reason)
                raise WorktreeModeError(reason) from exc
            completed = wt_summary.count(ItemResult.DONE)
            failed = wt_summary.count(ItemResult.FAILED)
            unmerged = wt_summary.count(ItemResult.UNMERGED)
            skipped = len(items) - completed - failed - unmerged
        else:
            sem = asyncio.Semaphore(parallel)
            tasks = [
                self._execute_item(
                    item, resolved_backlog, project_root, sem, dry_run, file_lock,
                    progress, resolved_model,
                    effective_effort, bool(thinking), run_id, project_id, abort,
                    fault_gate,
                )
                for item in items
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # 6. Sonuçları say
            completed = sum(1 for r in results if r is True)
            failed = sum(1 for r in results if r is False or isinstance(r, Exception))
            skipped = len(items) - completed - failed
        # AUDIT-004: altyapı hatası koşuyu iptal ettiyse run 'failed' kapanır;
        # denenmemiş item'lar skipped'tır ve BACKLOG.md'de pending kalmıştır.
        aborted = abort.triggered

        # Progress.json'u kapanış durumuna göre güncelle
        _closing: dict = {
            "completed": completed,
            "failed":    failed,
            "skipped":   skipped,
            "status":    "failed" if aborted else "completed",
            # Kapanışta canlı liste temizlenir (CancelledError gibi bump'a
            # ulaşmayan yollarda bayat ID kalmasın).
            "in_progress": [],
        }
        if wt_summary is not None:
            _closing["phase"] = "done"
            _closing["unmerged"] = unmerged
        if aborted:
            _closing["error"] = abort.reason
        await progress.update(**_closing)

        summary = (
            f"completed={completed} failed={failed} skipped={skipped} total={len(items)}"
        )
        if wt_summary is not None:
            summary += f" unmerged={unmerged}"
            if wt_summary.recovered or wt_summary.handed_back:
                summary += (
                    f" orphan_recovered={len(wt_summary.recovered)}"
                    f" orphan_handed_back={len(wt_summary.handed_back)}"
                )
        if orphan_report is not None and not orphan_report.clean:
            summary += f" orphans={len(orphan_report.orphans)} stuck={len(orphan_report.stuck)}"
        if aborted:
            summary = f"aborted ({abort.reason}) — {summary}"
            await lifecycle.mark_failed(agent_run_id, error_msg=summary)
            logger.error("BacklogExecutorAgent.run: %s — %s", project_id, summary)
        else:
            await lifecycle.mark_completed(agent_run_id, output=summary)
            logger.info("BacklogExecutorAgent.run: %s — %s", project_id, summary)

        # BACKLOG.md dışındaki dosyalar tamamen bitince backlog_dones/ klasörüne taşı.
        # İptal edilmiş koşuda arşivleme yapılmaz — item'lar denenmedi.
        # (Worktree modunda arşiv `_drive_worktree_run` içinde, kapanış commit'inden önce.)
        if not aborted and wt_summary is None:
            self._maybe_archive_backlog(resolved_backlog, project_root, parser)

        # Kapanış bildirimi — tüm işler bittikten sonra tek seferde
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings
            from ...i18n import t

            lang     = "tr"
            owner    = settings.owner_id
            duration = max(1, int((time.time() - started_at) / 60))
            project_name = project.get("name") or project_id
            if aborted:
                text = t(
                    "backlog.run_aborted",
                    lang,
                    project=project_name,
                    reason=abort.reason,
                    completed=completed,
                    total=len(items),
                    skipped=skipped,
                    minutes=duration,
                )
            else:
                text = t(
                    "backlog.done_summary",
                    lang,
                    project=project_name,
                    completed=completed,
                    total=len(items),
                    failed=failed,
                    minutes=duration,
                )
            extra = summary_lines(t, lang, slots, parallel, decision.reason, wt_summary)
            extra += orphan_summary_lines(
                t, lang, orphan_report,
                wt_summary.recovered if wt_summary else [],
                wt_summary.handed_back if wt_summary else [],
            )
            if extra:
                text = text + "\n\n" + "\n".join(extra)
            await get_messenger().send_text(owner, text)
        except Exception as _notify_err:
            logger.warning("BacklogExecutorAgent: bildirim gönderilemedi: %s", _notify_err)

        result = ExecutorResult(
            project_id=project_id,
            prefix=prefix,
            total=len(items),
            completed=completed,
            failed=failed,
            skipped=skipped,
            run_id=run_id,
            agent_run_id=agent_run_id,
        )
        if wt_summary is not None:
            result["worktree_mode"] = True
            result["unmerged_branches"] = list(wt_summary.unmerged_branches)
        if orphan_report is not None:
            result["orphans"] = orphan_report.to_dict()
        # EXEC-AUTO-CONTINUE-1: zincir, dağıtılan maddeleri (bitmeyenleri ayırmak
        # için) ve altyapı arızasını (devam etmemek için) bu rapordan okur.
        result["fault"] = abort.reason if aborted else ""
        chain.stamp(result, [item["item_id"] for item in items], abort.reason if aborted else "")
        return result

    # ── EXEC-ORPHAN-1: sahipsiz dallar ───────────────────────────────────

    async def _scan_orphans(
        self, project_root: str, backlog: Path, decision: ModeDecision,
    ) -> tuple[OrphanReport | None, list[RecoveryCandidate]]:
        """Önceki koşuların sahipsiz dallarını tespit et; `recover` kipinde sahiplen.

        Kip `off` → (None, []). `report` (varsayılan) → yalnız rapor, hiçbir şeye
        dokunulmaz. `recover` → yalnız worktree modunda (birleştirme fazı orada)
        adaylar seçilip `[~] ⏸` işaretlenir. Hata koşuyu durdurmaz: (None, []).
        """
        mode = orphan_mode_from_settings(get_settings())
        if mode is OrphanMode.OFF:
            return None, []
        layout = decision.layout
        root = layout.main_root if layout is not None else Path(project_root)
        paths = [backlog]
        root_backlog = root / "BACKLOG.md"
        if root_backlog.is_file() and root_backlog.resolve() != backlog.resolve():
            paths.append(root_backlog)
        try:
            report = await scan_orphans(
                GitClient(), root, paths, mode=mode,
                base_ref=layout.base_branch if layout is not None else "HEAD",
            )
            recovery: list[RecoveryCandidate] = []
            if mode is OrphanMode.RECOVER and layout is not None:
                recovery = plan_recovery(report, backlog)
                claim_recovery(BacklogParser(), backlog, recovery)
        except Exception:  # noqa: BLE001 — tespit best-effort; koşuyu bozmasın
            logger.exception("BacklogExecutorAgent: sahipsiz dal taraması başarısız (%s)", root)
            return None, []
        if not report.clean:
            logger.warning(
                "BacklogExecutorAgent: %s — %d sahipsiz dal, %d takılı [~] (kip=%s): %s",
                root.name, len(report.orphans), len(report.stuck), mode.value,
                ", ".join(b.branch for b in report.orphans[:10]),
            )
        return report, recovery

    # ── EXEC-WT-1: worktree modu yardımcıları ────────────────────────────

    async def _decide_mode(
        self, project_root: str, project_id: str, run_id: str, parallel: int, dry_run: bool,
    ) -> ModeDecision:
        """Koşunun yürütme yolunu seç. Paralel = 1 / kuru çalışma → hızlı yol, git yok."""
        if parallel <= 1 or dry_run:
            return ModeDecision(ModeKind.LEGACY)
        selector = WorktreeModeSelector.from_settings(get_settings(), GitClient())
        try:
            decision = await selector.decide(project_root, project_id, run_id, parallel, dry_run)
        except Exception as exc:  # noqa: BLE001
            logger.exception("BacklogExecutorAgent: worktree modu kararı verilemedi")
            return ModeDecision(ModeKind.REFUSED, f"worktree modu kararı verilemedi: {exc}")
        if decision.kind is ModeKind.LEGACY and decision.reason:
            logger.warning(
                "BacklogExecutorAgent: %s — paralel=%d ama worktree modu kapalı: %s",
                project_id, parallel, decision.reason,
            )
        return decision

    @staticmethod
    def _worktree_slot_count(parallel: int, item_count: int) -> int:
        """Slot = min(paralel, madde sayısı, BACKLOG_WORKTREE_MAX_SLOTS)."""
        cap = getattr(get_settings(), "backlog_worktree_max_slots", 0)
        cap = cap if isinstance(cap, int) and cap > 0 else DEFAULT_MAX_SLOTS
        slots = slot_count(parallel, item_count, cap)
        if parallel > cap:
            logger.warning(
                "BacklogExecutorAgent: paralel=%d worktree slot tavanını (%d) aşıyor — %d slot açılacak",
                parallel, cap, slots,
            )
        return slots

    def _create_worktree_run(
        self,
        layout: WorktreeLayout,
        project_id: str,
        backlog: Path,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
        abort: RunAbort,
        model: str,
        effort: str,
        thinking: bool,
        fault_gate: FaultGatePort = NO_FAULT_WAIT,
        sibling_sources: tuple[Path, ...] = (),
    ) -> WorktreeRun:
        """Runner'ın yeteneklerini `ItemServices` olarak bağlayıp koşuyu kur."""
        from ...guards.runtime_state import is_backlog_cancel_requested

        services = ItemServices(
            build_prompt=lambda item, root, ctx: self._build_prompt(item, root, worktree=ctx),
            call_bridge=partial(self._call_bridge, model=model, effort=effort, thinking=thinking),
            handle_failure=self._handle_failure,
            record_token_usage=self._record_item_token_usage,
            announce_progress=self._announce_item_progress,
            cancel_requested=lambda: is_backlog_cancel_requested(project_id),
            fault_gate=fault_gate,
        )
        return create_worktree_run(
            layout=layout,
            git=GitClient(),
            services=services,
            backlog_path=backlog,
            file_lock=file_lock,
            progress=progress,
            abort=abort,
            sibling_sources=sibling_sources,
        )

    async def _drive_worktree_run(
        self,
        wt_run: WorktreeRun,
        items: list[BacklogItem],
        backlog: Path,
        project_root: str,
        parser: BacklogParser,
        abort: RunAbort,
        recovery: list[RecoveryCandidate] | None = None,
    ) -> WorktreeRunSummary:
        """recover → setup → execute → (arşiv) ; söküm + kapanış commit'i HER çıkış yolunda.

        EXEC-ORPHAN-1: sahiplenilen dallar maddeler dağıtılmadan önce birleştirilir;
        dağıtılacak madde yoksa worktree hiç kurulmaz (birleştirme ana checkout'ta).

        owner'in kuralı: koşu nasıl biterse bitsin (başarı, hata, iptal, istisna)
        geride worktree dizini kalmaz; yalnız birleştirilemeyen madde dalları kalır.
        """
        archived: tuple[Path, ...] = ()
        try:
            await wt_run.recover(recovery or [])
            if items:
                await wt_run.setup()
            summary = await wt_run.execute(items)
            if not abort.triggered:
                dest = self._maybe_archive_backlog(backlog, project_root, parser)
                if dest is not None:
                    archived = (backlog, dest)
            return summary
        finally:
            await wt_run.teardown()
            await wt_run.finalize_checkout(archived)

    async def _record_refused_run(
        self,
        project: dict,
        project_id: str,
        run_id: str,
        backlog: Path,
        prefix: str,
        reason: str,
        started_at: float,
        metadata: dict,
    ) -> None:
        """Worktree modu koşuyu başlatmadı — kayıt + progress + bildirim (item'lara dokunmadan)."""
        lifecycle = AgentLifecycleManager()
        agent_run_id = await lifecycle.start_run(
            agent_type="backlog_executor",
            session_id=f"executor_{project_id}_{prefix or 'all'}",
            project_id=project_id,
            source="internal",
            metadata={**metadata, "worktree_mode": True},
        )
        await lifecycle.mark_failed(agent_run_id, error_msg=f"worktree modu: {reason}")
        await ProgressStore(_progress_file_path(project_id), {
            "run_id":        run_id,
            "project_id":    project_id,
            "backlog_file":  backlog.name,
            "total_items":   0,
            "completed":     0,
            "failed":        0,
            "skipped":       0,
            "started_at":    started_at,
            "status":        "failed",
            "error":         reason,
            "prefix":        prefix,
            "parallel":      metadata.get("parallel", 0),
            "in_progress":   [],
            "worktree_mode": True,
        }).update()
        logger.error("BacklogExecutorAgent.run: %s — worktree modu reddetti: %s", project_id, reason)
        await self._notify_worktree_refused(project, project_id, reason)

    async def _notify_worktree_refused(self, project: dict, project_id: str, reason: str) -> None:
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings
            from ...i18n import t

            text = t(
                "backlog.worktree_refused", "tr",
                project=project.get("name") or project_id,
                reason=reason.replace("`", "'"),
            )
            await get_messenger().send_text(settings.owner_id, text)
        except Exception as _notify_err:  # noqa: BLE001
            logger.warning("BacklogExecutorAgent: worktree ret bildirimi gönderilemedi: %s", _notify_err)

    async def _execute_item(
        self,
        item: BacklogItem,
        backlog_path: Path,
        project_root: str,
        sem: asyncio.Semaphore,
        dry_run: bool,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
        model: str = "",
        effort: str = "",
        thinking: bool = False,
        run_id: str = "",
        project_id: str = "",
        abort: RunAbort | None = None,
        fault_gate: FaultGatePort = NO_FAULT_WAIT,
    ) -> bool | None:
        """Tek bir BACKLOG item'ını işle.

        Args:
            item:          İşlenecek BacklogItem.
            backlog_path:  BACKLOG.md dosyasının Path'i.
            project_root:  Proje kök dizini.
            sem:           Eşzamanlılık sınırlayıcı Semaphore.
            dry_run:       True ise Bridge çağrısı yapılmadan done olarak işaretlenir.
            file_lock:     BACKLOG.md dosyasına eşzamanlı yazma koruması için Lock.
            progress:      Paylaşılan ProgressStore (run() tarafından oluşturulur).
            model:         Bridge'e gönderilecek Claude Code CLI model ID'si (alias çözülmüş).
                           Boş string → Bridge default'unu kullanır.
            project_id:    CONC-PROJ-1 — proje bazlı cancel flag kontrolü için.
            abort:         AUDIT-004 — koşu düzeyinde iptal bayrağı. Set ise item
                           hiç denenmeden atlanır; altyapı hatasında bu item set eder.
            fault_gate:    EXEC-NET-RESILIENCE-1 — bağlantı bekleme kapısı. Koşu
                           beklerken yeni madde başlamaz; geçici altyapı hatasında
                           madde bağlantı dönünce yeniden denenir (sayaca yazılmaz).

        Returns:
            True → başarı, False → item hatası, None → iptal/altyapı hatası
            nedeniyle atlandı (failed sayılmaz; BACKLOG satırı pending kalır).
        """
        abort = abort if abort is not None else RunAbort()
        async with sem:
            from ...guards.runtime_state import is_backlog_cancel_requested
            await fault_gate.wait_until_open()
            if is_backlog_cancel_requested(project_id):
                logger.info(
                    "BacklogExecutorAgent._execute_item: %s — iptal nedeniyle atlandı",
                    item["item_id"],
                )
                return None

            # AUDIT-004: Önceki bir item altyapı hatası aldıysa (kota bitti,
            # Bridge düştü, OAuth bozuk) bu item'ı denemenin anlamı yok —
            # denenirse sayacı boşuna artar ve [!] kilidine yaklaşır.
            if abort.triggered:
                logger.info(
                    "BacklogExecutorAgent._execute_item: %s — koşu iptali (%s) "
                    "nedeniyle atlandı, item'a dokunulmadı.",
                    item["item_id"], abort.reason,
                )
                return None

            # EXEC-DEP-PHRASE-1: worktree dışı yolda da öncülü (⛔) bitmemiş madde
            # denenmez — denenirse öncülü bulamayıp sayacı boşuna artırır.
            waiting_for = [
                pred
                for pred in required_predecessors(item["text"], item["item_id"])
                if not predecessor_done(backlog_path, pred)
            ]
            if waiting_for:
                logger.info(
                    "BacklogExecutorAgent._execute_item: %s — öncül bitmedi (%s), "
                    "bu koşuda atlandı, item'a dokunulmadı.",
                    item["item_id"], ", ".join(waiting_for),
                )
                return None

            parser = BacklogParser()
            async with file_lock:
                parser.mark_in_progress(backlog_path, item["item_id"])
            await progress.item_started(item["item_id"])

            if dry_run:
                async with file_lock:
                    parser.mark_done(backlog_path, item["item_id"])
                await progress.bump("completed", finished_item=item["item_id"])
                logger.info(
                    "BacklogExecutorAgent._execute_item: %s dry_run ile done.",
                    item["item_id"],
                )
                return True

            try:
                prompt = self._build_prompt(item, project_root)
                # EXEC-NET-RESILIENCE-1: geçici altyapı hatasında kapı bekler ve
                # çağrıyı yeniden yapar; diğer her hata eskisi gibi aşağıya düşer.
                outcome = await fault_gate.guard(item["item_id"], partial(
                    self._call_bridge,
                    item["item_id"], prompt,
                    session_id=f"executor_{item['item_id']}",
                    project_path=project_root,
                    model=model, effort=effort, thinking=thinking,
                ))
                if not outcome.ok:
                    return await self._handle_failure(
                        outcome.verdict, item, backlog_path, parser, file_lock,
                        progress, abort,
                    )

                async with file_lock:
                    parser.mark_done(backlog_path, item["item_id"])
                await progress.bump("completed", finished_item=item["item_id"])
                logger.info(
                    "BacklogExecutorAgent._execute_item: %s tamamlandı "
                    "(answer_len=%d, status_ok=%s).",
                    item["item_id"], len(outcome.answer), outcome.status_ok,
                )
                await self._announce_item_progress(item, progress)
                # TOKEN-PER-ITEM-1: Bridge'den dönen usage verisini kaydet
                await self._record_item_token_usage(item["item_id"], run_id, outcome.payload or {})
                return True

            except Exception as exc:  # noqa: BLE001
                # AUDIT-004: onun dışındaki (işaretleme vb.) istisnalar item hatası sayılır.
                verdict = FailureClassifier().classify_exception(exc)
                logger.exception(
                    "BacklogExecutorAgent._execute_item: %s için istisna (%s hatası) — %s",
                    item["item_id"], verdict.kind.value, exc,
                )
                return await self._handle_failure(
                    verdict, item, backlog_path, parser, file_lock,
                    progress, abort,
                )

    async def _call_bridge(
        self,
        item_id: str,
        prompt: str,
        *,
        session_id: str,
        project_path: str,
        model: str = "",
        effort: str = "",
        thinking: bool = False,
        timeout_s: float | None = None,
    ) -> BridgeOutcome:
        """Bridge `/query`'ye tek istek at ve sonucu sınıflandır (hiç istisna fırlatmaz).

        EXEC-WT-1: eskiden `_execute_item`'ın gövdesiydi; worktree modu ve koşu
        sonundaki birleştirme ajanı aynı çağrıyı kullandığı için ayrıldı. Hata
        sınıflandırması (AUDIT-004) ve sahte-tamamlama korumaları birebir aynı.

        Args:
            project_path: Bridge'in cwd'si. Yalnızca Bridge'in izinli kökleri
                (ROOT_DIR, ayarlıysa PROJECTS_DIR) altındaysa gönderilir —
                aksi halde Bridge 400 döner (`BridgePathPolicy`).
            timeout_s:    None → `BACKLOG_ITEM_TIMEOUT_SECONDS` (Bridge tavanına kırpılmış).
        """
        try:
            settings = get_settings()
            if timeout_s is None:
                timeout_s = _item_timeout_seconds(settings)
            url = f"{settings.claude_bridge_url}/query"
            headers = {
                "X-Api-Key": settings.api_key.get_secret_value(),
                "Content-Type": "application/json",
            }
            body: dict = {
                "session_id": session_id,
                "message": prompt,
                "init_prompt": "",
                "silent": True,
                # PERF-INIT-1: Bridge'in 15KB'lık agentIntro init prompt'unu atla —
                # executor prompt'u zaten dosya bağlamını + kuralları kendi sağlıyor.
                "bare": True,
                # EXEC-TIMEOUT-2: Bridge'in global varsayılanı yerine executor'ın
                # ayarlı süresi (BACKLOG_ITEM_TIMEOUT_SECONDS) kullanılsın.
                "timeout_ms": int(timeout_s * 1000),
            }
            if model:
                body["model"] = model
            # Effort + thinking iki bağımsız ayar: thinking off iken Bridge'e
            # effort gönderilmez (run() içinde effective_effort=""ye düşürüldü).
            if effort and thinking:
                body["effort"] = effort
                body["thinking"] = True
            # Bridge allowedRoots dışındaki yollar gönderilmez; Bridge o durumda
            # active_context.json üzerinden active_root_project.path'i kullanır.
            # EXEC-WT-1: izinli kökler artık PROJECTS_DIR'i de kapsar (Bridge ile aynı).
            bridge_path = BridgePathPolicy.from_settings(settings).bridge_path(project_path)
            if bridge_path:
                body["project_path"] = bridge_path
            # +60s buffer: Bridge'in kendi timeout_ms süresi dolup temiz bir hata
            # dönmesine fırsat ver; client bundan önce kesmesin.
            async with httpx.AsyncClient(timeout=timeout_s + 60.0) as client:
                response = await client.post(url, json=body, headers=headers)

            if response.status_code != 200:
                # AUDIT-004: 401/5xx gibi altyapı kodları item'ın suçu değil.
                # EXEC-NET-RESILIENCE-1: Bridge hata metnini gövdede taşır; 5xx'in
                # nedeni (kota / kimlik / süre aşımı / ayırt edilemeyen) ondan okunur.
                detail = self._error_detail(response)
                verdict = FailureClassifier().classify_http_status(response.status_code, detail)
                logger.error(
                    "BacklogExecutorAgent._call_bridge: %s — HTTP %d (%s hatası, neden=%s) %s",
                    item_id, response.status_code, verdict.kind.value, verdict.cause.value,
                    detail[:200],
                )
                return BridgeOutcome.failed(verdict)

            # HTTP 200 yeterli değil: Bridge, Claude Code CLI exit code 0 ile
            # boş cevap verirse de 200 döner (server.js:988). Sahte tamamlamayı
            # önlemek için response body'sini doğrula.
            try:
                payload = response.json()
            except Exception as parse_err:  # noqa: BLE001
                logger.error(
                    "BacklogExecutorAgent._call_bridge: %s — JSON parse hatası: %s",
                    item_id, parse_err,
                )
                return BridgeOutcome.failed(
                    FailureVerdict(FailureKind.ITEM, f"JSON parse: {parse_err}"),
                )

            answer = (payload.get("answer") or "").strip()
            cancelled = bool(payload.get("cancelled"))
            # EXEC-PROMPT-001: Prompt sözleşmesi modelden son satırda
            # `STATUS: ok` veya `STATUS: failed` ister. Bu satır mevcutsa
            # mekanik olarak okunur; yoksa eski davranış (uzunluk eşiği)
            # geriye-uyumluluk için korunur. Açık `STATUS: ok` varken kısa
            # ama geçerli bir özet uzunluk eşiğine takılmaz.
            status = _extract_status(answer)
            status_failed = status == "failed"
            status_ok = status == "ok"
            # EXEC-LIMIT-GUARD-1: STATUS: ok yokken yanıt bilinen bir kota
            # duyurusuysa "done" sayma — uzunluk eşiğini geçse bile failed.
            limit_hit = not status_ok and _looks_like_limit_message(answer)
            if cancelled or status_failed or limit_hit or (
                not status_ok and len(answer) < _MIN_ANSWER_LEN
            ):
                logger.error(
                    "BacklogExecutorAgent._call_bridge: %s — Bridge boş/eksik yanıt, "
                    "STATUS: failed veya kota/limit mesajı döndü (cancelled=%s, "
                    "answer_len=%d, status_failed=%s, limit_hit=%s). "
                    "Sahte tamamlama önlendi.",
                    item_id, cancelled, len(answer), status_failed, limit_hit,
                )
                # AUDIT-004: kota/limit duyurusu koşu düzeyinde bir hatadır —
                # item'ın sayacına yazılırsa kota bitmiş bir koşuda sırayla
                # tüm item'lar [!] kilidine düşer. Diğerleri (STATUS: failed,
                # boş/iptal yanıt) gerçek item hatasıdır.
                verdict = (
                    FailureClassifier().classify_limit_message(answer[-300:])
                    if limit_hit
                    else FailureVerdict(
                        FailureKind.ITEM,
                        f"cancelled={cancelled} status_failed={status_failed} "
                        f"answer_len={len(answer)}",
                    )
                )
                return BridgeOutcome.failed(verdict, payload)

            return BridgeOutcome(payload=payload, answer=answer, status_ok=status_ok)

        except Exception as exc:  # noqa: BLE001
            # AUDIT-004: Bridge'e hiç ulaşılamaması (ConnectError vb.) koşu
            # hatasıdır; onun dışındaki istisnalar item hatası sayılır.
            verdict = FailureClassifier().classify_exception(exc)
            logger.exception(
                "BacklogExecutorAgent._call_bridge: %s için istisna (%s hatası) — %s",
                item_id, verdict.kind.value, exc,
            )
            return BridgeOutcome.failed(verdict)

    @staticmethod
    def _error_detail(response: object) -> str:
        """Bridge hata yanıtının `error` metni + CLI'nin son sözü (`cli_tail`, EXEC-LIMIT-DETECT-002).

        Kota dolunca CLI token harcamadan kısa bir limit iletisiyle çıkar; Bridge bunu
        `502 empty_cli_response` + `cli_tail` olarak döner. Neden (kota mı?) ve sıfırlanma
        saati bu metinden okunur. Yoksa / okunamazsa boş.
        """
        try:
            body = response.json()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 — gövde JSON değil
            return ""
        if not isinstance(body, dict):
            return ""
        parts = [body.get("error"), body.get("cli_tail")]
        return " · ".join(part for part in parts if isinstance(part, str) and part)

    def _create_fault_gate(
        self, project: dict, project_id: str, progress: ProgressStore, abort: RunAbort,
    ) -> FaultGatePort:
        """EXEC-NET-RESILIENCE-1: koşunun bağlantı bekleme kapısını kur.

        `BACKLOG_FAULT_WAIT_SECONDS=0` → boş kapı (`NO_FAULT_WAIT`): hiçbir şey
        yoklanmaz, davranış özellikten öncekiyle aynıdır.
        """
        from ...guards.runtime_state import is_backlog_cancel_requested

        settings = get_settings()
        config = FaultWaitConfig.from_settings(settings)
        # EXEC-LIMIT-DETECT-002: kota beklemesi bağlantı beklemesinden bağımsız açılır.
        quota = QuotaWaitConfig.from_settings(settings)
        if not config.enabled and not quota.enabled:
            return NO_FAULT_WAIT
        return FaultGate(
            policy=FaultWaitPolicy(config),
            probe=build_connectivity_probe(settings),
            abort=abort,
            cancel_requested=partial(is_backlog_cancel_requested, project_id),
            reporter=FaultWaitMessenger(
                progress=progress, project=project.get("name") or project_id,
            ),
            clock=WaitClock(),
            quota_policy=QuotaWaitPolicy(quota),
        )

    async def _handle_failure(
        self,
        verdict: FailureVerdict,
        item: BacklogItem,
        backlog_path: Path,
        parser: BacklogParser,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
        abort: RunAbort,
    ) -> bool | None:
        """AUDIT-004: Sınıflandırılmış hatayı doğru yola yönlendir.

        Returns:
            False → item hatası (sayaç arttı, ``failed`` sayılır).
            None  → koşu hatası (item'a dokunulmadı, ``skipped`` sayılır).
        """
        if verdict.aborts_run:
            await self._record_run_failure(
                verdict, item, backlog_path, parser, file_lock,
                progress, abort,
            )
            return None
        await self._record_failure(
            item, backlog_path, parser, file_lock, progress,
        )
        return False

    async def _record_run_failure(
        self,
        verdict: FailureVerdict,
        item: BacklogItem,
        backlog_path: Path,
        parser: BacklogParser,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
        abort: RunAbort,
    ) -> None:
        """AUDIT-004: Altyapı hatası — item'ı sayaca yazmadan pending'e geri al.

        Item'ın retry sayacı ARTIRILMAZ: hata item'la ilgili değildir, bu yüzden
        item'ı ``[!]`` kilidine yaklaştırmak yanlış olur (OAuth bozukken tek
        koşuda birden çok item'ın kalıcı kilitlenmesine yol açıyordu). Koşu
        iptal bayrağı set edilir → kalan item'lar hiç denenmeden atlanır.
        """
        abort.trigger(verdict.reason)
        async with file_lock:
            parser.revert_to_pending(backlog_path, item["item_id"])
        await progress.bump("skipped", finished_item=item["item_id"], error=verdict.reason)
        logger.error(
            "BacklogExecutorAgent._record_run_failure: %s — altyapı hatası (%s); "
            "item sayacına yazılmadı, koşu iptal ediliyor.",
            item["item_id"], verdict.reason,
        )

    async def _record_failure(
        self,
        item: BacklogItem,
        backlog_path: Path,
        parser: BacklogParser,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
    ) -> None:
        """Item'ı failed olarak işaretle ve progress.json'ı güncelle.

        SRP: Hata yolu üç ayrı şube tarafından kullanılıyordu (HTTP error,
        boş yanıt doğrulaması, exception). Tek helper hâline alındı.
        """
        async with file_lock:
            parser.mark_failed(backlog_path, item["item_id"])
        await progress.bump("failed", finished_item=item["item_id"])
        await self._announce_item_progress(item, progress)

    async def _announce_item_progress(self, item: BacklogItem, progress: ProgressStore) -> None:
        """RVOICE-13: sesli oturuma ara ilerleme bildirimi gönderir (best-effort).

        `VoiceAnnouncer.announce_progress()` pasif modda veya aktif sesli WS
        soketi yokken zaten no-op'tur; burada sadece metni hazırlayıp iletiyoruz.
        Hata durumunda ana yürütme akışını asla bloklamaz/başarısız kılmaz.
        """
        try:
            from ...features.voice.announcer import get_voice_announcer
            from ...i18n import t
            snapshot = progress.snapshot()
            completed = snapshot.get("completed", 0) + snapshot.get("failed", 0)
            total = snapshot.get("total_items", 0)
            text = t(
                "voice.item_progress",
                "tr",
                item=item["item_id"],
                completed=completed,
                total=total,
            )
            await get_voice_announcer().announce_progress(text)
        except Exception as exc:
            logger.debug("BacklogExecutorAgent: sesli ilerleme bildirimi başarısız: %s", exc)

    async def _record_item_token_usage(
        self,
        item_id: str,
        run_id: str,
        payload: dict,
    ) -> None:
        """Bridge yanıtından usage verisini okuyarak task_token_usage tablosuna yazar.

        TOKEN-PER-ITEM-1: hata durumunda sessizce atlar — token kaydı kritik değil.
        """
        usage = payload.get("usage") or {}
        input_tokens: int = usage.get("input_tokens", 0)
        if input_tokens <= 0:
            return  # usage bilgisi yok — eski Bridge sürümü veya dry-run

        try:
            from ...store.repositories import token_stat_repo
            model_id: str = payload.get("model_id") or "(unknown)"
            await token_stat_repo.record_task_usage(
                task_id=item_id,
                task_type="backlog_item",
                run_id=run_id or None,
                model_id=model_id,
                model_name=model_id,
                backend="bridge",
                input_tokens=input_tokens,
                output_tokens=usage.get("output_tokens", 0),
                cache_read=usage.get("cache_read_input_tokens", 0),
                cache_write=usage.get("cache_creation_input_tokens", 0),
            )
        except Exception as _te:
            logger.warning(
                "BacklogExecutorAgent: per-item token kaydı başarısız (%s): %s",
                item_id, _te,
            )

    def _maybe_archive_backlog(
        self,
        backlog_file: Path,
        project_root: str,
        parser: BacklogParser,
    ) -> Path | None:
        """BACKLOG.md dışındaki dosyayı, hiç pending item kalmadıysa backlog_dones/ klasörüne taşır.

        Koşullar:
          - Dosya adı tam olarak "BACKLOG.md" değil (proje ana backlog'u korunur).
          - Dosyada hâlâ `- [ ]` pending item yok (tamamlanmış ya da başarısız olmuş).

        Returns:
            Taşındıysa hedef yol (EXEC-WT-1: worktree modu kapanış commit'ine
            katar), aksi halde None.
        """
        if backlog_file.name == "BACKLOG.md":
            return None

        remaining = parser.get_pending_items(backlog_file, prefix="")
        if remaining:
            logger.debug(
                "_maybe_archive_backlog: %s içinde %d pending item kaldı — taşınmıyor",
                backlog_file.name, len(remaining),
            )
            return None

        done_dir = Path(project_root) / "backlog_dones"
        try:
            done_dir.mkdir(parents=True, exist_ok=True)
            dest = done_dir / backlog_file.name
            # Aynı isimli dosya zaten varsa üzerine yaz
            backlog_file.rename(dest)
            logger.info(
                "_maybe_archive_backlog: %s → backlog_dones/%s",
                backlog_file.name, backlog_file.name,
            )
            return dest
        except Exception as _err:
            logger.warning(
                "_maybe_archive_backlog: taşıma başarısız %s — %s",
                backlog_file.name, _err,
            )
            return None

    def _build_prompt(
        self,
        item: BacklogItem,
        project_root: str,
        worktree: WorktreePromptContext | None = None,
    ) -> str:
        """Bridge'e gönderilecek implementation promptunu oluştur.

        Args:
            item:         Implement edilecek BacklogItem.
            project_root: Proje kök dizini (context için). Worktree modunda
                          maddenin worktree'si — git kuralları oraya bağlanır.
            worktree:     EXEC-WT-1 — verilirse worktree modu kuralları eklenir
                          ve ajanın notları ortak dosya yerine madde kuyruğuna gider.

        Returns:
            Prompt metni.
        """
        if worktree is None:
            comments_path = str(Path(project_root) / "EXECUTORS_COMMENTS.md")
        else:
            comments_path = str(Path(project_root) / QUEUE_RELDIR / item["item_id"] / "comments.md")
        return (
            f"Proje: `{project_root}`\n\n"
            f"Görev:\n{item['text']}\n\n"
            f"Kurallar:\n"
            f"- Projenin CLAUDE.md kurallarına eksiksiz uy (kalite, mimari, test ve doküman "
            f"kuralları dahil); görevi tam bitir.\n"
            f"- İş bitiminde 1–3 cümlelik ANLAMLI özet yaz: ne değiştirdiğini, hangi dosyaları "
            f"etkilediğini ya da yapılamadıysa nedenini (engel, eksik bilgi, halüsinasyon) net "
            f"açıkla. \"yapıldı.\" / \"yapılamadı.\" gibi tek kelimelik cevaplar YASAK — "
            f"yanıtın < 40 karakter ise executor item'ı failed kabul eder.\n"
            f"- Mesajın SON SATIRI mutlaka `STATUS: ok` veya `STATUS: failed` olmalı "
            f"(büyük harfli, başka karakter yok). Executor bu satıra göre item'ı done/failed "
            f"olarak işaretler; satır eksikse uzunluk eşiğine düşer.\n"
            f"- Tüm git komutları `git -C \"{project_root}\" ...` formatında — başka dizinde git ÇALIŞTIRMA, başka repo'ya dokunma.\n"
            f"- `git -C \"{project_root}\" status --porcelain` boşsa (hiç değişiklik yok) commit ATMA, durumu raporla ve bitir.\n"
            f"- `git -C \"{project_root}\" remote` boşsa commit ATMA; doluysa Conventional Commit mesajıyla (`feat:`/`fix:`/`refactor:`/`chore:`) commit at.\n"
            f"- `git push` YAPMA (kullanıcı ayrıca isterse yapılır).\n"
            f"{self._test_parallelism_rule()}"
            f"{self._worktree_prompt_rules(item, worktree)}"
            f"- Kullanıcıya soru sormana veya görevi atlaman gerektiğinde (belirsizlik, eksik bilgi, "
            f"kullanıcı kararı gerektiren durum, risk vs.) DURMA ve SORU SORMA. "
            f"Bunun yerine `{comments_path}` dosyasına şu formatta bir madde EKLE "
            f"(dosya yoksa oluştur, varsa mevcut içeriğe append et — üzerine YAZMA):\n"
            f"  `- [{item['item_id']}] <yorumun veya sorun>`\n"
            f"  Ardından görevi mümkün olduğunca tamamlamaya çalış; tamamen blokluysa bitir.\n\n"
            f"**Önemli not:** Bu görev Claude Code tarafından otomatik oluşturulmuştur; "
            f"halüsinasyon (var olmayan dosya/satır/sembol) içerebilir. "
            f"Eğer görev bir halüsinasyon ise (dosya yok, satır numarası tutmuyor, sorun gerçekte mevcut değil vb.) "
            f"`{comments_path}` dosyasına şu formatta bir madde EKLE:\n"
            f"  `- [{item['item_id']}] HALÜSINASYON: <kısa açıklama>`\n"
            f"  Ardından görevi bitir."
        )

    @staticmethod
    def _test_parallelism_rule() -> str:
        """EXEC-MEM-1: test/derleme işçi tavanı — Bridge ağacının bellek sınırı içinde kalmak için."""
        workers = int(getattr(get_settings(), "backlog_test_max_workers", 0) or 0)
        if workers <= 0:
            return ""
        return (
            f"- Test ve derleme paralelliğini sınırla: jest/vitest her çağrıda `--maxWorkers={workers}` "
            f"(ya da `--runInBand`), turbo `--concurrency=1`, pytest-xdist en çok `-n {workers}`. "
            f"Aynı makinede başka executor oturumları da koşuyor ve hepsi Bridge'in ortak bellek "
            f"tavanını paylaşıyor; varsayılan (çekirdek sayısı kadar işçi) tavanı aşar, işçiler "
            f"OOM ile ölür ve test sonucu anlamsızlaşır. Proje script'i kendi işçi sayısını "
            f"veriyorsa bayrağı komut satırında ez.\n"
        )

    @staticmethod
    def _worktree_prompt_rules(item: BacklogItem, worktree: WorktreePromptContext | None) -> str:
        """EXEC-WT-1: worktree modunda ajana verilen ek kurallar (sözleşme metni)."""
        if worktree is None:
            return ""
        queue = f"{QUEUE_RELDIR}/{item['item_id']}"
        return (
            f"- Bu madde ayrı bir git worktree'sinde, `{worktree.branch}` dalında çalışıyor. "
            f"Commit'lerini bu dalda at; başka dala geçme, merge/rebase/push yapma. "
            f"Ana checkout'a (`{worktree.main_root}`) DOKUNMA.\n"
            f"- `BACKLOG.md` ve `EXECUTORS_COMMENTS.md`'ye YAZMA: notlarını `{queue}/comments.md`'ye, "
            f"açacağın takip maddelerini (`- [ ] [ID] …` biçiminde) `{queue}/backlog.md`'ye yaz "
            f"ve commit'e kat. `backlog.md`'de maddeleri bölüm başlığı altında grupla: kodla "
            f"yapılabilen mekanik takip maddeleri öncelik başlığının altına (`## 🟠 Yüksek`, "
            f"`## 🟡 Orta`, `## 🟢 Düşük`), insan eylemi / karar / Stitch tasarımı bekleyenler "
            f"`## 🟡 Kullanıcı Eylemi Gereken` altına; başlıksız madde Kullanıcı Eylemi'ne düşer "
            f"ve executor onu görmez. Projenin CLAUDE.md'si ortak dosyalar için kuyruk kuralı "
            f"veriyorsa (worktree modu) ona uy.\n"
            f"{BacklogExecutorAgent._sibling_view_rule(worktree)}"
        )

    @staticmethod
    def _sibling_sources(project: dict | None) -> tuple[Path, ...]:
        """EXEC-SIBLING-VIEW-1: proje metadata'sındaki kardeş depolar; ayarı taşımayan (eski/sahte) ayarda yok."""
        projects_dir = getattr(get_settings(), "resolved_projects_dir", None)
        if not isinstance(projects_dir, Path) or not project:
            return ()
        return sibling_view_sources(project, projects_dir)

    @staticmethod
    def _sibling_view_rule(worktree: WorktreePromptContext) -> str:
        """EXEC-SIBLING-VIEW-1: kardeş depoların salt-okunur görünümü (yoksa boş)."""
        if not worktree.sibling_views:
            return ""
        views = ", ".join(f"`{v}`" for v in worktree.sibling_views)
        return (
            f"- Kardeş depolar bu worktree'den salt-okunur görünüm olarak açık: {views} (projenin CLAUDE.md'sinin "
            f"andığı `../<depo>` yolları bunlardır — maddedeki `reports/…` gibi atıfları oradan oku). Görünümlere "
            f"YAZMA ve commit atma: koşu sonunda silinirler; kalıcı not / rapor metni kuyruk notuna gider.\n"
        )
