/**
 * Sır maskeleyici — Bridge'in YAZMA yolundaki tek maskeleme noktası.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR (ölçülmüş, varsayılmamış)
 * ══════════════════════════════════════════════════════════════════════
 * 2026-08-16: bir `grep`, `JWT_SECRET` ve `JWT_REFRESH_SECRET` değerlerini
 * tool çıktısına bastı. O çıktı hiçbir süzgeçten geçmeden
 * `data/conv_history/<session>.json` içine yazıldı. Daha öncesinde de
 * `outputs/logs/root_actions.log` içinde `git remote -v` çıktısındaki GitHub
 * PAT'ı ve `docker exec … env` çıktısındaki `POSTGRES_PASSWORD` açık metin
 * bulunmuştu.
 *
 * Yani redaksiyon UZAKTAN LOG OKUMADA (`features/remote_cc/log_access.py`)
 * çalışıyordu ama YAZMA yolunda hiç yoktu: sır diske giriyor, yalnızca uzak
 * istemciden gizleniyordu. Dosyayı doğrudan okuyan (ya da yedeği eline
 * geçiren) taraf için hiçbir koruma yoktu.
 *
 * Kural: **maskele, sonra yaz.** Ham metin hiçbir aşamada dosyaya girmez.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN AYRI BİR KOPYA (Python'la paylaşılmıyor)
 * ══════════════════════════════════════════════════════════════════════
 * Bridge ayrı bir SÜREÇ ve ayrı bir DİLDİR; `secret_redactor.py`yi
 * çağırabilmesi için her log satırında bir Python süreci doğurması ya da
 * FastAPI'ye HTTP isteği atması gerekirdi. İkincisi ayrıca yanlış olurdu:
 * Bridge'in log yazması, FastAPI'nin ayakta olmasına bağlanmamalı.
 *
 * Kopyaların zamanla ayrışması gerçek risk — bu yüzden desen ADLARI
 * `scripts/tests/test_redactor_parity.py` ile üç dosya arasında teste
 * bağlandı (`secret_redactor.py`, bu dosya, `cc-admin/src/audit/redact.mjs`).
 * Yeni bir sır türü eklerken üçünü birden güncelle; test aksini söyler.
 *
 * Python sürümünden bilinçli fark: telefon maskeleme YOK. Bridge'in yazdığı
 * iki dosyada (`conv_history`, `root_actions.log`) telefon numarası alanı
 * geçmiyor; o maskeleme `store/message_logger.py` tarafında yapılıyor.
 */

import { trimChars } from "./_text.js";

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

/**
 * Sayaç alanları — adı sır sözcüğü içerse de değeri sır DEĞİL.
 * Bridge'de asıl gürültü kaynağı budur: `bridge.log`'daki
 * `"input_tokens":33,"output_tokens":1200` satırları `TOKEN` sözcüğüne
 * takılırdı. Token SAYISI teşhis için değerli, sır değil.
 */
const COUNTER_KEY = /(?:tokens|token_count|_count|_len|_size|_bytes|_ms)$/i;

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
  let name = key;
  const trimmed = key.trimEnd();
  if (trimmed.endsWith(":") || trimmed.endsWith("=")) name = trimmed.slice(0, -1);
  name = trimChars(name, "\"'\\ ").trim();
  return COUNTER_KEY.test(name);
}

/**
 * @param {string} text
 * @returns {[string, number]} maskelenmiş metin + maskeleme sayısı
 */
export function redactCounted(text) {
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
 * Yalnızca maskelenmiş metni döndüren kısayol — yazma yolundaki çağıranların
 * çoğu sayıyı kullanmaz ve her seferinde `[0]` yazmak, unutulduğunda diziyi
 * diske yazma hatasına açık kapı bırakırdı.
 *
 * @param {string} text
 * @returns {string}
 */
export function redact(text) {
  return redactCounted(text)[0];
}
