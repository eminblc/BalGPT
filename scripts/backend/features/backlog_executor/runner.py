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
from typing import Awaitable, Callable, NotRequired, TypedDict

# Bridge HTTP istemcisi `engines/transport.py`'de; testler `runner.httpx.AsyncClient`'ı
# yamaladığı için ad burada kalır (httpx modülünün kendisini yamalar).
import httpx  # noqa: F401

from ...config import get_settings
from ...store.repositories.project_repo import project_get
from ..orchestrator.core import AgentLifecycleManager
from ._auto_continue import (
    BLOCKED_ITEMS_KEY,
    STANDALONE_ROUND,
    AutoContinueChain,
    AutoContinueConfig,
    CarriedItem,
    ChainRound,
)
from ._auto_continue_report import ChainMessenger, RunSettingsLabel
from ._blocked import BlockedItemRecorder
from ._unfinished import IncludeSpec, UnfinishedLedgerStore, UnfinishedPolicy
from ._unfinished_run import (
    UnfinishedGate,
    UnfinishedPreview,
    blocked_reports,
    ledger_path,
    unfinished_retry_days,
)
from ._dependencies import declared_dependencies, limit_items
from ._dependency_run import ChainDependencyProbe, DependencyRun, pump_items
from ._dirty_checkout import OwnFilesSettler
from ._failures import (
    BridgeOutcome,
    FailureClassifier,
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
from ._live_op_lock import LiveOpLockBusyError, LiveOpLockConfig, default_live_op_lock_inspector
from ._migration_stamp import default_migration_stamp_rule
from ._quota_wait import QuotaWaitConfig, QuotaWaitPolicy
from ._sibling_views import sibling_view_sources
from ._generated_files import GeneratedFileRule, generated_file_rules
from ._git import GitClient
from ._hygiene import ChainHygiene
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
from ._token_record import OUTCOME_OK, TASK_TYPE_ITEM, TASK_TYPE_NOTES, AttemptInfo, TokenUsageRecorder, outcome_label
from ._queue import COMMENTS_FILENAME, CheckoutCommitter
from ._run_refusal import GIT_IDENTITY_REFUSAL, LIVE_OP_REFUSAL, PATH_ROOTS_REFUSAL, WORKTREE_REFUSAL, RunRefusal
from ._git_identity import GitIdentityGate, GitIdentityMissingError
from ._bridge_paths import BridgePathPolicy, ProjectOutsideRootsError, project_root_refusal
from ._work_queue import BacklogMergeState, dedupe_items, order_by_predecessors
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
    default_max_slots,
    QUEUE_RELDIR,
    ModeDecision,
    ModeKind,
    WorktreeLayout,
    WorktreeModeError,
    WorktreeModeSelector,
    WorktreeSetupError,
    slot_count,
)
from .engines.context_flags import ContextFlagsPolicy
from .engines import (
    DEFAULT_ENGINE_ID,
    CurrentEngineUpstream,
    EngineDispatcher,
    EngineFactory,
    EnginePlan,
    EngineSelection,
    EngineSelectionResolver,
    EngineSwitch,
    EngineSwitchMessenger,
    FallbackGate,
    ProjectEngineConfig,
    RulesFileAudit,
    get_engine_catalog,
)
from .parallel_policy import clamp_backlog_parallel, current_limits
from .parser import BacklogItem, BacklogParser
from .routing import (
    ItemModelRouter,
    ItemRoute,
    ModelRuleTable,
    RunModelRequest,
    order_by_weight,
    trigger_hint,
)

logger = logging.getLogger(__name__)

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


def _unfinished_ledger_path(project_id: str) -> Path:
    """EXEC-UNFINISHED-LEDGER-1: zincirler arası bitmeyenler defteri, ilerleme dosyasının yanında."""
    return ledger_path(_progress_file_path(project_id), project_id)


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
    # EXEC-STALE-CLEANUP-1: zincir başı + sonu temizliği (silinen dallar / ağaçlar, korunan kirli ağaçlar).
    hygiene: NotRequired[dict]
    # EXEC-ITEM-MODEL-1: `STATUS: blocked` dönen madde sayısı (`skipped`'ın içinde; yalnız > 0 iken).
    blocked: NotRequired[int]
    # EXEC-ITEM-DEPS-1: bağımlılık bekleyen madde sayısı / ajan harcanmadan engellenen maddeler
    # (ikincisi `blocked` ve `skipped`'ın içinde; yalnız > 0 iken).
    dependency_waited: NotRequired[int]
    dependency_blocked: NotRequired[list[str]]
    # EXEC-UNFINISHED-LEDGER-1: ajanı `STATUS: blocked` dönen maddeler → {reason, dependencies}
    # (zincirde bütün koşuların birleşimi; yalnız > 0 iken). Koşu sonunda deftere işlenir.
    agent_blocked_items: NotRequired[dict]
    # EXEC-UNFINISHED-LEDGER-1: önceki zincirlerde bitmediği için bu koşuda dışarıda kalanlar
    # (`Deferral.to_list()`); `not_started` doluysa koşu hiç başlamadı (hepsi defterdeydi).
    deferred_unfinished: NotRequired[list[dict]]
    not_started: NotRequired[str]


