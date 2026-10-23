/**
 * OpenAI Codex CLI (`codex exec`) — insansız kip.
 *
 * Doğrulama durumu: bu makinede kurulu değildi; bayraklar belgelenmiş
 * `codex exec` sözleşmesinden (docs/guides/coding-engines.md → "doğrulanmadı").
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

// Codex'in `model_reasoning_effort` değerleri: minimal | low | medium | high.
// xhigh / max her modelde yok — güvenli tarafta `high`a iner.
const EFFORT_MAP = Object.freeze({ low: "low", medium: "medium", high: "high", xhigh: "high", max: "high" });

export class CodexEngine extends CliEngine {
  constructor() {
    super({
      id: "codex",
      binary: "codex",
      promptVia: "stdin",
      envKeys: ["OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME"],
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
    }
    if (!sawJson) return super.parseOutput({ stdout });
    return { answer: answer.trim(), usage: usage.input_tokens > 0 ? usage : null, modelId: null, error };
  }
}
