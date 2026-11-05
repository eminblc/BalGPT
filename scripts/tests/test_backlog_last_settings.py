"""EXEC-LAST-SETTINGS-1 — `/backlog` sihirbazının "en son ayarlarla başlat" seçeneği.

Akış: ilk adım (özet + 🔁 düğmesi) → özet + "owner misin?" → Evet: normal başlatma yolu
(`menu._trigger_backlog_executor` → `POST /internal/backlog/execute`) · Hayır: ilk adım.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.features import menu
from backend.features.backlog_executor import _last_settings as store_mod

PID = "demo"
WIZARD_REPLIES = ("parallel_2", "backlogmode_auto", "backlogmodel_opus55", "backlogeffort_high", "backlogthinking_on")


class _Http:
    """`httpx.AsyncClient` sahtesi: iç uç gövdelerini toplar, durum ucunu cevaplar."""

    def __init__(self):
        self.bodies: list[dict] = []
        self.status: dict | None = {"status": "idle", "queue_size": 0}
        self.post_status = 200
        self.post_error: Exception | None = None

    def client(self, *_a, **_kw):
        http = self

        class _C:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_e):
                return False

            async def get(self, _url, params=None):
                if http.status is None:
                    raise ConnectionError("servis kapalı")
                return MagicMock(status_code=200, json=lambda: dict(http.status))

            async def post(self, _url, json=None):
                if http.post_error is not None:
                    raise http.post_error
                http.bodies.append(json)
                return MagicMock(status_code=http.post_status, text="patladı")

        return _C()


@pytest.fixture
def env(tmp_path, monkeypatch, _no_real_messenger_sends):
    project_dir = tmp_path / "proje"
    project_dir.mkdir()
    (project_dir / "BACKLOG.md").write_text(
        "## 🔴 Kritik\n- [ ] [SEC-001] bir\n- [ ] [SEC-002] iki\n- [ ] [BUG-001] üç\n", encoding="utf-8",
    )
    projects = {PID: {"id": PID, "path": str(project_dir)}}

    async def _project_get(project_id):
        return projects.get(project_id)

    store_dir = tmp_path / "data"
    monkeypatch.setattr(store_mod, "_data_dir", lambda: store_dir)
    http = _Http()
    settings = SimpleNamespace(backlog_engines="claude-code", backlog_auto_continue_max=3)
    with patch("backend.store.repositories.project_repo.project_get", _project_get), \
         patch("backend.config.get_settings", return_value=settings), \
         patch("httpx.AsyncClient", side_effect=http.client):
        yield SimpleNamespace(
            m=_no_real_messenger_sends, http=http, projects=projects, dir=project_dir, store_dir=store_dir,
        )


def _session(**params) -> dict:
    base = {"project_id": PID, "prefix": "", "max_items": 0, "dry_run": False}
    base.update(params)
    return {"lang": "tr", "_pending_parallel": {"cmd": "backlog", "params": base}}


async def _reply(session: dict, *replies: str) -> None:
    for reply in replies:
        await menu.handle_menu_reply("u1", reply, session)


async def _launch_with_wizard(env, session: dict | None = None) -> dict:
    """Normal sihirbazın sonuna kadar yürür; ilk koşunun gövdesini döndürür."""
    session = session if session is not None else _session()
    await _reply(session, *WIZARD_REPLIES, "backlogcont_2", "backlognotes_yes")
    return env.http.bodies[-1]


def _write_record(env, record: dict | str, pid: str = PID) -> None:
    env.store_dir.mkdir(parents=True, exist_ok=True)
    text = record if isinstance(record, str) else json.dumps(record)
    (env.store_dir / f"backlog_last_settings_{pid}.json").write_text(text, encoding="utf-8")


def _record(**params) -> dict:
    full = {
        "project_id": PID, "prefix": "", "max_items": 0, "dry_run": False, "parallel": 2,
        "model": "opus55", "effort": "high", "thinking": True, "auto_continue": 2, "analyze_comments": False,
    }
    full.update(params)
    return {
        "saved_at": 1_800_000_000.0, "all_files": False, "params": full,
        "known_fields": sorted(store_mod.KNOWN_FIELDS),
    }


async def _first_step(env, session: dict | None = None) -> tuple[str, list[dict]]:
    """`/backlog` komutunun ilk adımını açar; (metin, düğmeler)."""
    from backend.guards.commands.backlog_cmd import BacklogCommand

    with patch("backend.guards.commands._root_project_helpers.get_active_root_project", return_value={"id": PID}):
        await BacklogCommand().execute("u1", "", session if session is not None else {"lang": "tr"})
    text, buttons = env.m.send_buttons.await_args.args[1:3]
    return text, buttons


def _button_ids(buttons: list[dict]) -> list[str]:
    return [b["id"] for b in buttons]


def _last_buttons(env) -> tuple[str, list[dict]]:
    return env.m.send_buttons.await_args.args[1:3]


async def _confirm_buttons(env, session: dict) -> tuple[str, str, str]:
    """Özetli seçeneğe basar; (onay metni, Evet id, Hayır id)."""
    await _reply(session, f"backloglast_show_{PID}")
    text, buttons = _last_buttons(env)
    return text, buttons[0]["id"], buttons[1]["id"]


class TestFirstStep:

    async def test_no_record_keeps_todays_step(self, env):
        text, buttons = await _first_step(env)
        assert _button_ids(buttons) == [f"backlog_run_{PID}", "backlog_status"]
        assert "En son" not in text

    async def test_record_adds_summary_and_option_first(self, env):
        await _launch_with_wizard(env)
        text, buttons = await _first_step(env)

        assert _button_ids(buttons) == [f"backloglast_show_{PID}", f"backlog_run_{PID}", "backlog_status"]
        assert all(len(b["title"]) <= 20 for b in buttons)  # WhatsApp düğme sınırı
        for fragment in (PID, "BACKLOG.md", "Paralel: 2", "opus55", "claude-code", "en çok 2 kez",
                         "Not analizi: evet", "Kuru koşu: hayır", "Açık madde: 3"):
            assert fragment in text

    async def test_noroot_path_also_offers(self, env):
        from backend.guards.commands import _root_project_helpers as helpers

        await _launch_with_wizard(env)
        session = _session()
        with patch.object(helpers, "ensure_99root_in_db", AsyncMock(return_value={"id": PID, "name": PID})):
            await _reply(session, "noroot_y")
        assert _button_ids(_last_buttons(env)[1])[0] == f"backloglast_show_{PID}"
        assert "_pending_parallel" not in session

    async def test_summary_tells_current_item_count_prefix_and_limit(self, env):
        await _launch_with_wizard(env, _session(prefix="SEC", max_items=1))
        assert "Açık madde: 2" in (await _first_step(env))[0]
        assert "önek: SEC" in env.m.send_buttons.await_args.args[1]
        assert "en çok 1" in env.m.send_buttons.await_args.args[1]

        with (env.dir / "BACKLOG.md").open("a", encoding="utf-8") as fh:
            fh.write("- [ ] [SEC-003] yeni\n")
        assert "Açık madde: 3" in (await _first_step(env))[0]

    async def test_summary_shows_dry_run(self, env):
        session = _session(dry_run=True)
        await _reply(session, *WIZARD_REPLIES)
        assert env.http.bodies[-1]["dry_run"] is True
        assert "Kuru koşu: evet" in (await _first_step(env))[0]

    async def test_force_mode_summary(self, env):
        session = _session()
        await _reply(session, "parallel_2", "backlogmode_force", "backlogmodel_opus55", "backlogeffort_max",
                     "backlogcont_0", "backlognotes_no")
        text = (await _first_step(env))[0]
        assert "Hepsi zorla — opus55 / max" in text and "kapalı" in text

    async def test_corrupt_record_hides_option_and_logs(self, env, caplog):
        _write_record(env, "{bozuk json")
        text, buttons = await _first_step(env)
        assert _button_ids(buttons) == [f"backlog_run_{PID}", "backlog_status"]
        assert "En son" not in text
        assert "bozuk" in caplog.text

    @pytest.mark.parametrize("record", [
        {"params": "liste değil"},
        {"saved_at": "dün", "params": {"project_id": PID}},
        {"saved_at": 1.0, "params": {"project_id": "baska"}},
        {"saved_at": 1.0, "params": {"project_id": PID, "parallel": "dört"}},
        {"saved_at": 1.0, "params": {"project_id": PID, "dry_run": 1}},
        ["dizi"],
    ])
    async def test_wrong_shape_counts_as_corrupt(self, env, record):
        _write_record(env, json.dumps(record))
        assert f"backloglast_show_{PID}" not in _button_ids((await _first_step(env))[1])

    async def test_store_failure_never_breaks_wizard(self, env):
        await _launch_with_wizard(env)
        with patch.object(store_mod.LastRunSettingsStore, "load", side_effect=RuntimeError("disk")):
            assert _button_ids((await _first_step(env))[1]) == [f"backlog_run_{PID}", "backlog_status"]

    async def test_id_over_telegram_limit_hides_option(self, env):
        from backend.features.menu_backlog_last import send_first_step

        long_pid = "p" * 48
        env.projects[long_pid] = env.projects[PID]
        store_mod.remember_launch({"project_id": long_pid, "parallel": 2})
        await send_first_step("u1", "tr", long_pid)
        assert _button_ids(_last_buttons(env)[1]) == [f"backlog_run_{long_pid}", "backlog_status"]

    async def test_deleted_project_hides_option(self, env):
        await _launch_with_wizard(env)
        env.projects.clear()
        assert f"backloglast_show_{PID}" not in _button_ids((await _first_step(env))[1])


class TestConfirm:

    async def test_option_asks_are_you_sure_with_summary(self, env):
        await _launch_with_wizard(env)
        session = {"lang": "tr"}
        posts_before = len(env.http.bodies)
        text, yes_id, no_id = await _confirm_buttons(env, session)
        assert "owner misin?" in text and "opus55" in text
        assert yes_id.startswith("backloglast_ok_") and no_id.startswith("backloglast_no_")
        assert len(env.http.bodies) == posts_before

    async def test_no_returns_to_first_step_without_start(self, env):
        await _launch_with_wizard(env)
        session = {"lang": "tr"}
        _, _, no_id = await _confirm_buttons(env, session)
        with patch.object(menu, "_trigger_backlog_executor", AsyncMock()) as trigger:
            await _reply(session, no_id)
        trigger.assert_not_awaited()
        assert _button_ids(_last_buttons(env)[1])[:2] == [f"backloglast_show_{PID}", f"backlog_run_{PID}"]

    async def test_yes_replays_exact_body_through_normal_path(self, env):
        original = await _launch_with_wizard(env)
        session = {"lang": "tr"}
        _, yes_id, _ = await _confirm_buttons(env, session)
        with patch.object(menu, "_trigger_backlog_executor", wraps=menu._trigger_backlog_executor) as trigger:
            await _reply(session, yes_id)
        trigger.assert_awaited_once()
        assert env.http.bodies[-1] == original
        assert "Backlog başlatıldı" in env.m.send_text.await_args.args[1]

    async def test_force_mode_replays_exact_body(self, env):
        session = _session()
        await _reply(session, "parallel_2", "backlogmode_force", "backlogmodel_sonnet", "backlogeffort_low",
                     "backlogcont_1", "backlognotes_no")
        original = env.http.bodies[-1]
        assert original["force_model"] == "claude-sonnet-4-6"
        session = {"lang": "tr"}
        _, yes_id, _ = await _confirm_buttons(env, session)
        await _reply(session, yes_id)
        assert env.http.bodies[-1] == original

    async def test_named_backlog_file_replays_with_its_path(self, env):
        other = env.dir / "OTHER_BACKLOG.md"
        other.write_text("- [ ] [OTH-001] bir\n", encoding="utf-8")
        session = _session(backlog_path=str(other))
        original = await _launch_with_wizard(env, session)
        session = {"lang": "tr"}
        text, yes_id, _ = await _confirm_buttons(env, session)
        assert "OTHER_BACKLOG.md" in text and "Açık madde: 1" in text
        await _reply(session, yes_id)
        assert env.http.bodies[-1] == original

    async def test_all_files_decision_rescans_today(self, env):
        (env.dir / "A_BACKLOG.md").write_text("- [ ] [AAA-001] bir\n", encoding="utf-8")
        session = _session()
        session["_backlog_files"] = [str(env.dir / "A_BACKLOG.md"), str(env.dir / "BACKLOG.md")]
        await _reply(session, "backlogfile_all", *WIZARD_REPLIES, "backlogcont_0", "backlognotes_no")
        assert len(env.http.bodies) == 2

        (env.dir / "B_BACKLOG.md").write_text("- [ ] [BBB-001] bir\n", encoding="utf-8")
        session = {"lang": "tr"}
        text, yes_id, _ = await _confirm_buttons(env, session)
        assert "Tümü (3 dosya)" in text and "Açık madde: 5" in text
        await _reply(session, yes_id)
        assert sorted(b["backlog_path"].rsplit("/", 1)[1] for b in env.http.bodies[2:]) == [
            "A_BACKLOG.md", "BACKLOG.md", "B_BACKLOG.md",
        ]

    async def test_confirm_runs_what_was_shown_even_if_record_changed(self, env):
        original = await _launch_with_wizard(env)
        session = {"lang": "tr"}
        _, yes_id, _ = await _confirm_buttons(env, session)
        store_mod.remember_launch({**original, "parallel": 1})
        await _reply(session, yes_id)
        assert env.http.bodies[-1] == original


class TestDoubleStart:

    async def test_second_press_starts_nothing(self, env):
        await _launch_with_wizard(env)
        session = {"lang": "tr"}
        _, yes_id, _ = await _confirm_buttons(env, session)
        before = len(env.http.bodies)
        await _reply(session, yes_id)
        assert len(env.http.bodies) == before + 1
        await _reply(session, yes_id)
        assert len(env.http.bodies) == before + 1
        assert "süresi doldu" in env.m.send_text.await_args.args[1]

    async def test_old_button_does_not_fire_with_new_confirm_open(self, env):
        await _launch_with_wizard(env)
        session = {"lang": "tr"}
        _, old_yes, _ = await _confirm_buttons(env, session)
        _, new_yes, _ = await _confirm_buttons(env, session)
        assert old_yes != new_yes
        before = len(env.http.bodies)
        await _reply(session, old_yes)
        assert len(env.http.bodies) == before
        await _reply(session, new_yes)
        assert len(env.http.bodies) == before + 1

    async def test_expired_confirm_starts_nothing(self, env):
        from backend.features import menu_backlog_last

        await _launch_with_wizard(env)
        session = {"lang": "tr"}
        _, yes_id, _ = await _confirm_buttons(env, session)
        session[menu_backlog_last.PENDING_KEY]["at"] -= menu_backlog_last.CONFIRM_TTL_S + 1
        before = len(env.http.bodies)
        await _reply(session, yes_id)
        assert len(env.http.bodies) == before
        assert "süresi doldu" in env.m.send_text.await_args.args[1]

    async def test_other_session_cannot_use_the_button(self, env):
        await _launch_with_wizard(env)
        _, yes_id, _ = await _confirm_buttons(env, {"lang": "tr"})
        before = len(env.http.bodies)
        await _reply({"lang": "tr"}, yes_id)
        assert len(env.http.bodies) == before

    async def test_old_no_button_does_not_cancel_new_confirm(self, env):
        await _launch_with_wizard(env)
        session = {"lang": "tr"}
        _, _, old_no = await _confirm_buttons(env, session)
        _, new_yes, _ = await _confirm_buttons(env, session)
        before = len(env.http.bodies)
        await _reply(session, old_no, new_yes)
        assert len(env.http.bodies) == before + 1


class TestGates:

    async def _press_yes_with(self, env, change) -> list[dict]:
        """Onay sonrası durumu bozar, Evet'e basar; yeni POST gövdelerini döndürür."""
        await _launch_with_wizard(env)
        session = {"lang": "tr"}
        _, yes_id, _ = await _confirm_buttons(env, session)
        before = len(env.http.bodies)
        change()
        await _reply(session, yes_id)
        return env.http.bodies[before:]

    def _text(self, env) -> str:
        return env.m.send_text.await_args.args[1]

    async def test_running_run_rejected(self, env):
        def change():
            env.http.status = {"status": "running", "queue_size": 1}
        assert await self._press_yes_with(env, change) == []
        assert "zaten" in self._text(env)
        assert _button_ids(_last_buttons(env)[1])[0] == f"backloglast_show_{PID}"  # sihirbaza döndü

    async def test_queued_run_rejected(self, env):
        def change():
            env.http.status = {"status": "completed", "queue_size": 2}
        assert await self._press_yes_with(env, change) == []

    async def test_status_unknown_fails_closed(self, env):
        def change():
            env.http.status = None
        assert await self._press_yes_with(env, change) == []
        assert "okunamadı" in self._text(env)

    async def test_running_run_rejected_already_at_option(self, env):
        await _launch_with_wizard(env)
        env.http.status = {"status": "running", "queue_size": 1}
        session = {"lang": "tr"}
        await _reply(session, f"backloglast_show_{PID}")
        assert "zaten" in self._text(env)
        assert not any(b["id"].startswith("backloglast_ok_") for b in _last_buttons(env)[1])

    async def test_deleted_project_rejected_then_wizard(self, env):
        from backend.guards.commands import _root_project_helpers as helpers

        with patch.object(helpers, "get_active_root_project", return_value=None):
            assert await self._press_yes_with(env, env.projects.clear) == []
        assert "proje" in self._text(env).lower()
        assert _button_ids(_last_buttons(env)[1]) == ["noroot_y", "noroot_n"]

    async def test_deleted_file_rejected(self, env):
        assert await self._press_yes_with(env, (env.dir / "BACKLOG.md").unlink) == []
        assert "BACKLOG.md" in self._text(env)

    async def test_deleted_named_file_rejected(self, env):
        other = env.dir / "OTHER_BACKLOG.md"
        other.write_text("- [ ] [OTH-001] bir\n", encoding="utf-8")
        await _launch_with_wizard(env, _session(backlog_path=str(other)))
        other.unlink()
        session = {"lang": "tr"}
        before = len(env.http.bodies)
        await _reply(session, f"backloglast_show_{PID}")
        assert "OTHER_BACKLOG.md" in self._text(env)
        assert len(env.http.bodies) == before

    async def test_path_outside_project_rejected(self, env, tmp_path):
        outside = tmp_path / "BACKLOG.md"
        outside.write_text("- [ ] [OUT-001] bir\n", encoding="utf-8")
        _write_record(env, _record(backlog_path=str(outside)))
        await _reply({"lang": "tr"}, f"backloglast_show_{PID}")
        assert not any(b["id"].startswith("backloglast_ok_") for b in _last_buttons_or_empty(env))

    @pytest.mark.parametrize("params,fragment", [
        ({"model": "hic-boyle-model-yok"}, "hic-boyle-model-yok"),
        ({"model": None, "effort": None, "force_model": "hic-boyle-model-yok"}, "hic-boyle-model-yok"),
        ({"engine": "yok-motor"}, "yok-motor"),
        ({"parallel": 9}, "9"),
        ({"parallel": 0}, "0"),
    ])
    async def test_invalid_setting_rejected_with_message(self, env, params, fragment):
        _write_record(env, _record(**params))
        session = {"lang": "tr"}
        await _reply(session, f"backloglast_show_{PID}")
        assert fragment in self._text(env)
        assert env.http.bodies == []
        assert not any(b["id"].startswith("backloglast_ok_") for b in _last_buttons_or_empty(env))

    async def test_high_parallel_is_marked_in_confirm(self, env):
        _write_record(env, _record(parallel=6))  # sabit sınır: 6 / onay > 4
        text, *_ = await _confirm_buttons(env, {"lang": "tr"})
        assert "⚠️ yüksek" in text


