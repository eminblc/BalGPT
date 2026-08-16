/**
 * Denetim izinin İKİNCİ, BAĞIMSIZ kopyası — systemd journal'ı.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR: "denetim izi, denetlenen tarafından yazılabilir" kusuru
 * ══════════════════════════════════════════════════════════════════════
 * `audit.jsonl` `/var/log/cc-admin` altındadır ve o dizin `ccadmin`e aittir
 * (rotasyon `rename` yapabilmek için dizinde yazma hakkı ŞART). Yani denetim
 * kaydını, denetlenen ajanın ta kendisi silebilir/değiştirebilir. Root
 * yetkili ve guardrail'siz bir kanalda bu, izin en kritik anında (ajan ya da
 * kanalı ele geçiren biri iz siliyorken) yok olması demektir.
 *
 * Değerlendirilen üç seçenek ve neden BU seçildi:
 *
 *   (a) Log dizinini root:ccadmin + 0730 yapmak — dizinde yazma hakkı
 *       silme hakkını da verir (POSIX'te silme, DOSYANIN değil DİZİNİN
 *       yazma iznidir). Sticky bit (+t) de kurtarmaz: dosyayı zaten ccadmin
 *       oluşturduğu için sahibi odur ve kendi dosyasını silebilir.
 *       → Sorunu çözmüyor, yalnızca gizliyor.
 *
 *   (b) `chattr +a` (append-only) — silmeyi/değiştirmeyi gerçekten
 *       imkânsızlaştırır AMA `rename` da başarısız olur; rotasyonun tamamını
 *       copytruncate'e çevirmek gerekirdi. Copytruncate ise kopyalama ile
 *       truncate arasında yazılan satırları KAYBEDER — denetim kaydında
 *       kabul edilemez. Ayrıca `+a` bayrağı root'la konur ve ajan root
 *       olabildiği için `chattr -a` ile geri alabilir: koruma değil,
 *       yavaşlatıcı.
 *
 *   (c) SEÇİLEN — her satırı AYNI ANDA systemd journal'a da yazmak.
 *       journald'ın veri deposuna (`/var/log/journal`) ccadmin yazamaz;
 *       yazan tek şey journald'ın kendisidir ve ona ancak root olarak
 *       `systemctl stop systemd-journald` denerek dokunulabilir — o da
 *       kilitlenme kalıplarıyla BLOCK. İki iz birbirinden bağımsız olduğu
 *       için "dosya silinmiş ama journal'da duruyor" karşılaştırması tek
 *       başına manipülasyon kanıtıdır.
 *
 * Dürüstlük notu: (c) birincil dosyayı DEĞİŞMEZ yapmaz. Yaptığı şey
 * değişikliği TESPİT EDİLEBİLİR kılmaktır — silinen satır ikinci izde
 * durur. Bu kanal için doğru takas: yazmayı asla bekletmeyen, kurulum adımı
 * gerektirmeyen ve ajanın erişemediği bir depoya düşen bir iz.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN `spawnSync`, NEDEN SOKET DEĞİL
 * ══════════════════════════════════════════════════════════════════════
 * Node çekirdeğinde unix DATAGRAM soketi yoktur (`dgram` yalnız udp4/udp6),
 * dolayısıyla `/dev/log`a doğrudan yazılamaz. `/run/systemd/journal/stdout`
 * bir STREAM soketidir ve `net` ile erişilebilir — ama asenkrondur:
 * `hooks/pre_tool_use.mjs` kararını verip `process.exit()` çağırdığı için
 * kuyruğa alınmış son satır DİSKE HİÇ ULAŞMAZDAN kaybolurdu. Tam olarak
 * kaybını göze alamayacağımız satır da odur (engellenen tool çağrısı).
 * `spawnSync` yavaştır (~5 ms) ama satırın yazıldığını garanti eder;
 * kanalın hız sınırı zaten dakikada 60 istektir.
 *
 * MUTLAK YOL ZORUNLU: yazıcı `PATH`ten çözülseydi, denetlenen ajan (root
 * yetkili) kendi `PATH`ine sahte bir `systemd-cat` koyup ikinci izi sessizce
 * yutabilirdi. Mutlak yol bu kaçışı kapatır.
 */

import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";

/**
 * journald `LineMax` varsayılanı 48 KB'dır; üstü sessizce bölünür/atılır.
 * 32 KB sınırı hem altında kalır hem de tek bir `Write` çağrısının şişmiş
 * `content` alanının ikinci izi boğmasını engeller.
 */
const MAX_LINE_BYTES = 32 * 1024;

