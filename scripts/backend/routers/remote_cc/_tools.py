"""Remote CC tool registry — `/remote-cc/tools/{tool}` için ilk tool seti (RCC-4).

`guards/commands/registry.py` ile birebir aynı OCP deseni: her tool tek bir
sınıf (`tool_id`, `required_scope`, `param_model`, `async execute(params) -> dict`).
Yeni tool eklemek için yeni bir dosya + `from ._tools import registry` +
`registry.register(MyTool())` yeterlidir — bu dosyaya (Protocol/Registry
kısmına) dokunulmaz.

Bu registry'yi tüketen route `_tools_dispatch.py`'dedir (RCC-10) —
`Depends(remote_cc_jwt_guard)` + `claims.scope` içinde `tool.required_scope`
kontrolünden (`_require_tool_scope`) SONRA `registry.dispatch(tool_id, body)`
çağırır. RCC-5..9 arasında bu route hiç yazılmamıştı (bkz.
EXECUTORS_COMMENTS.md RCC-5/6/8/9 notları) — o boşluk artık kapandı.

İlk set (research/remote-cc-api_2026-08-10.md §3, §6, §8):
  backlog_run    (scope backlog:run)  — BacklogExecutorAgent.run()'ı arka planda
                                         başlatır, `remote_cc_jobs` job_id döner
                                         (tek uzun-koşan tool → job modeli).
  backlog_status (scope backlog:read) — AgentLifecycleManager.list_runs() +
                                         projeye özel progress dosyası (senkron).
  git_push       (scope git:push)     — GitOps.push() (force YOK); yalnızca
                                         DB'de kayıtlı proje İLE
                                         `remote_cc_git_push_allowed_projects_set`
                                         (config allowlist) kesişiminde çalışır
                                         (senkron; research doc §7 açık sorusunun
                                         kararı).
  agents_active  (scope agents:read)  — AgentLifecycleManager.list_active_runs()
                                         (senkron).

Audit/tam kayıt (RCC-6): `remote_cc.log`, `_tools_dispatch.py`'nin (RCC-10)
route'una düşen TÜM istekleri (reddedilenler dahil) `RemoteCcAuditMiddleware`
üzerinden otomatik kapsar (`remote_cc_tool` alanı artık `stash_audit_state`
ile dolduruluyor). Ayrıca tek senkron çağrı noktası olan `GitPushTool.execute()`
kendi başına `root_actions.log`'a yazıyor + owner'a Telegram bildirimi
gönderiyor (research doc §4.1: hassas tool çağrıları için ek denetim izi) —
bkz. `_append_root_action_log`/`_notify_git_push`.

RCC-7 (bu dosyada tamamlandı): `BacklogRunParams.callback_url` verilirse
`_run_backlog_job` job done/failed olduğunda
`features/remote_cc/job_callback.py::fire_job_callback` ile HMAC-imzalı
webhook POST'u tetikler — `_chat_job.py::_run_chat_job` ile aynı yerleşim deseni.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field, ValidationError, field_validator

# RCC-FILES-1: `root_actions.log` yazıcısı `_audit_log.py`'ye taşındı (tek kopya —
# `_tools_files.py`'nin file_put/file_get tool'ları da aynı denetim izini yazar).
# Buradaki takma ad, mevcut çağrı noktalarını ve `patch.object(_tools,
# "_append_root_action_log", ...)` yapan testleri değiştirmeden korur.
from ...features.backlog_executor._auto_continue import (
    BACKLOG_AUTO_CONTINUE_LIMIT,
    normalize_auto_continue,
)
from ...features.backlog_executor.engines import normalize_engine_id
from ...features.backlog_executor.routing.vocabulary import normalize_force_model
from ...features.backlog_executor.parallel_policy import (
    current_limits,
    validate_backlog_parallel,
)
from ...task_lifecycle import background_tasks
from ._audit_log import append_root_action_log as _append_root_action_log
from ._caller import caller_scope, current_caller_id, current_caller_ip
from ._job_runner import JobRunner

logger = logging.getLogger(__name__)

# AUDIT-026: `queued → running` kapısı `_chat_job.py` ile ortak.
_JOB_RUNNER = JobRunner("remote_cc backlog_run")

# RCC-DETECT-1: her tool çağrısı owner'a tek satırlık bildirim üretir —
# dispatch tek çıkış noktası olduğu için yeni bir tool eklendiğinde bildirim
# KENDİLİĞİNDEN gelir (OCP; önceden yalnızca git_push/file_put/file_get
# bildirim gönderiyordu, backlog_run/logs/health/file_list/file_roots
# tamamen sessizdi).
#
# Aşağıdaki tool'lar kendi ZENGİN bildirimlerini gönderir (dal, yol, boyut,
# sonuç) — jenerik satır onların üstüne ikinci bir bildirim koymasın.
_SELF_NOTIFYING_TOOLS = frozenset({"git_push", "file_put", "file_get"})

# Bildirimde gösterilmeyecek parametreler — base64 gövde vb. (`file_put`)
# tek satırlık bir Telegram mesajına sığmaz ve zaten kendi bildirimi var.
_PARAM_PREVIEW_SKIP_KEYS = frozenset({"content", "content_b64", "data", "body", "base64"})
_PARAM_PREVIEW_VALUE_LIMIT = 40
_PARAM_PREVIEW_TOTAL_LIMIT = 160


def _summarize_tool_params(raw_params: dict) -> str:
    """Tool parametrelerinin bildirim için kısaltılmış tek satırlık özeti."""
    if not isinstance(raw_params, dict) or not raw_params:
        return ""
    parts: list[str] = []
    for key, value in raw_params.items():
        if key in _PARAM_PREVIEW_SKIP_KEYS:
            continue
        text = str(value).replace("\n", " ")
        if len(text) > _PARAM_PREVIEW_VALUE_LIMIT:
            text = text[:_PARAM_PREVIEW_VALUE_LIMIT] + "…"
        parts.append(f"{key}={text}")
    if not parts:
        return ""
    summary = " ".join(parts)
    if len(summary) > _PARAM_PREVIEW_TOTAL_LIMIT:
        summary = summary[:_PARAM_PREVIEW_TOTAL_LIMIT] + "…"
    return f" · {summary}"


async def _notify_tool_call(tool_id: str, raw_params: dict, client_id: str | None, ip: str | None) -> None:
    """Jenerik "uzak tool çağrıldı" bildirimi (RCC-DETECT-1)."""
    if tool_id in _SELF_NOTIFYING_TOOLS:
        return
    from ...features.remote_cc.notify import get_remote_cc_notifier

    await get_remote_cc_notifier().routine(
        "remote_cc.tool_call_notify",
        source_ip=ip,
        tool=tool_id,
        client_id=client_id or "?",
        params=_summarize_tool_params(raw_params),
    )

# Effort whitelist — internal_router.py::_validate_effort ile aynı sözleşme.
# Bilinçli olarak kopyalanmış: internal_router bir route dosyası, paylaşılan
# util modülü değil (BacklogExecutorAgent._run_locked de kendi whitelist'ini
# ayrıca taşıyor — aynı desen).
_VALID_EFFORT_VALUES = frozenset({"low", "medium", "high", "xhigh", "max"})


def _validate_effort(value: str | None) -> str | None:
    """Effort string'ini whitelist'e karşı doğrula; 'off'/boş → None."""
    if value is None:
        return None
    v = value.strip().lower()
    if not v or v == "off":
        return None
    if v not in _VALID_EFFORT_VALUES:
        raise ValueError(
            f"Geçersiz effort seviyesi: {value!r}. "
            f"Kabul edilenler: {sorted(_VALID_EFFORT_VALUES)} | off"
        )
    return v


def _validate_callback_url(value: str | None) -> str | None:
    """callback_url'in temel biçimini doğrula (RCC-7) — https:// zorunlu.

    Host allowlist kontrolü BURADA yapılmaz (admin config'i, job oluşturma
    anında stale olabilirdi) — gönderim anında
    `features/remote_cc/job_callback.py::RemoteCcJobCallbackNotifier._is_allowed`
    içinde yapılır.
    """
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if not v.startswith("https://"):
        raise ValueError("callback_url https:// ile başlamalı")
    return v


class RemoteCcToolError(Exception):
    """Tool execute() sırasında beklenen (istemci) hata — dispatcher HTTP'ye çevirir.

    `code` makine tarafından okunabilir kısa bir tanımlayıcıdır (örn.
    "project_not_found"); istemciye gösterilmesi güvenli metin `message`'dadır.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@runtime_checkable
