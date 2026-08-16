/**
 * Depolama ölçümü — "disk doluyor mu?" sorusunun UZAKTAN cevabı.
 *
 * Watchdog `/` üzerindeki boş alan 2 GB'ın altına inince Telegram'a yazar,
 * ama bu **itme** (push) sinyalidir: eşik aşılmadan önce durumu merak eden
 * uzaktaki istemcinin sorabileceği bir yer yoktu. `GET /health` ve
 * `GET /gate` yanıtlarına eklenen `storage` alanı o boşluğu kapatır —
 * rcc istemcisi kapı durumunu sorarken diski de görür, ayrı bir çağrı
 * gerekmez.
 *
 * SRP: burada karar YOK, yalnızca ölçüm. Eşik/uyarı watchdog'un işi,
 * döndürme `rotation.mjs`in işi.
 *
 * Ölçüm ASLA fırlatmaz: sağlık ucunun kendisi, ölçemediği bir dosya yüzünden
 * 500 dönmemeli. Okunamayan her alan `null` olur.
 */

import { statSync, statfsSync } from "node:fs";

export class StorageStats {
  /**
   * @param {object} opts
   * @param {string} opts.auditPath       audit.jsonl yolu (yedekler: .1 … .N)
   * @param {string} opts.notifyQueuePath Telegram kuyruğu
   * @param {number} [opts.auditMaxBytes] Rotasyon eşiği (yayınlanır, uygulanmaz)
   * @param {number} [opts.auditKeep]     Tutulan yedek sayısı
   * @param {string} [opts.diskPath]      Boş alanın ölçüleceği yol
   */
  constructor({ auditPath, notifyQueuePath, auditMaxBytes = 0, auditKeep = 0, diskPath = "/" } = {}) {
    this._auditPath = auditPath;
    this._notifyQueuePath = notifyQueuePath;
    this._auditMaxBytes = auditMaxBytes;
    this._auditKeep = auditKeep;
    this._diskPath = diskPath;
  }

  /**
   * @param {{rotationError?: string|null, mirrorError?: string|null}} [audit]
   *        Canlı `AuditLog` — rotasyon ve journal aynası hataları yanıta
   *        taşınır (sessiz kalan bir rotasyon hatası bu mekanizmanın en kötü
   *        başarısızlık biçimi olurdu; sessiz kalan bir ayna hatası ise
   *        "ikinci iz var" sanılırken olmaması demektir).
   */
  snapshot(audit = null) {
    const live = fileSize(this._auditPath);
    let backups = 0;
    let backupBytes = 0;
    for (let i = 1; i <= this._auditKeep; i++) {
      const size = fileSize(`${this._auditPath}.${i}`);
      if (size === null) continue;
      backups++;
      backupBytes += size;
    }

    const disk = diskFree(this._diskPath);

    return {
      audit_bytes: live,
      audit_backup_bytes: backupBytes,
      audit_backup_files: backups,
      audit_max_bytes: this._auditMaxBytes,
      audit_keep: this._auditKeep,
      audit_rotation_error: audit?.rotationError ?? null,
      audit_journal_error: audit?.mirrorError ?? null,
      notify_queue_bytes: fileSize(this._notifyQueuePath) ?? 0,
      disk_free_bytes: disk.free,
      disk_free_mb: disk.free === null ? null : Math.floor(disk.free / 1_048_576),
      disk_used_percent: disk.usedPercent,
    };
  }
}

function fileSize(path) {
  try {
    return statSync(path).size;
  } catch {
    return null;
  }
}

function diskFree(path) {
  try {
    const s = statfsSync(path);
    const free = s.bsize * s.bavail;
    const total = s.bsize * s.blocks;
    return {
      free,
      usedPercent: total > 0 ? Math.round(((total - s.bsize * s.bfree) / total) * 100) : null,
    };
  } catch {
    return { free: null, usedPercent: null };
  }
}
