/**
 * Claude Code CLI sarmalayıcısı — Bridge'in `runClaude()`'unun sadeleştirilmiş,
 * cc_admin'e özel kardeşi.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN BRIDGE'İ YENİDEN KULLANMIYORUZ
 * ══════════════════════════════════════════════════════════════════════
 * Bağımlılık tablosu maddesi 2 (owner'in şartı): `/cli-update` komutu
 * `scripts/claude-code-bridge/node_modules` içindeki CLI'yı günceller ve
 * Bridge'i yeniden başlatır. 2026-08 CLI-BINPKG-1 olayında paket `cli.js`ten
 * derlenmiş binary'ye geçti ve Bridge sessizce 500 dönmeye başladı. Onarım
 * kanalının, onarılacak sistemle AYNI CLI kurulumunu paylaşması, tam da
 * ihtiyaç duyulduğu anda ikisinin birlikte düşmesi demektir.
 *
 * Bu yüzden cc_admin:
 *   • kendi `node_modules`'üne,
 *   • `package.json`da SABİTLENMİŞ (caret'siz) kendi CLI sürümüne,
 *   • kendi oturum dizinine (`$STATE/sessions`) sahiptir.
 *
 * ══════════════════════════════════════════════════════════════════════
 * OTURUM SÜREKLİLİĞİ
 * ══════════════════════════════════════════════════════════════════════
 * Bridge ile aynı desen: CLI'nın döndürdüğü `session_id` UUID'si dosyaya
 * yazılır, sonraki çağrıda `--resume <uuid>` ile devam edilir.
 */

import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { SpawnEnvFilter } from "./spawn_env.mjs";

const VALID_EFFORTS = new Set(["low", "medium", "high", "max"]);
const MODEL_ID_RE = /^[a-zA-Z0-9_\-.]{1,64}$/;

export class CliError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "CliError";
    this.code = code;
  }
}

export class ClaudeCliRunner {
  /**
   * @param {object} deps
   * @param {object} deps.config          `loadConfig()` çıktısı
   * @param {Record<string,string>} deps.cliEnv  CLI'ya aktarılacak açık değişkenler
   * @param {import("../audit/audit_log.mjs").AuditLog} deps.audit
   */
  /**
   * @param {{isWaiting(sessionId: string): boolean}} [deps.approvalProbe] Oturum şu an
   *   bir BLOCK/CONFIRM onayı mı bekliyor (CCA-CONFIRM-WAIT) — zaman aşımı uzatması için.
   */
  constructor({ config, cliEnv, audit, spawnImpl = spawn, approvalProbe = null }) {
    this._config = config;
    this._cliEnv = cliEnv;
    this._audit = audit;
    this._spawn = spawnImpl;
    this._approvalProbe = approvalProbe;
    this._envFilter = new SpawnEnvFilter({ passthrough: process.env.CC_ADMIN_ENV_PASSTHROUGH });
    this._active = new Map();   // sessionId → child process
    this._cancelled = new Set();  // cancel() ile kesilen oturumlar — close'da "cancelled" ayrımı
  }

  get activeCount() {
    return this._active.size;
  }

