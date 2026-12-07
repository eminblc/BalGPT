/**
 * ApprovalWaiter — bekleyen PreToolUse hook'unun onay turunu YOKLADIĞI yer
 * (CCA-CONFIRM-WAIT). SRP: yalnız "tur ne durumda?" sorusunu sorar ve bir
 * SONUÇ türü döndürür; sonucu karara (izin/red + gerekçe + denetim olayı)
 * çeviren `ToolCallGuard`'dır.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN BEKLİYOR (Tasarım notu
 * ══════════════════════════════════════════════════════════════════════
 * Eskiden BLOCK'a takılan çağrı reddedilir, ajan işi bitirir, çağıran onaylar
 * ve "tekrar dene" der, ajan komutu YENİDEN üretirdi. Komut birebir aynı
 * üretilmezse parmak izi kayar ve onay boşa giderdi (runbook §6.3, üç kez).
 * Şimdi hook aynı araç çağrısında bekler: onay gelince AYNI çağrı sürer.
 *
 * ══════════════════════════════════════════════════════════════════════
 * FAIL-CLOSED ÇIKIŞLAR
 * ══════════════════════════════════════════════════════════════════════
 * Yalnız `approved` izin demektir. Geri kalan her çıkış RED'dir:
 *   rejected            owner açıkça reddetti (mezar taşı)
 *   expired             tur penceresi doldu
 *   deadline            hook'un kendi bütçesi doldu (CLI zaman aşımından önce)
 *   closed              tur dışarıdan kapandı (iş iptali / iş sonu)
 *   consumed_elsewhere  aynı parmak izini bekleyen başka oturum onayı tüketti
 *   gate_hard           bekleme sırasında panik kilidi kuruldu
 *   abandoned           CLI süreci öldü — kararı okuyacak kimse yok
 *
 * Kayıt dosya sistemindedir (`ApprovalStore`): onayı veren süreç (HTTP
 * servisi) ile bekleyen süreç (hook) farklıdır, paylaşılan tek yer disktir.
 * Yoklama aralığı 1 sn: kayıt tek küçük JSON dosyasıdır.
 */

export const DEFAULT_POLL_MS = 1000;

export class ApprovalWaiter {
  /**
   * @param {object} deps
   * @param {import("./confirm.mjs").ApprovalStore} deps.approvals
   * @param {number} [deps.pollMs]
   * @param {() => boolean} [deps.isHardLocked] panik kilidi kuruldu mu
   * @param {() => boolean} [deps.isAbandoned]  CLI (üst süreç) öldü mü
   * @param {() => number} [deps.now]
   * @param {(ms: number) => Promise<void>} [deps.sleep]
   */
  constructor({
    approvals, pollMs = DEFAULT_POLL_MS,
    isHardLocked = () => false, isAbandoned = () => false,
    now = () => Date.now(), sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
  }) {
    this._approvals = approvals;
    this._pollMs = Math.max(1, pollMs);
    this._isHardLocked = isHardLocked;
    this._isAbandoned = isAbandoned;
    this._now = now;
    this._sleep = sleep;
  }

  /**
   * @param {{fingerprint: string, session: string, deadlineMs: number}} req
   * @returns {Promise<{kind: string, record?: object, waitedMs: number}>}
   */
  async wait({ fingerprint, session, deadlineMs }) {
    const startedAt = this._now();
    const done = (kind, record = null) => ({ kind, record, waitedMs: this._now() - startedAt });
    let lastSeen = null;

    for (;;) {
      if (this.#safe(this._isAbandoned)) return done("abandoned", lastSeen);
      if (this.#safe(this._isHardLocked)) return done("gate_hard", lastSeen);

      const rejected = this._approvals.takeRejection(fingerprint);
      if (rejected) return done("rejected", rejected);

      const approved = this._approvals.consume(fingerprint, session);
      if (approved) return done("approved", approved);

      const record = this._approvals.peek(fingerprint);   // süresi dolmuşu siler
      if (!record) return done(this.#vanished(lastSeen, fingerprint), lastSeen);
      if (record.rejected) { lastSeen = record; continue; }   // bir sonraki turda takeRejection
      lastSeen = record;

      const now = this._now();
      if (now >= deadlineMs) return done("deadline", record);
      await this._sleep(Math.min(this._pollMs, deadlineMs - now));
    }
  }

  /** Kayıt gözden kayboldu — neden? Son görülen hâlden çıkarılır. */
  #vanished(lastSeen, fingerprint) {
    if (!lastSeen) return "closed";
    if (lastSeen.redeemed?.length >= lastSeen.required) return "consumed_elsewhere";
    if (this._approvals.consumedMarker?.(fingerprint, lastSeen.created_at ?? 0)) return "consumed_elsewhere";
    if (lastSeen.expires_at <= this._now()) return "expired";
    return "closed";
  }

  /** Yoklama işlevi hata verirse güvenli taraf: "evet" (→ RED). */
  #safe(probe) {
    try { return Boolean(probe()); } catch { return true; }
  }
}
