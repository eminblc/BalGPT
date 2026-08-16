/**
 * ApprovalSpool — onay isteğinin İKİNCİ, bağımsız bildirim yolu (SRP: yalnızca bırakma).
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR — 2026-08-16'da yaşanan tavuk-yumurta
 * ══════════════════════════════════════════════════════════════════════
 * cc_admin'in Telegram kolu IPv6 arızası yüzünden çalışmıyordu. Sonuç:
 *   • BLOCK kademesinde İKİNCİ jeton yalnızca Telegram'a gider → onay fiilen
 *     imkânsız hâle geldi.
 *   • Onu onaracak deploy'un kendisi de BLOCK'un arkasındaydı.
 * Yani tek bildirim kanalının arızası, kanalı onarma yeteneğini de götürdü.
 *
 * Çözüm bir "yedek Telegram istemcisi" DEĞİL — aynı arızadan aynı şekilde
 * etkilenirdi. `emergency-logs` bileşeni bilerek FARKLI bir teknoloji
 * yığınıdır: shell + curl (Node `fetch`in Happy-Eyeballs davranışından
 * etkilenmez), AYRI bir bot token'ı, AYRI bir systemd birimi, root olarak
 * çalışır. Ortak nokta yalnızca `api.telegram.org`dur.
 *
 * ══════════════════════════════════════════════════════════════════════
 * ARAYÜZ: DOSYA BIRAK, KİMSE KİMSEYİ ÇAĞIRMASIN
 * ══════════════════════════════════════════════════════════════════════
 * cc_admin bir HTTP ucu açıp emergency-logs'un onu çağırmasını isteyebilirdi.
 * Seçilmedi: o uç, cc_admin süreci ayaktayken çalışır — oysa bu yolun
 * varlık sebebi tam da cc_admin'in bir kolunun ölmüş olmasıdır. Dosya
 * bırakmak süreçler arası en az bağlı sözleşmedir; yazan taraf çöktükten
 * sonra bile bırakılmış kayıt okunabilir.
 *
 * Sözleşme (emergency-logs `approval_spool` kuralı buna göre yazıldı):
 *   • Her istek için bir JSON dosyası: `<32 hex>.json`
 *   • `telegram_sent: false` olanlar emergency-logs tarafından GÖNDERİLİR.
 *     `true` olanlar yalnızca sayılır (günlük heartbeat'te görünür) —
 *     birincil yol çalışırken ikinci bot aynı mesajı tekrarlamaz; bu
 *     sistemin en büyük düşmanı bildirim yorgunluğudur.
 *   • Dosyaları SİLEN taraf emergency-logs'tur (root). cc_admin silmez:
 *     bkz. aşağıdaki dizin izinleri.
 *
 * ══════════════════════════════════════════════════════════════════════
 * DİZİN İZİNLERİ: BIRAKMA KUTUSU (root:ccadmin 0730)
 * ══════════════════════════════════════════════════════════════════════
 * Dosya adı 32 hex rastgeledir ve dizin `-wx` (yaz+geç, OKUMA YOK) verilecek
 * şekilde kurulur. Böylece cc_admin (ccadmin kullanıcısı) dosya OLUŞTURABİLİR
 * ama dizini LİSTELEYEMEZ; ajan kendi jetonlarını geri okuyamaz. Listeleyip
 * okuyan ve silen taraf yalnızca root'tur (emergency-logs).
 *
 * Dürüst sınır: kaydı YAZAN süreç (hook) jetonu zaten üretmiştir, dolayısıyla
 * o an biliyordur. Bırakma kutusunun engellediği şey, jetonun DAHA SONRA
 * ajan tarafından diskten toplanmasıdır. Kurulumda dizin oluşturulmamışsa
 * kod 0700 ile kendi oluşturur ve çalışmaya devam eder (bildirim yolu
 * kaybolmasın); bu durumda koruma yalnızca rastgele ada dayanır —
 * `deploy/INSTALL.md` bu yüzden dizini açıkça kurdurur.
 */

import { existsSync, mkdirSync, writeFileSync } from "node:fs";
import { randomBytes } from "node:crypto";
import { join } from "node:path";

export class ApprovalSpool {
  /**
   * @param {object} opts
   * @param {string} opts.dir
   * @param {() => number} [opts.now]
   */
  constructor({ dir, now = () => Date.now() }) {
    this._dir = dir;
    this._now = now;
  }

  get dir() {
    return this._dir;
  }

  /**
   * Bekleyen onayı bırakır.
   *
   * @param {object} entry
   * @param {string} entry.fingerprint
   * @param {string} entry.tier          BLOCK | CONFIRM
   * @param {string} entry.commandPreview Tek satır özet (Telegram'a gidecek)
   * @param {string} entry.url           Onay sayfası bağlantısı (jeton İÇERİR)
   * @param {number} entry.expiresAt     ms epoch
   * @param {boolean} entry.telegramSent Birincil yol gerçekten gitti mi
   * @param {object} [entry.requester]   {client_id, ip, ray}
   * @param {string} [entry.session]
   * @returns {string} yazılan dosya yolu ("" → yazılamadı)
   */
  write({ fingerprint, tier, commandPreview, url, expiresAt, telegramSent, requester = {}, session = "" }) {
    const record = {
      kind: "approval_request",
      fingerprint,
      tier,
      command_preview: commandPreview,
      url,
      session,
      requester,
      created_at: this._now(),
      expires_at: expiresAt,
      // Birincil (cc_admin Telegram botu) yolun sonucu. emergency-logs
      // yalnızca `false` olanları gönderir — sözleşmenin kalbi budur.
      telegram_sent: Boolean(telegramSent),
    };
    try {
      if (!existsSync(this._dir)) mkdirSync(this._dir, { recursive: true, mode: 0o700 });
      const path = join(this._dir, `${randomBytes(16).toString("hex")}.json`);
      writeFileSync(path, JSON.stringify(record), { mode: 0o600 });
      return path;
    } catch {
      // İkinci yol yazılamadıysa akış DEĞİŞMEZ: karar zaten verilmiştir,
      // birincil yolun sonucu `telegramSent`te raporlanır.
      return "";
    }
  }
}

/** Spool kapalıyken kullanılan eşdeğer (LSP) — hiçbir şey yazmaz. */
export class NullApprovalSpool {
  get dir() { return ""; }
  write() { return ""; }
}
