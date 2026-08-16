/**
 * SessionContextStore — "bu oturumu kim, nereden başlattı?" (SRP: yalnızca kalıcılık).
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR
 * ══════════════════════════════════════════════════════════════════════
 * Onay sayfası owner'e "isteyen kim?" bilgisini göstermek zorunda (client_id,
 * IP / CF-Ray). Bu bilgi yalnızca HTTP katmanında vardır — `/chat` isteğinin
 * Bearer claim'i ve Cloudflare başlıkları. Onay kaydını OLUŞTURAN taraf ise
 * PreToolUse hook'udur: ayrı bir süreçtir, HTTP isteğini hiç görmez ve
 * elindeki tek kimlik `session_id`dir.
 *
 * İki süreç arasındaki tek paylaşılan yer disktir (`ApprovalStore` ile aynı
 * gerekçe). Servis oturum başlarken bir satır bırakır, hook onay kaydını
 * kurarken okur.
 *
 * Alternatif — bu bilgiyi CLI'a ortam değişkeniyle geçirmek — bilerek
 * seçilmedi: ortam değişkenleri ajanın kendi okuyabildiği/değiştirebilebildiği
 * bir yüzeydir, dolayısıyla onay sayfasındaki "isteyen" alanı ajanın
 * söylediği şey olurdu. Diskteki kaydı yazan taraf servistir.
 *
 * Kayıtlar `purgeOlderThan()` ile budanır; oturum bağlamı, onay penceresinden
 * (5 dk) çok daha uzun yaşamasına gerek olmayan bir teşhis verisidir ama
 * job süresi boyunca durmalıdır — varsayılan budama eşiği bu yüzden saatler
 * mertebesindedir, dakikalar değil.
 */

import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const DEFAULT_RETENTION_MS = 24 * 60 * 60 * 1000;

export class SessionContextStore {
  /**
   * @param {object} opts
   * @param {string} opts.dir
   * @param {() => number} [opts.now]
   */
  constructor({ dir, now = () => Date.now() }) {
    this._dir = dir;
    this._now = now;
  }

  /** @param {{sessionId: string, clientId?: string, ip?: string, ray?: string, jobId?: string}} ctx */
  write({ sessionId, clientId = "", ip = "", ray = "", jobId = "" }) {
    if (!sessionId) return null;
    const record = {
      session_id: sessionId,
      client_id: clientId,
      ip,
      ray,
      job_id: jobId,
      started_at: this._now(),
    };
    try {
      mkdirSync(this._dir, { recursive: true, mode: 0o700 });
      writeFileSync(this.#path(sessionId), JSON.stringify(record), { mode: 0o600 });
    } catch {
      // Teşhis verisi — yazılamaması işi durdurmaz, sayfada "-" görünür.
      return null;
    }
    return record;
  }

  /** @returns {{session_id, client_id, ip, ray, job_id, started_at}|null} */
  read(sessionId) {
    if (!sessionId) return null;
    try {
      const path = this.#path(sessionId);
      if (!existsSync(path)) return null;
      return JSON.parse(readFileSync(path, "utf-8"));
    } catch {
      return null;
    }
  }

  /** Eski kayıtları siler; silinen sayısını döndürür. */
  purgeOlderThan(maxAgeMs = DEFAULT_RETENTION_MS) {
    let removed = 0;
    try {
      if (!existsSync(this._dir)) return 0;
      const cutoff = this._now() - maxAgeMs;
      for (const name of readdirSync(this._dir)) {
        if (!name.endsWith(".json")) continue;
        const path = join(this._dir, name);
        let record = null;
        try { record = JSON.parse(readFileSync(path, "utf-8")); } catch { /* bozuk → sil */ }
        if (!record || !(record.started_at > cutoff)) {
          rmSync(path, { force: true });
          removed++;
        }
      }
    } catch { /* temizlik best-effort */ }
    return removed;
  }

  /**
   * Dosya adı oturum kimliğinden TÜRETİLİR ama ham hâliyle kullanılmaz:
   * `session_id` dışarıdan (istemcinin `conversation_id`'sinden) beslenir ve
   * yol ayracı taşırsa dizin dışına yazdırırdı. Yalnızca güvenli karakterler
   * bırakılır; kalanı `_` olur.
   */
  #path(sessionId) {
    const safe = String(sessionId).replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 128);
    return join(this._dir, `${safe}.json`);
  }
}

/** Bağlam yoksa (kapalı/kurulmamış) sessizce boş dönen sürüm — LSP eşdeğeri. */
export class NullSessionContextStore {
  write() { return null; }
  read() { return null; }
  purgeOlderThan() { return 0; }
}
