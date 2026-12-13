/**
 * CHAT-ENGINE-CODEX-1 — sohbet yolları için Codex (`codex exec` + `codex exec resume`).
 *
 * Executor'ın `CodexEngine`'inden iki farkı var:
 *   1. Oturum sürer: ilk çağrının `thread.started` kimliği saklanır, sonraki çağrı
 *      `codex exec resume <kimlik>` ile aynı konuşmayı sürdürür (Claude yolundaki `--resume`).
 *   2. Kum havuzu AÇIK: sohbette Claude'un PreToolUse onay kancasının (Telegram onayı,
 *      `_perm_check.js`) Codex karşılığı yok; bu yüzden `--dangerously-bypass-…` yerine
 *      `sandbox_mode` (varsayılan `workspace-write`: yalnız çalışma dizinine yazar, ağ kapalı)
 *      ve `approval_policy="never"` (insansız: izin isteyen komut reddedilir, beklemez).
 *
 * Örnek kayıtta değil: çağrı başına `forCall()` ile yeni örnek üretilir (oturum kimliği ve
 * çıktıdan okunan yeni kimlik örnekte tutulur — `EngineRunner` sözleşmesi değişmez).
 * Bayraklar codex-cli 0.167.2'de gerçek çağrıyla doğrulandı (2026-12-13, Mac).
 */

import { CodexEngine } from "./codex.js";
import { CliEngine } from "./cli_engine.js";

export const CHAT_SANDBOX_MODES = Object.freeze(["read-only", "workspace-write", "danger-full-access"]);
export const DEFAULT_CHAT_SANDBOX = "workspace-write";
const THREAD_ID_RE = /^[A-Za-z0-9-]{8,64}$/;
const EFFORTS = new Set(["low", "medium", "high", "xhigh", "max"]);

export class CodexChatEngine extends CodexEngine {
  /**
   * @param {object} [opts]
   * @param {string} [opts.sandbox]   CHAT_SANDBOX_MODES'dan biri (bilinmeyen → varsayılan)
   * @param {string} [opts.resumeRef] sürdürülecek Codex oturum kimliği ("" → yeni oturum)
   */
  constructor({ sandbox = DEFAULT_CHAT_SANDBOX, resumeRef = "" } = {}) {
    super();
    this.sandbox = CHAT_SANDBOX_MODES.includes(sandbox) ? sandbox : DEFAULT_CHAT_SANDBOX;
    this.resumeRef = THREAD_ID_RE.test(String(resumeRef || "")) ? String(resumeRef) : "";
    this.threadId = "";
  }

  /** Aynı kum havuzu ayarıyla, verilen oturumu sürdüren yeni örnek. */
  forCall(resumeRef = "") {
    return new CodexChatEngine({ sandbox: this.sandbox, resumeRef });
  }

  buildArgs({ model, effort, cwd }) {
    const args = ["exec"];
    if (this.resumeRef) args.push("resume");
    args.push("--json", "--skip-git-repo-check",
      "-c", `sandbox_mode="${this.sandbox}"`, "-c", 'approval_policy="never"');
    // `exec resume` `-C` almaz; çalışma dizini süreç cwd'sidir (EngineRunner verir).
    if (cwd && !this.resumeRef) args.push("-C", cwd);
    const safe = CliEngine.safeModel(model);
    if (safe) args.push("-m", safe);
    if (EFFORTS.has(effort)) args.push("-c", `model_reasoning_effort="${effort}"`);
    if (this.resumeRef) args.push(this.resumeRef);
    args.push("-");
    return args;
  }

  parseOutput(ctx) {
    for (const line of String(ctx.stdout || "").split("\n")) {
      if (!line.includes("thread.started")) continue;
      try {
        const ev = JSON.parse(line);
        if (ev.type === "thread.started" && THREAD_ID_RE.test(String(ev.thread_id || ""))) this.threadId = ev.thread_id;
      } catch { /* JSON olmayan satır */ }
    }
    return super.parseOutput(ctx);
  }
}
