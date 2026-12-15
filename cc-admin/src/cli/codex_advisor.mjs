import { lstatSync } from "node:fs";
import { connect } from "node:net";
import { CliError } from "./runner.mjs";

export const CODEX_SOCKET = "/run/cc-admin-codex.sock";
const failure = (code, reason) => new CliError(code, "Yönetim danışmanı: " + reason);

// Yalıtılmış işçi yalnız yorum veya sabit kimlikli öneri verir. Komut ve onay kaydı almaz.
export class CodexAdvisor {
  #active = new Map();
  constructor({ config, audit, dial = connect }) {
    this.timeout = Math.min(120000, config.timeoutMs);
    this.audit = audit;
    this.dial = dial;
  }
  get activeCount() { return this.#active.size; }
  available() {
    try {
      const stat = lstatSync(CODEX_SOCKET);
      return stat.isSocket() && stat.uid === 0 && stat.gid === process.getgid() && (stat.mode & 0o777) === 0o660;
    } catch { return false; }
  }
  run({ sessionId, message, timeoutMs }) {
    return this.#exchange(sessionId, timeoutMs, { message });
  }
  propose({ sessionId, message, timeoutMs, engine, services }) {
    return this.#exchange(sessionId, timeoutMs, { message, engine, services });
  }
  async #exchange(sessionId, timeoutMs, payload) {
    if (this.#active.has(sessionId)) throw failure("session_busy", "Oturum meşgul");
    if (!this.available()) throw failure("unavailable", "Güvenli soket bulunamadı");
    const request = JSON.stringify(payload) + "\n";
    if (Buffer.byteLength(request) > 65536) throw failure("limit", "Soru çok uzun");
    this.audit.write("advisor_request", { session: sessionId, engine: payload.engine ?? "codex" });
    return new Promise((resolve, reject) => {
      const socket = this.dial(CODEX_SOCKET);
      let data = "";
      let done = false;
      const finish = (err, value) => {
        if (done) return;
        done = true;
        this.#active.delete(sessionId);
        clearTimeout(timer);
        socket.destroy();
        if (err) reject(err);
        else resolve(value);
      };
      const delay = timeoutMs > 0 ? Math.min(timeoutMs, this.timeout) : this.timeout;
      const timer = setTimeout(() => finish(failure("timeout", "Süre doldu")), delay);
      this.#active.set(sessionId, () => finish(failure("cancelled", "İptal edildi")));
      socket.setEncoding("utf8");
      socket.once("connect", () => socket.write(request));
      socket.on("error", () => finish(failure("unavailable", "Hizmet erişilemiyor")));
      socket.once("close", () => finish(failure("interrupted", "Bağlantı kesildi")));
      socket.on("data", chunk => {
        data += chunk;
        if (Buffer.byteLength(data) > 131072) return finish(failure("limit", "Yanıt çok uzun"));
        if (!data.includes("\n")) return;
        try {
          const { answer, action } = JSON.parse(data);
          if (typeof answer !== "string" || !answer.trim()) throw new Error();
          if (payload.engine) {
            if (typeof action !== "string") throw new Error();
            return finish(null, { action, answer });
          }
          finish(null, { answer: "Codex · Yalnız danışma, sunucuda işlem yapılmadı.\n" + answer,
            cliSessionId: null, modelId: "gpt-6-luna", toolCalls: 0, usage: null });
        } catch { finish(failure("invalid", "Geçerli bir yanıt alınamadı")); }
      });
    });
  }
  cancel(sessionId) {
    const cancel = this.#active.get(sessionId);
    if (!cancel) return false;
    cancel();
    return true;
  }
  cancelAll() {
    const count = this.activeCount;
    for (const cancel of [...this.#active.values()]) cancel();
    return count;
  }
}
