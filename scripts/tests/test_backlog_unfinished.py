"""EXEC-UNFINISHED-LEDGER-1 — zincirler arası "bitmeyenler" defteri.

Olay (2026-11-30): zincir "yalnız bu zincirde tamamlanamayan 11 madde kaldı — aynı zincirde yeniden
denenmez" diye bitti; kullanıcı yeni koşu başlatınca aynı 11 madde (hepsi `STATUS: blocked`: tarih
tetikleyicisi, cihaz, kardeş depo, hukuk cevabı …) yeniden seçildi ve her biri bir ajan oturumu harcadı.

Katmanlar:
  * Saf birimler — satır özeti, dahil etme, politika (değerlendirme + işleme), defter dosyası.
  * Zincir — önceki zincirden taşınan maddeler ilk turda dışlanır, kalanlar listesinde nedenle görünür.
  * Runner bütünleşik — gerçek `run()`: engelli madde deftere yazılır, sonraki koşu onu seçmez; satır
    değişince / açıkça dahil edilince seçer; hepsi defterdeyse koşu başlamaz; `[x]` olunca defterden düşer.
  * Yüzeyler — iç uç dışlananları bildirir, dahil etme parametresini taşır, madde kalmadıysa kuyruğa almaz.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend.features.backlog_executor._auto_continue import (
    AutoContinueChain,
    AutoContinueConfig,
    CarriedItem,
    ChainLedger,
    ChainStop,
)
from backend.features.backlog_executor._unfinished import (
    REASON_BLOCKED,
    REASON_WAITING,
    BlockedReport,
    IncludeSpec,
    ReleaseReason,
    UnfinishedEntry,
    UnfinishedLedgerStore,
    UnfinishedPolicy,
    line_digest,
)

_DAY = 86400.0
_NOW = datetime(2026, 11, 30, 21, 0).timestamp()


def _entry(item_id="A-1", text="- [ ] [A-1] iş", **kw) -> UnfinishedEntry:
    base = dict(
        item_id=item_id, reason=REASON_BLOCKED, detail="tetikleyici yok", line_hash=line_digest(text),
        attempts=1, first_seen=_NOW, last_attempt=_NOW, chain_id="c1",
    )
    base.update(kw)
    return UnfinishedEntry(**base)


def _never_merged(_item_id: str) -> bool:
    return False


# ═════════════════════════════════════════════════════════════════════════════
# Saf birimler
# ═════════════════════════════════════════════════════════════════════════════

class TestLineDigest:
    def test_checkbox_state_and_failure_counter_do_not_change_digest(self):
        """Executor'ın kendi işaretleri ([~], sayaç) satırı "değişmiş" göstermez."""
        plain = line_digest("- [ ] [A-1] **İş** — açıklama")
        assert line_digest("- [~] [A-1] **İş** — açıklama") == plain
        assert line_digest("- [ ] [A-1] **İş** — açıklama (1/3 başarısız)") == plain
        assert line_digest("- [ ] [A-1]  **İş** —  açıklama\n") == plain

    def test_content_edit_changes_digest(self):
        assert line_digest("- [ ] [A-1] **İş** — açıklama") != line_digest(
            "- [ ] [A-1] **İş** — açıklama **Ek (owner):** tetikleyici kalktı",
        )


class TestIncludeSpec:
    @pytest.mark.parametrize("value, everything, ids", [
        (None, False, set()),
        (False, False, set()),
        (True, True, set()),
        (["A-1", " b-2 "], False, {"A-1", "B-2"}),
        ("A-1, B-2", False, {"A-1", "B-2"}),
        ("", False, set()),
    ])
    def test_parse(self, value, everything, ids):
        spec = IncludeSpec.parse(value)
        assert spec.everything is everything and set(spec.ids) == ids

    def test_covers(self):
        assert IncludeSpec.parse(True).covers("X-1")
        assert IncludeSpec.parse(["A-1"]).covers("A-1") and not IncludeSpec.parse(["A-1"]).covers("B-1")
        assert not IncludeSpec().covers("A-1")


