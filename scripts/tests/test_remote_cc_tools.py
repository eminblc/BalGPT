"""RCC-4 — remote_cc tool registry + ilk tool seti testleri.

Kapsam: RemoteCcToolRegistry (register/get/dispatch — guards/commands/registry.py
ile aynı isinstance-Protocol deseni, bkz. `test_remote_cc_gate.py`'nin komut perm
testleri), effort whitelist validator'ı, ve dört tool'un (`backlog_run`,
`backlog_status`, `git_push`, `agents_active`) happy-path + hata yolları. Tüm
DB/dış bağımlılıklar fonksiyon seviyesinde mock'lanır (`test_remote_cc_jobs.py`'nin
tmp-SQLite yaklaşımının aksine — burada test edilen birim repo katmanı değil,
tool orkestrasyon mantığıdır).
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel, ValidationError


@pytest.fixture(autouse=True)
def _gate_open():
    """SEC-SKILL-P16A-017: iş başlatma yolu kapıyı yeniden denetler; bu dosyadaki
    testler kapı AÇIKKEN çalışan job davranışını sınar (kapalı kapı: test_remote_cc_gate_jobs.py)."""
    from backend.guards.runtime_state import set_remote_cc_gate_open

    set_remote_cc_gate_open(True)
    yield
    set_remote_cc_gate_open(False)


# AUDIT-007: `queued → running` geçişi artık koşullu atomik bir UPDATE
# (`remote_cc_job_mark_running`). Arka plan görevlerini çağıran her test için
# varsayılan olarak "yarışı kazandım" (True) döndürülür — yarış senaryosu
# testleri bunu kendi `with patch(...)` bloğunda False'a çevirir.
@pytest.fixture(autouse=True)
def mark_running_mock():
    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_mark_running",
        AsyncMock(return_value=True),
    ) as m:
        yield m



# ══════════════════════════════════════════════════════════════════
# Effort whitelist validator
# ══════════════════════════════════════════════════════════════════

def test_validate_effort_none_passthrough():
    from backend.routers.remote_cc import _tools
    assert _tools._validate_effort(None) is None


def test_validate_effort_off_and_blank_become_none():
    from backend.routers.remote_cc import _tools
    assert _tools._validate_effort("off") is None
    assert _tools._validate_effort("") is None
    assert _tools._validate_effort("   ") is None


def test_validate_effort_valid_values_lowercased():
    from backend.routers.remote_cc import _tools
    assert _tools._validate_effort("HIGH") == "high"
    assert _tools._validate_effort("max") == "max"


def test_validate_effort_invalid_raises():
    from backend.routers.remote_cc import _tools
    with pytest.raises(ValueError):
        _tools._validate_effort("ultra")


def test_backlog_run_params_rejects_invalid_effort():
    from backend.routers.remote_cc import _tools
    with pytest.raises(ValidationError):
        _tools.BacklogRunParams(project_id="demo", effort="ultra")


def test_backlog_run_params_normalizes_off_to_none():
    from backend.routers.remote_cc import _tools
    params = _tools.BacklogRunParams(project_id="demo", effort="off")
    assert params.effort is None


def test_backlog_run_params_rejects_out_of_range_max_items():
    from backend.routers.remote_cc import _tools
    with pytest.raises(ValidationError):
        _tools.BacklogRunParams(project_id="demo", max_items=101)


def test_backlog_run_params_rejects_zero_parallel():
    from backend.routers.remote_cc import _tools
    with pytest.raises(ValidationError):
        _tools.BacklogRunParams(project_id="demo", parallel=0)


def test_backlog_run_params_requires_project_id():
    from backend.routers.remote_cc import _tools
    with pytest.raises(ValidationError):
        _tools.BacklogRunParams()


# ══════════════════════════════════════════════════════════════════
# callback_url validator (RCC-7)
# ══════════════════════════════════════════════════════════════════

def test_validate_callback_url_none_passthrough():
    from backend.routers.remote_cc import _tools
    assert _tools._validate_callback_url(None) is None


def test_validate_callback_url_blank_becomes_none():
    from backend.routers.remote_cc import _tools
    assert _tools._validate_callback_url("   ") is None


def test_validate_callback_url_rejects_non_https():
    from backend.routers.remote_cc import _tools
    with pytest.raises(ValueError):
        _tools._validate_callback_url("http://example.com/hook")


def test_validate_callback_url_accepts_https():
    from backend.routers.remote_cc import _tools
    assert _tools._validate_callback_url("https://example.com/hook") == "https://example.com/hook"


def test_backlog_run_params_callback_url_defaults_to_none():
    from backend.routers.remote_cc import _tools
    params = _tools.BacklogRunParams(project_id="demo")
    assert params.callback_url is None


def test_backlog_run_params_rejects_non_https_callback_url():
    from backend.routers.remote_cc import _tools
    with pytest.raises(ValidationError):
        _tools.BacklogRunParams(project_id="demo", callback_url="http://example.com/hook")


def test_backlog_run_params_accepts_https_callback_url():
    from backend.routers.remote_cc import _tools
    params = _tools.BacklogRunParams(project_id="demo", callback_url="https://example.com/hook")
    assert params.callback_url == "https://example.com/hook"


# ══════════════════════════════════════════════════════════════════
# dry_run
# ══════════════════════════════════════════════════════════════════

def test_backlog_run_params_dry_run_defaults_to_false():
    from backend.routers.remote_cc import _tools
    params = _tools.BacklogRunParams(project_id="demo")
    assert params.dry_run is False


def test_backlog_run_params_accepts_dry_run_true():
    from backend.routers.remote_cc import _tools
    params = _tools.BacklogRunParams(project_id="demo", dry_run=True)
    assert params.dry_run is True


# ══════════════════════════════════════════════════════════════════
# RemoteCcToolError
# ══════════════════════════════════════════════════════════════════

def test_tool_error_carries_code_and_message():
    from backend.routers.remote_cc._tools import RemoteCcToolError
    err = RemoteCcToolError("some_code", "some message")
    assert err.code == "some_code"
    assert err.message == "some message"
    assert str(err) == "some message"


# ══════════════════════════════════════════════════════════════════
# RemoteCcToolRegistry — register / get / dispatch
# ══════════════════════════════════════════════════════════════════

class _DummyParams(BaseModel):
    value: int


class _DummyTool:
    tool_id = "dummy"
    required_scope = "dummy:scope"
    param_model = _DummyParams

    async def execute(self, params: _DummyParams) -> dict:
        return {"echo": params.value}


class _BadTool:
    """`required_scope` eksik — Protocol'ü karşılamaz."""
    tool_id = "bad"
    param_model = _DummyParams

    async def execute(self, params):
        return {}


