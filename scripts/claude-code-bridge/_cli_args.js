/**
 * SEC-SKILL-P16A-010 — Claude Code CLI argv'sinin tek kurulum yeri.
 *
 * `runClaude()` argv'yi satır içinde kuruyordu ve env koruma kancası
 * (`--settings`, bkz. `_env_guard.js`) yalnız `bare=true` çağrılara
 * ekleniyordu. Kurulum buraya çıkarıldı ki "her oturumda kanca var" kuralı
 * tek yerde, test edilebilir dursun: bu sınıfın `bare` / oturum türü diye bir
 * girdisi **yoktur** — kanca koşulsuz eklenir.
 */

import { buildEnvGuardSettings } from "./_env_guard.js";

// Claude Code CLI --effort flag için izin verilen seviyeler (CLI 2.1.258).
// Backend ile AYNI set olmalı (bkz. bridge_provider._VALID_EFFORTS,
// routers/*/_VALID_EFFORT_VALUES). "xhigh" EXEC-EFFORT-XHIGH-1 ile eklendi:
// CLI binary kataloğu `xhigh_effort` capability'si taşıyor ve canlı testte
// uygulanan seviye ($CLAUDE_EFFORT) "xhigh" döndü.
export const VALID_EFFORTS = new Set(["low", "medium", "high", "xhigh", "max"]);

// FEAT-MODEL: geçerli model ID formatı — alfanumerik + tire (path/flag injection önlemi)
const MODEL_ID_RE = /^[a-zA-Z0-9_\-.]{1,64}$/;

export class ClaudeCliArgsBuilder {
  /**
   * @param {{ maxTurns: number, nodePath: string, envGuardHookPath: string }} deps
   */
  constructor({ maxTurns, nodePath, envGuardHookPath }) {
    this._maxTurns = maxTurns;
    this._guardSettings = JSON.stringify(buildEnvGuardSettings(nodePath, envGuardHookPath));
  }

  /**
   * @param {{ permMode: string, model?: string, effort?: string, thinking?: boolean, resumeSessionId?: string|null }} opts
   * @returns {string[]}
   */
  build({ permMode, model = "", effort = "", thinking = false, resumeSessionId = null }) {
    const args = [
      "--print",
      "--verbose",
      "--output-format", "stream-json",
      "--max-turns", String(this._maxTurns),
      "--permission-mode", permMode,
    ];
    if (model && MODEL_ID_RE.test(model)) args.push("--model", model);
    // Effort + Thinking iki bağımsız ayar (VS Code UX'iyle birebir aynı).
    // CLI'ya --effort flag'i SADECE thinking=true iken emit edilir;
    // kapalıyken effort seviyesi seçili olsa bile CLI varsayılan davranışını kullanır.
    if (thinking && effort && VALID_EFFORTS.has(effort)) args.push("--effort", effort);
    // EXEC-ENV-GUARD-1 + SEC-SKILL-P16A-010: env / süreç ortamı yasağı HER oturumda
    // PreToolUse kancasıyla kodda uygulanır — sahibin `main`, web chat ve rcc `/chat`
    // oturumları da `bypassPermissions` ile koşar; istem satırındaki yasak yetmez.
    args.push("--settings", this._guardSettings);
    if (resumeSessionId) args.push("--resume", resumeSessionId);
    return args;
  }
}
