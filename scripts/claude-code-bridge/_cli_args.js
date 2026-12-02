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

// EXEC-MINIMAL-CONTEXT-1: executor madde / birleştirme oturumlarının her turda yeniden okuduğu
// sabit bağlamı küçültür. Sonda (CLI 2.1.296, 2 çağrılı oturum, toplam girdi bağlamı/çağrı):
//   bayraksız 20,6k → 23,2k (2. çağrıda claude.ai Docs/Drive MCP eki + ertelenmiş araç listesi)
//   --strict-mcp-config: MCP eki yok (23,2k → 20,7k)
//   --disable-slash-commands: skill listesi (~18k kr) ve Skill aracı gider AMA Workflow aracının
//     tanımı 9k → 44k kr şişer (iş akışı rehberi içine gömülür) — tek başına net ~0
//   üçü + `--disallowedTools Workflow`: 11,8k / 11,9k (çağrı başına −8,8k / −11,3k token)
// Workflow aracı yalnız kullanıcının açık isteğiyle (ultracode) çağrılır; executor kullanmaz.
// Agent aracı ve alt ajan listesi DURUR. `--bare` kullanılmaz (OAuth'u okumaz).
export const MINIMAL_CONTEXT_ARGS = Object.freeze([
  "--disable-slash-commands",
  "--strict-mcp-config",
  "--disallowedTools", "Workflow",
]);

// EXEC-EXCLUDE-DYNAMIC-1: sistem isteminin oturuma özgü parçaları (çalışma dizini, git durumu …)
// ilk kullanıcı mesajına taşınır ki farklı worktree'lerdeki oturumlar sistem istemi önbelleğini
// paylaşsın. Sonda (CLI 2.1.296, iki ayrı dizin, aynı CLAUDE.md): ikinci oturumun ilk çağrı
// cache_read'i yalnız +794 token arttı (10 584 → 11 378) — CLAUDE.md eki yolu taşıdığından ilk
// mesaj dizine göre ayrışıyor. Bu yüzden executor'da varsayılan KAPALI; yuva bazlı A/B için açılır.
export const EXCLUDE_DYNAMIC_ARG = "--exclude-dynamic-system-prompt-sections";

export class ClaudeCliArgsBuilder {
  /**
   * @param {{ maxTurns: number, nodePath: string, envGuardHookPath: string }} deps
   */
  constructor({ maxTurns, nodePath, envGuardHookPath }) {
    this._maxTurns = maxTurns;
    this._guardSettings = JSON.stringify(buildEnvGuardSettings(nodePath, envGuardHookPath));
  }

  /**
   * @param {{ permMode: string, model?: string, effort?: string, thinking?: boolean, resumeSessionId?: string|null,
   *           minimalContext?: boolean, excludeDynamic?: boolean }} opts
   * @returns {string[]}
   */
  build({ permMode, model = "", effort = "", thinking = false, resumeSessionId = null, minimalContext = false, excludeDynamic = false }) {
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
    if (minimalContext === true) args.push(...MINIMAL_CONTEXT_ARGS);
    if (excludeDynamic === true) args.push(EXCLUDE_DYNAMIC_ARG);
    // EXEC-ENV-GUARD-1 + SEC-SKILL-P16A-010: env / süreç ortamı yasağı HER oturumda
    // PreToolUse kancasıyla kodda uygulanır — sahibin `main`, web chat ve rcc `/chat`
    // oturumları da `bypassPermissions` ile koşar; istem satırındaki yasak yetmez.
    args.push("--settings", this._guardSettings);
    if (resumeSessionId) args.push("--resume", resumeSessionId);
    return args;
  }
}
