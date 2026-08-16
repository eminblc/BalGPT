/**
 * JSONL denetim (audit) yazıcısı — cc_admin'in kalıcı hafızası.
 *
 * Hook'tan geçen HER tool çağrısı (Bash + Write/Edit + diğerleri), her onay
 * jetonu üretimi/kullanımı, her job başlangıcı/bitişi ve her kimlik doğrulama
 * hatası buraya yazılır. Kanalın tamamı denetlenebilir olmalı: cc_admin root
 * yetkiyle çalışır ve dışarıdan (uzak makineden) tetiklenir — "ne oldu?"
 * sorusunun tek dürüst cevabı bu dosyadır.
 *
 * **Maskeleme YAZMADAN ÖNCE** çalışır (`redact.mjs`): satır diske düştükten
 * sonra temizlemek diye bir şey yoktur.
 *
 * Tasarım notları:
 *   • `appendFileSync` — kayıp tolere edilmez, tampon yok. Süreç çöktüğünde
 *     son satırın diskte olması gerekir (hook süreci zaten kısa ömürlüdür).
 *   • Yazma hatası SESSİZ YUTULMAZ ama akışı da durdurmaz: stderr'e düşer.
 *     Audit yazamıyoruz diye onay akışını kilitlemek, kilitlenme riskini
 *     azaltmaz — artırır.
 *   • Boyut kontrolü: `MAX_FIELD_CHARS` üstü alanlar kısaltılır; tek bir
 *     `Write` çağrısının 2 MB'lık `content` alanı audit'i şişirmemeli.
 */

import { appendFileSync, mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { DEFAULT_REDACTOR } from "./redact.mjs";

const MAX_FIELD_CHARS = 4000;

export class AuditLog {
  /**
   * @param {string} path        JSONL dosya yolu
   * @param {object} [deps]
   * @param {SecretRedactor} [deps.redactor]
   * @param {(msg: string) => void} [deps.onError]
   */
  constructor(path, { redactor = DEFAULT_REDACTOR, onError = (m) => console.error(m) } = {}) {
    this._path = path;
    this._redactor = redactor;
    this._onError = onError;
    this._ready = false;
  }

  get path() {
    return this._path;
  }

  /**
   * Tek bir denetim olayı yazar.
   *
   * @param {string} event  Olay tipi: hook_decision | job_started | job_finished | confirm_minted | …
   * @param {object} fields Olaya özel alanlar (maskelenir + kısaltılır)
   */
  write(event, fields = {}) {
    const [safeFields, redactedCount] = this._redactor.redactValue(truncateDeep(fields));
    const line = JSON.stringify({
      ts: new Date().toISOString(),
      event,
      ...safeFields,
      redacted: redactedCount,
    });

    try {
      if (!this._ready) {
        mkdirSync(dirname(this._path), { recursive: true });
        this._ready = true;
      }
      appendFileSync(this._path, line + "\n", { mode: 0o600 });
    } catch (err) {
      this._onError(`[cc-admin] audit yazılamadı (${this._path}): ${err.message}`);
    }
  }
}

function truncateDeep(value, depth = 0) {
  if (depth > 8) return "…";
  if (typeof value === "string") {
    return value.length > MAX_FIELD_CHARS ? `${value.slice(0, MAX_FIELD_CHARS)}…[kısaltıldı]` : value;
  }
  if (Array.isArray(value)) return value.slice(0, 50).map((v) => truncateDeep(v, depth + 1));
  if (value && typeof value === "object") {
    const out = {};
    for (const [k, v] of Object.entries(value)) out[k] = truncateDeep(v, depth + 1);
    return out;
  }
  return value;
}
