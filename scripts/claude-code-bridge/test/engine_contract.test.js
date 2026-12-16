/**
 * EXEC-ENGINE-PLUGGABLE-001 — motor sözleşme testleri: her kayıtlı motor, kendi
 * çıktı biçimini taklit eden SAHTE bir CLI'ye karşı gerçek `spawn` ile koşar.
 * Ağa çıkan / kota harcayan hiçbir gerçek motor çalışmaz.
 *
 * Sahte CLI (geçici dizinde, motorun ikili adıyla) argv + stdin'i kayda yazar ve
 * FAKE_SCENARIO'ya göre davranır: ok · quota · auth · network · empty · notice · hang.
 */

import { after, before, describe, it } from "node:test";
import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { spawn } from "node:child_process";

import { BinaryResolver } from "../engines/binary_resolver.js";
import { EngineRunner } from "../engines/engine_runner.js";
import { FailureKind } from "../engines/failure_kinds.js";
import { createDefaultEngineRegistry } from "../engines/registry.js";

const ANSWER = "Madde uygulandı: a.py güncellendi, testler geçti.\nSTATUS: ok";

// Motor → sahte CLI'nin "ok" senaryosunda bastığı çıktı (gerçek biçimin taklidi).
const OK_OUTPUT = {
  codex: [
    { type: "thread.started", thread_id: "t1" },
    { type: "item.completed", item: { type: "agent_message", text: ANSWER } },
    { type: "turn.completed", usage: { input_tokens: 321, cached_input_tokens: 21, output_tokens: 45 } },
  ].map((e) => JSON.stringify(e)).join("\n"),
  gemini: JSON.stringify({ response: ANSWER, stats: { models: { "gemini-2.5-pro": { tokens: { prompt: 300, candidates: 40, cached: 0 } } } } }),
  "cursor-agent": JSON.stringify({ type: "result", subtype: "success", is_error: false, result: ANSWER }),
};

function fakeCliSource(engineId) {
  const okOutput = OK_OUTPUT[engineId] ?? ANSWER;
  return `#!/usr/bin/env node
const fs = require("fs");
let stdin = "";
try { stdin = fs.readFileSync(0, "utf8"); } catch (_) {}
fs.writeFileSync(process.env.FAKE_LOG, JSON.stringify({ argv: process.argv.slice(2), stdin, cwd: process.cwd(), env: Object.keys(process.env) }));
const scenario = process.env.FAKE_SCENARIO;
const out = (s) => process.stdout.write(s);
if (scenario === "ok") { out(${JSON.stringify(okOutput)}); process.exit(0); }
if (scenario === "denied") {
  out(JSON.stringify({ type: "turn.failed", error: { message: "403 You do not have access to model gpt-6.3-astra" } }));
  process.exit(1);
}
if (scenario === "quota") { process.stderr.write("Error: You've hit your usage limit · resets 3am"); process.exit(1); }
if (scenario === "auth") { process.stderr.write("401 Unauthorized: Not logged in"); process.exit(1); }
if (scenario === "network") { process.stderr.write("getaddrinfo ENOTFOUND api.example.com"); process.exit(1); }
if (scenario === "crash") { process.stderr.write("TypeError: boom"); process.exit(2); }
if (scenario === "empty") { process.exit(0); }
if (scenario === "notice") { out("You've hit your usage limit"); process.exit(0); }
if (scenario === "hang") { setTimeout(() => {}, 60000); }
`;
}

let binDir;
let workDir;
let logPath;
const registry = createDefaultEngineRegistry();

function runner({ scenario, escalations = [] }) {
  return new EngineRunner({
    spawn,
    resolver: new BinaryResolver({ extraDirs: [binDir] }),
    buildEnv: () => ({ PATH: dirname(process.execPath), FAKE_LOG: logPath, FAKE_SCENARIO: scenario, SECRET_NOT_PASSED: undefined }),
    redact: (s) => s,
    escalateKill: (proc) => { escalations.push(proc.pid); return null; },
  });
}

function task(overrides = {}) {
  return { prompt: "Proje: x\nGörev: SEC-1 düzelt", model: "", effort: "", cwd: workDir, timeoutMs: 15000, sessionId: "executor_SEC-1", ...overrides };
}

const readLog = () => JSON.parse(readFileSync(logPath, "utf8"));

before(() => {
  binDir = mkdtempSync(join(tmpdir(), "fake-engines-"));
  workDir = mkdtempSync(join(tmpdir(), "fake-work-"));
  logPath = join(binDir, "call.json");
  for (const id of registry.ids()) {
    const path = join(binDir, registry.get(id).binary);
    writeFileSync(path, fakeCliSource(id));
    chmodSync(path, 0o755);
  }
});