def _last_buttons_or_empty(env) -> list[dict]:
    call = env.m.send_buttons.await_args
    return call.args[2] if call else []


class TestOldRecord:

    async def test_missing_field_uses_default_and_summary_says_so(self, env):
        record = _record()
        del record["params"]["analyze_comments"]
        record["known_fields"].remove("analyze_comments")
        _write_record(env, record)

        session = {"lang": "tr"}
        text, yes_id, _ = await _confirm_buttons(env, session)
        assert "varsayılan" in text and "not analizi" in text.lower()
        await _reply(session, yes_id)
        assert env.http.bodies[-1]["analyze_comments"] is False

    async def test_record_without_known_fields_treats_every_absent_as_default(self, env):
        _write_record(env, {"saved_at": 1.0, "params": {"project_id": PID, "parallel": 3}})
        session = {"lang": "tr"}
        text, yes_id, _ = await _confirm_buttons(env, session)
        assert "varsayılan" in text
        await _reply(session, yes_id)
        from backend.routers.internal_router import BacklogExecuteRequest

        request = BacklogExecuteRequest(**env.http.bodies[-1])
        assert (request.parallel, request.prefix, request.max_items, request.dry_run) == (3, "", 0, False)

    async def test_field_chosen_as_absent_is_not_reported(self, env):
        await _launch_with_wizard(env)   # `engine` hiç seçilmedi
        text = (await _first_step(env))[0]
        assert "Kayıtta yoktu" not in text

    async def test_unknown_field_is_dropped_from_body(self, env):
        record = _record()
        record["params"]["kaldirilan_ayar"] = 7
        _write_record(env, record)
        session = {"lang": "tr"}
        _, yes_id, _ = await _confirm_buttons(env, session)
        await _reply(session, yes_id)
        assert "kaldirilan_ayar" not in env.http.bodies[-1]