def test_registry_register_and_get():
    from backend.routers.remote_cc._tools import RemoteCcToolRegistry
    reg = RemoteCcToolRegistry()
    tool = _DummyTool()
    reg.register(tool)
    assert reg.get("dummy") is tool
    assert reg.get("missing") is None
    assert reg.all_ids() == ["dummy"]


def test_registry_rejects_tool_missing_required_scope():
    from backend.routers.remote_cc._tools import RemoteCcToolRegistry
    reg = RemoteCcToolRegistry()
    with pytest.raises(TypeError):
        reg.register(_BadTool())


@pytest.mark.asyncio
async def test_registry_dispatch_unknown_tool_raises():
    from backend.routers.remote_cc._tools import RemoteCcToolError, RemoteCcToolRegistry
    reg = RemoteCcToolRegistry()
    with pytest.raises(RemoteCcToolError) as exc_info:
        await reg.dispatch("nonexistent", {})
    assert exc_info.value.code == "tool_not_found"


@pytest.mark.asyncio
async def test_registry_dispatch_invalid_params_raises():
    from backend.routers.remote_cc._tools import RemoteCcToolError, RemoteCcToolRegistry
    reg = RemoteCcToolRegistry()
    reg.register(_DummyTool())
    with pytest.raises(RemoteCcToolError) as exc_info:
        await reg.dispatch("dummy", {"value": "not-an-int"})
    assert exc_info.value.code == "invalid_params"


@pytest.mark.asyncio
async def test_registry_dispatch_valid_params_calls_execute():
    from backend.routers.remote_cc._tools import RemoteCcToolRegistry
    reg = RemoteCcToolRegistry()
    reg.register(_DummyTool())
    result = await reg.dispatch("dummy", {"value": 42})
    assert result == {"echo": 42}


