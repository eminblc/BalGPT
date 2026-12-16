/**
 * OpenAI Codex CLI (`codex exec`) — insansız kip.
 *
 * Doğrulama durumu (EXEC-ENGINE-CODEX-1, 2026-12-13): bayraklar codex-cli 0.167.2 ve
 * 0.177.4 `codex exec --help` çıktısıyla ve gerçek bir `--json` çağrısıyla doğrulandı
 * (Mac, ChatGPT girişi). Sunucuda henüz koşmadı (docs/guides/coding-engines.md).
 *   codex exec --json --skip-git-repo-check
 *              --dangerously-bypass-approvals-and-sandbox -C <cwd>
 *              [-m <model>] [-c model_reasoning_effort="<seviye>"] -
 * `-` → istem stdin'den okunur (argv sınırı yok). Kum havuzu kapalı: madde
 * worktree'de commit atar, worktree'nin `.git`'i çalışma dizini dışındadır
 * (Claude Code tarafındaki `bypassPermissions` ile eşdeğer).
 *
 * `--json` JSONL olay akışı: `item.completed` (agent_message) → yanıt,
 * `turn.completed.usage` → token, `turn.failed` / `error` → hata metni.
 * Eski sürümlerin `{"msg": {...}}` biçimi de okunur.
 */

import { CliEngine } from "./cli_engine.js";
import { FailureKind } from "./failure_kinds.js";

// EXEC-ENGINE-CODEX-1: Codex'in `model_reasoning_effort` değerleri bugünkü modellerde
// low | medium | high | xhigh | max (`codex debug models`, 2026-12-13) — executor'ın
// effort sözlüğüyle birebir; seviye artık `high`a indirilmez.
const EFFORT_MAP = Object.freeze({ low: "low", medium: "medium", high: "high", xhigh: "xhigh", max: "max" });

// Hesabın kullanamadığı / tanımadığı model: beklemek düzeltmez → koşu iptal (model_unavailable
// = ENGINE_UNAVAILABLE). Ör. "The 'gpt-6.3-astra' model is not supported when using Codex
// with a ChatGPT account." (2026-12-13, Mac denemesi).
const CODEX_FAILURE_PATTERNS = Object.freeze([
  // Kimlik/kota yedeği model ve efor kısıtlarını aşmamalı (403 yanıtları dahil).
  { kind: FailureKind.MODEL_UNAVAILABLE, re: /model_not_found|model_not_supported|unsupported_model|invalid_model|unknown model/i },
  { kind: FailureKind.MODEL_UNAVAILABLE, re: /model(?! metadata)\b.{0,100}(?:not supported|not available|does not exist|does not support|not found|access denied|not allowed|unavailable)/i },
  { kind: FailureKind.MODEL_UNAVAILABLE, re: /(?:do not have access|access denied|not authorized|unsupported|not supported).{0,90}(?:model|reasoning[._ ]effort)/i },
  { kind: FailureKind.MODEL_UNAVAILABLE, re: /reasoning[._ ]effort.{0,100}(?:not supported|not available)/i },
]);

export class CodexEngine extends CliEngine {
  constructor() {
    super({
      id: "codex",
      binary: "codex",
      promptVia: "stdin",
      envKeys: ["OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME"],
      failurePatterns: CODEX_FAILURE_PATTERNS,
    });
  }

  buildArgs({ model, effort, cwd }) {
    const args = ["exec", "--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox"];
    if (cwd) args.push("-C", cwd);
    const safe = CliEngine.safeModel(model);
    if (safe) args.push("-m", safe);
    const level = EFFORT_MAP[effort];
    if (level) args.push("-c", `model_reasoning_effort="${level}"`);
    args.push("-");
    return args;
  }

  parseOutput({ stdout }) {
    let answer = "";
    let error = "";
    let sawJson = false;
    const usage = { input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0 };
    for (const line of String(stdout || "").split("\n")) {
      if (!line.trim()) continue;
      let ev;
      try { ev = JSON.parse(line); } catch { continue; }
      sawJson = true;
      const msg = ev.msg || {};
      if (ev.type === "item.completed" && ev.item?.type === "agent_message") answer = String(ev.item.text || "");
      if (msg.type === "agent_message") answer = String(msg.message || "");
      const u = ev.type === "turn.completed" ? ev.usage : null;
      if (u) {
        usage.input_tokens += u.input_tokens || 0;
        usage.output_tokens += u.output_tokens || 0;
        usage.cache_read_input_tokens += u.cached_input_tokens || 0;
      }
      if (ev.type === "turn.failed") error = String(ev.error?.message || "turn.failed");
      if (ev.type === "error") error = String(ev.message || "error");
      if (msg.type === "error") error = String(msg.message || "error");
      // EXEC-ENGINE-CODEX-1: akış kopunca Codex `{"type":"error","message":"Reconnecting… 1/5"}`
      // yazıp yeniden bağlanır; ardından tur tamamlandıysa o ara hata maddeyi düşürmez.
      if (ev.type === "turn.completed") error = "";
    }
    if (!sawJson) return super.parseOutput({ stdout });
    return { answer: answer.trim(), usage: usage.input_tokens > 0 ? usage : null, modelId: null, error };
  }
}
