/**
 * EXEC-ENGINE-OLLAMA-ADDR-1 — yerel motorların Ollama adresi tek kaynaktan.
 *
 * Executor'ın bağlantı yoklaması (`engines/probe_targets.py`, `SettingsUrlTarget`)
 * `OLLAMA_BASE_URL`'i (`settings.ollama_base_url`) okur. Bridge aynı `.env`'i yükler
 * (server.js dotenv, systemd EnvironmentFile, compose env_file); yerel CLI'lerin
 * kendi değişkenleri (aider → `OLLAMA_API_BASE`, OpenCode → `OLLAMA_HOST`) bu yüzden
 * Bridge ortamından ayrıca okunmaz, `OLLAMA_BASE_URL`'den türetilir — yoklanan adres
 * ile CLI'nin konuştuğu adres ayrışamaz.
 *
 * Geçerlilik kuralı yoklamanınkiyle aynıdır: boş / bozuk (ana makine yok, port
 * belirlenemiyor, geçersiz port) → varsayılan.
 */

export const OLLAMA_BASE_URL_ENV = "OLLAMA_BASE_URL";
// Python `config.py` (`ollama_base_url`) ve `builtin.py` (`_OLLAMA_PROBE`) varsayılanıyla aynı (testte).
export const DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434";

const DEFAULT_PORT_SCHEMES = new Set(["http:", "https:"]);

function isUsable(value) {
  let url;
  try {
    url = new URL(value);
  } catch {
    return false;
  }
  return url.hostname !== "" && (url.port !== "" || DEFAULT_PORT_SCHEMES.has(url.protocol));
}

// Sondaki '/'ler döngüyle atılır: `/\/+$/` her başlangıçta geri izler (Sonar S8786).
function stripTrailingSlashes(url) {
  let end = url.length;
  while (end > 0 && url[end - 1] === "/") end -= 1;
  return url.slice(0, end);
}

/**
 * @param {object} sourceEnv  genellikle process.env
 * @returns {string} sondaki '/' atılmış Ollama adresi
 */
export function ollamaBaseUrl(sourceEnv = {}) {
  const raw = typeof sourceEnv[OLLAMA_BASE_URL_ENV] === "string" ? sourceEnv[OLLAMA_BASE_URL_ENV].trim() : "";
  return raw && isUsable(raw) ? stripTrailingSlashes(raw) : DEFAULT_OLLAMA_BASE_URL;
}
