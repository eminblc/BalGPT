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
"""
from .builtin import get_engine_catalog, normalize_engine_id
from .catalog import DEFAULT_ENGINE_ID, EngineCatalog, EngineDescriptor, EngineModel, UnknownEngineError
from .dispatcher import EngineDispatcher
from .rules import RulesFileAudit, RulesPreamble, RulesWarning
from .selection import EngineSelection, EngineSelectionResolver, ProjectEngineConfig, offered_engines
from .transport import CodingEngine, EngineFactory

__all__ = [
    "DEFAULT_ENGINE_ID",
    "CodingEngine",
    "EngineCatalog",
    "EngineDescriptor",
    "EngineDispatcher",
    "EngineFactory",
    "EngineModel",
    "EngineSelection",
    "EngineSelectionResolver",
    "ProjectEngineConfig",
    "RulesFileAudit",
    "RulesPreamble",
    "RulesWarning",
    "UnknownEngineError",
    "get_engine_catalog",
    "normalize_engine_id",
    "offered_engines",
]
