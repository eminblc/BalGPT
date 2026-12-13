/**
 * CHAT-ENGINE-CODEX-1 — sohbet yollarının (Telegram serbest sohbeti, rcc `ask`, zamanlanmış
 * `run_bridge`, tarama/inceleme LLM çağrıları) isteğe bağlı Codex motoru.
 *
 * Varsayılan KAPALI: `BRIDGE_CHAT_ENGINE` boş ya da `claude-code` iken `/query` bugünkü Claude
 * yolunda bit bit aynı koşar (`ChatEngineSwitch.applies()` hep false). `codex` yazılınca `/query`
 * isteği burada Codex'e gider — Claude aboneliği bitince sohbetin tek ayarla ayakta kalması için.
 *
 * Kapsam dışı (bilinçli): executor'ın `/query` çağrıları (`require_project_path: true`) her zaman
 * Claude'da kalır — executor motorunu kendi seçer (`engine` / proje `executor_engine` → `/engine/query`).
 *
 * Claude yolundan farklar (docs/guides/coding-engines.md "Sohbet motoru"):
 *   - 99-root'un Claude'a özgü init istemi (`buildInitPrompt`: ajan tanıtımı, KESİN YASAKLAR,
 *     yerel konuşma geçmişi) eklenmez; yalnız çağıranın `init_prompt`'u yeni oturumun başına konur.
 *   - İzin kancası yok → Codex kum havuzu açık (`BRIDGE_CHAT_SANDBOX`, varsayılan workspace-write,
 *     ağ kapalı); `perm_mode` kısıtlıysa (`bypassPermissions` dışı) read-only.
 *   - Oturum sürekliliği Codex oturum kimliğiyle (`<SESSIONS_DIR>/<session_id>.codex-thread.json`);
 *     `/reset` onu da siler. Model: istekteki Claude takma adı Codex'e geçmez → `BRIDGE_CHAT_MODEL`
 *     (boş = Codex CLI'nin varsayılanı); effort yalnız `thinking` açıkken.
 */

import { existsSync, readFileSync, unlinkSync, writeFileSync } from "fs";
import { join } from "path";

import { STATUS_BY_KIND } from "./_engine_route.js";
import { CodexChatEngine, DEFAULT_CHAT_SANDBOX } from "./engines/codex_chat.js";

const SESSION_ID_RE = /^[a-zA-Z0-9_-]{1,64}$/;
const VALID_EFFORTS = new Set(["low", "medium", "high", "xhigh", "max"]);
const MAX_MESSAGE_CHARS = 500_000;   // /query ile aynı tavan
const UNRESTRICTED_PERM_MODES = new Set(["", "bypassPermissions"]);

/** Hangi sohbet motoru? Kayıt tablosu (OCP): yeni motor = yeni satır. */
const CHAT_ENGINE_FACTORIES = Object.freeze({
  codex: ({ sandbox }) => new CodexChatEngine({ sandbox }),
});

export class ChatEngineSwitch {
  /**
   * @param {object} opts
   * @param {string} [opts.engineId]  BRIDGE_CHAT_ENGINE ("" / "claude-code" → kapalı)
   * @param {string} [opts.sandbox]   BRIDGE_CHAT_SANDBOX
   * @param {string} [opts.model]     BRIDGE_CHAT_MODEL
   */
  constructor({ engineId = "", sandbox = DEFAULT_CHAT_SANDBOX, model = "" } = {}) {
    const id = String(engineId || "").trim().toLowerCase();
    const factory = CHAT_ENGINE_FACTORIES[id];
    this.engineId = factory ? id : "";
    this.unknownEngine = id && id !== "claude-code" && !factory ? id : "";
    this.engine = factory ? factory({ sandbox }) : null;
    this.model = String(model || "").trim();
  }

  static fromEnv(env) {
    return new ChatEngineSwitch({
      engineId: env.BRIDGE_CHAT_ENGINE,
      sandbox: env.BRIDGE_CHAT_SANDBOX || DEFAULT_CHAT_SANDBOX,
      model: env.BRIDGE_CHAT_MODEL,
    });
  }

  get enabled() {
    return this.engine !== null;
  }

  /** Bu `/query` isteği Codex'e mi gidecek? Kapalıyken ve executor isteğinde HER ZAMAN false. */
  applies(body) {
    return this.enabled && (body || {}).require_project_path !== true;
  }

  describe() {
    if (this.unknownEngine) return `BRIDGE_CHAT_ENGINE=${this.unknownEngine} tanınmıyor — sohbet Claude'da`;
    return this.enabled ? `sohbet motoru: ${this.engineId} (kum havuzu ${this.engine.sandbox})` : "sohbet motoru: claude-code";
  }
}

/** Bridge oturumu → Codex oturum kimliği (dosya başına bir oturum; sır içermez). */
export class ChatThreadStore {
  constructor(dir) {
    this._dir = dir;
  }

  _file(sessionId) {
    return join(this._dir, `${sessionId}.codex-thread.json`);
  }