class TestPolicyEvaluate:
    def test_unchanged_line_is_deferred(self):
        text = "- [ ] [A-1] iş"
        deferral = UnfinishedPolicy(7).evaluate(
            {"A-1": _entry(text=text, retry_after=_NOW + _DAY)}, {"A-1": text}, _never_merged, _NOW, IncludeSpec(),
        )
        assert deferral.ids == {"A-1"}
        assert deferral.released == {}

    def test_changed_line_releases(self):
        deferral = UnfinishedPolicy(7).evaluate(
            {"A-1": _entry(text="- [ ] [A-1] iş")}, {"A-1": "- [ ] [A-1] iş — Ek: anahtar geldi"},
            _never_merged, _NOW, IncludeSpec(),
        )
        assert deferral.ids == frozenset()
        assert deferral.released == {"A-1": ReleaseReason.LINE_CHANGED}

    def test_closed_or_removed_item_is_ignored(self):
        """`[x]` olan / BACKLOG'dan kalkan madde açık değildir — dışlanacak bir şey yok."""
        deferral = UnfinishedPolicy(7).evaluate({"A-1": _entry()}, {}, _never_merged, _NOW, IncludeSpec())
        assert deferral.ids == frozenset() and deferral.released == {}

    def test_explicit_include_releases(self):
        text = "- [ ] [A-1] iş"
        entries = {"A-1": _entry(text=text), "B-1": _entry("B-1", "- [ ] [B-1] iş")}
        texts = {"A-1": text, "B-1": "- [ ] [B-1] iş"}
        only_a = UnfinishedPolicy(7).evaluate(entries, texts, _never_merged, _NOW, IncludeSpec.parse(["A-1"]))
        assert only_a.ids == {"B-1"} and only_a.released == {"A-1": ReleaseReason.INCLUDED}
        everything = UnfinishedPolicy(7).evaluate(entries, texts, _never_merged, _NOW, IncludeSpec.parse(True))
        assert everything.ids == frozenset() and set(everything.released) == {"A-1", "B-1"}

    def test_waiting_item_released_when_predecessor_merges(self):
        """Öncül bekleyen madde öncülü birleşince serbest kalır (EXEC-ITEM-DEPS-1 ile aynı yön)."""
        text = "- [ ] [A-2] [after:A-1] iş"
        entry = _entry("A-2", text, reason=REASON_WAITING, waiting_on=("A-1",))
        held = UnfinishedPolicy(7).evaluate({"A-2": entry}, {"A-2": text}, _never_merged, _NOW, IncludeSpec())
        assert held.ids == {"A-2"}
        freed = UnfinishedPolicy(7).evaluate({"A-2": entry}, {"A-2": text}, lambda i: i == "A-1", _NOW, IncludeSpec())
        assert freed.released == {"A-2": ReleaseReason.DEPENDENCY_MERGED}

    def test_retry_time_releases(self):
        text = "- [ ] [A-1] iş"
        entry = _entry(text=text, retry_after=_NOW - 1)
        deferral = UnfinishedPolicy(7).evaluate({"A-1": entry}, {"A-1": text}, _never_merged, _NOW, IncludeSpec())
        assert deferral.released == {"A-1": ReleaseReason.RETRY_DUE}

    def test_describe_lists_id_and_reason_with_limit(self):
        entries = {f"A-{n}": _entry(f"A-{n}", f"- [ ] [A-{n}] iş") for n in range(1, 18)}
        texts = {item_id: f"- [ ] [{item_id}] iş" for item_id in entries}
        deferral = UnfinishedPolicy(0).evaluate(entries, texts, _never_merged, _NOW, IncludeSpec())
        text = deferral.describe(limit=15)
        assert text.startswith("A-1 (engelli), A-2 (engelli)")
        assert text.count("(engelli)") == 15 and text.endswith("… +2")