  /**
   * @param {{sessionId: string, message: string, model?: string, effort?: string, thinking?: boolean, timeoutMs?: number}} req
   * @returns {Promise<{answer: string, cliSessionId: string|null, usage: object|null, modelId: string, toolCalls: number}>}
   */
  run({ sessionId, message, model = "", effort = "", thinking = false, timeoutMs = 0 }) {
    if (!existsSync(this._config.cliPath)) {
      throw new CliError("cli_missing", `Claude Code CLI bulunamadı: ${this._config.cliPath}`);
    }
    // FAIL-CLOSED: kanca ayar dosyası yoksa CLI kancasız, korumasız çalışırdı.
    if (!this._config.settingsPath || !existsSync(this._config.settingsPath)) {
      throw new CliError("settings_missing", `cc_admin kanca ayarı bulunamadı: ${this._config.settingsPath || "(tanımsız)"}`);
    }
    if (this._active.has(sessionId)) {
      throw new CliError("session_busy", `Bu oturum zaten çalışıyor: ${sessionId}`);
    }

    const sessionFile = join(this._config.sessionsDir, `${sanitize(sessionId)}.json`);
    const args = [
      "--print",
      "--verbose",
      "--output-format", "stream-json",
      "--max-turns", String(this._config.maxTurns),
      "--permission-mode", "bypassPermissions",
      // Kanca, ajanın yazabildiği çalışma alanından değil kök sahipli kurulum
      // dizininden kayıtlıdır (SEC-SKILL-P16A-026): proje düzeyi ayar dosyası
      // silinse/bozulsa da CLI bu dosyadaki PreToolUse kancasını yükler.
      "--settings", this._config.settingsPath,
    ];

    const chosenModel = model || this._config.model;
    if (chosenModel && MODEL_ID_RE.test(chosenModel)) args.push("--model", chosenModel);
    // Bridge ile aynı kural: `--effort` yalnızca thinking açıkken emit edilir.
    if (thinking && effort && VALID_EFFORTS.has(effort)) args.push("--effort", effort);

    const resumeId = readSessionId(sessionFile);
    if (resumeId) args.push("--resume", resumeId);
    args.push(message);

    const { env, dropped } = this._envFilter.build(process.env, {
      ...this._cliEnv,
      CC_ADMIN_SESSION_ID: sessionId,
    });
    if (!env.ANTHROPIC_API_KEY && this._config.anthropicApiKey) env.ANTHROPIC_API_KEY = this._config.anthropicApiKey;

    const effectiveTimeout = timeoutMs > 0 ? Math.min(timeoutMs, this._config.timeoutMs) : this._config.timeoutMs;
    this._audit.write("cli_spawn", {
      session: sessionId, model: chosenModel || "(varsayılan)", resumed: Boolean(resumeId),
      env_dropped: dropped, timeout_ms: effectiveTimeout,
    });

    return new Promise((resolve, reject) => {
      const child = this._spawn(this._config.cliPath, args, {
        cwd: existsSync(this._config.workdir) ? this._config.workdir : process.cwd(),
        env,
        stdio: ["ignore", "pipe", "pipe"],
        // Kendi süreç grubu: iptal/zaman aşımı CLI'nın başlattığı araç
        // süreçlerine (rsync, find…) de ulaşsın — yalnız CLI'yı öldürmek
        // onları sahipsiz bırakıp çalıştırmaya devam ettiriyordu.
        detached: true,
      });
      this._active.set(sessionId, child);

      let buffer = "";
      let stderr = "";
      let answer = "";
      let cliSessionId = null;
      let usage = null;
      let modelId = "(unknown)";
      let toolCalls = 0;
      let killed = false;
      let killTimer = null;

      const finish = (fn, value) => {
        clearTimeout(timer);
        if (killTimer) clearTimeout(killTimer);
        this._active.delete(sessionId);
        this._cancelled.delete(sessionId);
        fn(value);
      };

      // İş azami süresi onay beklemesini TAŞIR (CCA-CONFIRM-WAIT): zaman aşımı
      // anında hook bir onay bekliyorsa süre adım adım uzatılır — toplamda en
      // çok BİR bekleme penceresi kadar (confirmWaitSeconds). Bekleme yoksa
      // davranış eskisiyle aynıdır.
      const maxExtensionMs = Math.max(0, Number(this._config.confirmWaitSeconds ?? 0) * 1000);
      const stepMs = Math.max(1, Number(this._config.timeoutExtendStepMs ?? 60_000));
      let extendedMs = 0;
      const onTimeout = () => {
        let waiting = false;
        try { waiting = Boolean(this._approvalProbe?.isWaiting(sessionId)); } catch { waiting = false; }
        if (waiting && extendedMs < maxExtensionMs) {
          const step = Math.min(stepMs, maxExtensionMs - extendedMs);
          extendedMs += step;
          this._audit.write("cli_timeout_extended", { session: sessionId, extended_ms: extendedMs, max_ms: maxExtensionMs });
          timer = setTimeout(onTimeout, step);
          return;
        }
        killed = true;
        this.#terminate(child);
        finish(reject, new CliError("timeout", `Zaman aşımı (${effectiveTimeout + extendedMs} ms)`));
      };
      let timer = setTimeout(onTimeout, effectiveTimeout);

      child.stdout.on("data", (chunk) => {
        buffer += chunk.toString();
        const lines = buffer.split("\n");
        buffer = lines.pop();
        for (const line of lines) {
          if (!line.trim()) continue;
          let event;
          try { event = JSON.parse(line); } catch { continue; }

          if (event.type === "assistant") {
            const evModel = event.message?.model;
            if (evModel && evModel !== "<synthetic>") modelId = evModel;
            for (const block of event.message?.content ?? []) {
              if (block.type === "tool_use") toolCalls++;
            }
          }
          if (event.type === "result" && event.result !== undefined) {
            answer = event.result;
            if (event.usage) usage = event.usage;
            if (event.session_id) {
              cliSessionId = event.session_id;
              writeSessionId(sessionFile, event.session_id);
            }
          }
        }
      });

      child.stderr.on("data", (chunk) => { stderr += chunk.toString(); });

      child.on("error", (err) => {
        this._audit.write("cli_error", { session: sessionId, error: err.message });
        finish(reject, new CliError("spawn_failed", `CLI başlatılamadı: ${err.code || err.message}`));
      });

      child.on("close", (code) => {
        if (killed) return;               // timeout zaten reject etti
        if (this._cancelled.has(sessionId)) {
          this._audit.write("cli_exit", { session: sessionId, code, tool_calls: toolCalls, cancelled: true });
          finish(reject, new CliError("cancelled", "İptal edildi"));
          return;
        }
        this._audit.write("cli_exit", { session: sessionId, code, tool_calls: toolCalls, answer_chars: answer.length });
        if (!answer && code !== 0) {
          finish(reject, new CliError("cli_failed", `CLI ${code} koduyla çıktı: ${stderr.slice(-500) || "(stderr boş)"}`));
          return;
        }
        finish(resolve, { answer, cliSessionId, usage, modelId, toolCalls });
      });
    });
  }

