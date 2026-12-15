import { randomUUID } from "node:crypto";
import { RequestFingerprint } from "../guard/confirm.mjs";
import { operation } from "./service_operations.mjs";

const engines = new Map([["codex", "codex"], ["claude", "claude"], ["claude-code", "claude"]]);

// Model tek bir sabit işlem önerebilir. Yetki kararı ve sonuç metni yalnız sunucuya aittir.
export class ManagedRunner {
  #jobs = new Map();
  constructor({ advisor, operations, makeGuard, gate, audit, config }) {
    if (!(config.confirmWaitSeconds > 0)) throw new Error("Yönetim için beklemeli onay gerekli");
    this.defaultEngine = config.chatEngine.slice("managed-".length);
    this.advisor = advisor;
    this.operations = operations;
    this.makeGuard = makeGuard;
    this.gate = gate;
    this.audit = audit;
    this.timeout = config.timeoutMs;
  }
  available() { return this.advisor.available(); }
  get activeCount() { return this.#jobs.size; }
  cancel(id) {
    const job = this.#jobs.get(id);
    if (!job || job.started) return false;
    job.cancelled = true;
    this.advisor.cancel(id);
    return true;
  }
  cancelAll() { return [...this.#jobs.keys()].filter(id => this.cancel(id)).length; }

  async run({ sessionId, message, model, timeoutMs }) {
    const engine = engines.get(model || this.defaultEngine);
    if (!engine) throw new Error("Motor codex veya claude olmalı");
    if (this.#jobs.has(sessionId)) throw new Error("Oturum meşgul");
    const deadline = Date.now() + Math.min(this.timeout, timeoutMs > 0 ? timeoutMs : this.timeout);
    const job = { cancelled: false, started: false };
    const live = () => !job.cancelled && Date.now() < deadline && this.gate.state().open === true;
    const check = () => { if (!live()) throw new Error("İptal, kapalı kapı veya zaman aşımı"); };
    this.#jobs.set(sessionId, job);
    try {
      check();
      const services = await this.operations.snapshot();
      check();
      const result = await this.advisor.propose({ engine, message, services, sessionId, timeoutMs: deadline - Date.now() });
      check();
      const base = { modelId: engine, cliSessionId: null, usage: null, toolCalls: 0 };
      const states = Object.entries(services).map(([name,state]) => name + " · " + state).join("\n");
      if (result.action === "none") {
        return { ...base, answer: states + "\nİşlem yapılmadı. Model yorumu\n" + result.answer };
      }
      const op = operation(result.action);
      const toolInput = { command: op.command, requestId: randomUUID(), sessionId, engine };
      const event = { session: sessionId, engine, action: result.action, request: toolInput.requestId };
      this.audit.write("managed_requested", event);
      const guard = this.makeGuard(op, () => !live(), deadline);
      const verdict = await guard.decide({ sessionId, toolName: "Bash", toolInput, cwd: "/" });
      check();
      if (verdict.allow !== true || ![op.minimum, "BLOCK"].includes(verdict.tier) ||
          verdict.fingerprint !== RequestFingerprint.of("Bash", toolInput)) {
        this.audit.write("managed_denied", event);
        throw new Error("Gerekli onay tamamlanmadı. İşlem yapılmadı.");
      }
      const state = await this.operations.restart(op, () => {
        check();
        job.started = true;
        this.audit.write("managed_dispatch", event);
      });
      this.audit.write("managed_result", { ...event, state });
      return { ...base, toolCalls: 1, answer: op.unit + " için onaylı yeniden başlatma gönderildi. Son durum · " + state };
    } finally { this.#jobs.delete(sessionId); }
  }
}