class RemoteCcTool(Protocol):
    tool_id:        str
    required_scope: str
    param_model:    type[BaseModel]

    async def execute(self, params: Any) -> dict:
        """Tool'u çalıştır; sonucu (uzun işler için `{"job_id": ...}`) dict olarak döndür."""
        ...


class RemoteCcToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, RemoteCcTool] = {}

    def register(self, tool: RemoteCcTool) -> None:
        # guards/commands/registry.py::CommandRegistry.register ile aynı gerekçe:
        # isinstance() Protocol'ün tamamını (tool_id, required_scope, param_model,
        # execute) doğrular — eksik required_scope sessizce scope kontrolünü
        # bypass eder (güvenlik riski).
        if not isinstance(tool, RemoteCcTool):
            tool_id = getattr(tool, "tool_id", repr(tool))
            raise TypeError(
                f"Tool {tool_id!r} RemoteCcTool Protocol'ünü karşılamıyor. "
                "tool_id (str), required_scope (str), param_model (type[BaseModel]) "
                "ve async execute(params) zorunlu."
            )
        self._tools[tool.tool_id] = tool
        logger.debug("remote_cc tool kaydedildi: %s", tool.tool_id)

    def get(self, tool_id: str) -> RemoteCcTool | None:
        return self._tools.get(tool_id)

    def all_ids(self) -> list[str]:
        return list(self._tools.keys())

    async def dispatch(
        self,
        tool_id: str,
        raw_params: dict,
        *,
        caller_client_id: str | None = None,
        caller_ip: str | None = None,
    ) -> dict:
        """Ham (JSON'dan gelen) params'ı doğrula ve tool'u çalıştır.

        RCC-5'in `/remote-cc/tools/{tool}` route'unun tek çağrı noktası olması
        beklenir. Scope kontrolü (`tool.required_scope` in `claims.scope`)
        dispatch'ten ÖNCE route/guard katmanında yapılmalıdır — bu metot
        yalnızca param şeması doğrulaması + execute() yapar.

        RCC-JOBOWN-1: `caller_client_id` (çağıran JWT'nin `sub`'ı) execute()
        süresince istek kapsamlı bağlama konur — job AÇAN tool'lar kaydı
        sahibiyle etiketleyebilsin diye (bkz. `_caller.py`). Tool imzaları
        değişmez.

        RCC-DETECT-1: parametreler doğrulandıktan SONRA, execute()'tan önce
        owner'a tek satırlık bildirim gider (`_notify_tool_call`) — böylece
        şema hatasıyla reddedilen çağrılar bildirim üretmez ama gerçekten
        çalışan her tool (yenileri dahil) üretir.
        """
        tool = self.get(tool_id)
        if tool is None:
            raise RemoteCcToolError("tool_not_found", f"Bilinmeyen tool: {tool_id!r}")
        try:
            parsed = tool.param_model.model_validate(raw_params)
        except ValidationError as exc:
            raise RemoteCcToolError("invalid_params", str(exc)) from exc
        await _notify_tool_call(tool_id, raw_params, caller_client_id, caller_ip)
        with caller_scope(caller_client_id, caller_ip):
            return await tool.execute(parsed)