# ── RCC-JOBOWN-1: çağıran kimliği tool'a istek kapsamlı taşınır ────

@pytest.mark.asyncio
async def test_dispatch_exposes_caller_client_id_to_tool():
    from backend.routers.remote_cc._caller import current_caller_id
    from backend.routers.remote_cc._tools import RemoteCcToolRegistry

    seen: list[str | None] = []

    class _CallerAwareTool:
        tool_id = "caller_probe"
        required_scope = "x:y"
        param_model = _DummyParams

        async def execute(self, params) -> dict:
            seen.append(current_caller_id())
            return {}

    reg = RemoteCcToolRegistry()
    reg.register(_CallerAwareTool())
    await reg.dispatch("caller_probe", {"value": 1}, caller_client_id="mcp")

    assert seen == ["mcp"]
    # Bağlam dispatch dışına sızmaz
    assert current_caller_id() is None


@pytest.mark.asyncio
async def test_dispatch_without_caller_leaves_context_empty():
    """Fail-closed: bağlam kurulmazsa tool sahipsiz job üretir (kimseye görünmez)."""
    from backend.routers.remote_cc._caller import current_caller_id
    from backend.routers.remote_cc._tools import RemoteCcToolRegistry

    seen: list[str | None] = []

    class _CallerAwareTool:
        tool_id = "caller_probe2"
        required_scope = "x:y"
        param_model = _DummyParams

        async def execute(self, params) -> dict:
            seen.append(current_caller_id())
            return {}

    reg = RemoteCcToolRegistry()
    reg.register(_CallerAwareTool())
    await reg.dispatch("caller_probe2", {"value": 1})

    assert seen == [None]


@pytest.mark.asyncio
async def test_backlog_run_tags_job_with_caller_client_id():
    from backend.routers.remote_cc import _tools

    fake_project = {"id": "demo", "name": "Demo", "path": "/tmp/demo"}
    create_mock = AsyncMock(return_value="job-777")

    with patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=fake_project)), \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_create", create_mock), \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock()), \
         patch.object(_tools, "_run_backlog_job", AsyncMock()):
        await _tools.registry.dispatch(
            "backlog_run", {"project_id": "demo"}, caller_client_id="mcp",
        )

    assert create_mock.await_args.kwargs["client_id"] == "mcp"


# ══════════════════════════════════════════════════════════════════
# İlk tool seti — kayıt sözleşmesi (research doc §3/§8)
# ══════════════════════════════════════════════════════════════════

def test_first_tool_set_registered_with_expected_scopes():
    from backend.routers.remote_cc._tools import RemoteCcTool, registry

    expected = {
        "backlog_run":    "backlog:run",
        "backlog_status": "backlog:read",
        "git_push":       "git:push",
        "agents_active":  "agents:read",
    }
    # Kapsama (⊇) kontrolü, eşitlik DEĞİL: registry OCP ile büyür — başka
    # dosyalar kendi tool'larını kaydeder (RCC-FILES-1: `_tools_files.py`,
    # bkz. test_remote_cc_file_transfer.py). Bu test RCC-4'ün İLK setinin
    # sözleşmesini korur, registry'nin genişlemesini yasaklamaz.
    assert set(registry.all_ids()) >= set(expected)
    for tool_id, scope in expected.items():
        tool = registry.get(tool_id)
        assert tool is not None
        assert tool.required_scope == scope
        assert isinstance(tool, RemoteCcTool)
        assert issubclass(tool.param_model, BaseModel)


# ══════════════════════════════════════════════════════════════════
# backlog_run — job_id + arka plan yürütme
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_backlog_run_execute_raises_when_project_missing():
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="ghost")
    with patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=None)):
        with pytest.raises(_tools.RemoteCcToolError) as exc_info:
            await _tools.BacklogRunTool().execute(params)
    assert exc_info.value.code == "project_not_found"


