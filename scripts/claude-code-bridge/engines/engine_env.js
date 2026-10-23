/**
 * EXEC-ENGINE-PLUGGABLE-001 — motor süreçlerinin ortamı (BUG-BR-5 beyaz listesi + motorun kimliği).
 *
 * Taban, Claude CLI'ye uygulanan beyaz listenin aynısıdır (`_spawn_env.js`): Bridge
 * ortamındaki sırlar (TOTP, sudo parolası, bot jetonları …) hiçbir motora geçmez.
 * Motor yalnız kendi kimlik değişkenlerini ek olarak görür (ör. codex →
 * `OPENAI_API_KEY`, gemini → `GEMINI_API_KEY`); başka motorun anahtarını görmez.
 * Motorun `derivedEnv` değişkenleri kaynaktan hesaplanıp en son yazılır (aynı adlı
 * geçirilmiş değeri ezer) — ör. yerel motorların Ollama adresi `OLLAMA_BASE_URL`'den.
 */

import { SPAWN_ENV_DEFAULTS, SpawnEnvFilter } from "../_spawn_env.js";

export class EngineEnvBuilder {
  /**
   * @param {object} opts
   * @param {object} opts.sourceEnv     genellikle process.env
   * @param {string} [opts.passthrough] BRIDGE_ENV_PASSTHROUGH
   */
  constructor({ sourceEnv, passthrough = "" }) {
    this._source = sourceEnv;
    this._passthrough = passthrough;
    this._filters = new Map();
  }

  _filterFor(engine) {
    let filter = this._filters.get(engine.id);
    if (!filter) {
      filter = new SpawnEnvFilter({
        keys: [...SPAWN_ENV_DEFAULTS.keys, ...engine.envKeys],
        prefixes: [...SPAWN_ENV_DEFAULTS.prefixes, ...engine.envPrefixes],
        passthrough: this._passthrough,
      });
      this._filters.set(engine.id, filter);
    }
    return filter;
  }

  build(engine) {
    const env = this._filterFor(engine).build(this._source);
    for (const [name, derive] of Object.entries(engine.derivedEnv || {})) env[name] = derive(this._source);
    return env;
  }
}
