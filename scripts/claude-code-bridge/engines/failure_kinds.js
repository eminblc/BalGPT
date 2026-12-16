/**
 * EXEC-ENGINE-PLUGGABLE-001 — kodlama motoru hatalarının ortak sözlüğü (SRP).
 *
 * Claude Code dışındaki CLI'lerin (codex, gemini, cursor-agent, agy …) her biri
 * kota / kimlik / ağ hatasını kendi diliyle söyler. Bridge bu metni tek bir
 * `engine_error` türüne indirger; Python tarafındaki executor türü bugünkü
 * AUDIT-004 semantiğine eşler (kota → limit_hit, kimlik → koşu hatası, ağ →
 * geçici altyapı hatası; hiçbiri madde sayacına yazılmaz).
 *
 * Sıra önemlidir: ilk eşleşen tür kazanır. Kimlik kotadan önce bakılır —
 * "401 … rate limit" gibi karışık bir metinde bozuk kimlik düzelmeden kota
 * beklemek boşuna olurdu.
 */

export const FailureKind = Object.freeze({
  QUOTA: "quota",                 // kullanım / kota / hız sınırı
  AUTH: "auth",                   // kimlik yok, süresi dolmuş, oturum açılmamış
  NETWORK: "network",             // sağlayıcıya ulaşılamadı, 5xx, geçici servis hatası
  MODEL_UNAVAILABLE: "model_unavailable", // CLI seçilen modeli veya eforu reddetti
  NOT_INSTALLED: "not_installed", // CLI PATH'te yok / çalıştırılamıyor
  TIMEOUT: "timeout",             // Bridge'in madde süresi doldu
  CLI_ERROR: "cli_error",         // sıfır olmayan çıkış, nedeni ayırt edilemedi
  EMPTY: "empty",                 // CLI başarıyla çıktı ama yanıt boş
});

// Motorlar arası ortak kalıplar. Motora özgü kalıplar (`CliEngine.failurePatterns`)
// bunların ÖNÜNE eklenir.
export const COMMON_FAILURE_PATTERNS = Object.freeze([
  {
    kind: FailureKind.AUTH,
    re: /\b40[13]\b|unauthori[sz]ed|forbidden|invalid[ _-]?api[ _-]?key|api key (?:is )?(?:missing|not (?:set|valid|found))|not logged in|please (?:run )?[`'"]?\S*\s?login|authentication (?:failed|required|error)|oauth token|missing credentials|no credentials|login required|sign in to continue/i,
  },
  {
    kind: FailureKind.QUOTA,
    re: /usage limit|rate[ _-]?limit|quota (?:exceeded|reached)|individual quota|insufficient_quota|resource[_ ]exhausted|\b429\b|too many requests|credit balance|out of (?:extra )?usage|hit your (?:[\w-]+ )?limit|limit reached|you'?(?:ve| have) reached your|limit will reset/i,
  },
  {
    kind: FailureKind.NETWORK,
    re: /ENOTFOUND|ECONNREFUSED|ECONNRESET|ETIMEDOUT|EAI_AGAIN|getaddrinfo|network (?:error|is unreachable)|socket hang up|fetch failed|connection (?:refused|reset|error|closed)|stream disconnected|service unavailable|\bUNAVAILABLE\b|\b50[234]\b|overloaded/i,
  },
]);

/**
 * Metni sırayla kalıplara karşı dener; ilk eşleşen türü, yoksa null döndürür.
 *
 * @param {string} text
 * @param {{kind: string, re: RegExp}[]} patterns
 * @returns {string|null}
 */
export function classifyFailureText(text, patterns = COMMON_FAILURE_PATTERNS) {
  const subject = String(text || "");
  if (!subject) return null;
  for (const { kind, re } of patterns) {
    if (re.test(subject)) return kind;
  }
  return null;
}