after(() => {
  rmSync(binDir, { recursive: true, force: true });
  rmSync(workDir, { recursive: true, force: true });
});

for (const id of createDefaultEngineRegistry().ids()) {
  describe(`motor sözleşmesi: ${id}`, () => {
    it("başarı: istem CLI'ye ulaşır, yanıt STATUS satırıyla döner, cwd proje dizini", async () => {
      const engine = registry.get(id);
      const result = await runner({ scenario: "ok" }).run(engine, task());
      assert.equal(result.ok, true, JSON.stringify(result));
      assert.equal(result.answer, ANSWER);
      const log = readLog();
      const reached = engine.promptVia === "stdin" ? log.stdin : log.argv.join("\n");
      assert.ok(reached.includes("SEC-1 düzelt"), `istem ulaşmadı: ${JSON.stringify(log)}`);
      assert.equal(log.cwd, (await import("node:fs")).realpathSync(workDir));
    });

    for (const [scenario, kind] of [
      ["quota", FailureKind.QUOTA],
      ["auth", FailureKind.AUTH],
      ["network", FailureKind.NETWORK],
      ["crash", FailureKind.CLI_ERROR],
      ["empty", FailureKind.EMPTY],
      ["notice", FailureKind.QUOTA],
    ]) {
      it(`${scenario} → ${kind}`, async () => {
        const result = await runner({ scenario }).run(registry.get(id), task());
        assert.equal(result.ok, false);
        assert.equal(result.kind, kind, JSON.stringify(result));
        assert.ok(result.detail.length <= 300);
      });
    }
  });
}

describe("EngineRunner — ortak güvenceler", () => {
  it("kullanım ve model bilgisi taşınır (codex)", async () => {
    const result = await runner({ scenario: "ok" }).run(registry.get("codex"), task({ model: "gpt-5-codex" }));
    assert.deepEqual(result.usage, { input_tokens: 321, output_tokens: 45, cache_read_input_tokens: 21 });
    assert.ok(readLog().argv.includes("gpt-5-codex"));
  });

  for (const [model, effort] of [
    ["gpt-6-luna", "medium"], ["gpt-6.2-sol", "high"], ["gpt-6.1-terra", "high"],
    ["gpt-6.3-astra", "high"], ["gpt-6.3-astra", "xhigh"], ["gpt-6.3-astra", "max"],
  ]) {
    it(`Codex işçisi ${model} / ${effort} CLI'ye aynen aktarılır`, async () => {
      const result = await runner({ scenario: "ok" }).run(registry.get("codex"), task({ model, effort }));
      assert.equal(result.ok, true);
      assert.deepEqual(readLog().argv.slice(-5), ["-m", model, "-c", `model_reasoning_effort="${effort}"`, "-"]);
    });
  }

  it("Codex model erişim reddi koşuyu durdurur, kimlik yedeğine geçirmez", async () => {
    const request = task({ model: "gpt-6.3-astra", effort: "high" });
    const result = await runner({ scenario: "denied" }).run(registry.get("codex"), request);
    assert.equal(result.kind, FailureKind.MODEL_UNAVAILABLE);
    assert.match(result.detail, /gpt-6\.3-astra/);
  });

  it("kurulu değil → not_installed (açık hata, sessiz düşüş yok)", async () => {
    const r = new EngineRunner({
      spawn,
      resolver: new BinaryResolver({ extraDirs: [] }),
      buildEnv: () => ({ PATH: "/nonexistent" }),
      redact: (s) => s,
    });
    const result = await r.run(registry.get("codex"), task());
    assert.equal(result.kind, FailureKind.NOT_INSTALLED);
    assert.match(result.detail, /codex/);
  });

  it("süre aşımı → timeout + SIGTERM + yükseltme kancası; takip kaydı süreç ölünce kapanır", async () => {
    const escalations = [];
    const events = [];
    const result = await runner({ scenario: "hang", escalations }).run(registry.get("antigravity"), task({
      timeoutMs: 400,
      track: { start: () => events.push("start"), end: () => events.push("end") },
    }));
    assert.equal(result.kind, FailureKind.TIMEOUT);
    assert.match(result.detail, /Zaman aşımı/);
    assert.equal(escalations.length, 1);
    await new Promise((r) => setTimeout(r, 300));
    assert.deepEqual(events, ["start", "end"]);
  });

  it("argv motorunda aşırı uzun istem süreç doğmadan reddedilir", async () => {
    const result = await runner({ scenario: "ok" }).run(registry.get("cursor-agent"), task({ prompt: "x".repeat(200 * 1024) }));
    assert.equal(result.kind, FailureKind.CLI_ERROR);
    assert.match(result.detail, /argv/);
  });
});
