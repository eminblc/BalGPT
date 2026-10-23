/**
 * Google Gemini CLI (`gemini`) — insansız kip.
 *
 * Doğrulama durumu: bu makinede kurulu değildi; bayraklar belgelenmiş
 * sözleşmeden (docs/guides/coding-engines.md → "doğrulanmadı").
 *   gemini --output-format json --yolo [-m <model>] -p "<kısa yönerge>"   (görev stdin'de)
 * Gemini CLI stdin'e borulanan metni `-p` isteminin önüne ekler; görev metni
 * argv'ye girmez (Linux tek argv sınırı 128 KB). `--yolo` tüm araç onaylarını
 * kendiliğinden verir (Claude Code'daki `bypassPermissions` karşılığı).
 *
 * `--output-format json` tek nesne: `response` → yanıt, `stats.models.<ad>.tokens`
 * → kullanım, `error.message` → hata. Effort bayrağı yok (düşünme bütçesi
 * yalnız ayar dosyasından) — effort sessizce yok sayılır.
 */

import { CliEngine } from "./cli_engine.js";

// Görev stdin'de; `-p` yalnız onu çalıştırmasını söyler.
const STDIN_INSTRUCTION = "Standart girdideki görevi eksiksiz uygula.";

export class GeminiEngine extends CliEngine {
  constructor() {
    super({
      id: "gemini",
      binary: "gemini",
      promptVia: "stdin",
      envKeys: [
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_APPLICATION_CREDENTIALS",
      ],
    });
  }

  buildArgs({ model }) {
    const args = ["--output-format", "json", "--yolo"];
    const safe = CliEngine.safeModel(model);
    if (safe) args.push("-m", safe);
    args.push("-p", STDIN_INSTRUCTION);
    return args;
  }

  parseOutput({ stdout }) {
    let doc;
    try { doc = JSON.parse(String(stdout || "").trim()); } catch { return super.parseOutput({ stdout }); }
    if (!doc || typeof doc !== "object") return super.parseOutput({ stdout });
    let modelId = null;
    const usage = { input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0 };
    for (const [name, stats] of Object.entries(doc.stats?.models || {})) {
      modelId = modelId || name;
      const tokens = stats?.tokens || {};
      usage.input_tokens += tokens.prompt || 0;
      usage.output_tokens += tokens.candidates || 0;
      usage.cache_read_input_tokens += tokens.cached || 0;
    }
    return {
      answer: String(doc.response || "").trim(),
      usage: usage.input_tokens > 0 ? usage : null,
      modelId,
      error: doc.error ? String(doc.error.message || doc.error.type || "error") : "",
    };
  }
}
