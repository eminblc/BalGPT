/**
 * EXEC-ENGINE-PLUGGABLE-001 — Claude Code dışındaki kodlama motorlarının taban sınıfı.
 *
 * Bir motor = insansız çalıştırılabilen bir kodlama CLI'si (codex, gemini,
 * cursor-agent, agy, aider, opencode …). Motor yalnızca ŞUNLARI bilir:
 *   - hangi ikili çalışır ve argv nasıl kurulur (`buildArgs`),
 *   - istem argv'den mi stdin'den mi gider (`promptVia`),
 *   - model / effort CLI bayraklarına nasıl eşlenir,
 *   - çıktıdan yanıt + kullanım nasıl okunur (`parseOutput`),
 *   - hata metni hangi `FailureKind`'a düşer (`classifyFailure`),
 *   - ortamından hangi değişkenleri görmesi gerekir (`envKeys` / `envPrefixes`),
 *   - hangi değişkenleri Bridge ortamındaki başka bir kaynaktan türetir (`derivedEnv`).
 *
 * Süreç doğurma, süre sınırı, sinyal yükseltmesi ve sonuç sözleşmesi motorun
 * işi DEĞİLDİR — `engine_runner.js` (SRP). Yeni motor = bu sınıftan türeyen
 * yeni dosya + `registry.js`'e tek satır (OCP); Bridge ve executor değişmez.
 *
 * Claude Code bu kayıtta yoktur: o, `/query` + `runClaude` yolunda (oturum,
 * izin kancası, akış JSON'u) bugünkü gibi koşar — varsayılan davranış bit bit
 * aynı kalsın diye.
 */

import { COMMON_FAILURE_PATTERNS, classifyFailureText } from "./failure_kinds.js";

// Model kimliği: argv'ye gidecek tek eleman. Kabuk yok (spawn argv) ama `-` ile
// başlayan bir değer bayrak sanılabilir; boşluk/kontrol karakteri de reddedilir.
// `[]=,` cursor-agent'ın parametreli model sözdizimi, `:/` ollama adları için.
const SAFE_MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9_\-.:/[\]=,]{0,95}$/;

export class CliEngine {
  /**
   * @param {object}   spec
   * @param {string}   spec.id               kayıt anahtarı (Python kataloğuyla aynı)
   * @param {string}   spec.binary           PATH'te aranan ikili adı
   * @param {"stdin"|"argv"} [spec.promptVia] istem nereden gider (varsayılan stdin)
   * @param {string[]} [spec.envKeys]        beyaz listeye eklenecek tam adlar (kimlik vb.)
   * @param {string[]} [spec.envPrefixes]    beyaz listeye eklenecek önekler
   * @param {Object<string, Function>} [spec.derivedEnv] ad → (kaynakOrtam) → değer; beyaz
   *        listedeki aynı adlı değerin yerine geçer (ör. Ollama adresi, EXEC-ENGINE-OLLAMA-ADDR-1)
   * @param {{kind: string, re: RegExp}[]} [spec.failurePatterns] motora özgü kalıplar
   * @param {boolean}  [spec.experimental]   ölçülmemiş / iskelet motor
   */
  constructor({ id, binary, promptVia = "stdin", envKeys = [], envPrefixes = [], derivedEnv = {}, failurePatterns = [], experimental = false }) {
    if (new.target === CliEngine) throw new TypeError("CliEngine soyut — alt sınıf kullan");
    this.id = id;
    this.binary = binary;
    this.promptVia = promptVia;
    this.envKeys = Object.freeze([...envKeys]);
    this.envPrefixes = Object.freeze([...envPrefixes]);
    this.derivedEnv = Object.freeze({ ...derivedEnv });
    this.experimental = experimental;
    this._patterns = Object.freeze([...failurePatterns, ...COMMON_FAILURE_PATTERNS]);
  }

  /** Güvenli model kimliği ya da "" (CLI'nin kendi varsayılanı). */
  static safeModel(model) {
    const value = String(model || "").trim();
    return SAFE_MODEL_RE.test(value) ? value : "";
  }

  /**
   * CLI argümanları (ikili adı hariç).
   * @param {{prompt: string, model: string, effort: string, cwd: string}} _ctx
   * @returns {string[]}
   */
  buildArgs(_ctx) {
    throw new Error(`${this.id}: buildArgs uygulanmadı`);
  }

  /** stdin'e yazılacak metin; istem argv'den gidiyorsa null. */
  stdinFor(prompt) {
    return this.promptVia === "stdin" ? prompt : null;
  }

  /**
   * CLI çıktısını sözleşmeye çevirir. Varsayılan: düz metin stdout = yanıt.
   * @returns {{answer: string, usage: object|null, modelId: string|null, error: string}}
   */
  parseOutput({ stdout }) {
    return { answer: String(stdout || "").trim(), usage: null, modelId: null, error: "" };
  }

  /** Hata metnini `FailureKind`'a indirger (eşleşme yoksa null). */
  classifyFailure(text) {
    return classifyFailureText(text, this._patterns);
  }
}