  /**
   * Çalışan bir oturumu iptal eder: süreç GRUBUNA SIGTERM, grace sonunda
   * SIGKILL. run() sözü `CliError("cancelled")` ile düşer.
   * @returns {boolean} bulundu mu
   */
  cancel(sessionId) {
    const child = this._active.get(sessionId);
    if (!child) return false;
    this._cancelled.add(sessionId);
    this.#terminate(child);
    this._audit.write("cli_cancelled", { session: sessionId });
    return true;
  }

  /** SIGTERM yakalanabilir; grace sonunda SIGKILL'e yükselt (BUG-BR-3 dersi). */
  #terminate(child) {
    signalGroup(child, "SIGTERM");
    const escalate = setTimeout(() => {
      if (child.exitCode === null && child.signalCode === null) signalGroup(child, "SIGKILL");
    }, this._config.killGraceMs);
    escalate.unref?.();
  }

  /**
   * Çalışan TÜM oturumları iptal eder. @returns {number} kesilen oturum sayısı
   *
   * Yalnızca **hard** (panik) kapatmada çağrılır: soft kapatma yeni istekleri
   * reddeder ama uçuştaki işi yarıda kesmez. Kesilen job `failed` olarak biter
   * (CLI sıfırdan farklı kodla çıkar) — "cancelled" statüsü uydurmuyoruz,
   * çünkü job'ın işi gerçekten yarım kalmıştır.
   */
  cancelAll() {
    let count = 0;
    for (const sessionId of [...this._active.keys()]) {
      if (this.cancel(sessionId)) count++;
    }
    return count;
  }
}

/**
 * Önce süreç grubunu (negatif pid) dener — `detached: true` ile CLI grup
 * lideridir. Grup yoksa (sahte spawn, pid yok) yalnız çocuğa düşer.
 */
function signalGroup(child, signal) {
  try {
    if (Number.isInteger(child.pid)) { process.kill(-child.pid, signal); return; }
  } catch { /* grup bitmiş ya da izin yok — çocuğu dene */ }
  try { child.kill(signal); } catch { /* zaten ölmüş */ }
}

function sanitize(value) {
  return String(value).replace(/[^a-zA-Z0-9_-]/g, "_").slice(0, 96);
}

function readSessionId(path) {
  try {
    if (!existsSync(path)) return null;
    return JSON.parse(readFileSync(path, "utf-8")).session_id ?? null;
  } catch {
    return null;
  }
}

function writeSessionId(path, sessionId) {
  try {
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, JSON.stringify({ session_id: sessionId }), { mode: 0o600 });
  } catch { /* oturum sürekliliği best-effort */ }
}
