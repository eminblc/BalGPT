/**
 * Boyut tabanlı günlük döndürme (rotation) — audit.jsonl diski doldurmasın.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN KOD İÇİNDE, `logrotate` İLE DEĞİL
 * ══════════════════════════════════════════════════════════════════════
 * cc_admin'in var oluş sebebi "başka her şey kırıldığında ayakta kalmak".
 * Disk korumasını harici bir kuruluma (logrotate paketi + doğru yazılmış
 * `/etc/logrotate.d/cc-admin` + çalışan cron/timer) bağlamak, tam da bu
 * varsayımı ihlal ederdi: kurulum adımı atlanırsa koruma yok olur ve bunu
 * kimse fark etmez. Rotasyon, audit yazan sürecin kendi içindedir; kurulum
 * adımı yoktur, unutulamaz.
 *
 * ══════════════════════════════════════════════════════════════════════
 * ROTASYON, YAZMAYI ASLA ENGELLEMEZ
 * ══════════════════════════════════════════════════════════════════════
 * `rotate()` **hiçbir koşulda fırlatmaz**; hatayı döndürür. Gerekçe
 * `audit_log.mjs`teki "yazma hatası akışı durdurmaz" kararının aynısı:
 * denetim kaydını döndüremediğimiz için root yetkili onarım kanalını
 * kilitlemek, kilitlenme riskini azaltmaz — artırır. Hata, çağıranın
 * (`AuditLog`) kendi kaydına `audit_rotation_failed` olayı olarak düşer ve
 * `GET /health` + `GET /gate` yanıtlarında uzaktan görülür.
 *
 * ══════════════════════════════════════════════════════════════════════
 * EŞZAMANLILIK
 * ══════════════════════════════════════════════════════════════════════
 * Aynı dosyaya iki süreç yazar: `cc-admin.service` ve her araç çağrısında
 * ayrı ayrı doğan PreToolUse hook süreci. İkisi aynı anda eşiği görürse iki
 * rotasyon üst üste gelebilir; `rename` atomik olduğu için sonuç en fazla
 * "bir yedek dosyası beklenenden erken kaydı" olur, veri bozulmaz. Kilit
 * dosyası BİLEREK kullanılmadı: kilit, yazmayı bekletebilecek tek mekanizma
 * olurdu ve yukarıdaki kural bunu yasaklıyor.
 */

import { existsSync, renameSync, rmSync, statSync } from "node:fs";

/** Gerçek dosya sistemi cephesi — testler sahtesini enjekte eder (DIP). */
const REAL_FS = { existsSync, renameSync, rmSync, statSync };

export class SizeRotator {
  /**
   * @param {object} opts
   * @param {number} opts.maxBytes  Eşik; `<= 0` → rotasyon kapalı
   * @param {number} opts.keep      Tutulacak yedek sayısı (.1 … .N); `<= 0` →
   *                                yedek tutulmaz, eşiği aşan dosya silinir
   * @param {object} [opts.fs]      `{existsSync, renameSync, rmSync, statSync}`
   */
  constructor({ maxBytes, keep, fs = REAL_FS } = {}) {
    this._maxBytes = Number.isFinite(maxBytes) ? maxBytes : 0;
    this._keep = Number.isFinite(keep) ? Math.max(0, keep) : 0;
    this._fs = fs;
  }

  get enabled() {
    return this._maxBytes > 0;
  }

  get maxBytes() {
    return this._maxBytes;
  }

  get keep() {
    return this._keep;
  }

  /**
   * Eşik aşıldıysa döndürür. ASLA fırlatmaz.
   *
   * @param {string} path
   * @returns {{rotated: boolean, error: string|null, size: number}}
   */
  rotate(path) {
    if (!this.enabled) return { rotated: false, error: null, size: 0 };

    let size = 0;
    try {
      size = this._fs.statSync(path).size;
    } catch (err) {
      // Dosya henüz yok (ENOENT) → rotasyona gerek yok, hata da değil.
      if (err?.code === "ENOENT") return { rotated: false, error: null, size: 0 };
      return { rotated: false, error: `boyut okunamadı: ${err.message}`, size: 0 };
    }

    if (size < this._maxBytes) return { rotated: false, error: null, size };

    try {
      this.#shift(path);
      return { rotated: true, error: null, size };
    } catch (err) {
      return { rotated: false, error: `döndürülemedi: ${err.message}`, size };
    }
  }

  /** `.N` silinir, `.i → .(i+1)` kaydırılır, canlı dosya `.1` olur. */
  #shift(path) {
    if (this._keep <= 0) {
      this._fs.rmSync(path, { force: true });
      return;
    }

    this._fs.rmSync(`${path}.${this._keep}`, { force: true });
    for (let i = this._keep - 1; i >= 1; i--) {
      const from = `${path}.${i}`;
      if (this._fs.existsSync(from)) this._fs.renameSync(from, `${path}.${i + 1}`);
    }
    this._fs.renameSync(path, `${path}.1`);
  }
}

/** Rotasyon istenmediğinde (testler, tek seferlik araçlar) kullanılan boş uygulama. */
export class NullRotator {
  get enabled() { return false; }
  get maxBytes() { return 0; }
  get keep() { return 0; }
  rotate() { return { rotated: false, error: null, size: 0 }; }
}