registry = RemoteCcToolRegistry()


# ══════════════════════════════════════════════════════════════════
# backlog_run — arka planda BacklogExecutorAgent, job_id döner
# ══════════════════════════════════════════════════════════════════


class BacklogRunParams(BaseModel):
    project_id: str
    prefix:     str = ""
    max_items:  int = Field(default=0, ge=0, le=100)
    # EXEC-PARALLEL-CAP-1 / -HW-1: 1..max; onay eşiğinin üstü `confirm_high_parallel: true`
    # ister (menüdeki "owner misin?" onayının rcc karşılığı). Sınırlar donanımdan hesaplanır
    # (parallel_policy.current_limits()) — 15 GB / 16 iş parçacığında 6 / onay > 4.
    parallel:   int = 2
    confirm_high_parallel: bool = False
    dry_run:    bool = False
    # EXEC-AUTO-CONTINUE-1: koşu bitince açık madde kalırsa aynı ayarlarla en çok kaç
    # koşu daha (0–3; 0 = devam yok). Menüdeki "otomatik devam edilsin mi?" sorusunun
    # rcc karşılığı. Verilmezse BACKLOG_AUTO_CONTINUE_MAX; ayarı aşan değer ayara çekilir.
    # `false` = 0, `true` = varsayılan.
    auto_continue: int | None = Field(default=None, ge=0, le=BACKLOG_AUTO_CONTINUE_LIMIT)
    model:      str | None = None
    effort:     str | None = None
    # EXEC-ENGINE-PLUGGABLE-001: kodlama motoru ("claude-code" | "codex" | "gemini" |
    # "cursor-agent" | "antigravity" | "aider-ollama" | "opencode-ollama"). Verilmezse
    # projenin varsayılanı (metadata.executor_engine), o da yoksa claude-code. `model`
    # seçilen motor için yorumlanır (alias ya da CLI'nin model kimliği).
    engine:     str | None = None
    # EXEC-ITEM-MODEL-1: bütün maddeleri bu model / effort'la zorla (madde etiketi `[@opus/high]`
    # ve kural tablosunun önünde). Verilmezse madde başı seçim açık (etiket > kural > model/effort).
    force_model:  str | None = None
    force_effort: str | None = None
    # EXEC-POSTRUN-NOTES-1: koşu temiz bitince executor notlarını analiz et.
    analyze_comments: bool = False
    # RCC-7: job done/failed olduğunda opsiyonel webhook bildirimi (bkz.
    # features/remote_cc/job_callback.py).
    callback_url: str | None = Field(default=None, max_length=2048)

    @field_validator("parallel")
    @classmethod
    def _check_parallel(cls, v):
        return validate_backlog_parallel(v)

    @field_validator("effort", "force_effort", mode="before")
    @classmethod
    def _check_effort(cls, v):
        return _validate_effort(v)

    @field_validator("force_model", mode="before")
    @classmethod
    def _check_force_model(cls, v):
        return normalize_force_model(v)

    @field_validator("callback_url")
    @classmethod
    def _check_callback_url(cls, v):
        return _validate_callback_url(v)

    @field_validator("engine", mode="before")
    @classmethod
    def _check_engine(cls, v):
        return normalize_engine_id(v)

    @field_validator("auto_continue", mode="before")
    @classmethod
    def _check_auto_continue(cls, v):
        # Yalnız boole çevrilir (false = 0, true = varsayılan); geri kalanı şema doğrular.
        return normalize_auto_continue(v) if isinstance(v, bool) else v


