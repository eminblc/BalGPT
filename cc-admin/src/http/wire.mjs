/**
 * HTTP tel biçimi (wire) yardımcıları — gövde okuma / yanıt yazma.
 *
 * `app.mjs`ten ayrıldı çünkü artık iki route tablosu var (`app.mjs` çekirdek
 * uçlar, `gate_routes.mjs` kapı uçları) ve ikisi de aynı gövde/yanıt
 * sözleşmesini kullanmak zorunda. Kopyalanmış bir `send()` ikinci bir
 * Content-Type/Length davranışı demek olurdu.
 *
 * Burada iş mantığı YOKTUR: sadece byte'lar.
 */

const MAX_BODY_BYTES = 1_048_576;

/** JSON yanıt (Content-Length dahil — chunked kaçınılır, istemci basit kalır). */
export function send(res, status, body, headers = {}) {
  const payload = JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(payload),
    ...headers,
  });
  res.end(payload);
}

export function sendHtml(res, status, html) {
  res.writeHead(status, { "Content-Type": "text/html; charset=utf-8", "Content-Length": Buffer.byteLength(html) });
  res.end(html);
}

/**
 * Gövdeyi JSON olarak okur. Bozuk JSON → `{}` (istemciye biçim hatası yerine
 * alan doğrulama hatası döndürmek daha yararlı bir teşhis verir).
 * Aşırı büyük gövde → hata (bellek koruması).
 */
export async function readJson(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY_BYTES) throw new Error("İstek gövdesi çok büyük");
    chunks.push(chunk);
  }
  if (!chunks.length) return {};
  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf-8"));
  } catch {
    return {};
  }
}

export function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

export function clamp(value, min, max) {
  if (!Number.isFinite(value)) return min;
  return Math.min(max, Math.max(min, value));
}

/** Bildirim kuyruğu derinliği — `queueLength()` uygulamayan notifier'lar için 0. */
export function notifyQueueDepth(notifier) {
  try {
    return typeof notifier?.queueLength === "function" ? notifier.queueLength() : 0;
  } catch {
    return 0;
  }
}

/**
 * Bildirim kanalı sağlığı (derinlik + son başarılı gönderim).
 *
 * `notify_queue` alanı SAYI olarak kalır ve bu bilgi AYRI alanlarda yayınlanır:
 * mevcut istemciler (rcc, kabul testi, emergency-logs kuralları) o alanı sayı
 * varsayarak yazıldı; nesneye çevirmek onları sessizce bozardı. Ekleme geriye
 * dönük uyumludur, dönüştürme değildi.
 */
export function notifyHealth(notifier) {
  try {
    if (typeof notifier?.health === "function") return notifier.health();
  } catch { /* teşhis alanı — hata akışı bozmasın */ }
  return { queued: notifyQueueDepth(notifier), last_success_at: null, last_error: "", last_error_at: null };
}

/**
 * Depolama ölçümü — ölçüm yoksa (veya patlarsa) `null`.
 * Sağlık/kapı ucu, disk ölçemediği için 500 dönmemeli.
 */
export function storageSnapshot(storage, audit) {
  try {
    return typeof storage?.snapshot === "function" ? storage.snapshot(audit) : null;
  } catch {
    return null;
  }
}

/** Route tanımı — `app.mjs` ve `gate_routes.mjs` ortak kullanır. */
export function route(method, pattern, options, handler) {
  const match = typeof pattern === "string"
    ? (path) => (path === pattern ? {} : null)
    : (path) => { const m = pattern.exec(path); return m ? { ...m.groups } : null; };
  return { method, match, handler, ...options };
}
