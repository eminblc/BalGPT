/**
 * Cursor Agent CLI (`cursor-agent`) — insansız kip.
 *
 * Doğrulama durumu: bayraklar bu Mac'teki `cursor-agent --help` çıktısından
 * (2026-10-23): `-p/--print`, `--output-format json`, `--force`, `--trust`,
 * `--sandbox disabled`, `--workspace`, `--model`; parametreli modellerde effort
 * köşeli parantezle verilir (`claude-opus-4-8[effort=high]`). İstemin stdin'den
 * okunduğu belgelenmediği için istem konumsal argümandır.
 *
 * `--output-format json` tek nesne (`type: "result"`): `result` → yanıt,
 * `is_error` → hata. Kimlik: `cursor-agent login` ya da `CURSOR_API_KEY`.
 */

import { CliEngine } from "./cli_engine.js";

const EFFORTS = new Set(["low", "medium", "high"]);

export class CursorAgentEngine extends CliEngine {
  constructor() {
    super({
      id: "cursor-agent",
      binary: "cursor-agent",
      promptVia: "argv",
      envKeys: ["CURSOR_API_KEY", "CURSOR_API_ENDPOINT"],
    });
  }

  buildArgs({ prompt, model, effort, cwd }) {
    const args = ["-p", "--output-format", "json", "--force", "--trust", "--sandbox", "disabled"];
    if (cwd) args.push("--workspace", cwd);
    const safe = CliEngine.safeModel(model);
    if (safe) {
      const withEffort = EFFORTS.has(effort) && !safe.includes("[") ? `${safe}[effort=${effort}]` : safe;
      args.push("--model", withEffort);
    }
    args.push(prompt);
    return args;
  }

  parseOutput({ stdout }) {
    let doc;
    try { doc = JSON.parse(String(stdout || "").trim()); } catch { return super.parseOutput({ stdout }); }
    if (!doc || typeof doc !== "object") return super.parseOutput({ stdout });
    const text = String(doc.result || "").trim();
    const failed = doc.is_error === true || (doc.subtype && doc.subtype !== "success");
    return { answer: failed ? "" : text, usage: null, modelId: doc.model || null, error: failed ? (text || String(doc.subtype)) : "" };
  }
}