async def _run_backlog_job(job_id: str, params: BacklogRunParams) -> None:
    """`backlog_run` tool'unun arka plan görevi — job'ı running → done/failed günceller.

    RCC-7: `params.callback_url` verildiyse terminal durum geçişinin hemen
    ardından `fire_job_callback` çağrılır (best-effort, hiçbir İstisna
    fırlatmaz) — `_chat_job.py::_run_chat_job` ile aynı yerleşim deseni.

    RCC-JOBCANCEL-1 / AUDIT-007: `queued → running` geçişinin iptal koruması
    `_job_runner.py::JobRunner.claim()`'dedir (AUDIT-026) — `_chat_job.py` ile
    ORTAK, gerekçesi o modülün docstring'inde. Job zaten `running`a geçtikten
    SONRA gelen bir cancel ayrı bir yoldan işler:
    `runtime_state.request_backlog_cancel` (cooperative — `_job_cancel.py`),
    bu fonksiyonun kendisi değiştirilmez.
    """
    from ...config import settings
    from ...features.backlog_executor.runner import BacklogExecutorAgent
    from ...features.remote_cc.job_callback import fire_job_callback
    from ...store.repositories import remote_cc_job_repo

    if not await _JOB_RUNNER.claim(job_id):
        return

    # SEC-SKILL-P16A-018: kapanış adımı `git add -u` + ileri sarma push'u yapar — rcc kanalında
    # bu, `git_push` tool'uyla aynı izin listesine tabidir; listede olmayan projede kapanış koşmaz.
    closing_allowed = params.project_id in settings.remote_cc_git_push_allowed_projects_set
    try:
        result = await BacklogExecutorAgent().run(
            params.project_id,
            prefix=params.prefix,
            max_items=params.max_items,
            parallel=params.parallel,
            dry_run=params.dry_run,
            model=params.model,
            effort=params.effort,
            # Thinking, effort verilmişse otomatik açılır — remote_cc tool
            # yüzeyi ayrı bir thinking parametresi almaz (research doc'taki
            # minimal param seti: project/prefix/max_items/parallel/model/effort).
            thinking=bool(params.effort),
            auto_continue=params.auto_continue,
            # Motor verilmediyse çağrı bugünküyle aynı kalır (runner projenin varsayılanına bakar).
            **({"engine": params.engine} if params.engine else {}),
            **({"force_model": params.force_model} if params.force_model else {}),
            **({"force_effort": params.force_effort} if params.force_effort else {}),
            **({"analyze_comments": True} if params.analyze_comments else {}),
            allow_closing=closing_allowed,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("remote_cc backlog_run: job %s başarısız", job_id)
        await remote_cc_job_repo.remote_cc_job_update_status(
            job_id, "failed", result=str(exc)[:500],
        )
        await fire_job_callback(params.callback_url, job_id)
        return

    summary = f"completed={result['completed']} failed={result['failed']} total={result['total']}"
    # EXEC-WT-1: worktree modunda birleştirilemeyen dallar job sonucunda da görünsün
    # (BACKLOG'da "⚠️ birleştirilemedi" işaretli; dal korunur, elle birleştirilmeli).
    if result.get("unmerged_branches"):
        summary += " unmerged=" + ",".join(result["unmerged_branches"])
    # EXEC-ORPHAN-1: önceki koşulardan kalan sahipsiz dal / takılı [~] sessiz kalmasın.
    orphans = result.get("orphans") or {}
    if orphans.get("orphan_branches") or orphans.get("stuck_items"):
        summary += f" orphans={orphans['orphan_branches']} stuck={orphans['stuck_items']}"
    # EXEC-AUTO-CONTINUE-1: zincir yürüdüyse sayaçlar bütün koşuların toplamıdır —
    # kaç otomatik devam yapıldığı ve neden durduğu job sonucunda da görünsün.
    chain = result.get("chain") or {}
    if chain.get("auto_continues"):
        summary += (
            f" auto_continues={chain['auto_continues']}/{chain.get('max_auto_continues')}"
            f" stop={chain.get('stop')} open={chain.get('open_items', 0)}"
        )
    # RCC-BACKLOG-FK-1: `remote_cc_jobs.run_id` → `agent_runs(id)` FK'lidir; buraya
    # runner'ın progress UUID'si (`run_id`) değil lifecycle'ın `agent_run_id`'si
    # yazılır. Eskiden `run_id` yazılıyordu → IntegrityError → fire-and-forget
    # task ölüyor, job sonsuza dek `running` kalıyordu (2026-08-16 teşhisi).
    # Terminal durum yazımı ASLA sessizce başarısız olmamalı: FK/DB hatasında
    # run_id'siz tekrar dene, o da olmazsa 'failed' + log — job takılı kalmaz.
    agent_run_id = result.get("agent_run_id") or None
    try:
        await remote_cc_job_repo.remote_cc_job_update_status(
            job_id, "done", result=summary, run_id=agent_run_id,
        )
    except Exception:  # noqa: BLE001
        logger.exception(
            "remote_cc backlog_run: job %s 'done' yazılamadı (run_id=%r) — run_id'siz tekrar",
            job_id, agent_run_id,
        )
        try:
            await remote_cc_job_repo.remote_cc_job_update_status(job_id, "done", result=summary)
        except Exception as exc2:  # noqa: BLE001
            logger.exception("remote_cc backlog_run: job %s terminal durum yazılamadı", job_id)
            try:
                await remote_cc_job_repo.remote_cc_job_update_status(
                    job_id, "failed", result=f"{summary}; status-write-error: {str(exc2)[:200]}",
                )
            except Exception:  # noqa: BLE001
                pass
    await fire_job_callback(params.callback_url, job_id)


class BacklogRunTool:
    """BACKLOG.md item'larını arka planda çalıştırır — tek uzun-koşan tool, job_id döner."""

    tool_id        = "backlog_run"
    required_scope = "backlog:run"
    param_model    = BacklogRunParams

    async def execute(self, params: BacklogRunParams) -> dict:
        from ...features.backlog_executor._last_settings import remember_launch
        from ...store.repositories import remote_cc_job_repo
        from ...store.repositories.project_repo import project_get

        limits = current_limits()
        if limits.needs_confirm(params.parallel) and not params.confirm_high_parallel:
            raise RemoteCcToolError(
                "high_parallel_needs_confirm",
                f"parallel={params.parallel} {limits.confirm_above}'ün üstünde: her slot ayrı "
                f"worktree + pnpm install + DB kopyası + doğrulama demek, sunucu belleği "
                f"(~{limits.ram_gb:.0f} GB) dolabilir. Bilerek istiyorsan "
                f"`\"confirm_high_parallel\": true` ekle; değilse parallel ≤ "
                f"{limits.confirm_above} kullan.",
            )

        project = await project_get(params.project_id)
        if project is None:
            raise RemoteCcToolError("project_not_found", f"Proje bulunamadı: {params.project_id!r}")

        job_id = await remote_cc_job_repo.remote_cc_job_create(
            self.tool_id,
            params_summary=(
                f"project={params.project_id} prefix={params.prefix or '-'} "
                f"max_items={params.max_items} parallel={params.parallel}"
                + ("" if params.auto_continue is None else f" auto_continue={params.auto_continue}")
                + ("" if params.engine is None else f" engine={params.engine}")
                + ("" if params.force_model is None else f" force_model={params.force_model}")
                + ("" if params.force_effort is None else f" force_effort={params.force_effort}")
                + (" analyze_comments=yes" if params.analyze_comments else "")
            ),
            # RCC-JOBOWN-1: job sahibi = bu tool'u çağıran JWT'nin `sub`'ı
            # (`_caller.py`, dispatch tarafından kurulur).
            client_id=current_caller_id(),
            # RCC-JOBCANCEL-1: `POST /jobs/{id}/cancel` bunu
            # `runtime_state.request_backlog_cancel(project_id)`'a çözer.
            project_id=params.project_id,
        )
        # Ateşle-unut: olay döngüsü göreve yalnız zayıf referans tutar; güçlü referansı
        # `background_tasks()` kümesi tutar, görev bitince bırakır (S7502).
        background_tasks().spawn(_run_backlog_job(job_id, params))
        # EXEC-LAST-SETTINGS-1: sihirbazın "en son ayarlar"ı rcc koşusunu da bilir. thinking
        # `_run_backlog_job`'daki kuralla aynı: effort verilmişse açık.
        remember_launch({
            **params.model_dump(exclude={"callback_url", "confirm_high_parallel"}),
            "thinking": bool(params.effort),
        })
        logger.info(
            "remote_cc backlog_run: job_id=%s project_id=%s prefix=%r",
            job_id, params.project_id, params.prefix,
        )
        return {"job_id": job_id, "status": "queued"}


registry.register(BacklogRunTool())


# ══════════════════════════════════════════════════════════════════
# backlog_status — ilerleme dosyası + son run'lar (senkron)
# ══════════════════════════════════════════════════════════════════


class BacklogStatusParams(BaseModel):
    project_id: str


def _read_backlog_progress(project_id: str) -> dict | None:
    """Projeye özel `backlog_progress_{id}.json` dosyasını oku; yoksa/bozuksa None.

    `BacklogExecutorAgent._progress_file_path` ile aynı dosya; yol formülü
    `internal_router.py::_read_backlog_project_status` deseniyle burada da
    ayrıca hesaplanır (private bir runner sembolüne çapraz-modül bağımlılık
    kurulmaz) — tek fark `settings.resolved_data_dir` kullanılması (K6 merkezi
    yol yönetimi, `Path(__file__).parent × N` yerine).
    """
    from ...config import settings

    path = settings.resolved_data_dir / f"backlog_progress_{project_id}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("remote_cc backlog_status: progress dosyası okunamadı: %s", exc)
        return None


async def _backlog_orphans(project: dict, progress: dict | None) -> dict | None:
    """EXEC-ORPHAN-1 özeti: koşu sürüyorsa progress'teki (koşu başı) tespit, değilse canlı tarama."""
    if progress and progress.get("status") == "running":
        return progress.get("orphans")
    try:
        from ...config import settings
        from ...features.backlog_executor._orphans import (
            orphan_mode_from_settings,
            project_orphan_status,
        )

        return await project_orphan_status(
            project["path"], (progress or {}).get("backlog_file"), orphan_mode_from_settings(settings),
        )
    except Exception as exc:  # noqa: BLE001 — durum aracı tarama yüzünden hata vermesin
        logger.debug("remote_cc backlog_status: sahipsiz dal taraması başarısız: %s", exc)
        return None


class BacklogStatusTool:
    """Bir projenin backlog executor ilerleme + son run'larını döndürür."""

    tool_id        = "backlog_status"
    required_scope = "backlog:read"
    param_model    = BacklogStatusParams

    async def execute(self, params: BacklogStatusParams) -> dict:
        from ...features.orchestrator.core import AgentLifecycleManager
        from ...store.repositories.project_repo import project_get

        project = await project_get(params.project_id)
        if project is None:
            raise RemoteCcToolError("project_not_found", f"Proje bulunamadı: {params.project_id!r}")

        recent_runs = await AgentLifecycleManager().list_runs(project_id=params.project_id, limit=10)
        backlog_runs = [r for r in recent_runs if r.get("agent_type") == "backlog_executor"]

        progress = _read_backlog_progress(params.project_id)
        return {
            "project_id": params.project_id,
            "progress":   progress,
            # EXEC-ORPHAN-1: sahipsiz exec/ dalları + takılı [~] (koşu sürerken koşu
            # başındaki tespit, değilse canlı tarama).
            "orphans":    await _backlog_orphans(project, progress),
            "recent_runs": [
                {
                    "id":           r["id"],
                    "status":       r["status"],
                    "started_at":   r.get("started_at"),
                    "completed_at": r.get("completed_at"),
                    "duration_ms":  r.get("duration_ms"),
                    "error_msg":    r.get("error_msg"),
                }
                for r in backlog_runs[:5]
            ],
        }


registry.register(BacklogStatusTool())


# ══════════════════════════════════════════════════════════════════
# git_push — GitOps.push(), force YOK (senkron)
# ══════════════════════════════════════════════════════════════════


class GitPushParams(BaseModel):
    project_id: str


async def _notify_git_push(project_id: str, branch: str, ok: bool) -> None:
    """git_push çağrısı için tek satırlık owner bildirimi (RCC-6, `remote_cc_notify_owner` ile kapatılabilir).

    RCC-DETECT-1: gönderim `RemoteCcOwnerNotifier`'a devredildi — kaynak IP
    satırı ve `logger.warning` seviyesinde hata izi oradan gelir.
    """
    from ...features.remote_cc.notify import get_remote_cc_notifier

    await get_remote_cc_notifier().routine(
        "remote_cc.git_push_notify",
        source_ip=current_caller_ip(),
        project_id=project_id, branch=branch, result="ok" if ok else "failed",
    )


class GitPushTool:
    """Bir projenin mevcut branch'ini remote'a push'lar — force YOK.

    Yalnızca DB'de kayıtlı proje İLE `remote_cc_git_push_allowed_projects_set`
    (config allowlist) kesişiminde çalışır (research doc §7 açık sorusunun
    kararı). Force push zaten `features/git_ops.py::GitOps`'ta hiç yok
    (GUARDRAILS uyumu, bkz. o modülün docstring'i) — bu tool ayrıca bir
    `force` parametresi de kabul etmez.

    RCC-6: hassas bir tool olduğu için normal `remote_cc.log` audit satırının
    (middleware, tüm route'lar için) ÜSTÜNE ek olarak `root_actions.log`'a da
    yazar + owner'a tek satırlık Telegram bildirimi gönderir.

    PUSHLOCK-1: Depo `<git-common-dir>/push-lock` ile kilitliyse burada
    `push_locked` hatası fırlatılır (HTTP 400 + `{"code","message"}`), böylece
    uzak istemci `{"ok": false}` gövdesini gözden kaçıramaz. `GitOps.push()`
    içindeki kontrol yine de yerinde duruyor — bu tool bypass edilse bile
    (örn. `/git_push` komutu) yasak uygulanır.
    """

    tool_id        = "git_push"
    required_scope = "git:push"
    param_model    = GitPushParams

    async def execute(self, params: GitPushParams) -> dict:
        from ...config import settings
        from ...features.git_ops import GitOps
        from ...features.git_push_lock import get_push_lock
        from ...store.repositories.project_repo import project_get

        if params.project_id not in settings.remote_cc_git_push_allowed_projects_set:
            raise RemoteCcToolError(
                "project_not_allowed",
                f"{params.project_id!r} git_push allowlist'inde değil "
                "(REMOTE_CC_GIT_PUSH_ALLOWED_PROJECTS).",
            )

        project = await project_get(params.project_id)
        if project is None or not project.get("path"):
            raise RemoteCcToolError("project_not_found", f"Proje bulunamadı: {params.project_id!r}")

        ops = GitOps(project["path"])
        if not await ops.is_repo():
            raise RemoteCcToolError("not_a_repo", f"{project['path']} bir git deposu değil.")

        lock = get_push_lock().check(project["path"])
        if lock.locked:
            logger.warning(
                "remote_cc git_push: reddedildi — depo kilitli (project_id=%s)", params.project_id,
            )
            _append_root_action_log(
                "remote_cc", "git_push_denied",
                f"project={params.project_id}", "push_locked",
            )
            raise RemoteCcToolError("push_locked", get_push_lock().describe(lock))

        branch = await ops.current_branch()
        result = await ops.push()
        logger.info(
            "remote_cc git_push: project_id=%s branch=%s ok=%s",
            params.project_id, branch, result.ok,
        )
        _append_root_action_log(
            "remote_cc", "git_push",
            f"project={params.project_id} branch={branch}",
            f"ok={result.ok} output={result.output[:200]}",
        )
        await _notify_git_push(params.project_id, branch, result.ok)
        return {
            "project_id": params.project_id,
            "branch":     branch,
            "ok":         result.ok,
            "output":     result.output,
        }


registry.register(GitPushTool())


# ══════════════════════════════════════════════════════════════════
# agents_active — pending+running tüm agent run'ları (senkron)
# ══════════════════════════════════════════════════════════════════


class AgentsActiveParams(BaseModel):
    """Parametre almaz — `AgentLifecycleManager.list_active_runs()` ile birebir."""


class AgentsActiveTool:
    """pending + running durumundaki TÜM agent run'larını (her proje/tip) döndürür."""

    tool_id        = "agents_active"
    required_scope = "agents:read"
    param_model    = AgentsActiveParams

    async def execute(self, params: AgentsActiveParams) -> dict:
        from ...features.orchestrator.core import AgentLifecycleManager

        runs = await AgentLifecycleManager().list_active_runs()
        return {
            "runs": [
                {
                    "id":         r["id"],
                    "agent_type": r.get("agent_type"),
                    "project_id": r.get("project_id"),
                    "status":     r.get("status"),
                    "started_at": r.get("started_at") or r.get("created_at"),
                }
                for r in runs
            ],
        }


registry.register(AgentsActiveTool())


__all__ = ["registry", "RemoteCcTool", "RemoteCcToolError", "RemoteCcToolRegistry"]
