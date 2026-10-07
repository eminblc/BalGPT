/**
 * Job kayıtları + long-poll — `rcc` istemcisinin tanıdığı sözleşme.
 *
 * ══════════════════════════════════════════════════════════════════════
 * RCC İLE AYNI ŞEKİL (owner'in şartı)
 * ══════════════════════════════════════════════════════════════════════
 * `POST /chat` düz alanlar döndürür (`job_id`, `status`, `answer`, …),
 * `GET /jobs/{id}` ise `result` alanını **JSON-encoded string** olarak verir —
 * 99-root'un `routers/remote_cc/_jobs.py`'siyle birebir aynı. Sebep: owner'in
 * MacBook'undaki `rcc` CLI'ı bu iki şekli zaten ayrıştırıyor; cc_admin farklı
 * bir şekil kullansaydı istemcinin ikinci bir ayrıştırıcıya ihtiyacı olurdu.
 *
 * Kalıcılık YOK (bellekte): cc_admin tek süreçlidir ve job'lar dakikalar
 * sürer. Yeniden başlatma sonrası çalışan job zaten ölmüştür — onu "queued"
 * olarak diriltmek yanıltıcı olurdu. Kalıcı iz `audit.jsonl`'dedir.
 */

import { randomUUID } from "node:crypto";

export const JOB_STATUSES = ["queued", "running", "done", "failed", "cancelled"];
const TERMINAL = new Set(["done", "failed", "cancelled"]);

export class JobService {
  constructor({ retentionMinutes = 240, now = () => Date.now() } = {}) {
    this._jobs = new Map();
    this._waiters = new Map();     // jobId → Array<() => void>
    this._retentionMs = retentionMinutes * 60_000;
    this._now = now;
  }

  create({ jobType = "chat", paramsSummary = "", clientId = "", conversationId = "" }) {
    this.#prune();
    const job = {
      id: randomUUID(),
      job_type: jobType,
      status: "queued",
      params_summary: paramsSummary,
      result: null,
      run_id: null,
      client_id: clientId,
      conversation_id: conversationId,
      cancel_requested: false,
      created_at: this._now() / 1000,
      finished_at: null,
    };
    this._jobs.set(job.id, job);
    return job;
  }

  get(id, clientId = null) {
    const job = this._jobs.get(id);
    if (!job) return null;
    // RCC-JOBOWN-1 ile aynı sahiplik kuralı: başkasının job'ı YOK sayılır
    // (404), "var ama senin değil" (403) demek varlık kehaneti yaratırdı.
    if (clientId !== null && job.client_id && job.client_id !== clientId) return null;
    return job;
  }

  listRecent({ limit = 20, clientId = null } = {}) {
    return [...this._jobs.values()]
      .filter((j) => clientId === null || !j.client_id || j.client_id === clientId)
      .sort((a, b) => b.created_at - a.created_at)
      .slice(0, limit);
  }

  markRunning(id, runId = null) {
    const job = this._jobs.get(id);
    // Başlamadan iptal edilen job diriltilmez (bkz. requestCancel).
    if (!job || TERMINAL.has(job.status)) return null;
    job.status = "running";
    job.run_id = runId;
    return job;
  }

  /** @param {object} result JSON'a çevrilebilir sonuç gövdesi */
  finish(id, status, result) {
    const job = this._jobs.get(id);
    if (!job) return null;
    job.status = status;
    job.result = JSON.stringify(result ?? {});
    job.finished_at = this._now() / 1000;
    this.#wake(id);
    return job;
  }

  /**
   * İptal isteğinin DURUM tarafı — süreci öldürmek runner'ın işidir (SRP).
   * Sonuçlar ana RCC sözleşmesiyle (RCC-JOBCANCEL-1) aynı adları taşır:
   *   queued   → hemen `cancelled`                       → "cancelled"
   *   running  → bayrak; runJob süreç bitince kapatır     → "cancel_requested"
   *   terminal → dokunulmaz, idempotent                  → "already_terminal"
   * @returns {{job: object, outcome: string}|null} null → yok ya da başkasının
   */
  requestCancel(id, clientId = null) {
    const job = this.get(id, clientId);
    if (!job) return null;
    if (TERMINAL.has(job.status)) return { job, outcome: "already_terminal" };
    if (job.status === "queued") {
      this.finish(id, "cancelled", { error: "cancelled" });
      return { job, outcome: "cancelled" };
    }
    job.cancel_requested = true;
    return { job, outcome: "cancel_requested" };
  }

  isCancelRequested(id) {
    return Boolean(this._jobs.get(id)?.cancel_requested);
  }

  /**
   * Long-poll: job terminal duruma geçene ya da süre dolana kadar bekler.
   * @param {number} waitSeconds 0 → beklemeden döner
   */
  async waitForTerminal(id, waitSeconds = 0, clientId = null) {
    const job = this.get(id, clientId);
    if (!job) return null;
    if (TERMINAL.has(job.status) || waitSeconds <= 0) return job;

    await new Promise((resolve) => {
      const timer = setTimeout(() => {
        this.#removeWaiter(id, waiter);
        resolve();
      }, waitSeconds * 1000);
      const waiter = () => { clearTimeout(timer); this.#removeWaiter(id, waiter); resolve(); };
      const list = this._waiters.get(id) ?? [];
      list.push(waiter);
      this._waiters.set(id, list);
    });

    return this.get(id, clientId);
  }

  #wake(id) {
    for (const waiter of this._waiters.get(id) ?? []) waiter();
    this._waiters.delete(id);
  }

  #removeWaiter(id, waiter) {
    const list = this._waiters.get(id);
    if (!list) return;
    const index = list.indexOf(waiter);
    if (index >= 0) list.splice(index, 1);
    if (!list.length) this._waiters.delete(id);
  }

  #prune() {
    const cutoff = this._now() - this._retentionMs;
    for (const [id, job] of this._jobs) {
      if (TERMINAL.has(job.status) && job.finished_at !== null && job.finished_at * 1000 < cutoff) {
        this._jobs.delete(id);
      }
    }
  }
}

/** HTTP'ye dönecek görünüm — iç alanlar (client_id) sızmaz. */
export function jobView(job) {
  return {
    id: job.id,
    job_type: job.job_type,
    status: job.status,
    params_summary: job.params_summary,
    result: job.result,
    run_id: job.run_id,
    created_at: job.created_at,
    finished_at: job.finished_at,
  };
}