@pytest.mark.asyncio
async def test_backlog_run_execute_creates_job_and_background_completes(mark_running_mock):
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo", prefix="SEC", max_items=3)
    fake_project = {"id": "demo", "name": "Demo", "path": "/tmp/demo"}
    fake_result = {
        "project_id": "demo", "prefix": "SEC", "total": 3, "completed": 3,
        "failed": 0, "skipped": 0, "run_id": "exec-run-1", "agent_run_id": "agent-run-1",
    }
    update_mock = AsyncMock()
    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(return_value=fake_result)

    with patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=fake_project)), \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_create",
               AsyncMock(return_value="job-123")) as create_mock, \
         patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls):
        result = await _tools.BacklogRunTool().execute(params)

        # Fire-and-forget arka plan görevi (backup_api.py::_export_async ile aynı
        # desen) — testin kendi task'ı dışındaki bekleyen task'ları bulup bekle.
        background = [
            t for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done()
        ]
        if background:
            await asyncio.gather(*background)

    assert result == {"job_id": "job-123", "status": "queued"}
    create_mock.assert_awaited_once_with(
        "backlog_run",
        params_summary="project=demo prefix=SEC max_items=3 parallel=2",
        client_id=None,   # RCC-JOBOWN-1: doğrudan execute() — dispatch bağlamı yok
        project_id="demo",   # RCC-JOBCANCEL-1: cancel'ın request_backlog_cancel hedefi
    )
    mark_running_mock.assert_awaited_once_with("job-123")
    last_call = update_mock.await_args_list[-1]
    assert last_call.args == ("job-123", "done")
    assert last_call.kwargs["result"] == "completed=3 failed=0 total=3"
    # RCC-BACKLOG-FK-1: FK'li sütuna progress UUID'si değil lifecycle agent_run_id yazılır
    assert last_call.kwargs["run_id"] == "agent-run-1"


@pytest.mark.asyncio
async def test_run_backlog_job_success_marks_done_with_summary_and_run_id(mark_running_mock):
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo")
    fake_result = {
        "project_id": "demo", "prefix": "", "total": 5, "completed": 4,
        "failed": 1, "skipped": 0, "run_id": "exec-run-9", "agent_run_id": "agent-run-9",
    }
    update_mock = AsyncMock()
    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(return_value=fake_result)

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls):
        await _tools._run_backlog_job("job-1", params)

    mark_running_mock.assert_awaited_once_with("job-1")
    assert update_mock.await_count == 1
    last_call = update_mock.await_args_list[-1]
    assert last_call.args == ("job-1", "done")
    assert last_call.kwargs == {"result": "completed=4 failed=1 total=5", "run_id": "agent-run-9"}


@pytest.mark.asyncio
async def test_run_backlog_job_status_write_fk_error_falls_back_without_run_id():
    """RCC-BACKLOG-FK-1: terminal durum yazımı FK/DB hatasıyla düşerse job
    'running'de takılı kalmamalı — run_id'siz ikinci deneme yapılır."""
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo")
    fake_result = {
        "project_id": "demo", "prefix": "", "total": 2, "completed": 2,
        "failed": 0, "skipped": 0, "run_id": "exec-run-2", "agent_run_id": "dangling-run",
    }
    calls: list[tuple] = []

    async def _update(job_id, status, **kwargs):
        calls.append((job_id, status, kwargs))
        if status == "done" and kwargs.get("run_id"):
            raise RuntimeError("FOREIGN KEY constraint failed")

    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(return_value=fake_result)

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", new=AsyncMock(side_effect=_update)), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls):
        await _tools._run_backlog_job("job-1", params)   # istisna dışarı sızmamalı

    assert [c[1] for c in calls] == ["done", "done"]
    assert calls[0][2]["run_id"] == "dangling-run"
    assert "run_id" not in calls[1][2]
    assert calls[1][2]["result"] == "completed=2 failed=0 total=2"


