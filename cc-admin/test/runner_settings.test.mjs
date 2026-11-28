/**
 * Runner `--settings` — kanca kaydı ajanın yazabildiği çalışma alanından
 * değil kök sahipli kurulum dizininden gelir (SEC-SKILL-P16A-026).
 */

import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { ClaudeCliRunner, CliError } from "../src/cli/runner.mjs";
import { loadConfig } from "../src/config.mjs";

let dir;
let cliPath;
let settingsPath;

const audit = { write() {} };

/** Sahte spawn: argv'yi kaydeder, hemen temiz çıkar. */
function fakeSpawn(calls) {
  return (cmd, args) => {
    calls.push({ cmd, args });
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    setImmediate(() => {
      child.stdout.emit("data", Buffer.from(`${JSON.stringify({ type: "result", result: "tamam" })}\n`));
      child.emit("close", 0);
    });
    return child;
  };
}

const build = (overrides, calls) => new ClaudeCliRunner({
  config: {
    cliPath, settingsPath, sessionsDir: join(dir, "sessions"), workdir: dir,
    maxTurns: 1, model: "", timeoutMs: 60_000, killGraceMs: 200, anthropicApiKey: "",
    ...overrides,
  },
  cliEnv: {},
  audit,
  spawnImpl: fakeSpawn(calls),
});

before(() => {
  dir = mkdtempSync(join(tmpdir(), "cc-admin-settings-"));
  cliPath = join(dir, "sahte-cli");
  settingsPath = join(dir, "settings.json");
  writeFileSync(cliPath, "");
  writeFileSync(settingsPath, "{}");
});

after(() => rmSync(dir, { recursive: true, force: true }));

describe("ClaudeCliRunner --settings", () => {
  it("CLI'ya kurulum dizinindeki ayar dosyasını --settings ile verir", async () => {
    const calls = [];
    await build({}, calls).run({ sessionId: "s1", message: "x" });
    const args = calls[0].args;
    assert.equal(args[args.indexOf("--settings") + 1], settingsPath);
  });

  it("ayar dosyası yoksa CLI başlatılmaz (fail-closed)", () => {
    const calls = [];
    const runner = build({ settingsPath: join(dir, "yok.json") }, calls);
    assert.throws(() => runner.run({ sessionId: "s2", message: "x" }), (e) => e instanceof CliError && e.code === "settings_missing");
    assert.equal(calls.length, 0);
  });

  it("ayar yolu tanımsızsa CLI başlatılmaz", () => {
    const calls = [];
    const runner = build({ settingsPath: "" }, calls);
    assert.throws(() => runner.run({ sessionId: "s3", message: "x" }), (e) => e.code === "settings_missing");
  });

  it("varsayılan yol çalışma alanında değil kurulum dizinindedir", () => {
    const cfg = loadConfig({});
    assert.equal(cfg.settingsPath, "/opt/cc-admin/claude/settings.json");
    assert.ok(!cfg.settingsPath.startsWith(cfg.workdir));
  });
});
