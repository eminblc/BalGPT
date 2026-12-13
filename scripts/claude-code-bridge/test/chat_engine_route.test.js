/**
 * CHAT-ENGINE-CODEX-1 — sohbet motoru anahtarı, Codex sohbet argv'si ve `/query` yönlendirmesi.
 * express gerekmez; istek/yanıt ve EngineRunner taklit edilir. Gerçek CLI çalışmaz.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, existsSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";

import { ChatEngineSwitch, ChatThreadStore, handleChatQuery } from "../_chat_engine_route.js";
import { CodexChatEngine } from "../engines/codex_chat.js";
import { FailureKind } from "../engines/failure_kinds.js";

function fakeRes() {
  return {
    statusCode: 200,
    body: null,
    headers: {},
    status(code) { this.statusCode = code; return this; },
    set(k, v) { this.headers[k] = v; return this; },
    json(b) { this.body = b; return this; },
  };
}

function setup({ result = { ok: true, answer: "merhaba", usage: null, modelId: null }, threadOut = "th-0000-1111", env = {} } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "chat-thr-"));
  const calls = { runs: [], released: 0 };
  const chatSwitch = ChatEngineSwitch.fromEnv({ BRIDGE_CHAT_ENGINE: "codex", ...env });
  const deps = {
    chatSwitch,
    threads: new ChatThreadStore(dir),
    runner: {
      run: async (engine, task) => {
        calls.runs.push({ engine, args: engine.buildArgs(task), ...task });
        engine.parseOutput({ stdout: JSON.stringify({ type: "thread.started", thread_id: threadOut }) });
        return result;
      },
    },
    pathPolicy: {
      resolve: (p) => (p.startsWith("/izinli") ? { ok: true, path: p } : { ok: false, error: "kök dışı" }),
      resolveActiveProject: () => ({ ok: false }),
    },
    activeProjectPath: () => "",
    defaultCwd: "/kok",
    cliGate: { acquire: async () => true, release: () => { calls.released += 1; } },
    activeProcesses: new Map(),
    cancelledSessions: new Set(),
    sanitize: (m) => m,
    logError: () => {},
    defaultTimeoutMs: 1000,
    maxTimeoutMs: 5000,
  };
  return { deps, calls, dir };
}

describe("ChatEngineSwitch — varsayılan kapalı (Claude yolu aynen)", () => {
  it("ayar yok / boş / claude-code → kapalı, hiçbir istek Codex'e gitmez", () => {
    for (const env of [{}, { BRIDGE_CHAT_ENGINE: "" }, { BRIDGE_CHAT_ENGINE: "claude-code" }, { BRIDGE_CHAT_ENGINE: " Claude-Code " }]) {
      const sw = ChatEngineSwitch.fromEnv(env);
      assert.equal(sw.enabled, false);
      assert.equal(sw.applies({ message: "x" }), false);
      assert.equal(sw.applies({ message: "x", bare: true }), false);
    }
  });

  it("bilinmeyen motor → kapalı (Claude), uyarı metniyle", () => {
    const sw = ChatEngineSwitch.fromEnv({ BRIDGE_CHAT_ENGINE: "gpt" });
    assert.equal(sw.applies({ message: "x" }), false);
    assert.match(sw.describe(), /tanınmıyor/);
  });

  it("codex açıkken bile executor isteği (require_project_path) Claude'da kalır", () => {
    const sw = ChatEngineSwitch.fromEnv({ BRIDGE_CHAT_ENGINE: "codex" });
    assert.equal(sw.applies({ message: "x" }), true);
    assert.equal(sw.applies({ message: "x", require_project_path: true }), false);
  });
});

describe("CodexChatEngine argv", () => {
  it("yeni oturum: kum havuzu açık, onay yok, -C ile dizin; bypass bayrağı YOK", () => {
    const args = new CodexChatEngine().buildArgs({ model: "gpt-6-luna", effort: "high", cwd: "/w" });
    assert.deepEqual(args, [
      "exec", "--json", "--skip-git-repo-check", "-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="never"',
      "-C", "/w", "-m", "gpt-6-luna", "-c", 'model_reasoning_effort="high"', "-",
    ]);
    assert.ok(!args.includes("--dangerously-bypass-approvals-and-sandbox"));
  });

  it("sürdürme: exec resume <kimlik> -, -C yok; bozuk kimlik yok sayılır", () => {
    const args = new CodexChatEngine({ resumeRef: "01a2707c-2549-7d63" }).buildArgs({ cwd: "/w" });
    assert.deepEqual(args.slice(0, 2), ["exec", "resume"]);
    assert.deepEqual(args.slice(-2), ["01a2707c-2549-7d63", "-"]);
    assert.ok(!args.includes("-C"));
    assert.equal(new CodexChatEngine({ resumeRef: "--last" }).resumeRef, "");
  });

  it("bilinmeyen kum havuzu kipi varsayılana düşer", () => {
    assert.equal(new CodexChatEngine({ sandbox: "yok" }).sandbox, "workspace-write");
  });
});

describe("handleChatQuery", () => {
  it("ilk çağrı oturum kimliğini saklar, ikinci çağrı sürdürür; init_prompt yalnız ilkinde", async () => {
    const { deps, calls, dir } = setup();
    const res1 = fakeRes();
    await handleChatQuery({ body: { session_id: "main", message: "selam", init_prompt: "TANIM", model: "opus" } }, res1, deps);
    assert.equal(res1.statusCode, 200);
    assert.equal(res1.body.answer, "merhaba");
    assert.equal(res1.body.engine, "codex");
    assert.equal(calls.runs[0].prompt, "TANIM\n\nselam");
    assert.equal(calls.runs[0].model, "", "Claude takma adı Codex'e geçmez");
    assert.equal(calls.runs[0].cwd, "/kok");
    assert.equal(JSON.parse(readFileSync(join(dir, "main.codex-thread.json"), "utf8")).thread_id, "th-0000-1111");

    await handleChatQuery({ body: { session_id: "main", message: "devam", init_prompt: "TANIM" } }, fakeRes(), deps);
    assert.equal(calls.runs[1].prompt, "devam");
    assert.deepEqual(calls.runs[1].args.slice(0, 2), ["exec", "resume"]);
    assert.equal(calls.released, 2);

    deps.threads.reset("main");
    assert.equal(existsSync(join(dir, "main.codex-thread.json")), false);
  });

  it("bare çağrı oturum saklamaz; kısıtlı perm_mode read-only koşar; BRIDGE_CHAT_MODEL geçer", async () => {
    const { deps, calls, dir } = setup({ env: { BRIDGE_CHAT_MODEL: "gpt-6-luna" } });
    await handleChatQuery({ body: { session_id: "scan_1", message: "x", bare: true, perm_mode: "plan" } }, fakeRes(), deps);
    assert.ok(calls.runs[0].args.includes('sandbox_mode="read-only"'));
    assert.equal(calls.runs[0].model, "gpt-6-luna");
    assert.equal(existsSync(join(dir, "scan_1.codex-thread.json")), false);
  });

  it("effort yalnız thinking açıkken gider", async () => {
    const { deps, calls } = setup();
    await handleChatQuery({ body: { message: "x", effort: "high" } }, fakeRes(), deps);
    await handleChatQuery({ body: { message: "x", effort: "high", thinking: true } }, fakeRes(), deps);
    assert.equal(calls.runs[0].effort, "");
    assert.equal(calls.runs[1].effort, "high");
  });

  it("motor hatası türe göre durum kodu + engine_error; kök dışı yol 400", async () => {
    const { deps } = setup({ result: { ok: false, kind: FailureKind.AUTH, detail: "Not logged in" } });
    const res = fakeRes();
    await handleChatQuery({ body: { message: "x" } }, res, deps);
    assert.equal(res.statusCode, 401);
    assert.equal(res.body.engine_error, FailureKind.AUTH);
    const bad = fakeRes();
    await handleChatQuery({ body: { message: "x", project_path: "/baska" } }, bad, deps);
    assert.equal(bad.statusCode, 400);
  });
});
