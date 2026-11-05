/**
 * BUG-BR-4 — Bridge genelinde global CLI eşzamanlılık tavanı (SRP).
 *
 * ## Kapatılan delik
 *
 * `POST /query` her çağrıda bir Claude Code CLI süreci doğuruyordu ve bunun
 * BRIDGE TARAFINDA ÜST SINIRI YOKTU. Tavan yalnızca çağıranların kendi
 * semaphore'larındaydı ve bunlar birbirinden habersizdir:
 *
 *   - `features/remote_cc/concurrency.py` → `/chat` için 2 (+8 kuyruk)
 *   - `features/scan_pipeline/scanner_agent.py` → chunk başına 3
 *   - `features/backlog_executor/runner.py` → `parallel` (UI'da 1–3, metinle serbest)
 *   - WhatsApp/Telegram `main` oturumu → 1
 *
 * Dahası `features/remote_cc/concurrency.py` docstring'i, Bridge'deki bu global
 * tavanı "her iki yolu da kapsayan ikinci ve bağımsız bir kapak" olarak
 * ANLATIYORDU — yani Python tarafı, var olmayan bir savunma hattına güveniyordu.
 * Ölçülen risk oradaki ile aynı: ~80 eşzamanlı CLI süreci kullanılabilir RAM'i
 * tüketiyor; OOM killer'ın ilk kurbanları `personal-agent` ve Bridge — yani
 * `/restart` zincirinin ta kendisi, owner'in makineye tek erişim yolu.
 *
 * ## Model: kuyruk, 429 değil (bir yere kadar)
 *
 * Python istemcileri (`routers/_bridge_client.py`) `raise_for_status()`
 * kullanır: 429 dönmek geçici bir doygunluğu kullanıcıya görünen bir hataya
 * (ya da `failed` işaretlenmiş bir backlog item'ına) çevirirdi. Bu yüzden tavan
 * dolduğunda doğru davranış isteği reddetmek değil, SIRAYA ALMAKTIR — çağıran
 * tarafta hiçbir değişiklik gerekmez, istek sadece biraz geç başlar.
 *
 * Kuyruk da sınırsız olamaz; ama sınırı, meşru bir yükün ASLA dokunmayacağı
 * kadar yüksek tutulur. Kuyruk da dolduysa artık geçici bir tepe değil, gerçek bir
 * kontrolsüz çoğalma vardır: orada 429 + `Retry-After` doğru yanıttır.
 *
 * Yuva devri (`release()` → sıradaki `acquire()`) doğrudan yapılır: `_running`
 * hiç düşmez, böylece uyanan istekler arasında yarış (thundering herd) oluşmaz.
 */

// Meşru en kötü hal: executor HARD_CAP 10 slot + 1 birleştirme ajanı (EXEC-MERGE-WORKER-1) + /chat 2 +
// main 1 = 14. Tavan bundan küçükse birleştirme ajanı ya da owner'in sorgusu saatlik bir maddenin
// bitmesini FIFO kuyrukta bekler. Sayaç yalnız gerçek talebi sınırlar; normal yükü artırmaz.
const DEFAULT_MAX_CONCURRENT = 14;
const DEFAULT_MAX_QUEUED     = 32;  // buraya kadar dolduysa artık kontrolsüz çoğalma vardır

/** Pozitif tamsayıya indirger; geçersiz/eksik değerde `fallback` döner. */
function toPositiveInt(value, fallback) {
  const n = Number.parseInt(value, 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

export class CliConcurrencyGate {
  /**
   * @param {object}  [opts]
   * @param {number}  [opts.maxConcurrent] Aynı anda doğabilecek CLI süreci sayısı.
   * @param {number}  [opts.maxQueued]     Çalışanların ÜSTÜNE sıraya alınabilecek istek sayısı.
   */
  constructor({ maxConcurrent, maxQueued } = {}) {
    this._maxConcurrent = toPositiveInt(maxConcurrent, DEFAULT_MAX_CONCURRENT);
    // 0 geçerli bir değerdir (hiç kuyruk yok → tavan dolunca doğrudan 429).
    const queued = Number.parseInt(maxQueued, 10);
    this._maxQueued = Number.isFinite(queued) && queued >= 0 ? queued : DEFAULT_MAX_QUEUED;
    this._running = 0;
    this._waiters = [];   // FIFO — bekleyen acquire()'ların resolve fonksiyonları
  }

  get maxConcurrent() { return this._maxConcurrent; }
  get maxQueued()     { return this._maxQueued; }
  get running()       { return this._running; }
  get queued()        { return this._waiters.length; }

  /**
   * Bir spawn yuvası ister.
   *   - Boş yuva varsa → anında `true`.
   *   - Kuyruk doluysa → `false`; HİÇBİR sayaç değişmez, `release()` çağrılmamalıdır.
   *   - Aksi halde     → sıraya girer, yuva boşalınca `true` ile çözülür.
   * @returns {Promise<boolean>}
   */
  acquire() {
    if (this._running < this._maxConcurrent) {
      this._running += 1;
      return Promise.resolve(true);
    }
    if (this._waiters.length >= this._maxQueued) return Promise.resolve(false);
    return new Promise((resolve) => this._waiters.push(resolve));
  }

  /**
   * Yuvayı bırakır. Sırada bekleyen varsa yuva DOĞRUDAN ona devredilir
   * (`_running` sabit kalır); yoksa çalışan sayacı düşer.
   * `acquire()` `false` döndüyse çağrılmamalıdır.
   */
  release() {
    const next = this._waiters.shift();
    if (next) {
      next(true);
      return;
    }
    this._running = Math.max(0, this._running - 1);
  }

  /** `/status` ve `/health` için gözlemlenebilirlik özeti. */
  stats() {
    return {
      running: this._running,
      queued: this._waiters.length,
      max_concurrent: this._maxConcurrent,
      max_queued: this._maxQueued,
    };
  }
}

export const GATE_DEFAULTS = Object.freeze({
  maxConcurrent: DEFAULT_MAX_CONCURRENT,
  maxQueued: DEFAULT_MAX_QUEUED,
});
