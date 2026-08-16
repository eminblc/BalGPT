/**
 * Kapı (gate) — cc_admin erişiminin açma/kapama durum makinesi.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN İKİ KADEME (soft / hard)
 * ══════════════════════════════════════════════════════════════════════
 * Aynı credential hem kapatıp hem açabiliyorsa, kapı bir güvenlik sınırı
 * değil yalnızca bir kolaylık anahtarıdır: credential'ı ele geçiren, kapıyı
 * kapatıp kendi zamanında geri açar. Bu yüzden ikiye ayrılır:
 *
 *   soft close  → API ile de Telegram ile de açılır. Günlük "şu an canlı
 *                 olmasın" ihtiyacı. Çalışan job KESİLMEZ.
 *   hard close  → API ile AÇILAMAZ (409 hard_locked). Yalnız Telegram'dan
 *                 ya da makinede bayrak dosyası silinerek açılır. "Credential
 *                 sızdı" senaryosu. Çalışan job İPTAL EDİLİR.
 *
 * API yalnızca **sertleştirebilir**: hard kilitliyken gelen `close{hard:false}`
 * isteği kilidi soft'a indirmez (indirebilseydi, sızan credential iki adımda
 * — önce indir, sonra aç — panik kilidini aşardı). Telegram yolu indirebilir.
 *
 * ══════════════════════════════════════════════════════════════════════
 * DURUM NEREDE TUTULUR
 * ══════════════════════════════════════════════════════════════════════
 * Mevcut `DISABLED` bayrak dosyasının ta kendisi (`config.disabledFlag`).
 * Yeni bir dosya icat edilmedi çünkü bu bayrak zaten üç yerde tanınıyor:
 * watchdog, `bin/acceptance_test.sh` ve `hooks/pre_tool_use.mjs`.
 *
 *   • dosya YOK               → kapı açık
 *   • dosya var + geçerli JSON → kapalı, `hard` alanı okunur
 *   • dosya var + BOŞ/BOZUK    → kapalı ve **HARD** (fail-safe)
 *
 * Son madde bilinçli: `touch DISABLED` elle yapılan bir panik hareketidir;
 * onu API ile açılabilir "soft" saymak, panik anında yanlış tarafa düşmektir.
 * Dosya diskte durduğu için servis yeniden başlatması durumu DEĞİŞTİRMEZ —
 * kapalı servis kapalı açılır, sessizce kendini açmaz.
 *
 * ══════════════════════════════════════════════════════════════════════
 * IDLE OTOMATİK KAPANMA YOKTUR
 * ══════════════════════════════════════════════════════════════════════
 * 99-root'un `/remote-cc` kapısının aksine burada "uzun süre kullanılmadı"
 * diye kapanma yoktur. Bu kanal acil durum kanalıdır; ihtiyaç duyulduğu an
 * tam da aylardır kullanılmadığı andır.
 */

import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

export class GateError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "GateError";
    this.code = code;
  }
}

/** Çalışan job'ı olmayan kurulum için varsayılan (test/kuru çalıştırma). */
const NULL_CANCELLER = { cancelAll: () => 0 };

export class GateService {
  /**
   * @param {object} deps
   * @param {string} deps.flagPath            `config.disabledFlag`
   * @param {import("../audit/audit_log.mjs").AuditLog} [deps.audit]
   * @param {{send(text: string): Promise<boolean>}} [deps.notifier]
   * @param {{cancelAll(): number}} [deps.canceller]  hard close'da çalışan job'ları keser
   * @param {() => number} [deps.now]
   */
  constructor({ flagPath, audit = null, notifier = null, canceller = NULL_CANCELLER, now = () => Date.now() }) {
    this._flagPath = flagPath;
    this._audit = audit;
    this._notifier = notifier;
    this._canceller = canceller || NULL_CANCELLER;
    this._now = now;
    // Kapı AÇIKKEN `since` diskte tutulamaz (dosyanın varlığı = kapalı).
    // Bu yüzden açık durumun `since`i, bu sürecin kapıyı açık gördüğü andır:
    // servis başlangıcı ya da son `open()` çağrısı.
    this._openedAtMs = now();
  }

  get flagPath() {
    return this._flagPath;
  }

  /** @returns {{open: boolean, hard: boolean, since: number, reason: string}} */
  state() {
    if (!existsSync(this._flagPath)) {
      return { open: true, hard: false, since: this._openedAtMs / 1000, reason: "" };
    }
    const raw = this.#readRaw();
    if (!raw || typeof raw.hard !== "boolean") {
      // Boş/bozuk dosya → elle konmuş bayrak → en katı yorum.
      return { open: false, hard: true, since: 0, reason: "Bayrak dosyası elle konmuş ya da bozuk — hard kabul edildi." };
    }
    return {
      open: false,
      hard: raw.hard,
      since: typeof raw.since_ms === "number" ? raw.since_ms / 1000 : 0,
      reason: typeof raw.reason === "string" ? raw.reason : "",
    };
  }

