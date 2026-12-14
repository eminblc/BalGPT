"""İsteğe bağlı dış model tablosunun kodla uyumunu denetle."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from backend.features.backlog_executor.engines import EngineSelection, get_engine_catalog
from backend.features.backlog_executor.parser import BacklogItem
from backend.features.backlog_executor.routing import ItemModelRouter, ModelRuleTable, RunModelRequest

def _table_path() -> Path | None:
    env = os.environ.get("CODEX_MODEL_TAGS_JSON")
    return Path(env) if env else None


@pytest.fixture(scope="module")
def table() -> dict:
    path = _table_path()
    if path is None:
        pytest.skip("CODEX_MODEL_TAGS_JSON ile harici tablo verilmedi")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _route(family: str, effort: str):
    codex = get_engine_catalog().require("codex")
    router = ItemModelRouter(EngineSelection(codex, "", "", False), ModelRuleTable.default(), RunModelRequest())
    item = BacklogItem(item_id="FEAT-1", text="- [ ] [FEAT-1] görev", line_no=0, prefix="FEAT")
    item.update(model_tag=family, effort_tag=effort)
    return router.route(item)


def test_effort_levels_match(table):
    codex = get_engine_catalog().require("codex")
    assert codex.effort_levels == set(table["codex"]["effortlar"])


def test_families_match(table):
    codex = get_engine_catalog().require("codex")
    assert set(codex.family_aliases()) == set(table["codex"]["aile_modeli"])


def test_every_tag_routes_like_the_table(table):
    codex = get_engine_catalog().require("codex")
    for family, model_id in table["codex"]["aile_modeli"].items():
        assert codex.resolve_model(codex.family_aliases()[family]) == model_id, family
        for claude_effort, codex_effort in table["codex"]["effort"].items():
            route = _route(family, claude_effort)
            assert (route.selection.model, route.selection.effort) == (model_id, codex_effort), (family, claude_effort)
            assert route.warnings == ()


def test_no_family_targets_unsupported_model(table):
    codex = get_engine_catalog().require("codex")
    unsupported = set(table["codex"].get("desteklenmeyen_modeller", {}))
    targets = {codex.resolve_model(alias) for alias in codex.family_aliases().values()}
    assert not targets & unsupported
    assert table["codex"]["yedek_model"] in {m.model_id for m in codex.models}
