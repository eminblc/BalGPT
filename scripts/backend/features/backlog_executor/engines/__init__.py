"""EXEC-ENGINE-PLUGGABLE-001 — backlog executor'ın kodlama motoru soyutlaması.

Executor artık Claude Code'a bağlı değil: madde, koşunun seçtiği motorla
(Claude Code · Codex · Gemini · Cursor Agent · Antigravity · yerel) uygulanır.
Varsayılan `claude-code`'dur ve bugünkü yol (Bridge `/query`) bit bit aynıdır.

  catalog.py    — motor tanımı + kayıt (OCP)
  builtin.py    — yerleşik motorlar, `get_engine_catalog()`
  selection.py  — proje varsayılanı + koşu parametresi → seçim
  transport.py  — Bridge `/query` / `/engine/query` çağrısı + hata eşlemesi
  dispatcher.py — koşunun tek çağrı noktası (runner motoru buradan alır, DIP)
  rules.py      — Claude dışı motora AGENTS.md / CLAUDE.md önsözü + eksiklik denetimi
  fallback.py   — EXEC-ENGINE-FALLBACK-001: kota / kimlik hatasında yedek motora geçiş
  probe_targets.py — EXEC-ENGINE-PROBE-1: bağlantı beklemesinin motora özgü yoklama ucu
"""
from .builtin import get_engine_catalog, normalize_engine_id
from .catalog import DEFAULT_ENGINE_ID, EngineCatalog, EngineDescriptor, EngineModel, UnknownEngineError
from .dispatcher import EngineDispatcher
from .fallback import FALLBACK_CAUSES, EngineSwitch, FallbackGate
from .fallback_report import EngineSwitchMessenger
from .probe_targets import CurrentEngineUpstream, ProbeTarget, SettingsUrlTarget, TlsHostTarget
from .rules import RulesFileAudit, RulesPreamble, RulesWarning
from .selection import EnginePlan, EngineSelection, EngineSelectionResolver, ProjectEngineConfig, offered_engines
from .transport import CodingEngine, EngineFactory

__all__ = [
    "DEFAULT_ENGINE_ID",
    "CodingEngine",
    "CurrentEngineUpstream",
    "EngineCatalog",
    "EngineDescriptor",
    "EngineDispatcher",
    "EngineFactory",
    "EnginePlan",
    "EngineSwitch",
    "EngineSwitchMessenger",
    "FALLBACK_CAUSES",
    "FallbackGate",
    "EngineModel",
    "ProbeTarget",
    "EngineSelection",
    "EngineSelectionResolver",
    "ProjectEngineConfig",
    "RulesFileAudit",
    "RulesPreamble",
    "RulesWarning",
    "SettingsUrlTarget",
    "TlsHostTarget",
    "UnknownEngineError",
    "get_engine_catalog",
    "normalize_engine_id",
    "offered_engines",
]
