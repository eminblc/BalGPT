/**
 * EXEC-ENGINE-PLUGGABLE-001 — motor kaydı, argv kurulumu, çıktı ayrıştırma ve
 * hata sınıflandırması (saf birim testleri; süreç doğurulmaz).
 *
 * Çalıştırma:  node --test scripts/claude-code-bridge/test/*.test.js
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { CliEngine } from "../engines/cli_engine.js";
import { FailureKind, classifyFailureText } from "../engines/failure_kinds.js";
import { EngineRegistry, createDefaultEngineRegistry } from "../engines/registry.js";
import { EngineEnvBuilder } from "../engines/engine_env.js";
import { BinaryResolver } from "../engines/binary_resolver.js";

const EXPECTED_IDS = ["codex", "gemini", "cursor-agent", "antigravity", "aider-ollama", "opencode-ollama"];
const ctx = { prompt: "GÖREV", model: "", effort: "", cwd: "/w/proj" };

describe("EngineRegistry", () => {
  it("varsayılan kayıt beklenen motorları taşır; claude-code burada yok (/query yolu)", () => {
    const reg = createDefaultEngineRegistry();
    assert.deepEqual(reg.ids(), EXPECTED_IDS);
    assert.equal(reg.get("claude-code"), null);
  });

  it("aynı id iki kez kaydedilemez, eksik sözleşme reddedilir", () => {
    const reg = createDefaultEngineRegistry();
    assert.throws(() => reg.register(reg.get("codex")), /zaten kayıtlı/);
    assert.throws(() => new EngineRegistry().register({ id: "x" }), /buildArgs/);
  });

  it("yalnız yerel motorlar deneysel", () => {
    const reg = createDefaultEngineRegistry();
    const experimental = reg.ids().filter((id) => reg.get(id).experimental);
    assert.deepEqual(experimental, ["aider-ollama", "opencode-ollama"]);
  });

  it("CliEngine soyut — doğrudan örneklenemez", () => {
    assert.throws(() => new CliEngine({ id: "x", binary: "x" }), /soyut/);
  });
});

describe("argv kurulumu", () => {
  const reg = createDefaultEngineRegistry();

  it("codex: insansız exec, istem stdin'den (-), model + effort eşlemesi", () => {
    const codex = reg.get("codex");
    assert.equal(codex.stdinFor("P"), "P");
    assert.deepEqual(codex.buildArgs({ ...ctx, model: "gpt-5-codex", effort: "max" }), [
      "exec", "--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
      "-C", "/w/proj", "-m", "gpt-5-codex", "-c", 'model_reasoning_effort="max"', "-",
    ]);
    assert.ok(!codex.buildArgs(ctx).includes("-m"));
  });

  it("codex: effort seviyeleri birebir geçer — xhigh/max artık high'a inmez (EXEC-ENGINE-CODEX-1)", () => {
    const codex = reg.get("codex");
    for (const level of ["low", "medium", "high", "xhigh", "max"]) {
      assert.ok(codex.buildArgs({ ...ctx, effort: level }).includes(`model_reasoning_effort="${level}"`), level);
    }
    assert.ok(!codex.buildArgs({ ...ctx, effort: "ultra" }).some((a) => a.startsWith("model_reasoning_effort")));
  });

  it("gemini: görev stdin'de, effort bayrağı yok", () => {
    const gemini = reg.get("gemini");
    const args = gemini.buildArgs({ ...ctx, model: "gemini-2.5-pro", effort: "high" });
    assert.deepEqual(args.slice(0, 5), ["--output-format", "json", "--yolo", "-m", "gemini-2.5-pro"]);
    assert.equal(args[5], "-p");
    assert.ok(!args.includes("GÖREV"));
    assert.equal(gemini.stdinFor("GÖREV"), "GÖREV");
  });

  it("cursor-agent: --help'teki bayraklar, effort köşeli parantezle, istem en sonda", () => {
    const cursor = reg.get("cursor-agent");
    const args = cursor.buildArgs({ ...ctx, model: "claude-opus-4-8", effort: "high" });
    assert.deepEqual(args, [
      "-p", "--output-format", "json", "--force", "--trust", "--sandbox", "disabled",
      "--workspace", "/w/proj", "--model", "claude-opus-4-8[effort=high]", "GÖREV",
    ]);
    assert.equal(cursor.stdinFor("GÖREV"), null);
    // Model zaten parametreliyse dokunulmaz; effort tanımsız seviyede eklenmez.
    assert.ok(cursor.buildArgs({ ...ctx, model: "gpt-5[fast=true]", effort: "high" }).includes("gpt-5[fast=true]"));
    assert.ok(cursor.buildArgs({ ...ctx, model: "gpt-5", effort: "max" }).includes("gpt-5"));
  });

  it("antigravity: izin atlama bayrağı şart, effort aynen, istem son argüman", () => {
    const agy = reg.get("antigravity");
    assert.equal(agy.binary, "agy");
    const args = agy.buildArgs({ ...ctx, model: "gemini-3.8-flash-high", effort: "xhigh" });
    assert.ok(args.includes("--dangerously-skip-permissions"));
    assert.deepEqual(args.slice(-5), ["--model", "gemini-3.8-flash-high", "--effort", "xhigh", "GÖREV"]);
  });

  it("yerel motorlar: model önekleri", () => {
    assert.ok(reg.get("aider-ollama").buildArgs({ ...ctx, model: "qwen3-coder:30b" }).includes("ollama_chat/qwen3-coder:30b"));
    assert.ok(reg.get("opencode-ollama").buildArgs({ ...ctx, model: "qwen3-coder:30b" }).includes("ollama/qwen3-coder:30b"));
  });

  it("güvensiz model kimliği argv'ye girmez (bayrak enjeksiyonu)", () => {
    for (const bad of ["--yolo", "a b", "x;rm", ""]) {
      assert.equal(CliEngine.safeModel(bad), "");
    }
    assert.ok(!reg.get("codex").buildArgs({ ...ctx, model: "--config=x" }).includes("--config=x"));
  });
});

describe("çıktı ayrıştırma", () => {
  const reg = createDefaultEngineRegistry();

  it("codex JSONL: son agent_message + kullanım + hata olayı", () => {
    const out = [
      JSON.stringify({ type: "thread.started", thread_id: "t" }),
      JSON.stringify({ type: "item.completed", item: { type: "agent_message", text: "ilk" } }),
      JSON.stringify({ type: "item.completed", item: { type: "agent_message", text: "son özet\nSTATUS: ok" } }),
      JSON.stringify({ type: "turn.completed", usage: { input_tokens: 100, cached_input_tokens: 40, output_tokens: 9 } }),
    ].join("\n");
    const parsed = reg.get("codex").parseOutput({ stdout: out });
    assert.equal(parsed.answer, "son özet\nSTATUS: ok");
    assert.deepEqual(parsed.usage, { input_tokens: 100, output_tokens: 9, cache_read_input_tokens: 40 });
    const failed = reg.get("codex").parseOutput({ stdout: JSON.stringify({ type: "turn.failed", error: { message: "quota exceeded" } }) });
    assert.equal(failed.error, "quota exceeded");
  });

  it("codex JSONL: yeniden bağlanma hatası sonrası tamamlanan tur başarılıdır (EXEC-ENGINE-CODEX-1)", () => {
    const out = [
      JSON.stringify({ type: "thread.started", thread_id: "t" }),
      JSON.stringify({ type: "error", message: "Reconnecting... 1/5 (stream disconnected before completion)" }),
      JSON.stringify({ type: "item.completed", item: { type: "agent_message", text: "bitti\nSTATUS: ok" } }),
      JSON.stringify({ type: "turn.completed", usage: { input_tokens: 5, output_tokens: 2 } }),
    ].join("\n");
    const parsed = reg.get("codex").parseOutput({ stdout: out });
    assert.equal(parsed.error, "");
    assert.equal(parsed.answer, "bitti\nSTATUS: ok");
  });

  it("codex: hesabın desteklemediği model model_unavailable (koşu iptal, bekleme yok)", () => {
    const text = "The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account.";
    for (const error of [
      text, "model_not_found", "403 Model access denied", "model gpt-6.2-sol is not available",
      "reasoning.effort xhigh is not supported", "Unsupported value for model_reasoning_effort",
    ]) {
      assert.equal(reg.get("codex").classifyFailure(error), FailureKind.MODEL_UNAVAILABLE, error);
    }
    assert.equal(reg.get("codex").classifyFailure("Model metadata for `x` not found. Defaulting to fallback metadata"), null);
  });

  it("gemini JSON: response + stats + error", () => {
    const parsed = reg.get("gemini").parseOutput({
      stdout: JSON.stringify({ response: "tamam\nSTATUS: ok", stats: { models: { "gemini-2.5-pro": { tokens: { prompt: 50, candidates: 7, cached: 3 } } } } }),
    });
    assert.equal(parsed.answer, "tamam\nSTATUS: ok");
    assert.equal(parsed.modelId, "gemini-2.5-pro");
    assert.deepEqual(parsed.usage, { input_tokens: 50, output_tokens: 7, cache_read_input_tokens: 3 });
    assert.equal(reg.get("gemini").parseOutput({ stdout: JSON.stringify({ error: { message: "API key not valid" } }) }).error, "API key not valid");
  });

  it("cursor-agent JSON: result / is_error", () => {
    const cursor = reg.get("cursor-agent");
    assert.equal(cursor.parseOutput({ stdout: JSON.stringify({ type: "result", subtype: "success", is_error: false, result: "bitti" }) }).answer, "bitti");
    const failed = cursor.parseOutput({ stdout: JSON.stringify({ type: "result", subtype: "error", is_error: true, result: "Not logged in" }) });
    assert.equal(failed.answer, "");
    assert.equal(failed.error, "Not logged in");
  });

  it("JSON olmayan çıktı düz metne düşer", () => {
    assert.equal(reg.get("codex").parseOutput({ stdout: "düz metin\n" }).answer, "düz metin");
    assert.equal(reg.get("antigravity").parseOutput({ stdout: " yanıt \n" }).answer, "yanıt");
  });
});

describe("hata sınıflandırması", () => {
  const reg = createDefaultEngineRegistry();
  const cases = [
    ["You've hit your usage limit · resets 3am", FailureKind.QUOTA],
    ["Error: 429 Too Many Requests", FailureKind.QUOTA],
    ["RESOURCE_EXHAUSTED: quota exceeded for model", FailureKind.QUOTA],
    ["insufficient_quota", FailureKind.QUOTA],
    ["401 Unauthorized", FailureKind.AUTH],
    ["Not logged in. Please run cursor-agent login", FailureKind.AUTH],
    ["Error: API key not valid. Please pass a valid API key.", FailureKind.AUTH],
    ["getaddrinfo ENOTFOUND api.openai.com", FailureKind.NETWORK],
    ["stream disconnected before completion", FailureKind.NETWORK],
    ["TypeError: cannot read property of undefined", null],
  ];
  for (const [text, kind] of cases) {
    it(`${JSON.stringify(text)} → ${kind}`, () => {
      assert.equal(classifyFailureText(text), kind);
      assert.equal(reg.get("codex").classifyFailure(text), kind);
    });
  }

  it("agy'ye özgü kalıplar ortak kalıplardan önce bakılır", () => {
    const agy = reg.get("antigravity");
    assert.equal(agy.classifyFailure("Individual quota reached. Resets in 1h50m"), FailureKind.QUOTA);
    assert.equal(agy.classifyFailure("Eligibility check failed: UNAVAILABLE (code 503)"), FailureKind.NETWORK);
  });
});

describe("EngineEnvBuilder — motor yalnız kendi kimliğini görür (BUG-BR-5)", () => {
  const source = {
    PATH: "/usr/bin", HOME: "/home/u", TOTP_SECRET: "s", SYSTEM_PSSWRD: "p",
    OPENAI_API_KEY: "sk-o", GEMINI_API_KEY: "g", CURSOR_API_KEY: "c", ANTHROPIC_API_KEY: "a",
  };
  const reg = createDefaultEngineRegistry();
  const builder = new EngineEnvBuilder({ sourceEnv: source, passthrough: "" });

  it("codex OPENAI_API_KEY alır, sırları ve başka motorun anahtarını almaz", () => {
    const env = builder.build(reg.get("codex"));
    assert.equal(env.OPENAI_API_KEY, "sk-o");
    assert.equal(env.PATH, "/usr/bin");
    for (const key of ["TOTP_SECRET", "SYSTEM_PSSWRD", "GEMINI_API_KEY", "CURSOR_API_KEY"]) {
      assert.equal(env[key], undefined, key);
    }
  });

  it("gemini yalnız Google anahtarlarını alır", () => {
    const env = builder.build(reg.get("gemini"));
    assert.equal(env.GEMINI_API_KEY, "g");
    assert.equal(env.OPENAI_API_KEY, undefined);
  });
});

describe("BinaryResolver", () => {
  it("PATH, sonra ek dizinler; göreli PATH girdisi atlanır; yol içeren ad reddedilir", () => {
    const present = new Set(["/opt/x/codex", "/home/u/.local/bin/agy"]);
    const resolver = new BinaryResolver({ extraDirs: ["/home/u/.local/bin", "rel/dir"], isExecutable: (p) => present.has(p) });
    assert.equal(resolver.resolve("codex", { PATH: "bin:/opt/x" }), "/opt/x/codex");
    assert.equal(resolver.resolve("agy", { PATH: "/usr/bin" }), "/home/u/.local/bin/agy");
    assert.equal(resolver.resolve("gemini", { PATH: "/usr/bin" }), null);
    assert.equal(resolver.resolve("../codex", { PATH: "/opt/x" }), null);
  });

  it("fromEnv: BRIDGE_ENGINE_PATH + HOME/.local/bin", () => {
    const seen = [];
    const resolver = BinaryResolver.fromEnv({ BRIDGE_ENGINE_PATH: "/a:/b", HOME: "/h" });
    resolver._isExecutable = (p) => { seen.push(p); return false; };
    resolver.resolve("codex", { PATH: "" });
    assert.deepEqual(seen, ["/a/codex", "/b/codex", "/h/.local/bin/codex"]);
  });
});
