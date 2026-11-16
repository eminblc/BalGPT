/**
 * Doğrusal metin kırpma yardımcıları (Sonar S8786) — cc-admin `src/text.mjs` ile aynı sözleşme.
 *
 * Sonu çapalı tekrarlı desenler (`/\/+$/`, `/^[…]+|[…]+$/g`) eşleşmeyen uzun bir dizide her
 * başlangıç noktasından yeniden tarar (karesel). Bu işlevler tek geçişte çalışır.
 */

/** `text`'in sonundaki ardışık `ch` karakterlerini atar. */
export function trimTrailingChar(text, ch) {
  let end = text.length;
  while (end > 0 && text[end - 1] === ch) end--;
  return text.slice(0, end);
}

/** `text`'in başındaki ve sonundaki, `chars` kümesindeki karakterleri atar. */
export function trimChars(text, chars) {
  let start = 0;
  let end = text.length;
  while (start < end && chars.includes(text[start])) start++;
  while (end > start && chars.includes(text[end - 1])) end--;
  return text.slice(start, end);
}
