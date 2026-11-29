/**
 * EXEC-ENGINE-PLUGGABLE-001 — bir motor CLI'sini tek görev için koşturur (SRP).
 *
 * Sözleşme: `run()` ASLA reddetmez; sonuç her zaman
 *   { ok: true,  answer, usage, modelId }                    ya da
 *   { ok: false, kind: FailureKind.*, detail }
 * olur. `detail` sırlardan arındırılmış son ~300 karakterdir.
 *
 * Claude yolundaki (`runClaude`) güvenceler aynen burada da var:
 *   - ortam beyaz listesi (BUG-BR-5) — motorun kimlik değişkenleri eklenerek,
 *   - süre sınırı → SIGTERM → grace → SIGKILL (BUG-BR-3),
 *   - `spawn` hatası Bridge'i düşürmez (BUG-BR-1),
 *   - istem argv yerine stdin'den (E2BIG-FIX) — motor destekliyorsa.
 * Kabuk kullanılmaz; argv doğrudan `spawn`a gider.
 */

import { FailureKind } from "./failure_kinds.js";

// Argv'den giden istem için tavan: Linux tek argv elemanını 128 KB ile sınırlar.
export const MAX_ARGV_PROMPT_BYTES = 120 * 1024;
// Bellek koruması: sınırsız çıktı Bridge'i şişirmesin (yalnız son kısım saklanır).
const MAX_CAPTURE_CHARS = 4 * 1024 * 1024;
// Başarılı çıkışta kısa yanıt kota/kimlik duyurusu olabilir (EXEC-LIMIT-GUARD-1 aynası).
const SHORT_NOTICE_MAX = 400;
// Durum satırı satır satır aranır: çok satırlı tek düzenli ifade (`/^\W*STATUS…\W*$/m`) her
// başlangıçta noktalama dizisini yeniden tarayıp geri izler (Sonar S8786).
const STATUS_VALUE_RE = /^STATUS:[ \t]*(?:ok|failed)$/i;
const WORD_CHAR_RE = /\w/;

function trimNonWord(line) {
  let start = 0;
  let end = line.length;
  while (start < end && !WORD_CHAR_RE.test(line[start])) start += 1;
  while (end > start && !WORD_CHAR_RE.test(line[end - 1])) end -= 1;
  return line.slice(start, end);
}

function hasStatusLine(text) {
  return text.split("\n").some((line) => STATUS_VALUE_RE.test(trimNonWord(line)));
}

function appendCapped(buffer, chunk) {
  const next = buffer + chunk;
  return next.length > MAX_CAPTURE_CHARS ? next.slice(-MAX_CAPTURE_CHARS) : next;
}

export class EngineRunner {
  /**
   * @param {object}   deps
   * @param {Function} deps.spawn          child_process.spawn uyumlu
   * @param {object}   deps.resolver       BinaryResolver
   * @param {Function} deps.buildEnv       (engine, cwd) → ortam nesnesi (cwd: `.nvmrc` seçimi için)
   * @param {Function} deps.redact         sır maskeleyici (metin → metin)
   * @param {Function} [deps.escalateKill] (proc, sessionId, startedAt) → timer|null
   * @param {Function} [deps.now]          test kancası
   */
  constructor({ spawn, resolver, buildEnv, redact, escalateKill = () => null, now = Date.now }) {
    this._spawn = spawn;
    this._resolver = resolver;
    this._buildEnv = buildEnv;
    this._redact = redact;
    this._escalateKill = escalateKill;
    this._now = now;
  }

  _tail(text) {
    return this._redact(String(text || "").trim()).slice(-300);
  }

