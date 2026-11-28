/**
 * Sır maskeleyici — `scripts/backend/features/remote_cc/log_access.py::LogRedactor`
 * deseninin JS'e taşınmış hâli (owner'in şartı: aynı redaksiyon desenini yeniden kullan).
 *
 * NEDEN ZORUNLU: cc_admin'in audit kaydı, hook'tan geçen HER tool çağrısını
 * ham komut metniyle birlikte yazar. 99-root tarafında ölçülmüş gerçek olay
 * (bkz. o Python modülünün docstring'i): `root_actions.log`'da `git remote -v`
 * çıktısındaki GitHub PAT'ı, `docker exec … env` çıktısındaki
 * `POSTGRES_PASSWORD`, PTY denetimindeki `MINIO_ROOT_PASSWORD` açık metin
 * duruyordu. cc_admin root yetkiyle çalıştığı için onun audit'i daha da
 * zengin bir sır kaynağı olurdu.
 *
 * **Sıra kritik: maskeleme YAZMADAN ÖNCE çalışır.** Ham satır hiçbir zaman
 * diske düşmez — Python tarafındaki "maskele, sonra süz" kuralının buradaki
 * karşılığı budur (`audit_log.mjs` yalnızca maskelenmiş nesneyi alır).
 *
 * Python sürümünden bilinçli farklar:
 *   • Telefon maskeleme YOK — cc_admin kanalında telefon numarası geçmiyor.
 *   • Sayaç muafiyeti (`output_tokens: 1200`) KORUNDU, aynı gerekçeyle.
 */

import { trimChars } from "../text.mjs";

const MASK = "<redacted>";

const SAFE_VALUES = new Set([
  "true", "false", "null", "none", "nil", "0", "1", "-", "''", '""',
  "<redacted>", "***", "yes", "no", "on", "off", "enabled", "disabled",
]);

/**
 * Sabit önekli kimlik bilgileri — en yüksek güven, doğrudan tam eşleşme.
 * Hepsi sınırlı yineleme kullanır (iç içe niceleyici yok) → ReDoS riski yok.
 */
const PREFIXED_PATTERNS = [
  ["anthropic_key", /sk-ant-[A-Za-z0-9_-]{8,250}/g],
  ["openai_key", /\bsk-(?:proj-)?[A-Za-z0-9]{20,250}/g],
  ["github_pat", /\bgithub_pat_[A-Za-z0-9_]{20,250}/g],
  ["github_token", /\bgh[pousr]_[A-Za-z0-9]{20,250}/g],
  ["aws_key", /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g],
  ["slack_token", /\bxox[baprs]-[A-Za-z0-9-]{10,250}/g],
  ["google_key", /\bAIza[A-Za-z0-9_-]{35}/g],
  ["jwt", /\beyJ[A-Za-z0-9_-]{6,600}\.[A-Za-z0-9_-]{6,600}\.[A-Za-z0-9_-]{4,600}/g],
  ["private_key", /-----BEGIN[A-Z ]{0,40}PRIVATE KEY-----/g],
  // Telegram bot token: `\b` YOK — URL'ye `.../bot<id>:<sır>/...` gömülü gelir.
  ["telegram_token", /(?<!\d)\d{6,}:[A-Za-z0-9_-]{30,250}/g],  // (?<!\d): rakam dizisinin içinden başlama → doğrusal (S8786)
  ["bearer", /\bBearer\s+[A-Za-z0-9._~+/=-]{12,600}/gi],
];

/** `scheme://kullanıcı:PAROLA@host` — yalnızca parola kısmı maskelenir. */
const URL_CREDENTIALS = /\b([a-z][a-z0-9+.-]{1,15}:\/\/[^\s:/@]{1,64}:)([^\s@/]{1,256})(@)/gi;

const SECRET_KEY_WORDS =
  "TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|" +
  "API[-_]?KEY|APIKEY|ACCESS[-_]?KEY|PRIVATE[-_]?KEY|SIGNING[-_]?KEY|" +
  "SESSION[-_]?KEY|AUTHORIZATION|AUTH[-_]TOKEN|PWD|PSSWRD|ENCRYPTION[-_]?KEY|_HASH";