class BacklogExecutorAgent:
    """BACKLOG item'larını sırayla veya paralel olarak Bridge'e gönderir.

    DIP: settings ve repo bağımlılıkları factory/accessor üzerinden alınır;
    concrete sınıflara doğrudan bağımlılık yoktur.
    """

    # EXEC-TOKEN-RECORD-1: deneme başına token satırları (testler sahte yazıcıyla değiştirir).
    _token_recorder: TokenUsageRecorder = TokenUsageRecorder()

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
        engine: str | None = None,
        force_model: str | None = None,
        force_effort: str | None = None,
        analyze_comments: bool = False,
        allow_closing: bool = True,
        include_unfinished: bool | list[str] | str | None = None,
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
            engine:       EXEC-ENGINE-PLUGGABLE-001 — kodlama motoru ("claude-code" |
                          "codex" | "gemini" | "cursor-agent" | "antigravity" |
                          "aider-ollama" | "opencode-ollama"). None → projenin varsayılanı
                          (`metadata.executor_engine.engine`), o da yoksa "claude-code".
                          `model` / `effort` seçilen motor için yorumlanır.
            force_model:  EXEC-ITEM-MODEL-1 — bütün maddeler bu modelle koşar (madde etiketi
                          ve kural tablosunun önünde). Aile adı (`opus`) ya da sabit sürüm
                          (`opus55`). None (varsayılan) → madde başı seçim açık.
            force_effort: EXEC-ITEM-MODEL-1 — bütün maddeler bu effort'la koşar (thinking
                          o maddeler için açılır). None → madde başı seçim.
            allow_closing: SEC-SKILL-P16A-018 — False ise koşu sonu kapanışı (EXEC-CLOSING-1:
                          commit + uzağa push + kardeş depo eşitleme) hiç çalışmaz. Çağıran
                          kanalın push yetkisi yoksa (rcc → `git_push` izin listesi) kapatılır.
            include_unfinished: EXEC-UNFINISHED-LEDGER-1 — önceki zincirlerde denenip bitmeyen
                          (ajanı `STATUS: blocked` dönen, satırı değişmemiş) maddeler varsayılan olarak
                          seçilmez. `True` → hepsi yine seçilsin; kimlik listesi → yalnız onlar.
                          Açık maddelerin hepsi defterdeyse koşu başlamaz (`not_started`).

        Returns:
            ExecutorResult — tamamlama istatistikleri (otomatik devam yapıldıysa
            zincirin toplamı + `chain` özeti).

        Raises:
            ValueError: Proje DB'de bulunamazsa ya da motor katalogda yoksa.
            FileNotFoundError: Projede BACKLOG.md yoksa.
        """
        from ...guards.runtime_state import (
            clear_backlog_cancel,
            enter_backlog_run,
            exit_backlog_run,
            is_backlog_cancel_requested,
            register_backlog_task,
            unregister_backlog_task,
        )

        # Kuyruk sayacı + cancel-all-queued semantiği (proje bazlı, CONC-PROJ-1):
        #  - enter_backlog_run(project_id) True döndürdüyse bu run, BU PROJENİN
        #    kuyruğuna giren ilk run'dır → cancel flag'ini temizleyebilir (taze başlangıç).
        #  - False döndürdüyse aynı projenin kuyruğunda bekleyen başka run(lar) var;
        #    cancel state'ini miras alır → flag set ise hemen atlayacak.
        # EXEC-PARALLEL-CAP-1: hangi yüzeyden gelirse gelsin (menü, rcc, iç uç)
        # paralel [1, etkin max] aralığında koşar — güvenlik tavanı (EXEC-PARALLEL-HW-1:
        # max donanımdan hesaplanır, parallel_policy.current_limits()).
        requested_parallel = parallel
        parallel = clamp_backlog_parallel(parallel)
        if parallel != requested_parallel:
            logger.warning(
                "BacklogExecutorAgent.run: paralel=%s tavan dışı — %d ile koşulacak (tavan %d)",
                requested_parallel, parallel, current_limits().max,
            )

        is_first = enter_backlog_run(project_id)
        # EXEC-FORCE-CANCEL-1: zorla iptal bu görevi `cancel()` edebilsin.
        current = asyncio.current_task()
        if current is not None:
            register_backlog_task(project_id, current)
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
                # EXEC-UNFINISHED-LEDGER-1: önceki zincirlerde bitmeyenler dışarıda; hepsi oradaysa koşu yok.
                preview = await self.preview_unfinished(
                    project_id, backlog_path, prefix, parallel, include_unfinished,
                )
                if preview.nothing_to_run:
                    return await self._refuse_all_deferred(project_id, prefix, preview)
                # EXEC-STALE-CLEANUP-1: önceki koşuların yetim ağaçları + artık gerekmeyen exec/ dalları
                # (zincir başı; sonu kapanıştan önce). Kuru çalışmada temizlik yok.
                hygiene = await self._chain_hygiene(project_id, backlog_path, dry_run)
                await hygiene.before()
                # EXEC-AUTO-CONTINUE-1: tek çağrı noktası. Otomatik devam 0 iken
                # zincir `_run_locked`'ı bir kez, zincir bağlamı olmadan çağırır.
                result = await self._auto_continue_chain(
                    project_id, prefix, max_items, parallel, dry_run, model,
                    backlog_path, effort, thinking, auto_continue, engine,
                    force_model=force_model, force_effort=force_effort,
                    carried=preview.deferral.carried(),
                ).run()
                if preview.deferral.deferred:
                    result["deferred_unfinished"] = preview.deferral.to_list()
                # EXEC-POSTRUN-STATE-1: analiz + kapanış sürerken ilerleme dosyası "running" kalır —
                # dışarıdaki okuyucular executor'ı boşta sanıp ana klona dokunmasın.
                from ._post_run_state import enter_post_run, leave_post_run
                progress_path = _progress_file_path(project_id)
                enter_post_run(progress_path, "notes_analysis" if analyze_comments else "closing")
                try:
                    # EXEC-POSTRUN-NOTES-1: istenmişse not analizi kapanıştan ÖNCE (kapanış analizin
                    # ana klondaki değişikliklerini de commit'leyip gönderir).
                    if analyze_comments:
                        await self._analyze_notes(
                            project_id, result, dry_run, is_backlog_cancel_requested(project_id), engine=engine,
                        )
                        enter_post_run(progress_path, "closing")
                    # EXEC-UNFINISHED-LEDGER-1: satır özeti not analizinden SONRA alınır (executor'ın kendi
                    # notu "satır değişti" sayılmasın); kapanış commit'i defteri değiştirmez.
                    if not dry_run:
                        await self._settle_unfinished(project_id, backlog_path, result)
                    await hygiene.after(result)
                    # EXEC-CLOSING-1: zincir başına bir kez, proje kilidi hâlâ tutulurken.
                    if allow_closing:
                        await self._close_run(project_id, result, dry_run, is_backlog_cancel_requested(project_id))
                    else:
                        logger.info("EXEC-CLOSING %s: çağıran kanalın push yetkisi yok — kapanış atlandı", project_id)
                finally:
                    leave_post_run(progress_path)
                return result
        finally:
            exit_backlog_run(project_id)
            if current is not None:
                unregister_backlog_task(project_id, current)

    # ── EXEC-STALE-CLEANUP-1: zincir başı / sonu temizliği ───────────────

    async def _chain_hygiene(self, project_id: str, backlog_path: str | None, dry_run: bool) -> ChainHygiene:
        """Projenin yolu bulunamazsa (ya da okunamazsa) temizlik kapalı bir nesne döner — koşu etkilenmez."""
        try:
            project = await project_get(project_id) or {}
        except Exception:  # noqa: BLE001
            logger.exception("Executor temizliği %s: proje okunamadı — temizlik atlandı", project_id)
            project = {}
        return ChainHygiene(
            project_id=project_id,
            project_root=project.get("path") if isinstance(project, dict) else None,
            project_name=(project.get("name") if isinstance(project, dict) else None) or project_id,
            backlog_file=backlog_path,
            progress_path=_progress_file_path(project_id),
            enabled=not dry_run,
        )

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

    # ── EXEC-POSTRUN-NOTES-1: koşu sonu not analizi ─────────────────────

    async def _analyze_notes(
        self, project_id: str, result: ExecutorResult, dry_run: bool, cancel_requested: bool,
        engine: str | None = None,
    ) -> None:
        """Temiz bitişte ana klonda not analizi oturumu; iptal / hata / kuru koşuda yok. Koşuyu asla düşürmez.

        EXEC-ENGINE-CODEX-1: analiz koşunun motoruyla koşar (koşu parametresi `engine` > proje varsayılanı >
        claude-code) — `motor-codex` ile başlatılan koşunun analizi Claude'a düşmesin. `engine` yoksa bugünkü yol.
        """
        from ._closing import ClosingConfig, is_clean_finish
        from ._git import GitClient
        from ._notes_analysis import NotesAnalyst, NotesMessenger, SiblingPublisher

        try:
            if not is_clean_finish(dict(result), dry_run=dry_run, cancel_requested=cancel_requested):
                return
            settings = get_settings()
            project = await project_get(project_id) or {}
            if not project.get("path"):
                return
            cfg = ClosingConfig.from_project(project, settings.resolved_projects_dir)
            plan = self._resolve_engine(
                project, engine, self._notes_model(settings, project, engine),
                getattr(settings, "backlog_notes_effort", "high"), True,
            )
            # EXEC-MINIMAL-CONTEXT-1: not analizi executor-notes skill'ine dayanır — tam bağlam.
            dispatcher = self._create_dispatcher(plan.primary, ContextFlagsPolicy.disabled())

            async def call(subject: str, prompt: str, session_id: str, path: str) -> tuple[bool, str]:
                started_at = time.time()
                outcome = await dispatcher.call(subject, prompt, session_id=session_id, project_path=path)
                # EXEC-TOKEN-RECORD-1: not analizi ayrı tür olarak sayılır (koşu kimliğiyle).
                await self._record_item_token_usage(
                    subject, result.get("run_id") or "", outcome.payload or {}, task_type=TASK_TYPE_NOTES,
                    outcome=outcome_label(outcome), started_at=started_at, finished_at=time.time(),
                )
                return outcome.ok, outcome.answer or (str(outcome.verdict) if outcome.verdict else "")

            report = await NotesAnalyst(call, SiblingPublisher(GitClient())).run(
                Path(project["path"]), list(cfg.siblings) if cfg else [], (result.get("run_id") or "koşu")[:8],
            )
            result["notes_analysis"] = report.to_dict()
            await NotesMessenger().report(report, project.get("name") or project_id)
        except Exception:  # noqa: BLE001
            logger.exception("EXEC-POSTRUN-NOTES %s: not analizi düştü — koşu sonucu etkilenmedi", project_id)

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
        engine: str | None = None,
        force_model: str | None = None,
        force_effort: str | None = None,
        carried: dict[str, CarriedItem] | None = None,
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
                backlog_path, effort, thinking, engine=engine,
                force_model=force_model, force_effort=force_effort,
            ),
            open_item_ids=partial(self._open_item_ids, project_id, backlog_path, prefix, parallel),
            cancel_requested=partial(is_backlog_cancel_requested, project_id),
            dependencies=ChainDependencyProbe(
                partial(self._existing_backlog, project_id, backlog_path),
                lambda path, exclude: self._select_items(BacklogParser(), path, prefix, parallel, exclude=exclude),
            ),
            carried=carried,
            reporter=ChainMessenger(
                progress_path=_progress_file_path(project_id),
                project_name=project_name,
                label=RunSettingsLabel(
                    parallel=parallel,
                    # EXEC-ENGINE-PLUGGABLE-001: varsayılan dışı motor "aynı ayarlarla" satırında görünsün.
                    model=self._model_label(engine, model, force_model, force_effort),
                    effort=(effort or "") if thinking else "",
                    prefix=prefix, max_items=max_items,
                ),
            ),
        )

    # ── EXEC-UNFINISHED-LEDGER-1: zincirler arası bitmeyenler ─────────────

    def _unfinished_gate(self, project_id: str, backlog: Path) -> UnfinishedGate:
        return UnfinishedGate(
            UnfinishedLedgerStore(_unfinished_ledger_path(project_id)),
            UnfinishedPolicy(unfinished_retry_days(get_settings())),
            backlog,
        )

    async def preview_unfinished(
        self,
        project_id: str,
        backlog_path: str | None = None,
        prefix: str = "",
        parallel: int = 2,
        include_unfinished: object = None,
    ) -> UnfinishedPreview:
        """Başlatmadan önce: bu koşunun süzgecine giren hangi maddeler defter yüzünden dışarıda kalır?

        Salt okunur (iç uç ve skill yoklaması da çağırır). Defter okunamazsa boş özet — özellikten
        önceki davranış; koşu asla bu yüzden düşmez.
        """
        try:
            backlog = await self._existing_backlog(project_id, backlog_path)
            if backlog is None:
                return UnfinishedPreview()
            deferral = self._unfinished_gate(project_id, backlog).evaluate(IncludeSpec.parse(include_unfinished))
            if not deferral.deferred and not deferral.released:
                return UnfinishedPreview()
            parser = BacklogParser()
            candidates = [item["item_id"] for item in self._select_items(parser, backlog, prefix, parallel)]
            selectable = [
                item["item_id"] for item in self._select_items(parser, backlog, prefix, parallel, exclude=deferral.ids)
            ]
            preview = UnfinishedPreview.build(deferral, candidates, selectable)
        except Exception:  # noqa: BLE001
            logger.exception("Bitmeyenler defteri değerlendirilemedi (%s) — dışlama yok", project_id)
            return UnfinishedPreview()
        if preview.deferral.deferred:
            logger.info(
                "Backlog %s: önceki zincirlerde bitmeyen %d madde dışarıda: %s",
                project_id, len(preview.deferral.deferred), preview.deferral.describe(),
            )
        for item_id, why in preview.deferral.released.items():
            logger.info("Backlog %s [%s]: bitmeyenler defterinden serbest — %s", project_id, item_id, why.value)
        return preview

    async def _refuse_all_deferred(self, project_id: str, prefix: str, preview: UnfinishedPreview) -> ExecutorResult:
        """Açık maddelerin hepsi defterde: koşu kaydı açılmaz, sahibine neden + kimlikler gider."""
        reason = "all_unfinished"
        logger.info(
            "BacklogExecutorAgent.run: %s — açık maddelerin hepsi bitmeyenler defterinde, koşu başlamadı: %s",
            project_id, preview.deferral.describe(),
        )
        project = await project_get(project_id)
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings
            from ...i18n import t

            text = t(
                "backlog.unfinished_all_deferred", "tr",
                project=(project or {}).get("name") or project_id,
                n=len(preview.deferral.deferred), items=preview.deferral.describe().replace("`", "'"),
            )
            await get_messenger().send_text(settings.owner_id, text)
        except Exception as _notify_err:  # noqa: BLE001
            logger.warning("BacklogExecutorAgent: koşu başlamadı bildirimi gönderilemedi: %s", _notify_err)
        result = ExecutorResult(
            project_id=project_id, prefix=prefix, total=0, completed=0, failed=0, skipped=0,
            run_id="", agent_run_id="",
        )
        result["not_started"] = reason
        result["deferred_unfinished"] = preview.deferral.to_list()
        return result

    async def _settle_unfinished(self, project_id: str, backlog_path: str | None, result: ExecutorResult) -> None:
        """Koşu sonu: engelli dönüp açık kalanları deftere yaz, kapananları düşür. Koşuyu asla düşürmez."""
        try:
            backlog = await self._existing_backlog(project_id, backlog_path)
            if backlog is None:
                return
            chain_id = (result.get("chain") or {}).get("id") or (result.get("run_id") or "")[:8]
            entries = self._unfinished_gate(project_id, backlog).settle(
                blocked_reports(result.get(BLOCKED_ITEMS_KEY)), chain_id,
            )
            if entries:
                logger.info("Backlog %s: bitmeyenler defterinde %d madde", project_id, len(entries))
        except Exception:  # noqa: BLE001
            logger.exception("Bitmeyenler defteri güncellenemedi (%s) — koşu sonucu etkilenmedi", project_id)

    @staticmethod
    def _model_label(
        engine: str | None, model: str | None, force_model: str | None, force_effort: str | None,
    ) -> str:
        """"Aynı ayarlarla" satırının model kısmı (varsayılan dışı motor + EXEC-ITEM-MODEL-1 zorlaması)."""
        label = f"{engine} · {model or '—'}" if engine and engine != DEFAULT_ENGINE_ID else (model or "")
        if force_model or force_effort:
            label = f"{label} (zorla: {force_model or '—'}/{force_effort or '—'})".strip()
        return label

    @staticmethod
    def _force_fields(force_model: str | None, force_effort: str | None) -> dict:
        """EXEC-ITEM-MODEL-1: zorlama kayıtta yalnız verildiyse görünür."""
        fields = {}
        if force_model:
            fields["force_model"] = force_model
        if force_effort:
            fields["force_effort"] = force_effort
        return fields

    @staticmethod
    def _route_items(router: ItemModelRouter, items: list[BacklogItem], project_id: str) -> dict[str, ItemRoute]:
        """EXEC-ITEM-MODEL-1: seçilen maddelerin model/effort seçimi — her karar loglanır."""
        routes: dict[str, ItemRoute] = {}
        for item in items:
            route = routes[item["item_id"]] = router.route(item)
            for warning in route.warnings:
                logger.warning("Backlog %s [%s]: %s", project_id, item["item_id"], warning)
            if route.escalated_from:
                logger.warning(
                    "Backlog %s [%s]: önceki deneme başarısız — %s → %s yükseltildi",
                    project_id, item["item_id"], route.escalated_from, route.model,
                )
            hint = trigger_hint(item["text"])
            if hint:
                logger.warning(
                    "Backlog %s [%s]: metinde tetikleyici/ön koşul izi (%r) — madde yine seçildi, "
                    "ajan koşulu doğrulayıp gerekirse STATUS: blocked dönecek",
                    project_id, item["item_id"], hint,
                )
            logger.info("Backlog %s [%s]: %s", project_id, item["item_id"], route.describe())
        return routes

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
        weigh: Callable[[BacklogItem], tuple[int, int]] | None = None,
    ) -> list[BacklogItem]:
        """Koşunun işleyeceği maddeler — executor'ın TEK seçim kuralı.

        Hem koşu gövdesi hem otomatik devam kararı (koşu sonrası "açık madde var
        mı?") bu işlevi kullanır; ikinci bir seçim mantığı yoktur.

        Args:
            exclude: EXEC-AUTO-CONTINUE-1 — zincirde denenip bitmeyen maddeler;
                adet sınırından ÖNCE düşülür ki sınır taze maddelerle dolsun.
            weigh: EXEC-ITEM-MODEL-1 — maddenin tahmini ağırlığı; verilirse bölüm içinde
                ağır madde önce sıralanır (öncül sırası ardından yine uygulanır).
        """
        items = parser.get_pending_items(backlog, prefix)
        if exclude:
            items = [item for item in items if item["item_id"] not in exclude]
        if parallel > 1:
            # EXEC-WT-1: aynı ID iki satırda geçiyorsa paralel koşuda iki işçiye
            # dağıtılmasın — yalnız ilk satır (uyarıyla). Paralel = 1 değişmez.
            items = dedupe_items(items)
        if weigh is not None:
            items = order_by_weight(items, weigh, backlog)
        # EXEC-DEP-PHRASE-1 / EXEC-ITEM-DEPS-1: aynı koşudaki öncül bağımlısından önce gelsin.
        items = order_by_predecessors(items)
        if max_items and max_items > 0:
            items = limit_items(items, max_items, BacklogMergeState(backlog).is_merged, exclude)
        return items

    async def _existing_backlog(self, project_id: str, backlog_path: str | None) -> Path | None:
        """Koşular arası bakılan dosya; proje ya da dosya yoksa None (arşivlenmiş dosya: madde kalmadı)."""
        project = await project_get(project_id)
        if project is None:
            return None
        backlog = self._resolve_backlog(project["path"], backlog_path)
        return backlog if backlog.exists() else None

    async def _open_item_ids(
        self, project_id: str, backlog_path: str | None, prefix: str, parallel: int,
    ) -> list[str]:
        """Koşu sonrası açık madde ID'leri (adet sınırı uygulanmadan).

        Dosya yoksa boş liste: BACKLOG.md dışındaki bir dosya tamamen bitince
        `backlog_dones/`'a taşınır — zincir için "madde kalmadı" demektir.
        """
        backlog = await self._existing_backlog(project_id, backlog_path)
        if backlog is None:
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
        engine: str | None = None,
        force_model: str | None = None,
        force_effort: str | None = None,
    ) -> ExecutorResult:
        """Tek koşunun gövdesi — proje kilidi altında, zincirde koşu başına bir kez.

        Cancel flag'i artık run() tarafından (kuyruk semantiğine uygun şekilde)
        yönetiliyor; bu metot içeride flag'e dokunmaz, sadece okur.

        Args:
            chain: EXEC-AUTO-CONTINUE-1 — koşunun zincir bağlamı. Varsayılan
                `STANDALONE_ROUND` hiçbir şey dışlamaz/eklemez (özellikten önceki
                davranış); zincirde bitmeyen maddeler seçimden düşer ve kayıt,
                ilerleme dosyası, sonuç zincir bilgisini taşır.
            engine: EXEC-ENGINE-PLUGGABLE-001 — koşu başına motor (bkz. `run`).

        Raises:
            LiveOpLockBusyError: OPS-EXEC-LIVE-LOCK-002 — hedef projede canlı işlem
                sürüyor (proje metadata'sındaki kilit dosyası geçerli). Koşu kaydı
                'failed' kapanır, bildirim gider; BACKLOG'a dokunulmaz.
            ProjectOutsideRootsError: EXEC-BRIDGE-ROOTS-1 — proje kökü Bridge'in izinli
                köklerinin dışında; koşu kaydı 'failed' kapanır, bildirim kökleri adıyla söyler.
            GitIdentityMissingError: EXEC-PREFLIGHT-GIT-IDENTITY-1 — ana klonda git
                `user.name`/`user.email` yok; koşu kaydı 'failed' kapanır, bildirim gider.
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

        # 1a. EXEC-ENGINE-PLUGGABLE-001: kodlama motoru — bilinmeyen motorda koşu başlamaz.
        # EXEC-ENGINE-FALLBACK-001: plan, projede ayarlıysa yedek motoru da taşır.
        engine_plan = self._resolve_engine(project, engine, model, effort, thinking)
        selection = engine_plan.primary
        # 1b. EXEC-ITEM-MODEL-1: madde başı model/effort — geçersiz zorlamada koşu başlamaz.
        router = ItemModelRouter(
            selection, ModelRuleTable.for_project(project_root),
            RunModelRequest(model or "", effort or "", bool(thinking), force_model or "", force_effort or ""),
        )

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
            "engine":       selection.engine_id,
            **self._fallback_fields(engine_plan),
            **self._force_fields(force_model, force_effort),
            **chain.metadata(),
        }

        # 1c. OPS-EXEC-LIVE-LOCK-002: hedef projede canlı işlem (deploy, canlı DB kurulumu) sürüyorsa
        # koşu başlamaz — git'e, BACKLOG'a, worktree'ye dokunulmadan; bayat kilit uyarıyla yok sayılır.
        live_lock = self._live_op_lock_reason(project)
        if live_lock:
            await self._record_refused_run(
                project, project_id, run_id, resolved_backlog, prefix, live_lock,
                started_at, run_metadata, refusal=LIVE_OP_REFUSAL,
            )
            raise LiveOpLockBusyError(live_lock)

        # 1d. EXEC-BRIDGE-ROOTS-1: proje kökü Bridge'e gönderilemiyorsa (izinli kök dışı) hiçbir
        # madde başlamaz — eskiden maddeler sessizce "skipped" bitiyor ya da aktif proje yedeğiyle
        # başka projenin klonunda koşuyordu. Sayaçlar artmaz, sahibine kökleri adıyla bildirim gider.
        roots_reason = project_root_refusal(BridgePathPolicy.from_settings(get_settings()), project_root)
        if roots_reason:
            await self._record_refused_run(
                project, project_id, run_id, resolved_backlog, prefix, roots_reason,
                started_at, run_metadata, refusal=PATH_ROOTS_REFUSAL,
            )
            raise ProjectOutsideRootsError(roots_reason)

        # 1e. EXEC-PREFLIGHT-GIT-IDENTITY-1: ana klonda commit kimliği yoksa kuyruk/kapanış commit'leri
        # "Author identity unknown" ile düşer ve klon sahnede kirli kalır — koşu hiç başlamasın.
        # Kuru çalışma commit atmaz; depo olmayan proje denetlenmez.
        if not dry_run:
            identity_reason = await GitIdentityGate(GitClient()).refusal(project_root)
            if identity_reason:
                await self._record_refused_run(
                    project, project_id, run_id, resolved_backlog, prefix, identity_reason,
                    started_at, run_metadata, refusal=GIT_IDENTITY_REFUSAL,
                )
                raise GitIdentityMissingError(identity_reason)

        # 2a. EXEC-WT-1: worktree modu kararı — stranded reset'ten ÖNCE: ret
        # nedenlerinden biri "ana checkout temiz değil"dir ve reset BACKLOG.md'yi
        # değiştirebilir. Paralel = 1 bu adımı hiç çalıştırmaz (git'e bile gitmez).
        decision = await self._decide_mode(
            project_root, project_id, run_id, parallel, dry_run, backlog=resolved_backlog,
        )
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
            weigh=router.weight,
        )
        routes = self._route_items(router, items, project_id)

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
            # EXEC-ENGINE-PLUGGABLE-001: koşunun (şu anki) kodlama motoru.
            "engine":        selection.engine_id,
            **self._fallback_fields(engine_plan),
            **self._force_fields(force_model, force_effort),
            # EXEC-ITEM-MODEL-1: madde başı model/effort + kaynağı (force/tag/rule/run/escalation).
            "item_models":   {item_id: route.to_progress() for item_id, route in routes.items()},
            "trigger_hints": {item["item_id"]: hint for item in items if (hint := trigger_hint(item["text"]))},
            "blocked":       0,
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
        from ...guards.runtime_state import is_backlog_cancel_requested
        file_lock = asyncio.Lock()  # BACKLOG.md concurrent yazma koruması
        # EXEC-ITEM-DEPS-1: ajan alamayacak maddeler dağıtımdan önce düşer (slot/kurulum harcamaz).
        deps = DependencyRun.create(
            items, backlog_path=resolved_backlog, file_lock=file_lock, progress=progress,
            comments_path=None if dry_run else Path(project_root) / COMMENTS_FILENAME,
            in_run=[candidate.item_id for candidate in recovery], unmerged=chain.exclude,
        )
        runnable = await deps.open(items)
        # EXEC-ENGINE-PLUGGABLE-001: model alias'ı, effort beyaz listesi ve "düşünme kapalıyken
        # effort gönderilmez" kuralı motor tanımında (engines/builtin.py); bütün Bridge
        # çağrıları (eski yol, worktree, birleştirme ajanı) bu tek çağrı noktasından geçer.
        # EXEC-MINIMAL-CONTEXT-1: madde + birleştirme oturumları minimal bağlamla (ayar / proje metadata'sı).
        dispatcher = self._create_dispatcher(selection, ContextFlagsPolicy.for_run(get_settings(), project))
        dispatcher.assign(routes)
        await self._audit_rules(selection, project, project_id, project_root, progress)
        # AUDIT-004: ilk altyapı hatasında set edilir; kuyrukta bekleyen item'lar
        # BACKLOG.md'ye hiç dokunmadan atlanır.
        abort = RunAbort()
        # EXEC-NET-RESILIENCE-1: geçici altyapı hatasında koşu iptal olmaz, bekler.
        fault_gate = self._create_fault_gate(project, project_id, progress, abort, dispatcher)
        # EXEC-ENGINE-FALLBACK-001: yedek motor ayarlıysa kapı kota / kimlik hatasında yedeğe geçer.
        fault_gate = self._with_fallback(
            fault_gate, engine_plan, dispatcher, project, project_id, project_root, progress, abort,
        )
        wt_summary: WorktreeRunSummary | None = None
        unmerged = 0
        slots = parallel
        if decision.layout is not None:
            slots = self._worktree_slot_count(parallel, len(runnable))
            layout = dataclasses.replace(decision.layout, parallel=slots)
            wt_run = self._create_worktree_run(
                layout, project_id, resolved_backlog, file_lock, progress, abort,
                dispatcher.call, fault_gate,
                sibling_sources=self._sibling_sources(project), dependencies=deps,
                generated_files=generated_file_rules(project),
            )
            try:
                wt_summary = await self._drive_worktree_run(
                    wt_run, runnable, resolved_backlog, project_root, parser, abort, recovery,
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
                await self._notify_refused(project, project_id, reason, WORKTREE_REFUSAL)
                raise WorktreeModeError(reason) from exc
            completed = wt_summary.count(ItemResult.DONE)
            failed = wt_summary.count(ItemResult.FAILED)
            unmerged = wt_summary.count(ItemResult.UNMERGED)
            skipped = len(items) - completed - failed - unmerged
            failed_ids = [iid for iid, r in wt_summary.results.items() if r is ItemResult.FAILED]
        else:
            sem = asyncio.Semaphore(parallel)
            results = await pump_items(
                deps, runnable, parallel,
                lambda item: self._execute_item(
                    item, resolved_backlog, project_root, sem, dry_run, file_lock,
                    progress, dispatcher.call, run_id, project_id, abort,
                    fault_gate,
                ),
                stop=lambda: abort.triggered or is_backlog_cancel_requested(project_id),
            )
            await deps.close()

            # 6. Sonuçları say
            completed = sum(1 for r in results.values() if r is True)
            failed_ids = [iid for iid, r in results.items() if r is False or isinstance(r, Exception)]
            failed = len(failed_ids)
            skipped = len(items) - completed - failed
        # AUDIT-004: altyapı hatası koşuyu iptal ettiyse run 'failed' kapanır;
        # denenmemiş item'lar skipped'tır ve BACKLOG.md'de pending kalmıştır.
        aborted = abort.triggered
        # EXEC-RUN-CANCELLED-1: kullanıcı durdurduysa tur 'cancelled' kapanır (önceden 'completed').
        from ._run_outcome import RunOutcome, resolve_outcome
        outcome = resolve_outcome(aborted, is_backlog_cancel_requested(project_id))

        # Progress.json'u kapanış durumuna göre güncelle
        _closing: dict = {
            "completed": completed,
            "failed":    failed,
            "skipped":   skipped,
            "status":    outcome.value,
            # Kapanışta canlı liste temizlenir (CancelledError gibi bump'a
            # ulaşmayan yollarda bayat ID kalmasın).
            "in_progress": [],
        }
        if wt_summary is not None:
            _closing["phase"] = "done"
            _closing["unmerged"] = unmerged
        if outcome is RunOutcome.FAILED:
            _closing["error"] = abort.reason
        await progress.update(**_closing)

        summary = (
            f"completed={completed} failed={failed} skipped={skipped} total={len(items)}"
        )
        # EXEC-ITEM-MODEL-1: engelli maddeler `skipped`'ın içindedir; ayrıca görünsün.
        blocked = int(progress.snapshot().get("blocked") or 0)
        if blocked:
            summary += f" blocked={blocked}"
        if deps.waited_count or deps.blocked_ids:
            summary += f" dep_waited={deps.waited_count} dep_blocked={len(deps.blocked_ids)}"
        if wt_summary is not None:
            summary += f" unmerged={unmerged}"
            if wt_summary.recovered or wt_summary.handed_back:
                summary += (
                    f" orphan_recovered={len(wt_summary.recovered)}"
                    f" orphan_handed_back={len(wt_summary.handed_back)}"
                )
        if orphan_report is not None and not orphan_report.clean:
            summary += f" orphans={len(orphan_report.orphans)} stuck={len(orphan_report.stuck)}"
        if outcome is RunOutcome.CANCELLED:
            summary = f"cancelled by user — {summary}"
            await lifecycle.mark_cancelled(agent_run_id, output=summary)
            logger.info("BacklogExecutorAgent.run: %s — %s", project_id, summary)
        elif outcome is RunOutcome.FAILED:
            summary = f"aborted ({abort.reason}) — {summary}"
            await lifecycle.mark_failed(agent_run_id, error_msg=summary)
            logger.error("BacklogExecutorAgent.run: %s — %s", project_id, summary)
        else:
            await lifecycle.mark_completed(agent_run_id, output=summary)
            logger.info("BacklogExecutorAgent.run: %s — %s", project_id, summary)

        # BACKLOG.md dışındaki dosyalar tamamen bitince backlog_dones/ klasörüne taşı.
        # İptal edilmiş ya da kullanıcının durdurduğu koşuda arşivleme yapılmaz — item'lar denenmedi.
        # (Worktree modunda arşiv `_drive_worktree_run` içinde, kapanış commit'inden önce.)
        if outcome is RunOutcome.COMPLETED and wt_summary is None:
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
            if outcome is RunOutcome.CANCELLED:
                text = t(
                    outcome.message_key,
                    lang,
                    project=project_name,
                    completed=completed,
                    total=len(items),
                    skipped=skipped,
                    minutes=duration,
                )
            elif outcome is RunOutcome.FAILED:
                text = t(
                    outcome.message_key,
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
                    outcome.message_key,
                    lang,
                    project=project_name,
                    completed=completed,
                    total=len(items),
                    failed=failed,
                    minutes=duration,
                )
            extra = summary_lines(t, lang, slots, parallel, decision.reason, wt_summary)
            extra += deps.summary_lines(t, lang, dry_run=dry_run)
            extra += self._engine_summary_lines(t, lang, dispatcher, progress.snapshot())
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
        if blocked:
            result["blocked"] = blocked
        if deps.waited_count:
            result["dependency_waited"] = deps.waited_count
        if deps.blocked_ids:
            result["dependency_blocked"] = list(deps.blocked_ids)
        # EXEC-UNFINISHED-LEDGER-1: engelli dönenler (zincir biriktirir, koşu sonunda deftere yazılır).
        agent_blocked_items = deps.agent_blocked_reports()
        if agent_blocked_items:
            result[BLOCKED_ITEMS_KEY] = agent_blocked_items
        if orphan_report is not None:
            result["orphans"] = orphan_report.to_dict()
        # EXEC-AUTO-CONTINUE-1: zincir, dağıtılan maddeleri (bitmeyenleri ayırmak
        # için) ve altyapı arızasını (devam etmemek için) bu rapordan okur.
        result["fault"] = abort.reason if aborted else ""
        # EXEC-ITEM-DEPS-1: ajan verilmeyen (bekletilen / engellenen) madde "denenmiş" sayılmaz.
        chain.stamp(
            result, deps.dispatched_ids(items), abort.reason if aborted else "",
            agent_blocked=deps.agent_blocked(), failed=failed_ids,
        )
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
        backlog: Path | None = None,
    ) -> ModeDecision:
        """Koşunun yürütme yolunu seç. Paralel = 1 / kuru çalışma → hızlı yol, git yok.

        EXEC-ITEM-MODEL-1: `backlog` verilirse ana checkout yalnız executor'ın kendi defter
        dosyalarıyla kirliyken onlar commit'lenir ve koşu sürer (`_dirty_checkout.py`).
        """
        if parallel <= 1 or dry_run:
            return ModeDecision(ModeKind.LEGACY)
        git = GitClient()
        selector = WorktreeModeSelector.from_settings(get_settings(), git)
        settler = OwnFilesSettler(git, backlog) if backlog is not None else None
        try:
            decision = await selector.decide(
                project_root, project_id, run_id, parallel, dry_run, settler=settler,
            )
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
        cap = cap if isinstance(cap, int) and cap > 0 else default_max_slots()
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
        call_engine: Callable[..., Awaitable[BridgeOutcome]],
        fault_gate: FaultGatePort = NO_FAULT_WAIT,
        sibling_sources: tuple[Path, ...] = (),
        dependencies: DependencyRun | None = None,
        generated_files: tuple[GeneratedFileRule, ...] = (),
    ) -> WorktreeRun:
        """Runner'ın yeteneklerini `ItemServices` olarak bağlayıp koşuyu kur."""
        from ...guards.runtime_state import is_backlog_cancel_requested, is_backlog_force_cancel_requested

        services = ItemServices(
            build_prompt=lambda item, root, ctx: self._build_prompt(item, root, worktree=ctx),
            call_bridge=call_engine,
            handle_failure=self._handle_failure,
            record_token_usage=self._record_item_token_usage,
            announce_progress=self._announce_item_progress,
            cancel_requested=lambda: is_backlog_cancel_requested(project_id),
            fault_gate=fault_gate,
            force_cancelled=lambda: is_backlog_force_cancel_requested(project_id),
            notify_owner=lambda key, **params: self._notify_owner(project_id, key, **params),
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
            dependencies=dependencies,
            generated_files=generated_files,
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
        refusal: RunRefusal = WORKTREE_REFUSAL,
    ) -> None:
        """Koşu başlamadı (worktree modu, canlı işlem kilidi …) — kayıt + progress + bildirim (item'lara dokunmadan)."""
        lifecycle = AgentLifecycleManager()
        agent_run_id = await lifecycle.start_run(
            agent_type="backlog_executor",
            session_id=f"executor_{project_id}_{prefix or 'all'}",
            project_id=project_id,
            source="internal",
            metadata={**metadata, "worktree_mode": refusal.worktree_mode},
        )
        await lifecycle.mark_failed(agent_run_id, error_msg=f"{refusal.label}: {reason}")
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
            "worktree_mode": refusal.worktree_mode,
        }).update()
        logger.error("BacklogExecutorAgent.run: %s — %s reddetti: %s", project_id, refusal.label, reason)
        await self._notify_refused(project, project_id, reason, refusal)

    @staticmethod
    def _live_op_lock_reason(project: dict) -> str:
        """OPS-EXEC-LIVE-LOCK-002: kilit geçerliyse ret nedeni; ayar yok / kilit boş ya da bayatsa ""."""
        cfg = LiveOpLockConfig.from_project(project)
        if cfg is None:
            return ""
        status = default_live_op_lock_inspector().inspect(cfg)
        return status.reason if status.blocks else ""

    @staticmethod
    async def _notify_owner(project_id: str, key: str, **params: object) -> None:
        """EXEC-QUEUE-COMMIT-FAIL-1: koşu ortasında sahibine tek mesaj (best-effort)."""
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings
            from ...i18n import t

            safe = {k: str(v).replace("`", "'") for k, v in params.items()}
            await get_messenger().send_text(settings.owner_id, t(key, "tr", project=project_id, **safe))
        except Exception as _notify_err:  # noqa: BLE001
            logger.warning("BacklogExecutorAgent: %s bildirimi gönderilemedi: %s", key, _notify_err)

    async def _notify_refused(self, project: dict, project_id: str, reason: str, refusal: RunRefusal) -> None:
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings
            from ...i18n import t

            text = t(
                refusal.message_key, "tr",
                project=project.get("name") or project_id,
                reason=reason.replace("`", "'"),
            )
            await get_messenger().send_text(settings.owner_id, text)
        except Exception as _notify_err:  # noqa: BLE001
            logger.warning("BacklogExecutorAgent: %s ret bildirimi gönderilemedi: %s", refusal.label, _notify_err)

    async def _execute_item(
        self,
        item: BacklogItem,
        backlog_path: Path,
        project_root: str,
        sem: asyncio.Semaphore,
        dry_run: bool,
        file_lock: asyncio.Lock,
        progress: ProgressStore,
        call_engine: Callable[..., Awaitable[BridgeOutcome]],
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
            call_engine:   EXEC-ENGINE-PLUGGABLE-001 — koşunun motor çağrı noktası
                           (`EngineDispatcher.call`): motor, model ve effort orada bağlı.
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
                started_at = time.time()
                outcome = await fault_gate.guard(item["item_id"], partial(
                    call_engine,
                    item["item_id"], prompt,
                    session_id=f"executor_{item['item_id']}",
                    project_path=project_root,
                ))
                # EXEC-TOKEN-RECORD-1: başarılı ya da değil, her denemenin tüketimi yazılır.
                await self._record_item_token_usage(
                    item["item_id"], run_id, outcome.payload or {},
                    outcome=outcome_label(outcome), started_at=started_at, finished_at=time.time(),
                )
                if not outcome.ok:
                    return await self._handle_failure(
                        outcome.verdict, item, backlog_path, parser, file_lock,
                        progress, abort,
                        comments_path=Path(project_root) / COMMENTS_FILENAME,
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

    # ── EXEC-ENGINE-PLUGGABLE-001: kodlama motoru ────────────────────────

    @staticmethod
    def _notes_model(settings: object, project: dict, engine: str | None = None) -> str:
        """EXEC-NOTES-MODEL-FAMILY-1: not analizi modeli; aile adı ailenin güncel sürümüne çözülür.

        `backlog_notes_model` varsayılanı aile adıdır (`opus`). Motorun `resolve_model`'i takma adı
        sohbet kataloğundan çözer; orada `opus` bilinçli olarak eski sürümdür (`/model opus`,
        `model_catalog._STATIC_ALIASES`) ve analiz bu yüzden Opus 4.8 ile koşuyordu. Madde etiketleri
        gibi burada da aile adı `family_aliases()` (Claude Code'da `FAMILY_CURRENT_ALIASES`) ile
        güncel sürüme çevrilir; sabit sürüm (`opus55`) ya da tam kimlik olduğu gibi kalır.
        EXEC-ENGINE-CODEX-1: motor koşu parametresinden (varsa) okunur; Codex'te `opus` →
        `CODEX_FAMILY_MODELS` (eskiden "opus" adı Codex CLI'ye aynen gidip reddediliyordu).
        """
        alias = (getattr(settings, "backlog_notes_model", "") or "opus").strip()
        engine_id = (engine or "").strip() or ProjectEngineConfig.from_project(project).engine or DEFAULT_ENGINE_ID
        descriptor = get_engine_catalog().get(engine_id)
        families = descriptor.family_aliases() if descriptor is not None else {}
        return families.get(alias.lower(), alias)

    @staticmethod
    def _resolve_engine(
        project: dict, engine: str | None, model: str | None, effort: str | None, thinking: bool,
    ) -> EnginePlan:
        """Koşu parametresi > proje varsayılanı > claude-code (+ projenin yedek motoru). Bilinmeyen → ValueError."""
        return EngineSelectionResolver(get_engine_catalog()).plan(
            ProjectEngineConfig.from_project(project), engine, model, effort, thinking,
        )

    @staticmethod
    def _fallback_fields(plan: EnginePlan) -> dict:
        """EXEC-ENGINE-FALLBACK-001: yedek motor kayıtta yalnız ayarlıyken görünür."""
        return {"fallback_engine": plan.fallback.engine_id} if plan.fallback is not None else {}

    def _with_fallback(
        self,
        gate: FaultGatePort,
        plan: EnginePlan,
        dispatcher: EngineDispatcher,
        project: dict,
        project_id: str,
        project_root: str,
        progress: ProgressStore,
        abort: RunAbort,
    ) -> FaultGatePort:
        """EXEC-ENGINE-FALLBACK-001: yedek yoksa kapı aynen döner (bugünkü davranış)."""
        if plan.fallback is None:
            return gate

        async def audit_rules(switch: EngineSwitch) -> None:
            await self._audit_rules(switch.to, project, project_id, project_root, progress)

        return FallbackGate(
            inner=gate,
            dispatcher=dispatcher,
            fallback=plan.fallback,
            abort=abort,
            listeners=(
                EngineSwitchMessenger(progress=progress, project=project.get("name") or project_id),
                audit_rules,
            ),
        )

    @staticmethod
    def _create_dispatcher(
        selection: EngineSelection, context_policy: ContextFlagsPolicy | None = None,
    ) -> EngineDispatcher:
        """Koşunun motor çağrı noktası — Bridge istemcileri koşunun ayarlarıyla kurulur.

        `context_policy` (EXEC-MINIMAL-CONTEXT-1): verilmezse bağlam bayrağı gönderilmez.
        """
        settings = get_settings()
        factory = EngineFactory(settings, partial(_item_timeout_seconds, settings), context_policy)
        return EngineDispatcher(selection, factory.create)

    async def _audit_rules(
        self, selection: EngineSelection, project: dict, project_id: str, project_root: str,
        progress: ProgressStore,
    ) -> None:
        """Claude dışı motorda AGENTS.md eksik / çok kısaysa koşu başında uyar (koşu sürer)."""
        if selection.descriptor.reads_claude_md:
            return
        try:
            warning = RulesFileAudit().check(project_root)
            if warning is None:
                return
            logger.warning(
                "BacklogExecutorAgent: %s — motor %s CLAUDE.md okumaz ve AGENTS.md %s",
                project_id, selection.engine_id, warning.value,
            )
            await progress.update(engine_warning=warning.value)
            from ...adapters.messenger import get_messenger
            from ...config import settings
            from ...i18n import t

            await get_messenger().send_text(settings.owner_id, t(
                f"backlog.engine_rules_{warning.value}", "tr",
                project=project.get("name") or project_id, engine=selection.engine_id,
            ))
        except Exception as exc:  # noqa: BLE001 — uyarı best-effort; koşuyu bozmasın
            logger.warning("BacklogExecutorAgent: kural dosyası denetimi başarısız: %s", exc)

    @staticmethod
    def _engine_summary_lines(
        translate: Callable[..., str], lang: str, dispatcher: EngineDispatcher, progress: dict,
    ) -> list[str]:
        """Kapanış bildiriminde motor satırı (varsayılan dışı motorda) + yedeğe geçişler."""
        lines = [
            translate("backlog.engine_switched_line", lang, from_engine=sw.get("from"), to_engine=sw.get("to"))
            for sw in progress.get("engine_switches") or []
        ]
        current = dispatcher.current
        if current.engine_id != DEFAULT_ENGINE_ID:
            lines.append(translate("backlog.engine_line", lang, engine=current.label))
        return lines

    def _create_fault_gate(
        self, project: dict, project_id: str, progress: ProgressStore, abort: RunAbort,
        dispatcher: EngineDispatcher,
    ) -> FaultGatePort:
        """EXEC-NET-RESILIENCE-1: koşunun bağlantı bekleme kapısını kur.

        `BACKLOG_FAULT_WAIT_SECONDS=0` → boş kapı (`NO_FAULT_WAIT`): hiçbir şey
        yoklanmaz, davranış özellikten öncekiyle aynıdır. Yoklanan dış uç koşunun
        o anki motorundan gelir (EXEC-ENGINE-PROBE-1).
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
            probe=build_connectivity_probe(
                settings, upstream=CurrentEngineUpstream(lambda: dispatcher.current.descriptor, settings),
            ),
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
        comments_path: Path | None = None,
    ) -> bool | None:
        """AUDIT-004: Sınıflandırılmış hatayı doğru yola yönlendir.

        Returns:
            False → item hatası (sayaç arttı, ``failed`` sayılır).
            None  → koşu hatası (item'a dokunulmadı, ``skipped`` sayılır) ya da
                    EXEC-ITEM-MODEL-1 engelli madde (sayaçsız `[ ]` + not, ``skipped``).
        """
        if verdict.blocked:
            await BlockedItemRecorder().record(
                item, verdict.reason, backlog_path=backlog_path, parser=parser,
                file_lock=file_lock, progress=progress, comments_path=comments_path,
            )
            return None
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
        # EXEC-FORCE-CANCEL-1: zorla kesilen madde başarısız deneme sayılmaz (sayaç artmaz,
        # `[~]` zorla iptalin temizliğinde `[ ]`'e döner).
        from ...guards.runtime_state import is_backlog_force_cancel_requested
        project_id = progress.snapshot().get("project_id")
        if project_id and is_backlog_force_cancel_requested(project_id):
            return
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
        *,
        task_type: str = TASK_TYPE_ITEM,
        attempt: int = 1,
        outcome: str = OUTCOME_OK,
        started_at: float | None = None,
        finished_at: float | None = None,
    ) -> None:
        """Bridge yanıtından denemenin token satırlarını yazar (EXEC-TOKEN-RECORD-1).

        TOKEN-PER-ITEM-1: hata durumunda sessizce atlar — token kaydı kritik değil.
        Başarısız deneme de (`outcome` "ok" değil) satır yazar; alt ajan tüketimi ayrı
        `subagent` satırına düşer (`_token_record.py`).
        """
        await self._token_recorder.record(
            AttemptInfo(
                task_id=item_id, run_id=run_id, task_type=task_type, attempt=attempt,
                outcome=outcome, started_at=started_at, finished_at=finished_at,
            ),
            payload,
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
            f"{self._blocked_rule(item)}"
            f"- Tüm git komutları `git -C \"{project_root}\" ...` formatında — başka dizinde git ÇALIŞTIRMA, başka repo'ya dokunma.\n"
            f"- `git -C \"{project_root}\" status --porcelain` boşsa (hiç değişiklik yok) commit ATMA, durumu raporla ve bitir.\n"
            f"- `git -C \"{project_root}\" remote` boşsa commit ATMA; doluysa Conventional Commit mesajıyla (`feat:`/`fix:`/`refactor:`/`chore:`) commit at.\n"
            f"- `git push` YAPMA (kullanıcı ayrıca isterse yapılır).\n"
            f"{self._test_parallelism_rule()}"
            f"{self._reading_economy_rule()}"
            f"{self._migration_stamp_rule(item, project_root)}"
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
    def _blocked_rule(item: BacklogItem) -> str:
        """EXEC-ITEM-MODEL-1: "engelli" sözleşmesi (+ metinde tetikleyici izi varsa doğrulama isteği)."""
        rule = BacklogExecutorAgent._dependency_note(item) + (
            "- Maddenin ön koşulu / tetikleyicisi sağlanmamışsa (bağımlı olduğu iş bitmemiş, beklenen "
            "karar, anahtar, dosya ya da dış olay yok) işi YAPMA, değişiklik ve commit bırakma; son "
            "satıra `STATUS: blocked — <kısa neden>` yaz. Bu başarısızlık sayılmaz: executor maddeyi "
            "sayaçsız bekletir ve nedeni not eder. Yalnız gerçekten ön koşul eksikse kullan; işin "
            "kendisi zorsa ya da hata aldıysan `STATUS: failed` yaz.\n"
        )
        hint = trigger_hint(item["text"])
        if hint:
            rule += (
                f"- Bu maddenin metninde ön koşul / tetikleyici ifadesi var (`{hint}`): işe başlamadan "
                f"önce koşulun gerçekten sağlandığını doğrula; sağlanmıyorsa `STATUS: blocked — <neden>` "
                f"ile bitir.\n"
            )
        return rule

    @staticmethod
    def _dependency_note(item: BacklogItem) -> str:
        """EXEC-ITEM-DEPS-1: madde ancak bağımlılığı birleşince dağıtılır; ajan bunu bilsin."""
        deps = declared_dependencies(item)
        if not deps:
            return ""
        listed = ", ".join(f"`{dep}`" for dep in deps)
        return (
            f"- Bu maddenin beyanlı bağımlılıkları ({listed}) taban dala birleşti; kodları bu çalışma "
            f"ağacında bulunur (arşivlenmiş olabilir). `STATUS: blocked` demeden önce kodu ara, "
            f"`git log` ile doğrula.\n"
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
    def _reading_economy_rule() -> str:
        """EXEC-PROMPT-READ-ECONOMY-1: okunan her çıktı sonraki her turda yeniden okunur.

        Gece ölçümünde tokenin ~%46'sı keşif çıktılarının yeniden okunmasıydı; çok araçlı çağrı
        oranı %4, 20k karakteri aşan keşif çıktısı ~130. Üç kısa yönerge bu kalemleri hedefler.
        """
        return (
            "- Okuma ekonomisi: birbirinden bağımsız okumaları (dosya, grep, ls) tek mesajda paralel "
            "araç çağrılarıyla yap.\n"
            "- 400 satırı aşan dosyada önce `grep -n` ile yeri bul, sonra yalnız o aralığı oku "
            "(`sed -n 'a,bp'` ya da Read offset/limit).\n"
            "- Aynı dosyayı yeniden okuma; ilk okumada gerekeni not al.\n"
        )

    @staticmethod
    def _migration_stamp_rule(item: BacklogItem, project_root: str) -> str:
        """EXEC-MIGRATION-TIMESTAMP-UNIQUE-001: göç dizini olan projede maddeye özgü göç damgası."""
        return default_migration_stamp_rule().render(Path(project_root), item["item_id"])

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
