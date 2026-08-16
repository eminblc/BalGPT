/**
 * Kuyruğa yazılan bildirimlerdeki onay JETONUNU maskeler (SRP: tek dönüşüm).
 *
 * ══════════════════════════════════════════════════════════════════════
 * SORUN
 * ══════════════════════════════════════════════════════════════════════
 * `notify_queue.jsonl` `ccadmin` kullanıcısına ait bir dosyadır ve ajan da
 * `ccadmin` olarak çalışır — yani ajan, gönderilememiş BLOCK bildirimini,
 * dolayısıyla kendisine verilmemesi gereken İKİNCİ onay jetonunu diskten
 * okuyabilir. Bugün sömürülebilir değil (jetonu kullanmak Cloudflare Access'i
 * geçmeyi gerektirir; localhost'tan `/confirm` çağrılamaz) ama savunmayı tek
 * katmana bırakmak, o tek katman değiştiğinde sessizce açığa dönüşür.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN MASKELEMEK BİR KAYIP DEĞİL
 * ══════════════════════════════════════════════════════════════════════
 * Kuyruk yalnızca GÖNDERİLEMEYEN mesajı tutar ve bir SONRAKİ başarılı
 * gönderimde boşaltılır. Onay jetonunun ömrü 300 saniyedir. Kuyruktan çıkan
 * bir jeton, tanımı gereği "gönderilemedikten sonra" iletilir; o an neredeyse
 * her zaman süresi çoktan dolmuştur ve zaten çalışmaz. Yani maskeleme,
 * pratikte işe yaramaz bir veriyi diskten kaldırır.
 *
 * Mesajın KENDİSİ kuyrukta kalır — owner gecikmeli de olsa "şu komut için onay
 * istenmişti, o an ulaşamadım" bilgisini görür. Kaybolan yalnızca tıklanabilir
 * bağlantıdır ve yerine ne olduğu açıkça yazılır.
 */

const MASK = "<jeton-maskelendi>";

/**
 * `https://…/confirm/<jeton>` ve `…/confirm/<jeton>/approve|reject`
 * biçimlerindeki jetonu maskeler. Jeton `body.signature` biçimindedir
 * (base64url + nokta), bu yüzden karakter sınıfı `[\w.-]`.
 *
 * Sınırlı yineleme kullanılır (iç içe niceleyici yok) → ReDoS riski yok.
 *
 * @param {string} text
 * @returns {[string, number]} maskelenmiş metin + maskeleme sayısı
 */
export function maskApprovalLinks(text) {
  if (!text || typeof text !== "string") return [text ?? "", 0];
  let count = 0;
  const out = text.replace(
    /(\/confirm\/)([\w.-]{16,4096})/g,
    (_m, prefix) => { count++; return `${prefix}${MASK}`; },
  );
  return [out, count];
}

export const QUEUE_MASK_NOTE =
  "\n(Bu mesaj bildirim kuyruğundan geldi; onay bağlantısındaki jeton diske " +
  "yazılmadan maskelendi ve süresi zaten dolmuştur. Onay gerekiyorsa ajan " +
  "aynı komutu tekrar denesin — yeni bir tur başlar.)";