@pytest.mark.asyncio
async def test_run_backlog_job_race_cancel_after_memory_check_never_starts_agent():
    """AUDIT-007 yarış senaryosu: `_chat.py`'deki eşinin backlog karşılığı —
    atomik `queued → running` UPDATE'i 0 satır etkilerse BacklogExecutorAgent
    hiç başlatılmamalı ve job `running`a geri çevrilmemeli."""
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo")
    update_mock = AsyncMock()
    fake_agent_cls = MagicMock()

    with patch(
        "backend.store.repositories.remote_cc_job_repo.remote_cc_job_mark_running",
        AsyncMock(return_value=False),
    ), patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls):
        await _tools._run_backlog_job("job-race", params)

    fake_agent_cls.assert_not_called()
    update_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_backlog_job_skips_agent_when_cancelled_while_queued():
    """RCC-JOBCANCEL-1: `consume_remote_cc_job_cancel` True dönerse BacklogExecutorAgent hiç başlatılmamalı."""
    from backend.guards.runtime_state import mark_remote_cc_job_cancelled
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo")
    mark_remote_cc_job_cancelled("job-1")
    update_mock = AsyncMock()
    fake_agent_cls = MagicMock()

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls):
        await _tools._run_backlog_job("job-1", params)

    update_mock.assert_not_awaited()
    fake_agent_cls.assert_not_called()


@pytest.mark.asyncio
async def test_run_backlog_job_passes_dry_run_to_agent_run():
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo", dry_run=True)
    fake_result = {
        "project_id": "demo", "prefix": "", "total": 2, "completed": 2,
        "failed": 0, "skipped": 0, "run_id": "exec-run-1",
    }
    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(return_value=fake_result)

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock()), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls):
        await _tools._run_backlog_job("job-1", params)

    fake_agent_cls.return_value.run.assert_awaited_once_with(
        "demo", prefix="", max_items=0, parallel=2, dry_run=True, model=None, effort=None, thinking=False,
        auto_continue=None,   # EXEC-AUTO-CONTINUE-1: verilmediyse karar ayara kalır
        allow_closing=False,  # SEC-SKILL-P16A-018: `demo` git_push izin listesinde değil
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("allowed", "expected"), [("", False), ("other", False), ("other,demo", True)])
async def test_run_backlog_job_closing_follows_git_push_allowlist(allowed, expected, monkeypatch):
    """SEC-SKILL-P16A-018: kapanış (commit + push) yalnız `git_push` izin listesindeki projede açılır."""
    from backend.config import settings
    from backend.routers.remote_cc import _tools

    monkeypatch.setattr(settings, "remote_cc_git_push_allowed_projects", allowed)
    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(return_value={
        "project_id": "demo", "prefix": "", "total": 1, "completed": 1,
        "failed": 0, "skipped": 0, "run_id": "exec-run-1",
    })

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock()), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls):
        await _tools._run_backlog_job("job-1", _tools.BacklogRunParams(project_id="demo"))

    assert fake_agent_cls.return_value.run.await_args.kwargs["allow_closing"] is expected


@pytest.mark.asyncio
async def test_run_backlog_job_empty_executor_run_id_becomes_none():
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo")
    fake_result = {
        "project_id": "demo", "prefix": "", "total": 0, "completed": 0,
        "failed": 0, "skipped": 0, "run_id": "", "agent_run_id": "",
    }
    update_mock = AsyncMock()
    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(return_value=fake_result)

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls):
        await _tools._run_backlog_job("job-1", params)

    last_call = update_mock.await_args_list[-1]
    assert last_call.kwargs["run_id"] is None


@pytest.mark.asyncio
async def test_run_backlog_job_exception_marks_failed():
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo")
    update_mock = AsyncMock()
    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(side_effect=ValueError("Proje bulunamadı: 'demo'"))

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", update_mock), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls):
        await _tools._run_backlog_job("job-1", params)

    assert update_mock.await_count == 1
    last_call = update_mock.await_args_list[-1]
    assert last_call.args == ("job-1", "failed")
    assert "Proje bulunamadı" in last_call.kwargs["result"]


# ══════════════════════════════════════════════════════════════════
# RCC-7 — callback_url verildiyse terminal durumda fire_job_callback
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_run_backlog_job_success_fires_callback():
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo", callback_url="https://hooks.example.com/x")
    fake_result = {
        "project_id": "demo", "prefix": "", "total": 1, "completed": 1,
        "failed": 0, "skipped": 0, "run_id": "exec-run-1",
    }
    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(return_value=fake_result)
    callback_mock = AsyncMock()

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock()), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls), \
         patch("backend.features.remote_cc.job_callback.fire_job_callback", callback_mock):
        await _tools._run_backlog_job("job-1", params)

    callback_mock.assert_awaited_once_with("https://hooks.example.com/x", "job-1")


