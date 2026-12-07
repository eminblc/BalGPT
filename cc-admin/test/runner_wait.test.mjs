/**
 * Runner — iş azami süresi onay beklemesini TAŞIR (CCA-CONFIRM-WAIT).
 *
 * Hook bir BLOCK onayını beklerken CLI süreci canlı ama boştadır. İşin azami
 * süresi (CC_ADMIN_TIMEOUT_MS) bu beklemeyi yememeli: zaman aşımı anında oturum
 * onay bekliyorsa süre en çok bir bekleme penceresi kadar uzatılır. Bekleme
 * yoksa zaman aşımı eskisi gibi işler.
 */

import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { ClaudeCliRunner, CliError } from "../src/cli/runner.mjs";

let dir;
let cli;
let settingsPath;
const audit = { events: [], write(event, data) { this.events.push({ event, ...data }); } };

before(() => {
  dir = mkdtempSync(join(tmpdir(), "cc-admin-runner-wait-"));
  cli = join(dir, "sahte-cli.sh");
  // 0.6 sn sürer, sonra stream-json sonucu basar.
  writeFileSync(cli, `#!/bin/sh\nsleep 0.6\necho '{"type":"result","result":"tamam","session_id":"u1"}'\n`);
  chmodSync(cli, 0o755);
  settingsPath = join(dir, "settings.json");
  writeFileSync(settingsPath, "{}");
});

after(() => rmSync(dir, { recursive: true, force: true }));

function runner({ waiting, maxWaitSeconds = 5 }) {
  return new ClaudeCliRunner({
    config: {
      cliPath: cli, settingsPath, sessionsDir: join(dir, "sessions"), workdir: dir,
      maxTurns: 1, model: "", timeoutMs: 200, killGraceMs: 100, anthropicApiKey: "",
      confirmWaitSeconds: maxWaitSeconds, timeoutExtendStepMs: 100,
    },
    cliEnv: {},
    audit,
    approvalProbe: { isWaiting: () => waiting() },
  });
}

describe("ClaudeCliRunner — onay beklemesi zaman aşımını uzatır", () => {
  it("oturum onay beklerken zaman aşımı ertelenir, iş tamamlanır", async () => {
    const r = runner({ waiting: () => true });
    const result = await r.run({ sessionId: "bekleyen", message: "x" });
    assert.equal(result.answer, "tamam");
    assert.ok(audit.events.some((e) => e.event === "cli_timeout_extended"));
  });

  it("bekleme yokken zaman aşımı eskisi gibi işler", async () => {
    const r = runner({ waiting: () => false });
    await assert.rejects(r.run({ sessionId: "beklemeyen", message: "x" }),
      (err) => err instanceof CliError && err.code === "timeout");
  });

  it("uzatma bir bekleme penceresiyle sınırlıdır", async () => {
    const r = runner({ waiting: () => true, maxWaitSeconds: 0.2 });
    await assert.rejects(r.run({ sessionId: "sinirli", message: "x" }),
      (err) => err instanceof CliError && err.code === "timeout");
  });
});