class TestRecording:

    async def test_successful_start_writes_record(self, env):
        original = await _launch_with_wizard(env)
        loaded = store_mod.last_settings_store().load(PID)
        assert loaded.params == original and loaded.all_files is False and loaded.defaulted == ()

    async def test_replay_refreshes_record(self, env):
        await _launch_with_wizard(env)
        path = env.store_dir / f"backlog_last_settings_{PID}.json"
        stored = json.loads(path.read_text(encoding="utf-8"))
        stored["saved_at"] = 1.0
        path.write_text(json.dumps(stored), encoding="utf-8")

        session = {"lang": "tr"}
        _, yes_id, _ = await _confirm_buttons(env, session)
        await _reply(session, yes_id)
        assert store_mod.last_settings_store().load(PID).saved_at > 1.0

    async def test_http_failure_does_not_touch_record(self, env):
        await _launch_with_wizard(env, _session(prefix="ILK"))
        env.http.post_status = 500
        await _launch_with_wizard(env, _session(prefix="IKINCI"))
        assert store_mod.last_settings_store().load(PID).params["prefix"] == "ILK"

    async def test_connection_failure_does_not_touch_record_and_tells_user(self, env):
        await _launch_with_wizard(env, _session(prefix="ILK"))
        env.http.post_error = ConnectionError("servis kapalı")
        env.m.send_text.reset_mock()
        await _launch_with_wizard_ignoring_body(_session(prefix="IKINCI"))
        assert store_mod.last_settings_store().load(PID).params["prefix"] == "ILK"
        env.m.send_text.assert_awaited()
        assert "başarısız" in env.m.send_text.await_args.args[1]

    async def test_failed_replay_returns_to_wizard(self, env):
        await _launch_with_wizard(env)
        session = {"lang": "tr"}
        _, yes_id, _ = await _confirm_buttons(env, session)
        env.http.post_status = 500
        env.m.send_buttons.reset_mock()
        await _reply(session, yes_id)
        assert "başarısız" in env.m.send_text.await_args.args[1]
        assert _button_ids(_last_buttons(env)[1])[0] == f"backloglast_show_{PID}"

    async def test_store_write_failure_does_not_fail_start(self, env):
        with patch.object(store_mod.LastRunSettingsStore, "save", side_effect=OSError("disk dolu")):
            await _launch_with_wizard(env)
        assert "Backlog başlatıldı" in env.m.send_text.await_args.args[1]

    async def test_write_is_atomic_and_per_project(self, env):
        store = store_mod.last_settings_store()
        store.save({"project_id": "a/../b", "parallel": 1}, all_files=False)
        store.save({"project_id": PID, "parallel": 2}, all_files=True)
        names = sorted(p.name for p in env.store_dir.iterdir())
        assert names == ["backlog_last_settings_a%2F..%2Fb.json", f"backlog_last_settings_{PID}.json"]
        assert store.load(PID).all_files is True
        assert store.load("a/../b").params["parallel"] == 1
        assert store.load("yok") is None

    async def test_rcc_run_is_recorded_with_what_it_runs(self, env):
        from backend.routers.remote_cc import _tools

        job_create = AsyncMock(return_value="job-1")
        with patch("backend.store.repositories.remote_cc_job_repo.remote_cc_job_create", job_create), \
             patch.object(_tools, "_run_backlog_job", AsyncMock()):
            await _tools.BacklogRunTool().execute(_tools.BacklogRunParams(
                project_id=PID, prefix="SEC", parallel=2, effort="high", model="opus55", callback_url=None,
            ))
        loaded = store_mod.last_settings_store().load(PID)
        assert (loaded.params["prefix"], loaded.params["thinking"]) == ("SEC", True)
        assert "callback_url" not in loaded.params and "confirm_high_parallel" not in loaded.params

    async def test_rcc_refusal_is_not_recorded(self, env):
        from backend.routers.remote_cc import _tools

        with pytest.raises(_tools.RemoteCcToolError):
            await _tools.BacklogRunTool().execute(_tools.BacklogRunParams(project_id="yok", parallel=2))
        assert store_mod.last_settings_store().load("yok") is None


async def _launch_with_wizard_ignoring_body(session: dict) -> None:
    await _reply(session, *WIZARD_REPLIES, "backlogcont_2", "backlognotes_yes")


class TestLocaleAndRouting:

    def test_locales_have_same_keys_and_short_titles(self):
        from pathlib import Path

        import backend

        root = Path(backend.__file__).parent / "locales"
        tr, en = (json.loads((root / f"{lang}.json").read_text(encoding="utf-8"))["backlog_last"] for lang in ("tr", "en"))
        assert tr.keys() == en.keys()
        for block in (tr, en):
            for key in ("btn_offer", "yes", "no"):
                assert len(block[key]) <= 20
            for field in store_mod.KNOWN_FIELDS - {"project_id"}:
                assert f"field_{field}" in block

    def test_prefixes_are_local(self):
        for reply in ("backloglast_show_x", "backloglast_ok_x", "backloglast_no_x"):
            assert menu.is_handled_locally(reply)

    async def test_english_flow(self, env):
        await _launch_with_wizard(env)
        session = {"lang": "en"}
        text, *_ = await _confirm_buttons(env, session)
        assert "Are you sure?" in text
