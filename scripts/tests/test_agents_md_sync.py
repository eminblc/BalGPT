"""EXEC-ENGINE-PLUGGABLE-001 — kökteki AGENTS.md, CLAUDE.md'nin üretilmiş tam kopyası.

Claude dışı kodlama motorları AGENTS.md okur; CLAUDE.md değişip AGENTS.md
güncellenmezse kurallar motorlara eksik ulaşır. Özel proje adları maskelenir
(adlar CLAUDE.md'deki denetim komutundan okunur, koda yazılmaz).
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _sync():
    spec = importlib.util.spec_from_file_location("agents_md_sync", _ROOT / "scripts" / "agents_md_sync.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_agents_md_is_in_sync_with_claude_md():
    sync = _sync()
    expected = sync.render((_ROOT / "CLAUDE.md").read_text(encoding="utf-8"))
    actual = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert actual == expected, "AGENTS.md eski — `python3 scripts/agents_md_sync.py` çalıştır"
    assert sync.main(["--check"]) == 0


def test_private_names_are_masked():
    sync = _sync()
    source = (_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    tokens = sync.private_tokens(source)
    assert tokens, "CLAUDE.md denetim komutu ad taşımalı"
    rendered = sync.render(source).lower()
    for token in tokens:
        assert token.lower() not in rendered
    assert "<özel-ad-1>" in rendered


def test_masking_keeps_word_boundary_wrappers_and_body():
    sync = _sync()
    source = (
        "# Kurallar\n"
        '- `alpha-proj` gizli, kısaltma `APX`\n'
        'git diff --cached | grep -iE "alpha-proj|\\\\bAPX\\\\b"\n'
        "APXL kelimesi ve alpha-project dokunulmaz\n"
    )
    out = sync.render(source)
    assert '"<özel-ad-1>|\\\\b<özel-ad-2>\\\\b"' in out
    assert "`<özel-ad-1>` gizli, kısaltma `<özel-ad-2>`" in out
    assert "APXL kelimesi ve alpha-project dokunulmaz" in out
    assert out.startswith(sync.HEADER)


def test_missing_guard_command_is_an_error():
    sync = _sync()
    with pytest.raises(sync.AgentsMdError):
        sync.render("# CLAUDE.md\nkural yok\n")