/** Genel `anahtar = değer` / `"anahtar": "değer"` biçimi. */
const ASSIGNED_SECRET = new RegExp(
  `([A-Za-z0-9_.\\[\\]-]{0,64}(?:${SECRET_KEY_WORDS})[A-Za-z0-9_.-]{0,32}` +
  `\\\\?["']?\\s*[:=]\\s*\\\\?["']?)` +
  `([^\\s"',;)}\\]\\\\]{4,512})`,
  "gi",
);

/** Sayaç alanları — adı sır sözcüğü içerse de değeri sır DEĞİL. */
const COUNTER_KEY = /(?:tokens|token_count|_count|_len|_size|_bytes|_ms)$/i;

/** Nesne ANAHTARI sır adı mı? (`redactValue`'nun yapılandırılmış veri kuralı) */
const SECRET_FIELD_NAME = new RegExp(`^[A-Za-z0-9_.\\[\\]-]{0,64}(?:${SECRET_KEY_WORDS})[A-Za-z0-9_.-]{0,32}$`, "i");

export class SecretRedactor {
  /**
   * @param {string} text
   * @returns {[string, number]} maskelenmiş metin + maskeleme sayısı
   */
  redact(text) {
    if (!text || typeof text !== "string") return [text ?? "", 0];

    let out = text;
    let count = 0;

    for (const [, pattern] of PREFIXED_PATTERNS) {
      out = out.replace(pattern, () => { count++; return MASK; });
    }

    out = out.replace(URL_CREDENTIALS, (_m, pre, _pw, post) => { count++; return `${pre}${MASK}${post}`; });

    out = out.replace(ASSIGNED_SECRET, (whole, key, value) => {
      if (isSafeValue(value) || isCounterField(key, value)) return whole;
      count++;
      return `${key}${MASK}`;
    });

    return [out, count];
  }

  /**
   * Nesnenin tüm string alanlarını (iç içe dahil) maskeler.
   * Audit yazıcısı JSON nesnesi yazdığı için asıl kullanılan giriş noktası budur.
   */
  redactValue(value, depth = 0) {
    if (depth > 8) return ["…", 0];
    if (typeof value === "string") return this.redact(value);
    if (Array.isArray(value)) {
      let total = 0;
      const arr = value.map((v) => { const [r, n] = this.redactValue(v, depth + 1); total += n; return r; });
      return [arr, total];
    }
    if (value && typeof value === "object") {
      let total = 0;
      const obj = {};
      for (const [k, v] of Object.entries(value)) {
        // Sır ADI taşıyan alanın DEĞERİ tamamen maskelenir. Metin
        // kuralları (`ASSIGNED_SECRET`) anahtar ve değeri aynı dizede arar;
        // yapılandırılmış nesnede ikisi ayrı düğümdür ve o kural hiç
        // tetiklenmezdi — `{"api_key": "gizli"}` maskesiz geçerdi.
        if (typeof v === "string" && v && SECRET_FIELD_NAME.test(k) && !isSafeValue(v) && !isCounterField(k, v)) {
          obj[k] = MASK;
          total += 1;
          continue;
        }
        const [r, n] = this.redactValue(v, depth + 1);
        obj[k] = r;
        total += n;
      }
      return [obj, total];
    }
    return [value, 0];
  }
}

function isSafeValue(value) {
  const stripped = String(value).trim().replace(/^["']|["']$/g, "");
  if (!stripped) return true;
  if (stripped.startsWith("$")) return true;                       // $CF_SECRET — referans
  if (SAFE_VALUES.has(stripped.toLowerCase())) return true;
  if (stripped.startsWith("<") && stripped.endsWith(">")) return true;
  return false;
}

function isCounterField(key, value) {
  const v = String(value).trim().replace(/^["']|["']$/g, "");
  if (!/^\d+$/.test(v)) return false;
  let name = key.trimEnd();
  if (name.endsWith(":") || name.endsWith("=")) name = name.slice(0, -1);
  name = trimChars(name.trimEnd(), "\"'\\ ");
  return COUNTER_KEY.test(name);
}

export const DEFAULT_REDACTOR = new SecretRedactor();