@pytest.mark.asyncio
async def test_run_backlog_job_failure_fires_callback():
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo", callback_url="https://hooks.example.com/x")
    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(side_effect=ValueError("boom"))
    callback_mock = AsyncMock()

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock()), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls), \
         patch("backend.features.remote_cc.job_callback.fire_job_callback", callback_mock):
        await _tools._run_backlog_job("job-1", params)

    callback_mock.assert_awaited_once_with("https://hooks.example.com/x", "job-1")


@pytest.mark.asyncio
async def test_run_backlog_job_without_callback_url_still_delegates_none_to_fire_job_callback():
    """`_run_backlog_job` kendi `if callback_url:` kontrolü yapmaz — None-check
    `fire_job_callback`'e devredilir (bkz. job_callback.py docstring'i)."""
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogRunParams(project_id="demo")
    fake_result = {
        "project_id": "demo", "prefix": "", "total": 0, "completed": 0,
        "failed": 0, "skipped": 0, "run_id": "",
    }
    fake_agent_cls = MagicMock()
    fake_agent_cls.return_value.run = AsyncMock(return_value=fake_result)
    callback_mock = AsyncMock()

    with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_update_status", AsyncMock()), \
         patch("backend.features.backlog_executor.runner.BacklogExecutorAgent", fake_agent_cls), \
         patch("backend.features.remote_cc.job_callback.fire_job_callback", callback_mock):
        await _tools._run_backlog_job("job-1", params)

    callback_mock.assert_awaited_once_with(None, "job-1")


# ══════════════════════════════════════════════════════════════════
# backlog_status — progress dosyası + son run'lar
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_backlog_status_raises_when_project_missing():
    from backend.routers.remote_cc import _tools

    params = _tools.BacklogStatusParams(project_id="ghost")
    with patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=None)):
        with pytest.raises(_tools.RemoteCcToolError) as exc_info:
            await _tools.BacklogStatusTool().execute(params)
    assert exc_info.value.code == "project_not_found"


@pytest.mark.asyncio
async def test_backlog_status_missing_progress_file_returns_none(tmp_path):
    from backend.routers.remote_cc import _tools

    fake_project = {"id": "demo", "name": "Demo", "path": "/tmp/demo"}
    fake_settings = SimpleNamespace(resolved_data_dir=tmp_path)
    fake_lifecycle_cls = MagicMock()
    fake_lifecycle_cls.return_value.list_runs = AsyncMock(return_value=[])

    with patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=fake_project)), \
         patch("backend.config.settings", fake_settings), \
         patch("backend.features.orchestrator.core.AgentLifecycleManager", fake_lifecycle_cls):
        result = await _tools.BacklogStatusTool().execute(_tools.BacklogStatusParams(project_id="demo"))

    assert result["progress"] is None
    assert result["recent_runs"] == []


@pytest.mark.asyncio
async def test_backlog_status_returns_progress_and_filters_backlog_runs(tmp_path):
    from backend.routers.remote_cc import _tools

    progress_file = tmp_path / "backlog_progress_demo.json"
    progress_file.write_text(
        json.dumps({"status": "running", "completed": 2, "total_items": 5}), encoding="utf-8",
    )
    fake_project = {"id": "demo", "name": "Demo", "path": "/tmp/demo"}
    fake_runs = [
        {
            "id": "r1", "agent_type": "backlog_executor", "status": "completed",
            "started_at": 1.0, "completed_at": 2.0, "duration_ms": 1000, "error_msg": None,
        },
        {"id": "r2", "agent_type": "scanner_agent", "status": "completed"},
    ]
    fake_settings = SimpleNamespace(resolved_data_dir=tmp_path)
    fake_lifecycle_cls = MagicMock()
    fake_lifecycle_cls.return_value.list_runs = AsyncMock(return_value=fake_runs)

    with patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=fake_project)), \
         patch("backend.config.settings", fake_settings), \
         patch("backend.features.orchestrator.core.AgentLifecycleManager", fake_lifecycle_cls):
        result = await _tools.BacklogStatusTool().execute(_tools.BacklogStatusParams(project_id="demo"))

    assert result["project_id"] == "demo"
    assert result["progress"] == {"status": "running", "completed": 2, "total_items": 5}
    assert len(result["recent_runs"]) == 1
    assert result["recent_runs"][0]["id"] == "r1"
    fake_lifecycle_cls.return_value.list_runs.assert_awaited_once_with(project_id="demo", limit=10)