class TestPolicySettle:
    def test_blocked_item_recorded_with_hash_reason_and_attempt(self):
        text = "- [ ] [A-1] iş"
        entries = UnfinishedPolicy(7).settle(
            {}, {"A-1": BlockedReport("cihaz yok")}, {"A-1": text}, _never_merged, _NOW, "c9",
        )
        entry = entries["A-1"]
        assert (entry.reason, entry.detail, entry.attempts, entry.chain_id) == (REASON_BLOCKED, "cihaz yok", 1, "c9")
        assert entry.line_hash == line_digest(text)
        assert entry.retry_after == pytest.approx(_NOW + 7 * _DAY)

    def test_second_block_increments_attempts_keeps_first_seen(self):
        text = "- [ ] [A-1] iş"
        first = _entry(text=text, first_seen=_NOW - 5 * _DAY, attempts=2)
        entries = UnfinishedPolicy(7).settle(
            {"A-1": first}, {"A-1": BlockedReport("yine yok")}, {"A-1": text}, _never_merged, _NOW, "c2",
        )
        assert entries["A-1"].attempts == 3 and entries["A-1"].first_seen == _NOW - 5 * _DAY
        assert entries["A-1"].chain_id == "c2"

    def test_closed_items_drop_out(self):
        """`[x]` olan, BACKLOG'dan kalkan madde defterden düşer; engelli dönüp aynı anda kapanan yazılmaz."""
        entries = UnfinishedPolicy(7).settle(
            {"A-1": _entry(), "B-1": _entry("B-1")}, {"C-1": BlockedReport("x")},
            {"B-1": "- [ ] [B-1] iş"}, _never_merged, _NOW, "c3",
        )
        assert set(entries) == {"B-1"}

    def test_unmerged_declared_dependency_makes_waiting_entry(self):
        entries = UnfinishedPolicy(7).settle(
            {}, {"A-2": BlockedReport("A-1 bitmedi", ("A-1", "A-0"))}, {"A-2": "- [ ] [A-2] iş"},
            lambda i: i == "A-0", _NOW, "c4",
        )
        assert entries["A-2"].reason == REASON_WAITING and entries["A-2"].waiting_on == ("A-1",)

    def test_merged_dependencies_mean_plain_block(self):
        """Bağımlılıklar zaten birleşmişse engelin nedeni o değildir."""
        entries = UnfinishedPolicy(7).settle(
            {}, {"A-2": BlockedReport("başka sebep", ("A-1",))}, {"A-2": "- [ ] [A-2] iş"},
            lambda _i: True, _NOW, "c5",
        )
        assert entries["A-2"].reason == REASON_BLOCKED and entries["A-2"].waiting_on == ()

    def test_future_trigger_date_in_reason_sets_retry(self):
        """"tetikleyici 2026-12-04, bugün 2026-11-30" → o gün yeniden denenir (süre sınırından bağımsız)."""
        entries = UnfinishedPolicy(30).settle(
            {}, {"A-1": BlockedReport("tetikleyici 2026-12-04, bugün 2026-11-30; tarih gelmedi")},
            {"A-1": "- [ ] [A-1] iş"}, _never_merged, _NOW, "c6",
        )
        assert entries["A-1"].retry_after == datetime(2026, 12, 4).timestamp()

    def test_zero_retry_days_without_date_never_expires(self):
        entries = UnfinishedPolicy(0).settle(
            {}, {"A-1": BlockedReport("kardeş depoda")}, {"A-1": "- [ ] [A-1] iş"}, _never_merged, _NOW, "c7",
        )
        assert entries["A-1"].retry_after is None


class TestStore:
    def test_roundtrip_and_atomic_file(self, tmp_path):
        store = UnfinishedLedgerStore(tmp_path / "ledger.json")
        assert store.load() == {}
        entry = _entry(waiting_on=("B-1",), retry_after=_NOW + 1)
        store.save({"A-1": entry})
        assert store.load() == {"A-1": entry}
        data = json.loads((tmp_path / "ledger.json").read_text(encoding="utf-8"))
        assert data["version"] == 1 and data["items"]["A-1"]["reason"] == REASON_BLOCKED
        assert not list(tmp_path.glob("*.tmp"))

    def test_empty_ledger_removes_file(self, tmp_path):
        store = UnfinishedLedgerStore(tmp_path / "ledger.json")
        store.save({"A-1": _entry()})
        store.save({})
        assert not (tmp_path / "ledger.json").exists()

    def test_corrupt_file_reads_as_empty(self, tmp_path):
        path = tmp_path / "ledger.json"
        path.write_text("{bozuk", encoding="utf-8")
        assert UnfinishedLedgerStore(path).load() == {}


