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
    ModelTier,
)
from .codex_policy import classify_task, resolve_worker
from .._fault_probe import UPSTREAM_HOST, UPSTREAM_PORT
from .probe_targets import SettingsUrlTarget, TlsHostTarget
from .transport import TRANSPORT_BRIDGE_CLI, TRANSPORT_CLAUDE_QUERY

# EXEC-EFFORT-XHIGH-2: Claude Code CLI'nin kabul ettiği seviyeler; Bridge server.js
# (VALID_EFFORTS), bridge_provider._VALID_EFFORTS ve remote_cc doğrulayıcılarıyla aynı.
_CLAUDE_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

# EXEC-ENGINE-PROBE-1: bağlantı beklemesinin yokladığı uçlar (yalnız TCP/TLS el sıkışması).
# Claude dışı uçlar CLI'lerin belgelenmiş API adresleridir — "motorun bulutuna yol açık mı?"
# sorusu için yeterli; CLI'nin oturum türüne göre konuştuğu asıl uç farklı olabilir
# (docs/guides/coding-engines.md).
_ANTHROPIC_PROBE = TlsHostTarget(UPSTREAM_HOST, UPSTREAM_PORT)
_OPENAI_PROBE = TlsHostTarget("api.openai.com")
_GEMINI_API_PROBE = TlsHostTarget("generativelanguage.googleapis.com")
_GOOGLE_CODE_ASSIST_PROBE = TlsHostTarget("cloudcode-pa.googleapis.com")
_CURSOR_PROBE = TlsHostTarget("api2.cursor.sh")
_OLLAMA_PROBE = SettingsUrlTarget("ollama_base_url", "http://localhost:11434")

# EXEC-ITEM-MODEL-1: madde başı seçimin katmanları — hafiften ağıra, TEK yer. Kural tablosu
# (`routing/rules.py`) katmanı adıyla anar; başarısız madde bir sonraki katmana yükseltilir.
# Sürüm değil aile yazılır: ailenin güncel sürümü `model_catalog.FAMILY_CURRENT_ALIASES`'ta.
TIER_LIGHT = ModelTier("light", "sonnet", "high")
TIER_HEAVY = ModelTier("heavy", "opus", "high")
_CLAUDE_TIERS: tuple[ModelTier, ...] = (TIER_LIGHT, TIER_HEAVY)

CLAUDE_CODE = ClaudeCodeDescriptor(
    engine_id=DEFAULT_ENGINE_ID,
    label="Claude Code",
    transport=TRANSPORT_CLAUDE_QUERY,
    effort_levels=_CLAUDE_EFFORTS,
    reads_claude_md=True,
    probe_target=_ANTHROPIC_PROBE,
    tiers=_CLAUDE_TIERS,
)

# Menü kısayolları erişim garantisi vermez. Desteklenmeyen seçim CLI'de açık hatayla durur.
CODEX_MODELS: tuple[EngineModel, ...] = (
    EngineModel("gpt6luna", "gpt-6-luna", "GPT-6 Luna"),
    EngineModel("gpt62sol", "gpt-6.2-sol", "GPT-6.2 Sol"),
    EngineModel("gpt61terra", "gpt-6.1-terra", "GPT-6.1 Terra"),
    EngineModel("gpt56luna", "gpt-5.6-luna", "GPT-5.6 Luna"),
    EngineModel("gpt63astra", "gpt-6.3-astra", "GPT-6.3 Astra"),
    EngineModel("gpt5codex", "gpt-5-codex", "GPT-5 Codex"),
    EngineModel("gpt5", "gpt-5", "GPT-5"),
)

# Harici model tablosunun yerel kopyası; uyum CODEX_MODEL_TAGS_JSON ile sınanır
# (test_codex_model_tag_parity.py).
CODEX_WORKER_POLICY = {
    "aile_modeli": {
        "opus": "gpt-6.3-astra", "sonnet": "gpt-6.2-sol",
        "haiku": "gpt-6-luna", "fable": "gpt-6.3-astra",
    },
    "mekanik_effortlar": ["low", "medium"],
    "gorsel_modeli": "gpt-6.1-terra",
    "asgari_effort": {"fable": "xhigh", "opus": "high"},
}
_CODEX_ALIASES = {model.model_id: model.alias for model in CODEX_MODELS}
CODEX_FAMILY_MODELS = tuple(
    (family, _CODEX_ALIASES[model_id]) for family, model_id in CODEX_WORKER_POLICY["aile_modeli"].items()
)


def _codex_worker(family: str, effort: str, title: str) -> tuple[str, str] | None:
    profile = classify_task(title)
    if not family and profile == "standart":
        return None  # Etiketsiz sıradan madde koşunun mevcut seçimini korur.
    model_id, level = resolve_worker(family or "sonnet", effort or "high", profile, CODEX_WORKER_POLICY)
    return _CODEX_ALIASES[model_id], level


CODEX = EngineDescriptor(
    engine_id="codex",
    label="OpenAI Codex",
    transport=TRANSPORT_BRIDGE_CLI,
    models=CODEX_MODELS,
    effort_levels=frozenset({"low", "medium", "high", "xhigh", "max"}),
    probe_target=_OPENAI_PROBE,
    family_models=CODEX_FAMILY_MODELS,
    worker_target=_codex_worker,
)

GEMINI = EngineDescriptor(
    engine_id="gemini",
    label="Gemini CLI",
    transport=TRANSPORT_BRIDGE_CLI,
    models=(
        EngineModel("gemini25pro", "gemini-2.5-pro", "Gemini 2.5 Pro"),
        EngineModel("gemini25flash", "gemini-2.5-flash", "Gemini 2.5 Flash"),
    ),
    probe_target=_GEMINI_API_PROBE,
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
    probe_target=_CURSOR_PROBE,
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
    probe_target=_GOOGLE_CODE_ASSIST_PROBE,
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
    probe_target=_OLLAMA_PROBE,
)

OPENCODE_OLLAMA = EngineDescriptor(
    engine_id="opencode-ollama",
    label="Yerel: OpenCode",
    transport=TRANSPORT_BRIDGE_CLI,
    models=AIDER_OLLAMA.models,
    experimental=True,
    probe_target=_OLLAMA_PROBE,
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
