/**
 * EXEC-ENV-GUARD-1 — bare oturumlarda `.env` erişim kancası.
 * Çalıştırma: node --test scripts/claude-code-bridge/test/
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import {
  buildEnvGuardSettings,
  commandTouchesEnvFile,
  decideEnvAccess,
  isProtectedEnvName,
} from "../_env_guard.js";

const HOOK = join(dirname(fileURLToPath(import.meta.url)), "..", "hooks", "env_guard.mjs");

describe("isProtectedEnvName", () => {
  for (const name of [".env", "apps/api/.env", "/etc/cc-admin.env", ".env.local", ".env.production", "prod.env", ".env*", "infra/docker/.env/"]) {
    it(`korur: ${name}`, () => assert.equal(isProtectedEnvName(name), true));
  }
  for (const name of [".env.example", "apps/api/.env.sample", ".env.production.template", "dotenv", "env.ts", ".envrc", "process.env.X", "src/env/index.ts", "", undefined]) {
    it(`serbest: ${String(name)}`, () => assert.equal(isProtectedEnvName(name), false));
  }
});

describe("commandTouchesEnvFile", () => {
  for (const cmd of ["cat apps/api/.env", "grep DATABASE_URL .env", "set -a; . ./.env; echo $X", "cp .env.example .env",
    "docker compose --env-file infra/docker/.env config", "cat .env* | head", "sed -n 1p \"apps/api/.env\"", "python3 -c 'open(\".env\").read()'"]) {
    it(`reddeder: ${cmd}`, () => assert.equal(commandTouchesEnvFile(cmd), true));
  }
  for (const cmd of ["pnpm --filter @sampleapp/api test", "cat apps/api/.env.example", "node -e 'console.log(process.env.NODE_ENV)'",
    "grep -rn \"\\.env\" src", "git status", ""]) {
    it(`geçirir: ${cmd}`, () => assert.equal(commandTouchesEnvFile(cmd), false));
  }
});

describe("decideEnvAccess", () => {
  it("dosya araçlarında yolu inceler", () => {
    assert.ok(decideEnvAccess("Read", { file_path: "/p/apps/api/.env" }));
    assert.ok(decideEnvAccess("Write", { file_path: "/p/.env.local" }));
    assert.ok(decideEnvAccess("Edit", { file_path: "/p/x.env" }));
    assert.ok(decideEnvAccess("Grep", { pattern: "X", path: "/p/.env" }));
    assert.ok(decideEnvAccess("Glob", { pattern: "**/.env*" }));
    assert.equal(decideEnvAccess("Read", { file_path: "/p/.env.example" }), null);
    assert.equal(decideEnvAccess("Grep", { pattern: "X", path: "/p/src" }), null);
  });
  it("tanımadığı araçta ve bozuk girdide karar vermez", () => {
    assert.equal(decideEnvAccess("WebFetch", { url: "https://x/.env" }), null);
    assert.equal(decideEnvAccess("Read", null), null);
  });
});

describe("buildEnvGuardSettings", () => {
  it("tırnaklı mutlak yollarla PreToolUse kancası kurar", () => {
    const s = buildEnvGuardSettings("/usr/bin/node", "/a b/hooks/env_guard.mjs");
    const hook = s.hooks.PreToolUse[0];
    assert.match(hook.matcher, /Bash/);
    assert.equal(hook.hooks[0].command, "'/usr/bin/node' '/a b/hooks/env_guard.mjs'");
    assert.equal(s.permissions, undefined);
  });
});

describe("hooks/env_guard.mjs", () => {
  const run = (payload) => spawnSync(process.execPath, [HOOK], { input: payload, encoding: "utf8" });
  it("korunan dosyada deny yazar", () => {
    const r = run(JSON.stringify({ tool_name: "Bash", tool_input: { command: "cat apps/api/.env" } }));
    assert.equal(r.status, 0);
    assert.equal(JSON.parse(r.stdout).hookSpecificOutput.permissionDecision, "deny");
  });
  it("serbest çağrıda hiçbir şey yazmaz", () => {
    const r = run(JSON.stringify({ tool_name: "Read", tool_input: { file_path: "/p/README.md" } }));
    assert.equal(r.status, 0);
    assert.equal(r.stdout, "");
  });
  it("bozuk girdide sessiz çıkar", () => {
    const r = run("{bozuk");
    assert.equal(r.status, 0);
    assert.equal(r.stdout, "");
  });
});
