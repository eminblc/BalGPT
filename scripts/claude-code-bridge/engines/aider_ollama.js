/**
 * DENEYSEL — yerel motor: aider + Ollama.
 *
 * Yerel ajan çatısı seçimi (aider mi OpenCode mu) henüz ölçülmedi; bu kayıt
 * iskelettir. Doğrulama durumu: kurulu değildi, bayraklar belgelerden
 * ("doğrulanmadı"): `aider --message <istem> --yes-always --no-pretty
 * --no-stream --no-check-update --model ollama_chat/<model>`. aider kabuk
 * komutu kendiliğinden koşturmaz ve kendi commit'ini atar — executor'ın test /
 * doğrulama kuralları bu motorda zayıf kalır.
 */

import { CliEngine } from "./cli_engine.js";
import { ollamaBaseUrl } from "./ollama_address.js";

export class AiderOllamaEngine extends CliEngine {
  constructor() {
    super({
      id: "aider-ollama",
      binary: "aider",
      promptVia: "argv",
      // Adres executor yoklamasıyla aynı kaynaktan: OLLAMA_BASE_URL (EXEC-ENGINE-OLLAMA-ADDR-1).
      derivedEnv: { OLLAMA_API_BASE: ollamaBaseUrl },
      experimental: true,
    });
  }

  buildArgs({ prompt, model }) {
    const args = ["--yes-always", "--no-pretty", "--no-stream", "--no-check-update", "--no-show-model-warnings"];
    const safe = CliEngine.safeModel(model);
    if (safe) args.push("--model", safe.includes("/") ? safe : `ollama_chat/${safe}`);
    args.push("--message", prompt);
    return args;
  }
}