  get(sessionId) {
    try {
      return String(JSON.parse(readFileSync(this._file(sessionId), "utf8")).thread_id || "");
    } catch {
      return "";
    }
  }

  set(sessionId, threadId) {
    try { writeFileSync(this._file(sessionId), JSON.stringify({ thread_id: threadId })); } catch { /* süreklilik yalnız kaybolur */ }
  }

  reset(sessionId) {
    try { if (existsSync(this._file(sessionId))) unlinkSync(this._file(sessionId)); } catch { /* yoksa sorun değil */ }
  }
}

/**
 * @param {object} req
 * @param {object} res
 * @param {object} deps
 * @param {ChatEngineSwitch} deps.chatSwitch
 * @param {ChatThreadStore}  deps.threads
 * @param {object}   deps.runner            EngineRunner
 * @param {object}   deps.pathPolicy        ProjectPathPolicy
 * @param {Function} deps.activeProjectPath () → aktif projenin yolu ya da ""
 * @param {string}   deps.defaultCwd        yol yoksa (ROOT_DIR)
 * @param {object}   deps.cliGate
 * @param {Map}      deps.activeProcesses
 * @param {Set}      deps.cancelledSessions
 * @param {Function} deps.sanitize
 * @param {Function} deps.logError
 * @param {number}   deps.defaultTimeoutMs
 * @param {number}   deps.maxTimeoutMs
 */
export async function handleChatQuery(req, res, deps) {
  const {
    session_id = "main", message, init_prompt = "", project_path = "", perm_mode = "",
    effort = "", thinking = false, bare = false, timeout_ms = 0,
  } = req.body || {};
  const { chatSwitch } = deps;
  if (!message || typeof message !== "string") return res.status(400).json({ error: "message gerekli" });
  if (!SESSION_ID_RE.test(session_id)) return res.status(400).json({ error: "Geçersiz session_id" });

  let cwd = deps.defaultCwd;
  if (project_path) {
    const checked = deps.pathPolicy.resolve(project_path);
    if (!checked.ok) return res.status(400).json({ error: checked.error });
    cwd = checked.path;
  } else {
    const active = deps.pathPolicy.resolveActiveProject(deps.activeProjectPath());
    if (active.ok) cwd = active.path;
  }

  const timeoutMs = (Number.isFinite(timeout_ms) && timeout_ms > 0 && timeout_ms <= deps.maxTimeoutMs)
    ? timeout_ms
    : deps.defaultTimeoutMs;
  const resumeRef = bare ? "" : deps.threads.get(session_id);
  const sanitized = deps.sanitize(message, MAX_MESSAGE_CHARS);
  const prompt = !resumeRef && init_prompt ? `${init_prompt}\n\n${sanitized}` : sanitized;
  const restricted = !UNRESTRICTED_PERM_MODES.has(String(perm_mode || ""));
  const engine = restricted
    ? new CodexChatEngine({ sandbox: "read-only", resumeRef })
    : chatSwitch.engine.forCall(resumeRef);

  const admitted = await deps.cliGate.acquire();
  if (!admitted) {
    deps.logError(session_id, "GATE_FULL", `Eşzamanlılık kapağı dolu (sohbet ${engine.id})`, 0);
    return res.status(429).set("Retry-After", "30").json({ error: "bridge_capacity_full", session_id });
  }
  if (req.socket && req.socket.destroyed) {   // BUG-BR-12
    deps.cliGate.release();
    return undefined;
  }
  const startedAt = Date.now();
  try {
    const result = await deps.runner.run(engine, {
      prompt,
      model: chatSwitch.model,
      effort: thinking && VALID_EFFORTS.has(effort) ? effort : "",
      cwd,
      timeoutMs,
      sessionId: session_id,
      track: {
        start: (proc) => deps.activeProcesses.set(session_id, { proc, startedAt }),
        end: (proc) => {
          const rec = deps.activeProcesses.get(session_id);
          if (rec && rec.proc === proc) {
            if (rec.killEscalationTimer) clearTimeout(rec.killEscalationTimer);
            deps.activeProcesses.delete(session_id);
          }
        },
      },
    });
    if (deps.cancelledSessions.has(session_id)) {
      deps.cancelledSessions.delete(session_id);
      return res.json({ answer: "", session_id, cancelled: true, engine: engine.id });
    }
    if (!bare && engine.threadId) deps.threads.set(session_id, engine.threadId);
    if (result.ok) {
      return res.json({
        answer: result.answer, session_id, usage: result.usage ?? null, usage_stats: null,
        model_id: result.modelId ?? (chatSwitch.model || null), engine: engine.id,
      });
    }
    deps.logError(session_id, `CHAT_${result.kind.toUpperCase()}`, result.detail, Date.now() - startedAt);
    return res.status(STATUS_BY_KIND[result.kind] || 500).json({
      error: `engine_${result.kind}: ${result.detail}`, session_id, engine: engine.id, engine_error: result.kind,
    });
  } finally {
    deps.cliGate.release();
  }
}
