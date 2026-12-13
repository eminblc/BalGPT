/**
 * PreToolUse hook SÜRECİ — bekleme yolunun uçtan uca davranışı (CCA-CONFIRM-WAIT).
 *
 * `confirm_wait.test.mjs` karar sınıfını süreç içinde sınar; burada hook gerçek
 * bir alt süreç olarak koşar (CLI'nin yaptığı gibi stdin'den çağrıyı alır,
 * çıkış koduyla karar verir). Kilitlenme korumasının üç fail-closed kuralı:
 *
 *   • iki onay → exit 0 (izin) — AYNI çağrı, komut yeniden üretilmez
 *   • süre dolumu → exit 2 (RED) + gerekçe
 *   • hook'un kendi bekçisi (CLI zaman aşımından ÖNCE) → exit 2. Doğrulandı
 *     (2026-12-07, Claude Code 2.1.282; CLI tarafı: cli_hook_contract.test.mjs): CLI zaman aşımına düşen PreToolUse
 *     hook'unu SIGTERM ile öldürür ve araç ÇALIŞIR (fail-open). Hook bu yüzden
 *     kararı her zaman CLI'nin zaman aşımından önce KENDİSİ vermelidir.
 *   • SIGTERM (iş iptali süreç grubunu öldürür) → exit 2
 */

import { describe, it, after } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

import { ApprovalStore, ConfirmTicketService } from "../src/guard/confirm.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const HOOK = join(ROOT, "hooks", "pre_tool_use.mjs");
const SECRET = "hook-wait-test-onay-sirri-32-karakterden-uzun";

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

function tmp() {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-hookwait-"));
  dirs.push(dir);
  return dir;
}

function startHook(dir, { command = "systemctl stop cloudflared", env = {} } = {}) {
  const child = spawn(process.execPath, [HOOK], {
    env: {
      PATH: process.env.PATH ?? "/usr/bin:/bin",
      CC_ADMIN_CONFIRM_SECRET: SECRET,
      CC_ADMIN_PUBLIC_URL: "https://cc-admin.example.com",
      CC_ADMIN_STATE_DIR: dir,
      CC_ADMIN_LOG_DIR: dir,
      CC_ADMIN_PATTERNS_PATH: join(ROOT, "lockout_patterns.json"),
      CC_ADMIN_DISABLED_FLAG: join(dir, "DISABLED"),
      CC_ADMIN_AUDIT_JOURNAL: "false",
      CC_ADMIN_CONFIRM_POLL_MS: "20",
      ...env,
    },
    stdio: ["pipe", "pipe", "pipe"],
  });
  let stdout = "";
  let stderr = "";
  child.stdout.on("data", (c) => { stdout += c; });
  child.stderr.on("data", (c) => { stderr += c; });
  const done = new Promise((resolve) => {
    child.on("close", (status, signal) => resolve({ status, signal, stdout, stderr }));
  });
  child.stdin.end(JSON.stringify({ session_id: "admin_macbook_c1", cwd: dir, tool_name: "Bash", tool_input: { command } }));
  return { child, done };
}

async function until(predicate, ms = 5000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const value = predicate();
    if (value) return value;
    await new Promise((r) => setTimeout(r, 20));
  }
  throw new Error("koşul zamanında gerçekleşmedi");
}

function pendingRecord(dir) {
  const adir = join(dir, "approvals");
  if (!existsSync(adir)) return null;
  const name = readdirSync(adir).find((n) => n.endsWith(".json"));
  return name ? JSON.parse(readFileSync(join(adir, name), "utf-8")) : null;
}

/** owner'in bağlantısı — Telegram yokken ikinci bildirim yolunda (spool) durur. */
function ownerUrl(dir) {
  const sdir = join(dir, "approval_spool");
  if (!existsSync(sdir)) return null;
  const name = readdirSync(sdir)[0];
  return name ? JSON.parse(readFileSync(join(sdir, name), "utf-8")).url : null;
}

describe("PreToolUse hook — BLOCK'ta bekler", () => {
  it("iki onay gelince exit 0 (izin) — aynı çağrı sürer", async () => {
    const dir = tmp();
    const { done } = startHook(dir);
    const record = await until(() => pendingRecord(dir));
    const owner = await until(() => ownerUrl(dir));

    const tickets = new ConfirmTicketService({ secret: SECRET });
    const service = new ApprovalStore({ dir: join(dir, "approvals") });
    service.redeem(tickets.verify(record.caller_url.split("/").pop()));
    service.redeem(tickets.verify(owner.split("/").pop()));

    const res = await done;
    assert.equal(res.status, 0, res.stderr);
    assert.match(res.stdout, /"permissionDecision":"allow"/);
  });

  it("süre dolunca exit 2 ve gerekçe", async () => {
    const dir = tmp();
    const { done } = startHook(dir, { env: { CC_ADMIN_CONFIRM_WAIT_SECONDS: "1" } });
    const res = await done;
    assert.equal(res.status, 2);
    assert.match(res.stderr, /SÜRESİ DOLDU/);
  });

  it("hook bütçesi (bekçi) bekleme süresinden kısaysa yine bütçe içinde RED verir", async () => {
    const dir = tmp();
    const t0 = Date.now();
    const { done } = startHook(dir, { env: { CC_ADMIN_HOOK_WATCHDOG_SECONDS: "1" } });
    const res = await done;
    assert.equal(res.status, 2);
    assert.ok(Date.now() - t0 < 2500, "karar bekçi süresi içinde verilmeli");
    assert.match(res.stderr, /SÜRESİ DOLDU|bekçi/);
  });

  it("SIGTERM (iş iptali) exit 2 ile RED verir", async () => {
    const dir = tmp();
    const { child, done } = startHook(dir);
    await until(() => pendingRecord(dir));
    child.kill("SIGTERM");
    const res = await done;
    assert.equal(res.status, 2);
  });

  it("CC_ADMIN_CONFIRM_WAIT_SECONDS=0 → eski kip: beklemeden reddeder", async () => {
    const dir = tmp();
    const { done } = startHook(dir, { env: { CC_ADMIN_CONFIRM_WAIT_SECONDS: "0" } });
    const res = await done;
    assert.equal(res.status, 2);
    assert.match(res.stderr, /İKİ bağımsız onay jetonu/);
  });
});
