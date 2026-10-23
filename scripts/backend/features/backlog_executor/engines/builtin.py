"""EXEC-ENGINE-PLUGGABLE-001 — yerleşik motor tanımları + katalog kurulumu.

Kimlikler Bridge kaydıyla (`scripts/claude-code-bridge/engines/registry.js`) aynıdır;
`claude-code` yalnız burada vardır (Bridge'de `/query` yolu). Eşitlik testte
(`test_engine_catalog.py`). Model listeleri menüdeki kısa yoldur — CLI'nin kendi
listesi esastır; listede olmayan güvenli biçimli kimlik de aynen geçer
(`EngineDescriptor.resolve_model`). Listeler kurulumda doğrulanmalı
(docs/guides/coding-engines.md).
"""
from __future__ import annotations

from functools import lru_cache

from .catalog import (
    DEFAULT_ENGINE_ID,
    ClaudeCodeDescriptor,
    EngineCatalog,
    EngineDescriptor,
    EngineModel,
)
from .transport import TRANSPORT_BRIDGE_CLI, TRANSPORT_CLAUDE_QUERY

# EXEC-EFFORT-XHIGH-2: Claude Code CLI'nin kabul ettiği seviyeler; Bridge server.js
# (VALID_EFFORTS), bridge_provider._VALID_EFFORTS ve remote_cc doğrulayıcılarıyla aynı.
_CLAUDE_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

CLAUDE_CODE = ClaudeCodeDescriptor(
    engine_id=DEFAULT_ENGINE_ID,
    label="Claude Code",
    transport=TRANSPORT_CLAUDE_QUERY,
    effort_levels=_CLAUDE_EFFORTS,
    reads_claude_md=True,
)

CODEX = EngineDescriptor(
    engine_id="codex",
    label="OpenAI Codex",
    transport=TRANSPORT_BRIDGE_CLI,
    models=(
        EngineModel("gpt5codex", "gpt-5-codex", "GPT-5 Codex"),
        EngineModel("gpt5", "gpt-5", "GPT-5"),
    ),
    effort_levels=frozenset({"low", "medium", "high", "xhigh", "max"}),
)

GEMINI = EngineDescriptor(
    engine_id="gemini",
    label="Gemini CLI",
    transport=TRANSPORT_BRIDGE_CLI,
    models=(
        EngineModel("gemini25pro", "gemini-2.5-pro", "Gemini 2.5 Pro"),
        EngineModel("gemini25flash", "gemini-2.5-flash", "Gemini 2.5 Flash"),
    ),
)

CURSOR_AGENT = EngineDescriptor(
    engine_id="cursor-agent",
    label="Cursor Agent",
    transport=TRANSPORT_BRIDGE_CLI,
    models=(
        EngineModel("gpt5", "gpt-5", "GPT-5"),
        EngineModel("sonnet4thinking", "sonnet-4-thinking", "Sonnet 4 Thinking"),
        EngineModel("opus48", "claude-opus-4-8", "Claude Opus 4.8"),
    ),
    effort_levels=frozenset({"low", "medium", "high"}),
)

ANTIGRAVITY = EngineDescriptor(
    engine_id="antigravity",
    label="Antigravity",
    transport=TRANSPORT_BRIDGE_CLI,
    models=(
        EngineModel("flash38high", "gemini-3.8-flash-high", "Gemini 3.8 Flash (high)"),
        EngineModel("pro31high", "gemini-3.1-pro-high", "Gemini 3.1 Pro (high)"),
        EngineModel("opus46thinking", "claude-opus-4-6-thinking", "Claude Opus 4.6 Thinking"),
        EngineModel("sonnet46", "claude-sonnet-4-6", "Claude Sonnet 4.6"),
    ),
    effort_levels=frozenset({"low", "medium", "high", "xhigh", "max"}),
)

AIDER_OLLAMA = EngineDescriptor(
    engine_id="aider-ollama",
    label="Yerel: aider",
    transport=TRANSPORT_BRIDGE_CLI,
    models=(
        EngineModel("qwen3coder30b", "qwen3-coder:30b", "Qwen3 Coder 30B"),
        EngineModel("qwen25coder14b", "qwen2.5-coder:14b", "Qwen2.5 Coder 14B"),
    ),
    experimental=True,
)

OPENCODE_OLLAMA = EngineDescriptor(
    engine_id="opencode-ollama",
    label="Yerel: OpenCode",
    transport=TRANSPORT_BRIDGE_CLI,
    models=AIDER_OLLAMA.models,
    experimental=True,
)

BUILTIN_ENGINES: tuple[EngineDescriptor, ...] = (
    CLAUDE_CODE,
    CODEX,
    GEMINI,
    CURSOR_AGENT,
    ANTIGRAVITY,
    AIDER_OLLAMA,
    OPENCODE_OLLAMA,
)


@lru_cache(maxsize=1)
def get_engine_catalog() -> EngineCatalog:
    """Süreç genelinde tek katalog (yerleşik tanımlarla)."""
    catalog = EngineCatalog()
    for descriptor in BUILTIN_ENGINES:
        catalog.register(descriptor)
    return catalog


def normalize_engine_id(value: str | None) -> str | None:
    """Uç doğrulayıcıları için: boş → None, bilinmeyen → ValueError, bilinen → kimlik."""
    if value is None or not str(value).strip():
        return None
    return get_engine_catalog().require(str(value)).engine_id