# ══════════════════════════════════════════════════════════════════
# git_push — allowlist kesişimi, force yok
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_git_push_rejects_project_outside_allowlist():
    from backend.routers.remote_cc import _tools

    fake_settings = SimpleNamespace(remote_cc_git_push_allowed_projects_set=set())
    with patch("backend.config.settings", fake_settings):
        with pytest.raises(_tools.RemoteCcToolError) as exc_info:
            await _tools.GitPushTool().execute(_tools.GitPushParams(project_id="demo"))
    assert exc_info.value.code == "project_not_allowed"


@pytest.mark.asyncio
async def test_git_push_raises_when_project_missing_in_db():
    from backend.routers.remote_cc import _tools

    fake_settings = SimpleNamespace(remote_cc_git_push_allowed_projects_set={"demo"})
    with patch("backend.config.settings", fake_settings), \
         patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=None)):
        with pytest.raises(_tools.RemoteCcToolError) as exc_info:
            await _tools.GitPushTool().execute(_tools.GitPushParams(project_id="demo"))
    assert exc_info.value.code == "project_not_found"


@pytest.mark.asyncio
async def test_git_push_raises_when_not_a_repo():
    from backend.routers.remote_cc import _tools

    fake_settings = SimpleNamespace(remote_cc_git_push_allowed_projects_set={"demo"})
    fake_project = {"id": "demo", "path": "/tmp/demo"}
    fake_ops_cls = MagicMock()
    fake_ops_cls.return_value.is_repo = AsyncMock(return_value=False)

    with patch("backend.config.settings", fake_settings), \
         patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=fake_project)), \
         patch("backend.features.git_ops.GitOps", fake_ops_cls):
        with pytest.raises(_tools.RemoteCcToolError) as exc_info:
            await _tools.GitPushTool().execute(_tools.GitPushParams(project_id="demo"))
    assert exc_info.value.code == "not_a_repo"


@pytest.mark.asyncio
async def test_git_push_success_returns_result():
    from backend.routers.remote_cc import _tools

    # owner_id="" → _notify_git_push kısa devre yapar, messenger'a hiç dokunulmaz.
    fake_settings = SimpleNamespace(
        remote_cc_git_push_allowed_projects_set={"demo"},
        remote_cc_notify_owner=True, owner_id="",
    )
    fake_project = {"id": "demo", "path": "/tmp/demo"}
    fake_ops_cls = MagicMock()
    fake_ops_cls.return_value.is_repo = AsyncMock(return_value=True)
    fake_ops_cls.return_value.current_branch = AsyncMock(return_value="develop")
    fake_ops_cls.return_value.push = AsyncMock(
        return_value=SimpleNamespace(ok=True, output="Everything up-to-date", returncode=0)
    )
    log_action_mock = MagicMock()

    with patch("backend.config.settings", fake_settings), \
         patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=fake_project)), \
         patch("backend.features.git_ops.GitOps", fake_ops_cls), \
         patch.object(_tools, "_append_root_action_log", log_action_mock):
        result = await _tools.GitPushTool().execute(_tools.GitPushParams(project_id="demo"))

    assert result == {
        "project_id": "demo", "branch": "develop", "ok": True, "output": "Everything up-to-date",
    }
    fake_ops_cls.assert_called_once_with("/tmp/demo")
    log_action_mock.assert_called_once_with(
        "remote_cc", "git_push", "project=demo branch=develop", "ok=True output=Everything up-to-date",
    )


