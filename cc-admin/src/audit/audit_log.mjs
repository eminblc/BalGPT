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
 *   • Boyut kontrolü İKİ KATMANLI:
 *       1. Satır içi: `MAX_FIELD_CHARS` üstü alanlar kısaltılır; tek bir
 *          `Write` çağrısının 2 MB'lık `content` alanı audit'i şişirmemeli.
 *       2. Dosya boyutu: her yazımdan ÖNCE `SizeRotator` eşiği kontrol eder
 *          (bkz. `rotation.mjs`). Guardrail'siz bir kanalın denetim kaydı,
 *          diski doldurup makineyi düşüren şey OLMAMALI.
 *     Rotasyon hatası yazmayı ENGELLEMEZ: satır yine de yazılır, hata
 *     `audit_rotation_failed` olayı olarak kendi kaydına düşer (yalnız
 *     durum değiştiğinde — her satırda tekrarlanmaz) ve `rotationError`
 *     üzerinden `GET /health` + `GET /gate` yanıtlarında görünür.
 *   • İKİNCİ, BAĞIMSIZ İZ: aynı satır systemd journal'a da yazılır
 *     (`journal.mjs`). Bu dosya `ccadmin`e ait bir dizindedir, yani
 *     DENETLENEN taraf onu silebilir; journal'a ise yazamaz. Ayna hatası
 *     audit dosyasına olay olarak YAZILMAZ (ayna bozukken her satır bir de
 *     hata satırı doğurur, dosyayı ve diski o şişirir) — `mirrorError`
 *     üzerinden sağlık uçlarında ve stderr'de görünür.
 */

import { appendFileSync, mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { NullJournalMirror } from "./journal.mjs";
import { DEFAULT_REDACTOR } from "./redact.mjs";
import { NullRotator } from "./rotation.mjs";

const MAX_FIELD_CHARS = 4000;

export class AuditLog {
  /**
   * @param {string} path        JSONL dosya yolu
   * @param {object} [deps]
   * @param {SecretRedactor} [deps.redactor]
   * @param {(msg: string) => void} [deps.onError]
   * @param {{rotate(path: string): {rotated: boolean, error: string|null}}} [deps.rotator]
   * @param {{write(line: string): {written: boolean, error: string|null}}} [deps.mirror]
   */
  constructor(path, {
    redactor = DEFAULT_REDACTOR,
    onError = (m) => console.error(m),
    rotator = new NullRotator(),
    mirror = new NullJournalMirror(),
  } = {}) {
    this._path = path;
    this._redactor = redactor;
    this._onError = onError;
    this._rotator = rotator;
    this._mirror = mirror;
    this._ready = false;
    this._rotationError = null;
    this._rotations = 0;
    this._mirrorError = null;
  }

  get path() {
    return this._path;
  }

  /** Son rotasyon hatası (düzeldiyse `null`) — sağlık uçları bunu yayınlar. */
  get rotationError() {
    return this._rotationError;
  }

  /** Bu süreçte kaç kez döndürüldü (teşhis). */
  get rotationCount() {
    return this._rotations;
  }

  /** Son journal aynası hatası (düzeldiyse `null`) — sağlık uçları yayınlar. */
  get mirrorError() {
    return this._mirrorError;
  }

  /**
   * Tek bir denetim olayı yazar.
   *
   * @param {string} event  Olay tipi: hook_decision | job_started | job_finished | confirm_minted | …
   * @param {object} fields Olaya özel alanlar (maskelenir + kısaltılır)
   */
  write(event, fields = {}) {
    this.#ensureDir();

    // Rotasyon ÖNCE: eşiği aşan dosyaya bir satır daha eklemek yerine önce
    // döndür. `rotate()` fırlatmaz — sözleşme `rotation.mjs`te.
    const rotation = this._rotator.rotate(this._path);
    if (rotation.rotated) this._rotations++;

    const previousError = this._rotationError;
    this._rotationError = rotation.error;

    this.#append(event, fields);

    // Durum DEĞİŞİMİ olayı: her satırda tekrarlamak, dolmakta olan diski
    // dolduran şeyin bizzat hata kaydı olmasına yol açardı.
    if (rotation.error && rotation.error !== previousError) {
      this._onError(`[cc-admin] audit döndürülemedi (${this._path}): ${rotation.error}`);
      this.#append("audit_rotation_failed", { path: this._path, error: rotation.error, size: rotation.size });
    } else if (!rotation.error && previousError) {
      this.#append("audit_rotation_recovered", { path: this._path, previous_error: previousError });
    }
  }

  /** Ham yazım — rotasyon YOK (rotasyon hatası olayının kendisi de buradan geçer). */
  #append(event, fields) {
    const [safeFields, redactedCount] = this._redactor.redactValue(truncateDeep(fields));
    const line = JSON.stringify({
      ts: new Date().toISOString(),
      event,
      ...safeFields,
      redacted: redactedCount,
    });

    try {
      appendFileSync(this._path, line + "\n", { mode: 0o600 });
    } catch (err) {
      this._onError(`[cc-admin] audit yazılamadı (${this._path}): ${err.message}`);
    }

    this.#mirrorLine(line);
  }

  /**
   * İkinci iz. Dosyaya yazım BAŞARISIZ olsa bile denenir: ikisinin aynı anda
   * bozulması, tam da aynanın var olma sebebidir.
   */
  #mirrorLine(line) {
    let result;
    try {
      result = this._mirror.write(line);
    } catch (err) {
      result = { written: false, error: `ayna beklenmedik hata: ${err?.message || err}` };
    }

    const previous = this._mirrorError;
    this._mirrorError = result?.error ?? null;

    // Yalnızca DURUM DEĞİŞİMİNDE bildir: ayna bozukken her satırda stderr'e
    // yazmak journal'ı/servis günlüğünü tıkardı.
    if (this._mirrorError && this._mirrorError !== previous) {
      this._onError(`[cc-admin] audit journal aynası yazamıyor: ${this._mirrorError}`);
    } else if (!this._mirrorError && previous) {
      this._onError("[cc-admin] audit journal aynası yeniden çalışıyor");
    }
  }

  #ensureDir() {
    if (this._ready) return;
    try {
      mkdirSync(dirname(this._path), { recursive: true });
    } catch (err) {
      this._onError(`[cc-admin] audit dizini oluşturulamadı (${this._path}): ${err.message}`);
    }
    this._ready = true;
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
