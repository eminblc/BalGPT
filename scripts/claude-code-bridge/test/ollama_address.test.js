/**
 * EXEC-ENGINE-OLLAMA-ADDR-1 — yerel motorların Ollama adresi executor yoklamasıyla aynı kaynaktan
 * (`OLLAMA_BASE_URL`). Sahte ortamla; süreç doğurulmaz.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { EngineEnvBuilder } from "../engines/engine_env.js";
import { DEFAULT_OLLAMA_BASE_URL, ollamaBaseUrl } from "../engines/ollama_address.js";
import { createDefaultEngineRegistry } from "../engines/registry.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
const BACKEND = join(__dirname, "..", "..", "backend");
const reg = createDefaultEngineRegistry();
const envFor = (engineId, sourceEnv, passthrough = "") =>
  new EngineEnvBuilder({ sourceEnv, passthrough }).build(reg.get(engineId));

describe("ollamaBaseUrl — yoklamanın (SettingsUrlTarget) geçerlilik kuralı", () => {
  const cases = [
    ["ayarsız", undefined, DEFAULT_OLLAMA_BASE_URL],
    ["boş", "", DEFAULT_OLLAMA_BASE_URL],
    ["yalnız boşluk", "   ", DEFAULT_OLLAMA_BASE_URL],
    ["ana makine yok", "http://", DEFAULT_OLLAMA_BASE_URL],
    ["şemasız (ana makine okunamaz)", "localhost:11434", DEFAULT_OLLAMA_BASE_URL],
    ["geçersiz port", "http://gpu-box:99999", DEFAULT_OLLAMA_BASE_URL],
    ["düz metin", "not a url", DEFAULT_OLLAMA_BASE_URL],
    ["uzak http", "http://gpu-box:11434", "http://gpu-box:11434"],
    ["https, sondaki '/' atılır", " https://ollama.example.com/ ", "https://ollama.example.com"],
    ["varsayılan portlu http", "http://10.0.0.5", "http://10.0.0.5"],
  ];
  for (const [label, value, expected] of cases) {
    it(label, () => assert.equal(ollamaBaseUrl(value === undefined ? {} : { OLLAMA_BASE_URL: value }), expected));
  }

  it("varsayılan Python ayarıyla ve yoklama hedefiyle aynı", () => {
    const config = readFileSync(join(BACKEND, "config.py"), "utf-8");
    const builtin = readFileSync(join(BACKEND, "features", "backlog_executor", "engines", "builtin.py"), "utf-8");
    assert.match(config, new RegExp(`ollama_base_url: str = "${DEFAULT_OLLAMA_BASE_URL}"`));
    assert.match(builtin, new RegExp(`SettingsUrlTarget\\("ollama_base_url", "${DEFAULT_OLLAMA_BASE_URL}"\\)`));
  });
});

describe("yerel motorların ortamı — adres OLLAMA_BASE_URL'den", () => {
  const source = { PATH: "/usr/bin", OLLAMA_BASE_URL: "http://gpu-box:11434/", OPENCODE_CONFIG: "/h/oc.json" };

  it("aider OLLAMA_API_BASE, OpenCode OLLAMA_HOST olarak aynı adresi alır", () => {
    assert.equal(envFor("aider-ollama", source).OLLAMA_API_BASE, "http://gpu-box:11434");
    const opencode = envFor("opencode-ollama", source);
    assert.equal(opencode.OLLAMA_HOST, "http://gpu-box:11434");
    assert.equal(opencode.OPENCODE_CONFIG, "/h/oc.json");
  });

  it("OLLAMA_BASE_URL yoksa iki motor da varsayılanı alır", () => {
    assert.equal(envFor("aider-ollama", { PATH: "/usr/bin" }).OLLAMA_API_BASE, DEFAULT_OLLAMA_BASE_URL);
    assert.equal(envFor("opencode-ollama", { PATH: "/usr/bin" }).OLLAMA_HOST, DEFAULT_OLLAMA_BASE_URL);
  });

  it("Bridge ortamındaki ayrı OLLAMA_API_BASE / OLLAMA_HOST (geçirilse de) tek kaynağı ezemez", () => {
    const stale = { ...source, OLLAMA_API_BASE: "http://stale:1", OLLAMA_HOST: "http://stale:2" };
    assert.equal(envFor("aider-ollama", stale, "OLLAMA_API_BASE").OLLAMA_API_BASE, "http://gpu-box:11434");
    assert.equal(envFor("opencode-ollama", stale, "OLLAMA_HOST").OLLAMA_HOST, "http://gpu-box:11434");
  });

  it("bulut motorları Ollama adresi almaz", () => {
    for (const id of ["codex", "gemini", "cursor-agent", "antigravity"]) {
      const env = envFor(id, source);
      assert.equal(env.OLLAMA_API_BASE, undefined, id);
      assert.equal(env.OLLAMA_HOST, undefined, id);
      assert.equal(env.OLLAMA_BASE_URL, undefined, id);
    }
  });
});
