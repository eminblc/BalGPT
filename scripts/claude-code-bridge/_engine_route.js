/**
 * EXEC-ENGINE-PLUGGABLE-001 — `POST /engine/query`: Claude Code dışındaki kodlama
 * motorlarıyla tek atımlık (bare) görev.
 *
 * Backlog executor, projenin / koşunun motoru `claude-code` değilse `/query`
 * yerine buraya gelir. Claude yolu (`/query` + `runClaude`) bu dosyadan
 * etkilenmez. Ortak güvenceler burada da geçerlidir:
 *   - API anahtarı (`authenticate`),
 *   - global CLI tavanı (`cliGate`, BUG-BR-4) — motor fark etmeksizin aynı yuvalar,
 *   - proje dizini izinli kökler içinde (`ProjectPathPolicy`, C2/G1),
 *   - `/cancel` aynı `activeProcesses` / `cancelledSessions` kaydıyla çalışır.
 *
 * Gövde: { engine, session_id, message, project_path, model?, effort?, timeout_ms? }
 * Başarı: 200 { answer, session_id, usage, model_id, engine }
 * Hata:   { error, engine, engine_error: FailureKind, cli_tail } — durum kodu türe göre
 *         (aşağıdaki tablo). Executor türü `engine_error`'dan okur; durum kodu
 *         eski istemciler ve günlükler içindir.
 */

import { FailureKind } from "./engines/failure_kinds.js";

const SESSION_ID_RE = /^[a-zA-Z0-9_-]{1,64}$/;
const VALID_EFFORTS = new Set(["low", "medium", "high", "xhigh", "max"]);
const MAX_MESSAGE_CHARS = 500_000;   // /query ile aynı tavan

export const STATUS_BY_KIND = Object.freeze({
  [FailureKind.NOT_INSTALLED]: 503,
  [FailureKind.MODEL_UNAVAILABLE]: 503,
  [FailureKind.AUTH]: 401,
  [FailureKind.QUOTA]: 503,
  [FailureKind.NETWORK]: 503,
  [FailureKind.TIMEOUT]: 504,
  [FailureKind.EMPTY]: 502,
  [FailureKind.CLI_ERROR]: 500,
});

/**
 * @param {object} app   express uygulaması (ya da `post(path, ...handlers)` taşıyan sahte)
 * @param {object} deps
 * @param {Function} deps.authenticate
 * @param {object}   deps.registry           EngineRegistry
 * @param {object}   deps.runner             EngineRunner
 * @param {object}   deps.pathPolicy         ProjectPathPolicy
 * @param {object}   deps.cliGate            { acquire(): Promise<bool>, release() }
 * @param {Map}      deps.activeProcesses
 * @param {Set}      deps.cancelledSessions
 * @param {Function} deps.sanitize           (msg, maxChars) → string
 * @param {Function} deps.logError           (sessionId, type, msg, latencyMs)
 * @param {number}   deps.defaultTimeoutMs
 * @param {number}   deps.maxTimeoutMs
 */
export function registerEngineRoutes(app, deps) {
  app.post("/engine/query", deps.authenticate, (req, res) => handleEngineQuery(req, res, deps));
}

export async function handleEngineQuery(req, res, deps) {
  const { engine: engineId = "", session_id = "", message, project_path = "", model = "", effort = "", timeout_ms = 0 } = req.body || {};
  const engine = deps.registry.get(String(engineId));
  if (!engine) {
    return res.status(400).json({ error: `Bilinmeyen motor: ${String(engineId).slice(0, 40)}`, engine_error: "unknown_engine" });
  }
  if (!message || typeof message !== "string") return res.status(400).json({ error: "message gerekli" });
  if (!SESSION_ID_RE.test(session_id)) return res.status(400).json({ error: "Geçersiz session_id" });
  const cwd = deps.pathPolicy.resolve(project_path);
  if (!cwd.ok) return res.status(400).json({ error: cwd.error });

  const timeoutMs = (Number.isFinite(timeout_ms) && timeout_ms > 0 && timeout_ms <= deps.maxTimeoutMs)
    ? timeout_ms
    : deps.defaultTimeoutMs;
  const prompt = deps.sanitize(message, MAX_MESSAGE_CHARS);

  const admitted = await deps.cliGate.acquire();
  if (!admitted) {
    deps.logError(session_id, "GATE_FULL", `Eşzamanlılık kapağı dolu (motor ${engine.id})`, 0);
    return res.status(429).set("Retry-After", "30").json({ error: "bridge_capacity_full", session_id });
  }
  if (req.socket && req.socket.destroyed) {   // BUG-BR-12: soket öldüyse CLI doğurma
    deps.cliGate.release();
    return undefined;
  }

  const startedAt = Date.now();
  try {
    const result = await deps.runner.run(engine, {
      prompt,
      model: String(model || ""),
      effort: VALID_EFFORTS.has(effort) ? effort : "",
      cwd: cwd.path,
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
    if (deps.cancelledSessions.has(session_id)) {   // FEAT-18: /cancel ile durduruldu
      deps.cancelledSessions.delete(session_id);
      return res.json({ answer: "", session_id, cancelled: true, engine: engine.id });
    }
    if (result.ok) {
      return res.json({ answer: result.answer, session_id, usage: result.usage, model_id: result.modelId, engine: engine.id });
    }
    deps.logError(session_id, `ENGINE_${result.kind.toUpperCase()}`, result.detail, Date.now() - startedAt);
    return res.status(STATUS_BY_KIND[result.kind] || 500).json({
      error: `engine_${result.kind}: ${result.detail}`,
      engine: engine.id,
      engine_error: result.kind,
      cli_tail: result.detail,
    });
  } finally {
    deps.cliGate.release();
  }
}