# ═════════════════════════════════════════════════════════════════════════════
# Zincir — önceki zincirden taşınanlar
# ═════════════════════════════════════════════════════════════════════════════

class TestChainCarried:
    def test_first_round_excludes_carried(self):
        ledger = ChainLedger(3, carried={"A-1": CarriedItem("engelli")})
        assert ledger.next_round().exclude == {"A-1"}

    def test_carried_waiting_item_released_when_dependency_merges_in_chain(self):
        ledger = ChainLedger(3, carried={"A-2": CarriedItem("öncül", ("A-1",))})
        ledger.next_round()
        ledger.record({"completed": 1, "round_report": {"item_ids": ["A-1"], "fault": ""}})
        ledger.settle([])
        assert ledger.release_blocked({"A-1"}) == ["A-2"]
        assert "A-2" not in ledger.next_round().exclude

    @pytest.mark.asyncio
    async def test_only_carried_left_stops_with_labels(self):
        """Taze maddeler bitti, yalnız önceki zincirden kalan engelli + bu zincirde başarısız olan kaldı."""
        rounds: list = []

        async def run_round(chain_round):
            rounds.append(chain_round)
            return {
                "completed": 1, "total": 2, "failed": 1,
                "round_report": {"item_ids": ["B-1", "C-1"], "fault": "", "failed": ["C-1"]},
            }

        stops: list = []

        class Reporter:
            async def continuing(self, summary):
                pass

            async def stopped(self, summary):
                stops.append(summary)

        chain = AutoContinueChain(
            config=AutoContinueConfig(max_continues=3),
            run_round=run_round,
            open_item_ids=AsyncMock(return_value=["A-1", "C-1"]),
            cancel_requested=lambda: False,
            reporter=Reporter(),
            carried={"A-1": CarriedItem("engelli")},
        )
        result = await chain.run()
        assert len(rounds) == 1 and rounds[0].exclude == {"A-1"}
        assert result["chain"]["stop"] == ChainStop.ONLY_UNFINISHED.value
        assert stops[0].leftover_labels == (("A-1", "engelli"), ("C-1", "başarısız"))
        assert result["chain"]["leftover"] == [{"item_id": "A-1", "reason": "engelli"},
                                               {"item_id": "C-1", "reason": "başarısız"}]

    @pytest.mark.asyncio
    async def test_standalone_run_also_excludes_carried(self):
        seen: list = []

        async def run_round(chain_round):
            seen.append(chain_round)
            return {"completed": 0}

        chain = AutoContinueChain(
            config=AutoContinueConfig(max_continues=0), run_round=run_round,
            open_item_ids=AsyncMock(return_value=[]), cancel_requested=lambda: False,
            reporter=AsyncMock(), carried={"A-1": CarriedItem("engelli")},
        )
        await chain.run()
        assert seen[0].exclude == {"A-1"} and not seen[0].tracked


class TestStopText:
    def test_chain_done_lists_leftovers_first_15(self):
        from backend.features.backlog_executor._auto_continue import ChainSummary
        from backend.features.backlog_executor._auto_continue_report import ChainMessenger, RunSettingsLabel

        labels = tuple((f"A-{n}", "engelli") for n in range(1, 18))
        summary = ChainSummary(
            "c1", 3, 3, {"completed": 60, "total": 72, "failed": 0},
            stop=ChainStop.ONLY_UNFINISHED, leftover=17, leftover_labels=labels,
        )
        messenger = ChainMessenger(progress_path=Path("/nonexistent"), project_name=AsyncMock(),
                                   label=RunSettingsLabel(parallel=8))
        text = messenger.stop_text(summary, "Demo")
        assert "Kalanlar (17): A-1 (engelli), A-2 (engelli)" in text
        assert "A-15 (engelli)" in text and "A-16 (engelli)" not in text and "… +2" in text
        assert "yeni koşularda da seçilmez" in text


# ═════════════════════════════════════════════════════════════════════════════
# Runner bütünleşik — gerçek run(), sahte Bridge (eski yol, paralel = 1)
# ═════════════════════════════════════════════════════════════════════════════

from tests.test_backlog_item_routing_runner import (  # noqa: E402  (fikstürler pytest'e bu adla görünür)
    FakeBridge,
    _reset_runtime_state,  # noqa: F401
    _run,
    _write_backlog,
    env,  # noqa: F401
)