/** Sırayla denenir; ilk MEVCUT olan kullanılır. Bkz. "MUTLAK YOL ZORUNLU". */
const DEFAULT_WRITERS = [
  { file: "/usr/bin/systemd-cat", args: (tag, pri) => ["-t", tag, "-p", pri] },
  { file: "/bin/systemd-cat", args: (tag, pri) => ["-t", tag, "-p", pri] },
  { file: "/usr/bin/logger", args: (tag, pri) => ["-t", tag, "-p", `authpriv.${pri}`, "--"] },
  { file: "/bin/logger", args: (tag, pri) => ["-t", tag, "-p", `authpriv.${pri}`, "--"] },
];

export class JournalMirror {
  /**
   * @param {object} [opts]
   * @param {string} [opts.tag]        `journalctl -t <tag>` ile aranır
   * @param {string} [opts.priority]   syslog önceliği (`notice`)
   * @param {number} [opts.timeoutMs]  journald asılırsa buradan çıkılır
   * @param {Array}  [opts.writers]    test için enjekte edilir (DIP)
   * @param {Function} [opts.spawn]    `spawnSync` cephesi
   * @param {Function} [opts.exists]   `existsSync` cephesi
   */
  constructor({
    tag = "cc-admin-audit",
    priority = "notice",
    timeoutMs = 2000,
    writers = DEFAULT_WRITERS,
    spawn = spawnSync,
    exists = existsSync,
  } = {}) {
    this._tag = tag;
    this._priority = priority;
    this._timeoutMs = timeoutMs;
    this._writers = writers;
    this._spawn = spawn;
    this._exists = exists;
    this._writer = null;
    this._resolved = false;
    this._error = null;
    this._written = 0;
  }

  get tag() {
    return this._tag;
  }

  /** Kullanılabilir bir yazıcı bulundu mu (ilk `write` ile kesinleşir). */
  get available() {
    return this.#resolve() !== null;
  }

  /** Son hata (düzeldiyse `null`) — sağlık uçları bunu yayınlar. */
  get lastError() {
    return this._error;
  }

  /** Bu süreçte kaç satır aynalandı (teşhis). */
  get writeCount() {
    return this._written;
  }

  /**
   * Tek bir satırı journal'a yazar. ASLA fırlatmaz.
   *
   * @param {string} line
   * @returns {{written: boolean, error: string|null}}
   */
  write(line) {
    const writer = this.#resolve();
    if (!writer) return { written: false, error: this._error };

    let result;
    try {
      result = this._spawn(writer.file, writer.args(this._tag, this._priority), {
        input: `${truncate(line)}\n`,
        timeout: this._timeoutMs,
        encoding: "utf-8",
      });
    } catch (err) {
      return this.#fail(`journal aynası yazamadı (${writer.file}): ${err.message}`);
    }

    if (result?.error) return this.#fail(`journal aynası yazamadı (${writer.file}): ${result.error.message}`);
    if (result?.signal) return this.#fail(`journal aynası ${writer.file} sinyalle sonlandı: ${result.signal}`);
    if (result?.status !== 0) return this.#fail(`journal aynası ${writer.file} çıkış kodu ${result?.status}`);

    this._error = null;
    this._written++;
    return { written: true, error: null };
  }

  #fail(message) {
    this._error = message;
    return { written: false, error: message };
  }

  /** Yazıcı çözümlemesi bir kez yapılır; süreç ömrü boyunca değişmez. */
  #resolve() {
    if (this._resolved) return this._writer;
    this._resolved = true;
    for (const writer of this._writers) {
      if (this._exists(writer.file)) {
        this._writer = writer;
        return this._writer;
      }
    }
    this._error = `journal aynası devre dışı: yazıcı bulunamadı (${this._writers.map((w) => w.file).join(", ")})`;
    return null;
  }
}

/** Ayna istenmediğinde (testler, systemd'siz ortamlar) kullanılan boş uygulama. */
export class NullJournalMirror {
  get tag() { return ""; }
  get available() { return false; }
  get lastError() { return null; }
  get writeCount() { return 0; }
  write() { return { written: false, error: null }; }
}

function truncate(line) {
  const text = String(line ?? "");
  if (Buffer.byteLength(text, "utf-8") <= MAX_LINE_BYTES) return text;
  // Bayt sınırı — çok baytlı karakterin ortasından kesmemek için Buffer üzerinden.
  const cut = Buffer.from(text, "utf-8").subarray(0, MAX_LINE_BYTES).toString("utf-8");
  return `${cut}…[ayna-kısaltıldı]`;
}
