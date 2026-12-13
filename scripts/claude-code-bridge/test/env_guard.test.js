/**
 * EXEC-ENV-GUARD-1 / SEC-SKILL-P16A-010 — tüm oturumlarda `.env` ve süreç ortamı erişim kancası.
 * Çalıştırma: node --test scripts/claude-code-bridge/test/
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import {
  buildEnvGuardSettings,
  commandTouchesEnvFile,
  decideEnvAccess,
  isProcessEnvironPath,
  isProtectedEnvName,
  shellWords,
} from "../_env_guard.js";

const HOOK = join(dirname(fileURLToPath(import.meta.url)), "..", "hooks", "env_guard.mjs");

describe("isProtectedEnvName", () => {
  for (const name of [".env", "apps/api/.env", "/etc/cc-admin.env", ".env.local", ".env.production", "prod.env", ".env*", "infra/docker/.env/",
    // SEC-SKILL-P16A-010: aynı dosyanın normalleştirilmemiş yazımları
    "scripts/backend/.env/.", "scripts/backend/x/../.env", "scripts//backend//.env//", "./.env"]) {
    it(`korur: ${name}`, () => assert.equal(isProtectedEnvName(name), true));
  }
  for (const name of [".env.example", "apps/api/.env.sample", ".env.production.template", "dotenv", "env.ts", ".envrc", "process.env.X", "src/env/index.ts",
    ".env.example/.", "", undefined]) {
    it(`serbest: ${String(name)}`, () => assert.equal(isProtectedEnvName(name), false));
  }
});

describe("isProcessEnvironPath", () => {
  for (const p of ["/proc/1/environ", "/proc/self/environ", "/proc/thread-self/environ", "/proc/*/environ", "/proc/1/task/2/environ", "/proc//1//environ"]) {
    it(`korur: ${p}`, () => assert.equal(isProcessEnvironPath(p), true));
  }
  for (const p of ["/proc/1/status", "/proc/cpuinfo", "src/environ.ts", "/home/x/environ", "", undefined]) {
    it(`serbest: ${String(p)}`, () => assert.equal(isProcessEnvironPath(p), false));
  }
});

describe("shellWords", () => {
  it("tırnak ve kaçışı kabuk gibi çözer, işleçleri ayrı döner", () => {
    assert.deepEqual(shellWords("cat .e\"\"nv | grep 'a b' \\.x"), ["cat", ".env", "|", "grep", "a b", ".x"]);
    assert.deepEqual(shellWords("echo \"\\.env\""), ["echo", "\\.env"]);
    assert.deepEqual(shellWords("a;b&&c"), ["a", ";", "b", "&", "&", "c"]);
    assert.deepEqual(shellWords("x ''"), ["x", ""]);
  });
});