  /**
   * Kapıyı açar.
   * @param {{via?: string, actor?: string, force?: boolean}} opts
   *        `force` YALNIZCA Telegram yolundan gelir — hard kilidi de açar.
   * @returns {Promise<{open: boolean, hard: boolean, since: number, reason: string, changed: boolean}>}
   * @throws {GateError} `hard_locked` — hard kilitliyken force olmadan çağrılırsa
   */
  async open({ via = "api", actor = "", force = false } = {}) {
    const current = this.state();
    if (current.open) return { ...current, changed: false };

    if (current.hard && !force) {
      this.#audit("gate_open_refused", { via, actor, reason: "hard_locked" });
      throw new GateError(
        "hard_locked",
        `Panik kilidi API ile açılamaz — Telegram'dan /gate-open ya da sunucuda ${this._flagPath} silinmeli.`,
      );
    }

    try {
      rmSync(this._flagPath, { force: true });
    } catch (err) {
      throw new GateError("write_failed", `Kapı bayrağı silinemedi (${this._flagPath}): ${err.message}`);
    }
    this._openedAtMs = this._now();

    this.#audit("gate_opened", { via, actor, was_hard: current.hard });
    await this.#notify(
      `🔓 cc_admin kapısı AÇILDI\nKanal: ${via}\nKim: ${actor || "?"}\n` +
      (current.hard ? "Önceki durum: HARD (panik) kilidi kaldırıldı.\n" : "Önceki durum: soft kapalı.\n") +
      `Zaman: ${new Date(this._now()).toISOString()}`,
    );
    return { ...this.state(), changed: true };
  }

  /**
   * Kapıyı kapatır. `hard:true` panik kilidi kurar ve çalışan job'ları keser.
   * @param {{hard?: boolean, reason?: string, via?: string, actor?: string}} opts
   */
  async close({ hard = false, reason = "", via = "api", actor = "" } = {}) {
    const current = this.state();
    // API yalnızca sertleştirebilir (modül docstring'i); Telegram indirebilir.
    const keepHard = !current.open && current.hard && via !== "telegram";
    const effectiveHard = Boolean(hard) || keepHard;
    const cleanReason = String(reason ?? "").replace(/\s+/g, " ").trim().slice(0, 500);

    if (!current.open && current.hard === effectiveHard) {
      return { ...current, changed: false };
    }

    this.#writeFlag({ hard: effectiveHard, since_ms: this._now(), reason: cleanReason, via, actor });

    let cancelled = 0;
    if (effectiveHard) {
      // Soft close çalışan job'ı KESMEZ; hard close keser.
      try { cancelled = this._canceller.cancelAll() ?? 0; } catch { cancelled = 0; }
    }

    this.#audit("gate_closed", { via, actor, hard: effectiveHard, reason: cleanReason, cancelled });
    await this.#notify(
      `🔒 cc_admin kapısı KAPATILDI${effectiveHard ? " — HARD (panik) kilidi" : " (soft)"}\n` +
      `Kanal: ${via}\nKim: ${actor || "?"}\n` +
      (cleanReason ? `Sebep: ${cleanReason}\n` : "") +
      (effectiveHard
        ? `Çalışan görev kesildi: ${cancelled}\nAPI ile AÇILAMAZ — Telegram'dan /gate-open ya da ${this._flagPath} silinmeli.\n`
        : "Çalışan görevler devam ediyor; yeni istekler 503.\n") +
      `Zaman: ${new Date(this._now()).toISOString()}`,
    );
    return { ...this.state(), changed: true };
  }

  #writeFlag(payload) {
    try {
      mkdirSync(dirname(this._flagPath), { recursive: true, mode: 0o750 });
      writeFileSync(this._flagPath, `${JSON.stringify(payload)}\n`, { mode: 0o600 });
    } catch (err) {
      throw new GateError("write_failed", `Kapı bayrağı yazılamadı (${this._flagPath}): ${err.message}`);
    }
  }

  #readRaw() {
    try {
      const text = readFileSync(this._flagPath, "utf-8").trim();
      if (!text) return null;
      const parsed = JSON.parse(text);
      return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
    } catch {
      return null;
    }
  }

  #audit(event, fields) {
    try { this._audit?.write(event, fields); } catch { /* denetim yazımı akışı durdurmaz */ }
  }

  async #notify(text) {
    if (!this._notifier) return false;
    try {
      const ok = await this._notifier.send(text);
      if (!ok) this.#audit("notify_failed", { context: "gate" });
      return Boolean(ok);
    } catch (err) {
      this.#audit("notify_failed", { context: "gate", error: String(err?.message || err) });
      return false;
    }
  }
}