  /**
   * @param {object} engine  CliEngine
   * @param {object} task
   * @param {string} task.prompt
   * @param {string} [task.model]
   * @param {string} [task.effort]
   * @param {string} task.cwd
   * @param {number} task.timeoutMs
   * @param {string} task.sessionId
   * @param {{start?: Function, end?: Function}} [task.track]  activeProcesses kancası
   */
  run(engine, { prompt, model = "", effort = "", cwd, timeoutMs, sessionId, track = {} }) {
    return new Promise((resolve) => {
      const env = this._buildEnv(engine, cwd);
      const binaryPath = this._resolver.resolve(engine.binary, env);
      if (!binaryPath) {
        resolve({ ok: false, kind: FailureKind.NOT_INSTALLED, detail: `${engine.id}: '${engine.binary}' bulunamadı (PATH / BRIDGE_ENGINE_PATH)` });
        return;
      }
      const stdinText = engine.stdinFor(prompt);
      if (stdinText === null && Buffer.byteLength(prompt, "utf8") > MAX_ARGV_PROMPT_BYTES) {
        resolve({ ok: false, kind: FailureKind.CLI_ERROR, detail: `${engine.id}: istem argv sınırını aşıyor (${MAX_ARGV_PROMPT_BYTES} bayt)` });
        return;
      }
      const args = engine.buildArgs({ prompt, model, effort, cwd });
      const startedAt = this._now();
      let proc;
      try {
        proc = this._spawn(binaryPath, args, { cwd, env, stdio: [stdinText === null ? "ignore" : "pipe", "pipe", "pipe"] });
      } catch (err) {
        resolve({ ok: false, kind: FailureKind.NOT_INSTALLED, detail: `${engine.id}: başlatılamadı (${err.code || err.message})` });
        return;
      }

      let settled = false;
      let timer = null;
      let stdout = "";
      let stderr = "";
      let escalation = null;
      const finish = (result) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(result);
      };
      const untrack = () => {
        if (escalation) { clearTimeout(escalation); escalation = null; }
        try { track.end?.(proc); } catch (_) {}
      };

      try { track.start?.(proc); } catch (_) {}
      if (stdinText !== null && proc.stdin) {
        proc.stdin.on("error", () => {});   // CLI erken ölürse EPIPE Bridge'i düşürmesin
        proc.stdin.end(stdinText);
      }
      proc.stdout?.on("data", (c) => { stdout = appendCapped(stdout, c.toString()); });
      proc.stderr?.on("data", (c) => { stderr = appendCapped(stderr, c.toString()); });

      timer = setTimeout(() => {
        try { proc.kill("SIGTERM"); } catch (_) {}
        escalation = this._escalateKill(proc, sessionId, startedAt);
        // "Zaman aşımı" ifadesi executor'ın süre aşımı sınıflandırmasıyla aynı (bkz. _failures.py).
        finish({ ok: false, kind: FailureKind.TIMEOUT, detail: `${engine.id}: Zaman aşımı (${timeoutMs}ms)` });
      }, timeoutMs);

      proc.on("error", (err) => {
        untrack();
        const kind = ["ENOENT", "EACCES"].includes(err.code) ? FailureKind.NOT_INSTALLED : FailureKind.CLI_ERROR;
        finish({ ok: false, kind, detail: `${engine.id}: başlatılamadı (${err.code || err.message})` });
      });

      proc.on("close", (code) => {
        untrack();
        finish(this._interpret(engine, { stdout, stderr, code }));
      });
    });
  }

  /** Çıkış kodu + çıktı → sonuç sözleşmesi. */
  _interpret(engine, { stdout, stderr, code }) {
    const parsed = engine.parseOutput({ stdout, stderr, code });
    const answer = String(parsed.answer || "");
    if (code !== 0 || parsed.error) {
      const text = [parsed.error, stderr, stdout].filter(Boolean).join("\n");
      const kind = engine.classifyFailure(text) || FailureKind.CLI_ERROR;
      return { ok: false, kind, detail: this._tail(`${engine.id} (çıkış ${code}): ${parsed.error || stderr || stdout}`) };
    }
    if (!answer.trim()) {
      return { ok: false, kind: FailureKind.EMPTY, detail: this._tail(`${engine.id}: boş yanıt ${stderr}`) };
    }
    // Başarılı çıkış + STATUS satırı olmayan kısa bir kota/kimlik duyurusu → iş değil.
    if (answer.length <= SHORT_NOTICE_MAX && !hasStatusLine(answer)) {
      const kind = engine.classifyFailure(answer);
      if (kind === FailureKind.QUOTA || kind === FailureKind.AUTH) {
        return { ok: false, kind, detail: this._tail(answer) };
      }
    }
    return { ok: true, answer, usage: parsed.usage || null, modelId: parsed.modelId || null };
  }
}
