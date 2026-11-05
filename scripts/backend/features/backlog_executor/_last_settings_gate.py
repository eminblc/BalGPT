"""EXEC-LAST-SETTINGS-1 — son ayarlarla başlatmadan önceki kapılar (SRP).

Başlatmanın kendisi normal yoldur (`menu._trigger_backlog_executor` → iç uç). Bu sınıf yalnız o
yolun koşu BAŞLADIKTAN sonra arka planda fark edeceği sorunları önceden, anlaşılır mesajla yakalar:
silinmiş proje/dosya, bilinmeyen motor ya da model, paralel sınırı. Motor ve model denetimleri
runner'ın kullandığı nesnelerden geçer, ikinci bir kural yazılmaz.

Çalışan koşu: normal sihirbaz aynı projede ikinci koşuyu sıraya alır (bilerek, "Tümü" buna dayanır);
tek dokunuşluk tekrar başlatma ise koşu ya da sıra varken REDDEDER. Durum okunamazsa da reddeder.

I/O bağımlılıkları kurucudan verilir (`default_gate` üretim bağlantısıdır).
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .engines import EngineSelectionResolver, ProjectEngineConfig, UnknownEngineError, get_engine_catalog
from .engines.selection import EnginePlan
from .parallel_policy import current_limits, validate_backlog_parallel
from .routing import InvalidForceModelError, ItemModelRouter, ModelRuleTable, RunModelRequest
from .routing.vocabulary import ModelVocabulary
from ._last_settings import LastRunSettings

logger = logging.getLogger(__name__)

_STATUS_URL = "http://localhost:8010/internal/backlog/status"


@dataclass(frozen=True)
class GateRefusal:
    """Reddin mesajı: `backlog_last.<key>` + yer tutucular."""

    key: str
    args: dict = field(default_factory=dict)


@dataclass(frozen=True)
class GateResult:
    refusal: GateRefusal | None = None
    files: tuple[str, ...] = ()  # o an koşulacak dosyalar


class LastRunGate:
    def __init__(
        self,
        *,
        project_lookup: Callable[[str], Awaitable[dict | None]],
        scan_files: Callable[[str], Awaitable[list[str]]],
        is_busy: Callable[[str], Awaitable[bool | None]],
    ) -> None:
        self._project_lookup = project_lookup
        self._scan_files = scan_files
        self._is_busy = is_busy

    async def check(self, settings: LastRunSettings) -> GateResult:
        project = await self._project_lookup(settings.project_id)
        if project is None:
            return GateResult(GateRefusal("err_project", {"project": settings.project_id}))
        files = await self.target_files(settings)
        if not files:
            return GateResult(GateRefusal("err_file", {"file": self.file_label(settings)}))
        refusal = self._check_engine_and_model(project, settings.params) or self._check_parallel(settings.params)
        return GateResult(refusal or await self._check_idle(settings.project_id), tuple(files))

    async def target_files(self, settings: LastRunSettings) -> list[str]:
        """Kararın bugünkü dosyaları: "Tümü" yeniden taranır; proje kökünde olmayan dosya sayılmaz."""
        scanned = await self._scan_files(settings.project_id)
        if settings.all_files:
            return scanned
        wanted = settings.params.get("backlog_path")
        return [path for path in scanned if (path == wanted if wanted else Path(path).name == "BACKLOG.md")]

    @staticmethod
    def file_label(settings: LastRunSettings) -> str:
        return Path(settings.params.get("backlog_path") or "BACKLOG.md").name

    @staticmethod
    def _plan(project: dict, params: dict) -> EnginePlan:
        return EngineSelectionResolver(get_engine_catalog()).plan(
            ProjectEngineConfig.from_project(project),
            params.get("engine"), params.get("model"), params.get("effort"), bool(params.get("thinking")),
        )

    @classmethod
    def _check_engine_and_model(cls, project: dict, params: dict) -> GateRefusal | None:
        try:
            selection = cls._plan(project, params).primary
        except UnknownEngineError:
            return GateRefusal("err_engine", {"engine": params.get("engine") or "?"})
        model = params.get("model")
        if model and ModelVocabulary(selection.descriptor).resolve(model) is None:
            return GateRefusal("err_model", {"model": model})
        force_model, force_effort = params.get("force_model") or "", params.get("force_effort") or ""
        try:
            ItemModelRouter(selection, ModelRuleTable.default(), RunModelRequest(
                force_model=force_model, force_effort=force_effort,
            ))
        except InvalidForceModelError:
            return GateRefusal("err_model", {"model": f"{force_model} / {force_effort}".strip(" /")})
        return None

    @staticmethod
    def _check_parallel(params: dict) -> GateRefusal | None:
        parallel = params.get("parallel", 2)
        try:
            validate_backlog_parallel(parallel)
        except ValueError:
            return GateRefusal("err_parallel", {"n": parallel, "max": current_limits().max})
        return None

    async def _check_idle(self, project_id: str) -> GateRefusal | None:
        busy = await self._is_busy(project_id)
        if busy is None:
            return GateRefusal("err_status_unknown", {"project": project_id})
        return GateRefusal("err_running", {"project": project_id}) if busy else None


async def backlog_busy(project_id: str) -> bool | None:
    """Projede koşu ya da sıra var mı (`/backlog durum`un kaynağı); okunamazsa None."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(_STATUS_URL, params={"project_id": project_id})
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data.get("status") == "running" or int(data.get("queue_size") or 0) > 0
    except Exception as exc:  # noqa: BLE001 — okunamayan durum "boşta" sayılmaz
        logger.warning("backlog son ayarlar: durum okunamadı (%s): %s", project_id, exc)
        return None


def default_gate() -> LastRunGate:
    from ...store.repositories import project_repo
    from ..menu import _scan_backlog_files

    return LastRunGate(
        project_lookup=lambda project_id: project_repo.project_get(project_id),
        scan_files=_scan_backlog_files,
        is_busy=backlog_busy,
    )