_BLOCKED = "Tetikleyici gelmedi.\nSTATUS: blocked — tetikleyici 2026-12-04, bugün 2026-11-30"


def _ledger(env) -> dict:
    path = env.progress.with_name("backlog_unfinished_proj.json")
    return json.loads(path.read_text(encoding="utf-8"))["items"] if path.exists() else {}


@pytest.mark.asyncio
class TestRunnerLedger:

    async def test_blocked_item_is_recorded_and_skipped_by_the_next_run(self, env, _no_real_messenger_sends):
        backlog = _write_backlog(env, "- [ ] [A-1] tarihli iş\n- [ ] [B-1] düz iş\n")
        first = FakeBridge({"A-1": _BLOCKED})
        await _run(env, first, parallel=1)
        assert first.order() == ["A-1", "B-1"]
        entry = _ledger(env)["A-1"]
        assert (entry["reason"], entry["attempts"]) == ("engelli", 1)
        assert entry["detail"].startswith("tetikleyici 2026-12-04")

        backlog.write_text(backlog.read_text(encoding="utf-8").replace(
            "## 🟡 Kullanıcı", "- [ ] [C-1] yeni iş\n## 🟡 Kullanıcı"), encoding="utf-8")
        second = FakeBridge()
        result = await _run(env, second, parallel=1)
        assert second.order() == ["C-1"]                      # A-1 boşuna yeniden denenmedi
        assert [d["item_id"] for d in result["deferred_unfinished"]] == ["A-1"]
        assert "- [ ] [A-1] tarihli iş" in backlog.read_text(encoding="utf-8")

    async def test_everything_deferred_means_no_run(self, env, _no_real_messenger_sends):
        _write_backlog(env, "- [ ] [A-1] tarihli iş\n")
        await _run(env, FakeBridge({"A-1": _BLOCKED}), parallel=1)
        env.lifecycle.start_run.reset_mock()
        _no_real_messenger_sends.send_text.reset_mock()

        bridge = FakeBridge()
        result = await _run(env, bridge, parallel=1)
        assert bridge.calls == [] and env.lifecycle.start_run.await_count == 0
        assert result["not_started"] == "all_unfinished" and result["total"] == 0
        sent = [c.args[1] for c in _no_real_messenger_sends.send_text.await_args_list]
        assert len(sent) == 1 and "Backlog koşusu başlamadı" in sent[0] and "A-1 (engelli)" in sent[0]

    async def test_line_edit_releases_item(self, env, _no_real_messenger_sends):
        backlog = _write_backlog(env, "- [ ] [A-1] tarihli iş\n")
        await _run(env, FakeBridge({"A-1": _BLOCKED}), parallel=1)
        backlog.write_text(backlog.read_text(encoding="utf-8").replace(
            "tarihli iş", "tarihli iş **Ek (sahip):** tetikleyici kalktı"), encoding="utf-8")
        bridge = FakeBridge()
        result = await _run(env, bridge, parallel=1)
        assert bridge.order() == ["A-1"] and result["completed"] == 1
        assert _ledger(env) == {}                             # [x] oldu → defterden düştü
        assert not env.progress.with_name("backlog_unfinished_proj.json").exists()

    @pytest.mark.parametrize("include", [True, ["A-1"], "a-1"])
    async def test_explicit_include_runs_it_again(self, env, _no_real_messenger_sends, include):
        _write_backlog(env, "- [ ] [A-1] tarihli iş\n")
        await _run(env, FakeBridge({"A-1": _BLOCKED}), parallel=1)
        bridge = FakeBridge({"A-1": _BLOCKED})
        await _run(env, bridge, parallel=1, include_unfinished=include)
        assert bridge.order() == ["A-1"]
        assert _ledger(env)["A-1"]["attempts"] == 2           # yine engelli → sayaç arttı

    async def test_failed_item_is_not_deferred(self, env, _no_real_messenger_sends):
        """Başarısızlık `[!]` 3 vuruş kilidinin işi: sonraki koşu yine dener, defter tutmaz."""
        _write_backlog(env, "- [ ] [A-1] iş\n")
        failing = "Yapılamadı.\nSTATUS: failed"
        await _run(env, FakeBridge({"A-1": failing}), parallel=1)
        assert _ledger(env) == {}
        bridge = FakeBridge()
        await _run(env, bridge, parallel=1)
        assert bridge.order() == ["A-1"]

    async def test_chain_end_message_lists_leftovers(self, env, _no_real_messenger_sends):
        _write_backlog(env, "- [ ] [A-1] tarihli iş\n- [ ] [B-1] düz iş\n")

        bridge = FakeBridge({"A-1": _BLOCKED})
        original = bridge.client

        def client(*a, **kw):          # ilk turda yeni madde açılır → zincir 2. tura geçer
            backlog = env.root / "BACKLOG.md"
            text = backlog.read_text(encoding="utf-8")
            if "C-1" not in text:
                backlog.write_text(text.replace("## 🟡 Kullanıcı", "- [ ] [C-1] takip\n## 🟡 Kullanıcı"),
                                   encoding="utf-8")
            return original(*a, **kw)

        bridge.client = client
        result = await _run(env, bridge, parallel=1, auto_continue=2)
        assert result["chain"]["stop"] == "only_unfinished"
        assert result["chain"]["leftover"] == [{"item_id": "A-1", "reason": "engelli"}]
        done = [c.args[1] for c in _no_real_messenger_sends.send_text.await_args_list if "zinciri bitti" in c.args[1]]
        assert done and "Kalanlar (1): A-1 (engelli)" in done[0]
        assert _ledger(env)["A-1"]["chain_id"] == result["chain"]["id"]


