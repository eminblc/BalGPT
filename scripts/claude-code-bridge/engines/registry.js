/**
 * EXEC-ENGINE-PLUGGABLE-001 — Bridge'in kodlama motoru kaydı (OCP).
 *
 * Yeni motor = `CliEngine`'den türeyen yeni dosya + aşağıdaki listeye tek satır.
 * Anahtarlar Python tarafındaki motor kataloğuyla
 * (`backend/features/backlog_executor/engines/builtin.py`) aynıdır; bu eşitlik
 * `scripts/tests/test_engine_catalog.py` ile teste bağlıdır.
 *
 * `claude-code` burada YOKTUR: o motor `/query` yolunda bugünkü gibi koşar.
 */

import { AiderOllamaEngine } from "./aider_ollama.js";
import { AntigravityEngine } from "./antigravity.js";
import { CodexEngine } from "./codex.js";
import { CursorAgentEngine } from "./cursor_agent.js";
import { GeminiEngine } from "./gemini.js";
import { OpenCodeOllamaEngine } from "./opencode_ollama.js";

export class EngineRegistry {
  constructor() {
    this._engines = new Map();
  }

  register(engine) {
    if (!engine || typeof engine.id !== "string" || typeof engine.buildArgs !== "function") {
      throw new TypeError("motor kaydı: id (string) ve buildArgs() zorunlu");
    }
    if (this._engines.has(engine.id)) throw new Error(`motor zaten kayıtlı: ${engine.id}`);
    this._engines.set(engine.id, engine);
    return this;
  }

  get(id) {
    return this._engines.get(id) || null;
  }

  ids() {
    return [...this._engines.keys()];
  }
}

export const BUILTIN_ENGINE_CLASSES = Object.freeze([
  CodexEngine,
  GeminiEngine,
  CursorAgentEngine,
  AntigravityEngine,
  AiderOllamaEngine,
  OpenCodeOllamaEngine,
]);

export function createDefaultEngineRegistry() {
  const registry = new EngineRegistry();
  for (const EngineClass of BUILTIN_ENGINE_CLASSES) registry.register(new EngineClass());
  return registry;
}
