"""EXEC-TOKEN-NIGHT-1 — `scripts/ops/exec_token_night.py` gece ölçüm betiği.

Sahte döküm ağacı (worktree yuvası + birleştirme + alt ajan + not analizi) ve küçük bir git
deposuyla: liste fiyatı hesabı, cost-state karşılaştırması, birleşen madde / satır, bağlam ekleri,
belge sayacı, kol dosyası ve budama.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "ops" / "exec_token_night.py"


@pytest.fixture(scope="module")
def night():
    spec = importlib.util.spec_from_file_location("exec_token_night", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["exec_token_night"] = module
    spec.loader.exec_module(module)
    return module


def _assistant(mid: str, model: str, usage: dict, tools: list[dict] | None = None, effort: str = "high") -> dict:
    content = [{"type": "tool_use", "id": t["id"], "name": t["name"], "input": t.get("input", {})} for t in tools or []]
    return {"type": "assistant", "effort": effort, "message": {"id": mid, "model": model, "usage": usage, "content": content}}


def _result(tool_id: str, text: str) -> dict:
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": text}]}}


def _write_jsonl(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")


def _u(inp=0, read=0, write=0, out=0) -> dict:
    return {"input_tokens": inp, "cache_read_input_tokens": read, "cache_creation_input_tokens": write, "output_tokens": out}


OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"


@pytest.fixture
def tree(tmp_path):
    base = tmp_path / "projects"
    clone = tmp_path / "clone" / "demo"
    wt = "-x-exec-worktrees-demo-aaaa1111"
    item = [
        {"type": "user", "message": {"content": "Görev: - [ ] [A-1] **Başlık** — yap"}},
        {"type": "attachment", "attachment": {"type": "skill_listing", "content": "s" * 100}},
        _assistant("m1", OPUS, _u(read=1_000_000, write=1_000_000, out=0),
                   [{"id": "t1", "name": "Read", "input": {"file_path": "/w/docs/rules/a.md"}},
                    {"id": "t2", "name": "Bash", "input": {"command": "grep -n x prisma/schema.prisma"}}]),
        _result("t1", "x" * 25_000),
        _result("t2", "y" * 10),
        _assistant("m2", OPUS, _u(inp=1_000_000, out=1_000_000)),
        {"type": "cost-state", "totalCostUSD": 33.0},
    ]
    _write_jsonl(base / f"{wt}-w1" / "s1.jsonl", item)
    # Alt ajan: Sonnet, 1M okuma
    _write_jsonl(base / f"{wt}-w1" / "s1" / "subagents" / "agent-1.jsonl", [_assistant("a1", SONNET, _u(read=1_000_000))])
    merge = [
        {"type": "user", "message": {"content": "Birleştir: [A-2] çakıştı"}},
        _assistant("m3", SONNET, _u(out=1_000_000), effort="medium"),
        {"type": "cost-state", "totalCostUSD": 10.0},
    ]
    _write_jsonl(base / f"{wt}-merge" / "s2.jsonl", merge)
    # Başka koşu — süzülmeli
    _write_jsonl(base / "-x-exec-worktrees-demo-bbbb2222-w1" / "s3.jsonl",
                 [{"type": "user", "message": {"content": "[Z-9]"}}, _assistant("z", OPUS, _u(out=1_000_000))])
    notes = [
        {"type": "user", "message": {"content": "EXEC-POSTRUN-NOTES-1 — executor koşusu (aaaa1111) temiz bitti."}},
        _assistant("n1", "claude-opus-4-8", _u(inp=1_000_000)),
        {"type": "cost-state", "totalCostUSD": 5.0},
    ]
    clone.mkdir(parents=True)
    _write_jsonl(base / night_encode(str(clone.resolve())) / "n.jsonl", notes)
    return base, clone


def night_encode(text: str) -> str:
    import re
    return re.sub(r"[^A-Za-z0-9]", "-", text)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _repo_with_merge(clone: Path) -> None:
    _git(clone, "init", "-q", "-b", "develop")
    _git(clone, "config", "user.email", "t@t")
    _git(clone, "config", "user.name", "t")
    _git(clone, "config", "commit.gpgsign", "false")
    (clone / "base.txt").write_text("a\n")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-qm", "init")
    _git(clone, "checkout", "-qb", "exec/aaaa1111/A-1")
    (clone / "src").mkdir()
    (clone / "src" / "x.py").write_text("1\n2\n3\n")
    (clone / "tests").mkdir()
    (clone / "tests" / "test_x.py").write_text("1\n")
    (clone / "README.md").write_text("d\n")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-qm", "feat: A-1")
    _git(clone, "checkout", "-q", "develop")
    _git(clone, "merge", "--no-ff", "-q", "-m", "Merge branch 'exec/aaaa1111/A-1' into develop", "exec/aaaa1111/A-1")


class TestNight:

    def test_prices_kinds_and_cost_state(self, night, tree):
        base, clone = tree
        finder = night.SessionFinder(base, night.TranscriptParser())
        sessions = finder.sessions(night.Selection(project="demo", runs=("aaaa1111",), clone=str(clone.resolve())))
        report = night.NightReport(sessions, {}, [], {}).build()
        # Opus: read 1M*0.2 + write 1M*8 (1 sa) + in 1M*4 + out 1M*20 = 32.2; alt ajan Sonnet read 0.1;
        # birleştirme Sonnet out 10; not analizi Opus 4.8 in 5.
        assert report["usd_by_kind"] == {"item": 32.2, "merge": 10.0, "notes": 5.0, "subagent": 0.1}
        assert report["usd_list_price"] == pytest.approx(47.3)
        assert report["usd_list_price_executor"] == pytest.approx(42.3)
        assert report["usd_cost_state"] == pytest.approx(48.0)
        assert report["sessions"] == {"item": 1, "merge": 1, "notes": 1, "subagent": 1}
        assert set(report["by_model_effort"]) == {f"{OPUS}/high", f"{SONNET}/medium", "claude-opus-4-8/high"}

    def test_five_minute_writes_priced_separately(self, night):
        call = night.Call(model=OPUS, write_5m=1_000_000)
        assert call.usd()["write"] == pytest.approx(5.0)  # 1,25 × 4

    def test_context_tools_docs(self, night, tree):
        base, clone = tree
        sessions = night.SessionFinder(base, night.TranscriptParser()).sessions(
            night.Selection(project="demo", runs=("aaaa1111",)))
        report = night.NightReport(sessions, {}, ["docs/rules/*", "schema.prisma"], {}).build()
        assert report["context"]["first_call_cache_read_median"] == pytest.approx(500_000)
        assert report["context"]["sessions_with_skill_listing"] == 1
        assert report["tools"]["big_explore_results_20k"] == 1
        assert report["tools"]["multi_tool_call_pct"] == 100.0
        assert report["docs"]["docs/rules/*"] == {"reads": 1, "chars": 25_000}
        assert report["docs"]["schema.prisma"]["reads"] == 1

    def test_merged_items_lines_and_arms(self, night, tree):
        base, clone = tree
        _repo_with_merge(clone)
        merged = night.MergedItems(clone, "develop").collect({"aaaa1111"})
        assert set(merged) == {"A-1"}
        assert (merged["A-1"].code, merged["A-1"].test, merged["A-1"].doc) == (3, 1, 1)
        sessions = night.SessionFinder(base, night.TranscriptParser()).sessions(
            night.Selection(project="demo", runs=("aaaa1111",)))
        arms = {"items": {"A-1": "opus/high"}, "slots": {"merge": "birlestirme"}}
        report = night.NightReport(sessions, merged, [], arms).build()
        m = report["merged"]
        assert m["items_merged"] == 1 and m["code_test_lines_added"] == 4
        # madde + birleştirme + alt ajan = 42.3 $; 4 satır
        assert m["usd_per_100_lines"] == pytest.approx(100 * 42.3 / 4, rel=1e-3)
        assert report["arms"]["opus/high"]["merged"] == 1
        assert report["arms"]["birlestirme"]["sessions"] == 1

    def test_hours_window_and_prune(self, night, tree):
        base, _clone = tree
        old = time.time() - 10 * 86400
        for p in (base / "-x-exec-worktrees-demo-bbbb2222-w1").rglob("*"):
            os.utime(p, (old, old))
        finder = night.SessionFinder(base, night.TranscriptParser())
        recent = finder.sessions(night.Selection(project="demo", since=time.time() - 3600))
        assert {s.run for s in recent if s.kind != "notes"} == {"aaaa1111"}
        listed = night.prune(finder, "demo", 7, apply=False)
        assert [Path(v).name for v in listed] == ["-x-exec-worktrees-demo-bbbb2222-w1"]
        assert (base / "-x-exec-worktrees-demo-bbbb2222-w1").exists()
        night.prune(finder, "demo", 7, apply=True)
        assert not (base / "-x-exec-worktrees-demo-bbbb2222-w1").exists()
        assert (base / "-x-exec-worktrees-demo-aaaa1111-w1").exists()

    def test_cli_json(self, night, tree, tmp_path, capsys):
        base, _clone = tree
        out = tmp_path / "r.json"
        assert night.main(["--project", "demo", "--runs", "aaaa1111", "--transcripts", str(base), "--json", str(out)]) == 0
        data = json.loads(out.read_text())
        assert data["runs"] == ["aaaa1111"] and data["usd_list_price_executor"] == pytest.approx(42.3)
        assert "liste fiyatı" in capsys.readouterr().out