# ═════════════════════════════════════════════════════════════════════════════
# Yüzey — iç uç POST /internal/backlog/execute
# ═════════════════════════════════════════════════════════════════════════════

def _preview(deferred_ids=(), selectable=()):
    from backend.features.backlog_executor._unfinished import Deferral
    from backend.features.backlog_executor._unfinished_run import UnfinishedPreview

    deferred = {item_id: _entry(item_id, f"- [ ] [{item_id}] iş") for item_id in deferred_ids}
    return UnfinishedPreview(Deferral(deferred), tuple(selectable))


async def _post_execute(body: dict, preview):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from backend.features.backlog_executor.runner import BacklogExecutorAgent
    from backend.routers.internal_router import router

    app = FastAPI()
    app.include_router(router)
    run = AsyncMock(return_value={})
    with patch.object(BacklogExecutorAgent, "preview_unfinished", new=AsyncMock(return_value=preview)) as prev, \
         patch.object(BacklogExecutorAgent, "run", new=run):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            resp = await client.post("/internal/backlog/execute", json=body)
    return resp, prev, run


@pytest.mark.asyncio
class TestExecuteEndpoint:

    async def test_queued_response_reports_deferred(self):
        resp, prev, run = await _post_execute({"project_id": "demo", "parallel": 2}, _preview(["A-1"], ["B-1"]))
        data = resp.json()
        assert resp.status_code == 200 and data["status"] == "queued"
        assert [d["item_id"] for d in data["deferred_unfinished"]] == ["A-1"]
        assert data["selectable"] == 1
        assert prev.await_args.args[-1] is False                  # varsayılan: dahil etme yok
        assert "include_unfinished" not in run.await_args.kwargs

    async def test_nothing_to_run_is_not_queued(self):
        resp, _prev, run = await _post_execute({"project_id": "demo"}, _preview(["A-1", "B-1"], []))
        data = resp.json()
        assert data["status"] == "nothing_to_run" and data["reason"] == "all_unfinished"
        assert [d["item_id"] for d in data["deferred_unfinished"]] == ["A-1", "B-1"]
        run.assert_not_awaited()

    @pytest.mark.parametrize("value, expected", [(True, True), (["a-1", "B-2"], ["A-1", "B-2"]), ("a-1, b-2", ["A-1", "B-2"])])
    async def test_include_unfinished_is_forwarded(self, value, expected):
        resp, prev, run = await _post_execute({"project_id": "demo", "include_unfinished": value}, _preview([], ["A-1"]))
        assert resp.json()["status"] == "queued"
        assert prev.await_args.args[-1] == expected
        assert run.await_args.kwargs["include_unfinished"] == expected