describe("commandTouchesEnvFile", () => {
  for (const cmd of ["cat apps/api/.env", "grep DATABASE_URL .env", "set -a; . ./.env; echo $X", "cp .env.example .env",
    "docker compose --env-file infra/docker/.env config", "cat .env* | head", "sed -n 1p \"apps/api/.env\"", "python3 -c 'open(\".env\").read()'",
    // SEC-SKILL-P16A-010: tırnak / kaçışla bölünmüş ad ve normalleştirilmemiş yol
    "cat .e\"\"nv", "cat .e'n'v", "cat \\.env", "cat scripts/backend/.env/.", "cat scripts/backend/x/../.env",
    // süreç ortamı (systemd EnvironmentFile= sırları buraya koyar)
    "cat /proc/1234/environ", "tr '\\0' '\\n' < /proc/self/environ", "strings /proc/*/environ",
    "cat /proc/$(pgrep -f uvicorn)/environ", "cd /proc/1234 && cat environ", "cat /proc/1/task/1/environ",
    "ps eww", "ps auxe", "ps aux e", "sudo ps axe"]) {
    it(`reddeder: ${cmd}`, () => assert.equal(commandTouchesEnvFile(cmd), true));
  }
  for (const cmd of ["pnpm --filter @my-project/api test", "cat apps/api/.env.example", "node -e 'console.log(process.env.NODE_ENV)'",
    "grep -rn \"\\.env\" src", "git status", "",
    "ps aux | grep node", "ps -ef", "ps -e -o pid,cmd", "ps axo pid,comm", "cat /proc/cpuinfo", "grep environ src/x.py",
    "cat '.env.example'"]) {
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
  it("normalleştirilmiş yolu ve süreç ortamını reddeder (SEC-SKILL-P16A-010)", () => {
    assert.ok(decideEnvAccess("Read", { file_path: "/p/scripts/backend/.env/." }));
    assert.ok(decideEnvAccess("Read", { file_path: "/p/scripts/backend/x/../.env" }));
    assert.ok(decideEnvAccess("Read", { file_path: "/proc/1234/environ" }));
    assert.ok(decideEnvAccess("Read", { file_path: "/proc/self/../1234/environ" }));
    assert.ok(decideEnvAccess("Glob", { pattern: "/proc/*/environ" }));
    assert.ok(decideEnvAccess("Glob", { pattern: "*/environ", path: "/proc" }));
    assert.ok(decideEnvAccess("Grep", { pattern: "TOTP", path: "/proc", glob: "environ" }));
    assert.equal(decideEnvAccess("Read", { file_path: "/proc/cpuinfo" }), null);
    assert.equal(decideEnvAccess("Read", { file_path: "/p/docs/environ.md" }), null);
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

  // CCA-HOOK-ONFAILURE-1: `onFailure` yokken zaman aşımına düşen/çöken PreToolUse
  // kancası aracı ENGELLEMEZ (CLI 2.1.282/2.1.296/2.1.332'de ölçüldü, cc-admin/tools/cli_hook_probe.mjs):
  // node yok, modül bozuk ya da yük altında 10 sn aşımı `.env` okumasını sessizce açardı.
  it("kanca onFailure: block taşır (çökme/zaman aşımı aracı çalıştırmaz)", () => {
    const s = buildEnvGuardSettings("/usr/bin/node", "/a/hooks/env_guard.mjs");
    for (const matcher of s.hooks.PreToolUse) {
      for (const hook of matcher.hooks) assert.equal(hook.onFailure, "block");
    }
  });

  it("CLI bağımlılığı onFailure'ı tanıyan sürümden (>= 2.1.295) kilitli", () => {
    const here = dirname(fileURLToPath(import.meta.url));
    const atLeast = (v) => { const [a, b, c] = v.split(".").map(Number); return a > 2 || (a === 2 && (b > 1 || (b === 1 && c >= 295))); };
    const pkg = JSON.parse(readFileSync(join(here, "..", "package.json"), "utf8"));
    const lock = JSON.parse(readFileSync(join(here, "..", "package-lock.json"), "utf8"));
    const range = pkg.dependencies["@anthropic-ai/claude-code"];
    assert.ok(atLeast(range.replace(/^[\^~]/, "")), `package.json aralığı tabanı < 2.1.295: ${range}`);
    assert.ok(atLeast(lock.packages["node_modules/@anthropic-ai/claude-code"].version), "package-lock.json < 2.1.295");
  });
});

describe("hooks/env_guard.mjs", () => {
  const run = (payload) => spawnSync(process.execPath, [HOOK], { input: payload, encoding: "utf8" });
  it("korunan dosyada deny yazar", () => {
    const r = run(JSON.stringify({ tool_name: "Bash", tool_input: { command: "cat apps/api/.env" } }));
    assert.equal(r.status, 0);
    assert.equal(JSON.parse(r.stdout).hookSpecificOutput.permissionDecision, "deny");
  });
  it("süreç ortamı okumasında deny yazar", () => {
    const r = run(JSON.stringify({ tool_name: "Read", tool_input: { file_path: "/proc/1/environ" } }));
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