@pytest.mark.asyncio
async def test_git_push_success_notifies_owner_when_enabled():
    from backend.routers.remote_cc import _tools

    fake_settings = SimpleNamespace(
        remote_cc_git_push_allowed_projects_set={"demo"},
        remote_cc_notify_owner=True, owner_id="12345", default_language="tr",
    )
    fake_project = {"id": "demo", "path": "/tmp/demo"}
    fake_ops_cls = MagicMock()
    fake_ops_cls.return_value.is_repo = AsyncMock(return_value=True)
    fake_ops_cls.return_value.current_branch = AsyncMock(return_value="develop")
    fake_ops_cls.return_value.push = AsyncMock(
        return_value=SimpleNamespace(ok=True, output="Everything up-to-date", returncode=0)
    )
    fake_messenger = MagicMock()
    fake_messenger.send_text = AsyncMock()

    with patch("backend.config.settings", fake_settings), \
         patch("backend.store.repositories.project_repo.project_get", AsyncMock(return_value=fake_project)), \
         patch("backend.features.git_ops.GitOps", fake_ops_cls), \
         patch.object(_tools, "_append_root_action_log", MagicMock()), \
         patch(
             "backend.adapters.messenger.messenger_factory.get_messenger",
             MagicMock(return_value=fake_messenger),
         ):
        await _tools.GitPushTool().execute(_tools.GitPushParams(project_id="demo"))

    fake_messenger.send_text.assert_awaited_once()
    call_args = fake_messenger.send_text.await_args.args
    assert call_args[0] == "12345"
    assert "demo" in call_args[1]
    assert "develop" in call_args[1]


def test_notify_git_push_skips_when_notify_owner_disabled():
    from backend.routers.remote_cc import _tools

    fake_settings = SimpleNamespace(remote_cc_notify_owner=False, owner_id="12345")
    messenger_mock = MagicMock()
    with patch("backend.config.settings", fake_settings), \
         patch("backend.adapters.messenger.messenger_factory.get_messenger", messenger_mock):
        asyncio.run(_tools._notify_git_push("demo", "develop", True))
    messenger_mock.assert_not_called()


def test_append_root_action_log_writes_matching_bridge_schema(tmp_path):
    from backend.routers.remote_cc import _tools

    fake_log_dir = tmp_path / "logs"
    with patch("backend.logging_config.LOG_DIR", fake_log_dir):
        _tools._append_root_action_log("remote_cc", "git_push", "project=demo", "ok=True")

    lines = (fake_log_dir / "root_actions.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["session"] == "remote_cc"
    assert entry["tool"] == "git_push"
    assert entry["input"] == "project=demo"
    assert entry["output"] == "ok=True"
    assert "ts" in entry


def test_append_root_action_log_swallows_oserror(tmp_path):
    from backend.routers.remote_cc import _tools

    unwritable = tmp_path / "not_a_dir_but_used_as_one"
    unwritable.write_text("blocking file", encoding="utf-8")
    with patch("backend.logging_config.LOG_DIR", unwritable):
        # unwritable bir dosya olduğu için mkdir/open OSError fırlatır — patlamamalı.
        _tools._append_root_action_log("remote_cc", "git_push", "in", "out")


# ══════════════════════════════════════════════════════════════════
# agents_active — pending+running tüm run'lar
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_agents_active_returns_shaped_runs():
    from backend.routers.remote_cc import _tools

    fake_runs = [
        {
            "id": "r1", "agent_type": "backlog_executor", "project_id": "demo",
            "status": "running", "started_at": 10.0, "created_at": 5.0,
        },
        {
            "id": "r2", "agent_type": "scanner_agent", "project_id": None,
            "status": "pending", "started_at": None, "created_at": 20.0,
        },
    ]
    fake_lifecycle_cls = MagicMock()
    fake_lifecycle_cls.return_value.list_active_runs = AsyncMock(return_value=fake_runs)

    with patch("backend.features.orchestrator.core.AgentLifecycleManager", fake_lifecycle_cls):
        result = await _tools.AgentsActiveTool().execute(_tools.AgentsActiveParams())

    assert result["runs"] == [
        {"id": "r1", "agent_type": "backlog_executor", "project_id": "demo", "status": "running", "started_at": 10.0},
        {"id": "r2", "agent_type": "scanner_agent", "project_id": None, "status": "pending", "started_at": 20.0},
    ]
