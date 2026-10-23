/**
 * Google Antigravity CLI (`agy`) — insansız kip.
 *
 * Doğrulama durumu: bayraklar bu Mac'teki `agy --help` çıktısından
 * (2026-10-23): `--print`, `--output-format text`, `--dangerously-skip-permissions`,
 * `--model`, `--effort low|medium|high|xhigh|max`. Bilinen tuzak: izin atlama
 * bayrağı olmadan araçlar headless'ta sessizce reddedilir (çıktı boş). İstem
 * konumsal argümandır (Go bayrak çözücüsü ilk konumsal argümanda durur — istem
 * en sonda). Kimlik ev dizinindeki OAuth oturumudur (`agy` ile giriş).
 *
 * Kural dosyası: `AGENTS.md` / `GEMINI.md` okur, `CLAUDE.md`'yi okumaz.
 */

import { CliEngine } from "./cli_engine.js";
import { FailureKind } from "./failure_kinds.js";

const EFFORTS = new Set(["low", "medium", "high", "xhigh", "max"]);

export class AntigravityEngine extends CliEngine {
  constructor() {
    super({
      id: "antigravity",
      binary: "agy",
      promptVia: "argv",
      failurePatterns: [
        // "Individual quota reached. Resets in 1h50m"
        { kind: FailureKind.QUOTA, re: /quota reached|resets in \d/i },
        // "Eligibility check failed: UNAVAILABLE (code 503)" — geçici servis hatası
        { kind: FailureKind.NETWORK, re: /eligibility check failed/i },
      ],
    });
  }

  buildArgs({ prompt, model, effort }) {
    const args = ["--print", "--output-format", "text", "--dangerously-skip-permissions"];
    const safe = CliEngine.safeModel(model);
    if (safe) args.push("--model", safe);
    if (EFFORTS.has(effort)) args.push("--effort", effort);
    args.push(prompt);
    return args;
  }
}
