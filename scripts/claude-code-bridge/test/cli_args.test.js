/**
 * SEC-SKILL-P16A-010 — CLI argv'sine env koruma kancası HER oturumda eklenir
 * (bare olmayan sahip / web chat / rcc oturumları dahil).
 * Çalıştırma: node --test scripts/claude-code-bridge/test/
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { ClaudeCliArgsBuilder, EXCLUDE_DYNAMIC_ARG, MINIMAL_CONTEXT_ARGS } from "../_cli_args.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const HOOK = "/x/hooks/env_guard.mjs";
const builder = new ClaudeCliArgsBuilder({ maxTurns: 7, nodePath: "/usr/bin/node", envGuardHookPath: HOOK });

function settingsOf(args) {
  const i = args.indexOf("--settings");
  assert.notEqual(i, -1, "--settings argv'de yok");
  return JSON.parse(args[i + 1]);
}

describe("ClaudeCliArgsBuilder", () => {
  for (const [label, opts] of [
    ["sahip main oturumu (bypass, resume)", { permMode: "bypassPermissions", resumeSessionId: "uuid-1" }],
    ["rcc / web chat (model + effort)", { permMode: "bypassPermissions", model: "claude-opus-5", effort: "high", thinking: true }],
    ["plan kipi", { permMode: "plan" }],
    ["default kipi", { permMode: "default" }],
  ]) {
    it(`env-guard kancası her zaman var: ${label}`, () => {
      const hook = settingsOf(builder.build(opts)).hooks.PreToolUse[0];
      assert.match(hook.matcher, /Bash/);
      assert.match(hook.matcher, /Read/);
      assert.ok(hook.hooks[0].command.includes(HOOK));
    });
  }

  it("temel bayrakları ve sırayı korur", () => {
    const args = builder.build({ permMode: "bypassPermissions", resumeSessionId: "u" });
    assert.deepEqual(args.slice(0, 8), ["--print", "--verbose", "--output-format", "stream-json", "--max-turns", "7", "--permission-mode", "bypassPermissions"]);
    assert.deepEqual(args.slice(-2), ["--resume", "u"]);
  });

  it("geçersiz model ve thinking kapalıyken effort eklemez", () => {
    const args = builder.build({ permMode: "default", model: "x; rm", effort: "max", thinking: false });
    assert.equal(args.includes("--model"), false);
    assert.equal(args.includes("--effort"), false);
    const ok = builder.build({ permMode: "default", model: "claude-opus-5", effort: "max", thinking: true });
    assert.deepEqual(ok.slice(ok.indexOf("--model"), ok.indexOf("--model") + 2), ["--model", "claude-opus-5"]);
    assert.deepEqual(ok.slice(ok.indexOf("--effort"), ok.indexOf("--effort") + 2), ["--effort", "max"]);
    assert.equal(builder.build({ permMode: "default", effort: "turbo", thinking: true }).includes("--effort"), false);
  });

  it("EXEC-MINIMAL-CONTEXT-1: minimal bağlam skill/MCP/Workflow'u kapatır, Agent'a dokunmaz", () => {
    const args = builder.build({ permMode: "bypassPermissions", minimalContext: true, resumeSessionId: "u" });
    for (const flag of ["--disable-slash-commands", "--strict-mcp-config"]) assert.ok(args.includes(flag), flag);
    const i = args.indexOf("--disallowedTools");
    assert.equal(args[i + 1], "Workflow");
    assert.equal(args.join(" ").includes("Agent"), false);
    assert.equal(args.includes("--bare"), false);           // OAuth'u okumaz — asla
    assert.deepEqual(args.slice(-2), ["--resume", "u"]);    // değişken listeli bayrak sonda kalmaz
    assert.ok(settingsOf(args).hooks.PreToolUse.length > 0);
  });

  it("minimal bağlam varsayılan kapalı; yalnız açık true açar", () => {
    for (const value of [undefined, false, "true", 1]) {
      const args = builder.build({ permMode: "default", minimalContext: value });
      assert.equal(MINIMAL_CONTEXT_ARGS.some((flag) => args.includes(flag)), false, String(value));
    }
  });

  it("server.js /query minimal_context alanını runClaude'a ve onay sonrası devama taşır", () => {
    const src = readFileSync(join(HERE, "..", "server.js"), "utf8");
    assert.match(src, /minimal_context = false[,\s}][^;]*= req\.body/);
    assert.match(src, /minimalContext: contextOptions\.minimal === true/);
    assert.match(src, /timeoutMsOverride, contextOptions\)/);
  });

  it("EXEC-EXCLUDE-DYNAMIC-1: yalnız açık true dinamik bölümleri dışarı alır", () => {
    assert.equal(EXCLUDE_DYNAMIC_ARG, "--exclude-dynamic-system-prompt-sections");
    assert.ok(builder.build({ permMode: "default", excludeDynamic: true }).includes(EXCLUDE_DYNAMIC_ARG));
    for (const value of [undefined, false, "true"]) {
      assert.equal(builder.build({ permMode: "default", excludeDynamic: value }).includes(EXCLUDE_DYNAMIC_ARG), false);
    }
    const both = builder.build({ permMode: "default", minimalContext: true, excludeDynamic: true, resumeSessionId: "u" });
    assert.ok(both.includes("--strict-mcp-config") && both.includes(EXCLUDE_DYNAMIC_ARG));
    assert.deepEqual(both.slice(-2), ["--resume", "u"]);
    const src = readFileSync(join(HERE, "..", "server.js"), "utf8");
    assert.match(src, /exclude_dynamic = false \} = req\.body/);
    assert.match(src, /excludeDynamic: contextOptions\.excludeDynamic === true/);
  });

  it("server.js argv'yi yalnız bu sınıfla kurar; bare'e bağlı kanca kapısı geri gelmez", () => {
    const src = readFileSync(join(HERE, "..", "server.js"), "utf8");
    assert.match(src, /cliArgsBuilder\.build\(/);
    assert.doesNotMatch(src, /envGuard\b/);
    assert.doesNotMatch(src, /buildEnvGuardSettings/);
  });
});
