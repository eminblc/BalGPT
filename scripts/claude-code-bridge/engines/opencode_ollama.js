/**
 * DENEYSEL — yerel motor: OpenCode + Ollama.
 *
 * Yerel ajan çatısı seçimi (aider mi OpenCode mu) henüz ölçülmedi; bu kayıt
 * iskelettir. Doğrulama durumu: kurulu değildi, bayraklar belgelerden
 * ("doğrulanmadı"): `opencode run [--model ollama/<model>] <istem>`. Ollama
 * sağlayıcısı OpenCode'un kendi yapılandırma dosyasında tanımlı olmalıdır.
 */

import { CliEngine } from "./cli_engine.js";
import { ollamaBaseUrl } from "./ollama_address.js";

export class OpenCodeOllamaEngine extends CliEngine {
  constructor() {
    super({
      id: "opencode-ollama",
      binary: "opencode",
      promptVia: "argv",
      envKeys: ["OPENCODE_CONFIG"],
      // Adres executor yoklamasıyla aynı kaynaktan: OLLAMA_BASE_URL (EXEC-ENGINE-OLLAMA-ADDR-1).
      derivedEnv: { OLLAMA_HOST: ollamaBaseUrl },
      experimental: true,
    });
  }

  buildArgs({ prompt, model }) {
    const args = ["run"];
    const safe = CliEngine.safeModel(model);
    if (safe) args.push("--model", safe.includes("/") ? safe : `ollama/${safe}`);
    args.push(prompt);
    return args;
  }
}
