/**
 * Runner iptali — GERÇEK süreçle: iptal, CLI'nın başlattığı araç sürecine
 * (torun) de ulaşmalı. 2026-10-07'de admin kanalında iptal yoktu; olsaydı da
 * yalnız CLI'ya SIGTERM gidiyor, rsync gibi torunlar sahipsiz sürüyordu.
 */

import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { ClaudeCliRunner, CliError } from "../src/cli/runner.mjs";

let dir;
let pidFile;
let runner;
let settingsPath;

const audit = { write() {} };

function alive(pid) {
  try { process.kill(pid, 0); return true; } catch { return false; }
}

async function waitFor(predicate, ms = 3000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (predicate()) return true;
    await new Promise((r) => setTimeout(r, 25));
  }
  return predicate();
}

before(() => {
  dir = mkdtempSync(join(tmpdir(), "cc-admin-runner-"));
  pidFile = join(dir, "torun.pid");
  const cli = join(dir, "sahte-cli.sh");
  // Sahte CLI: uzun süren bir torun başlatır, pid'ini yazar, onu bekler.
  writeFileSync(cli, `#!/bin/sh\nsleep 30 &\necho $! > "${pidFile}"\nwait\n`);
  chmodSync(cli, 0o755);
  settingsPath = join(dir, "settings.json");
  writeFileSync(settingsPath, "{}");
  runner = new ClaudeCliRunner({
    config: {
      cliPath: cli, settingsPath, sessionsDir: join(dir, "sessions"), workdir: dir,
      maxTurns: 1, model: "", timeoutMs: 60_000, killGraceMs: 200, anthropicApiKey: "",
    },
    cliEnv: {},
    audit,
  });
});

after(() => {
  if (existsSync(pidFile)) {
    const pid = Number(readFileSync(pidFile, "utf-8"));
    if (alive(pid)) process.kill(pid, "SIGKILL");
  }
  rmSync(dir, { recursive: true, force: true });
});

describe("ClaudeCliRunner.cancel", () => {
  it("süreç grubunu keser: torun da ölür, run() 'cancelled' ile düşer", async () => {
    const running = runner.run({ sessionId: "iptal-test", message: "x" });
    assert.ok(await waitFor(() => existsSync(pidFile) && readFileSync(pidFile, "utf-8").trim()), "torun başlamalı");
    const grandchild = Number(readFileSync(pidFile, "utf-8"));
    assert.ok(alive(grandchild));

    assert.equal(runner.cancel("iptal-test"), true);
    await assert.rejects(running, (err) => err instanceof CliError && err.code === "cancelled");
    assert.ok(await waitFor(() => !alive(grandchild)), "torun süreç de sonlanmalı");
    assert.equal(runner.activeCount, 0);
  });

  it("bilinmeyen oturum false döner", () => {
    assert.equal(runner.cancel("yok"), false);
  });
});
