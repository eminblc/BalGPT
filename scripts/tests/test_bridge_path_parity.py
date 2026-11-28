"""EXEC-ENGINE-PATH-PARITY-1 — Python `BridgePathPolicy.check()` ≡ Bridge `ProjectPathPolicy.resolve()`.

Ortak tablo `tests/fixtures/project_path_parity.json`; Bridge tarafı aynı tabloyu
`claude-code-bridge/test/project_path_parity.test.js`'te koşar. Ağaç gerçek dosya
sisteminde (geçici dizin + sembolik bağlar) kurulur.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from backend.features.backlog_executor._bridge_paths import BridgePathPolicy, PathRejection, parse_project_roots

_FIXTURE = Path(__file__).parent / "fixtures" / "project_path_parity.json"
_TABLE = json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _build_tree(base: Path) -> None:
    tree = _TABLE["tree"]
    for rel in tree["dirs"]:
        (base / rel).mkdir(parents=True, exist_ok=True)
    for rel in tree["files"]:
        (base / rel).write_text("", encoding="utf-8")
    for link, target in tree["symlinks"].items():
        os.symlink(base / target, base / link)


@pytest.fixture(scope="module")
def base(tmp_path_factory) -> Path:
    # macOS'ta /var → /private/var: beklenen gerçek yollar çözülmüş tabana göre.
    root = Path(os.path.realpath(tmp_path_factory.mktemp("pathparity")))
    _build_tree(root)
    return root


def _policy(base: Path, config: str) -> BridgePathPolicy:
    cfg = _TABLE["configs"][config]
    extra = cfg.get("sep", ":").join(str(base / rel) for rel in cfg.get("projects_dirs", []))
    return BridgePathPolicy(base / cfg["root"], str(base / cfg["projects"]) if cfg["projects"] else "", extra)


@pytest.mark.parametrize("case", _TABLE["parse_cases"], ids=[c["name"] for c in _TABLE["parse_cases"]])
def test_parse_project_roots_matches_bridge_table(case):
    """EXEC-BRIDGE-ROOTS-1: PROJECTS_DIR + PROJECTS_DIRS ayrıştırması Bridge ile aynı."""
    assert list(parse_project_roots(case["projects_dir"], case["projects_dirs"])) == case["expect"]


@pytest.mark.parametrize("case", _TABLE["cases"], ids=[c["name"] for c in _TABLE["cases"]])
def test_check_matches_bridge_table(base, case):
    raw = case["input"] if case.get("raw") else f"{base}/{case['input']}"
    result = _policy(base, case["config"]).check(raw)
    if case["expect"] == "ok":
        assert result.ok and result.rejection is None
        assert result.path == str(base / case["path"])
    else:
        assert not result.ok
        assert result.rejection is PathRejection(case["expect"])


def test_bridge_path_is_check_path(base):
    policy = _policy(base, "both")
    assert policy.bridge_path(base / "root" / "inner") == str(base / "projects" / "app")
    assert policy.bridge_path(f"{base}/projects/app/../app") is None
    assert policy.bridge_path(base / "projects" / "nope") is None


def test_non_string_is_invalid(base):
    policy = _policy(base, "both")
    for value in ([str(base / "root")], 42, {"p": 1}, True):
        assert policy.check(value).rejection is PathRejection.INVALID   # type: ignore[arg-type]


def test_rejection_names_match_bridge_path_errors():
    """Tablodaki ret adları Bridge `PathError` anahtarlarının küçük harflisidir."""
    src = (Path(__file__).parent.parent / "claude-code-bridge" / "_project_path.js").read_text(encoding="utf-8")
    block = src.split("export const PathError = Object.freeze({", 1)[1].split("});", 1)[0]
    keys = {line.split(":", 1)[0].strip().lower() for line in block.splitlines() if ":" in line}
    assert keys == {r.value for r in PathRejection}


def test_allows_still_accepts_not_yet_created_dirs(base):
    """Worktree planı için kök üyeliği: yol henüz yokken de karar verir (check'ten farkı bu)."""
    policy = _policy(base, "both")
    future = base / "projects" / ".exec-worktrees" / "p" / "run" / "w1"
    assert policy.allows(future)
    assert policy.check(future).rejection is PathRejection.NOT_FOUND
