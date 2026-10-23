/**
 * EXEC-ENGINE-PLUGGABLE-001 — `POST /engine/query` uç sözleşmesi ve ProjectPathPolicy.
 * express gerekmez: rota sahte bir `app` ile kaydedilir, istek/yanıt taklit edilir.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { STATUS_BY_KIND, registerEngineRoutes } from "../_engine_route.js";
import { ProjectPathPolicy } from "../_project_path.js";
import { FailureKind } from "../engines/failure_kinds.js";
import { createDefaultEngineRegistry } from "../engines/registry.js";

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

function setup({ result = { ok: true, answer: "iş bitti\nSTATUS: ok", usage: null, modelId: "m" }, admitted = true, pathOk = true } = {}) {
  const routes = {};
  const app = { post: (path, ...handlers) => { routes[path] = handlers; } };
  const calls = { released: 0, runs: [], logs: [] };
  const deps = {
    authenticate: (_req, _res, next) => next(),
    registry: createDefaultEngineRegistry(),
    runner: {
      run: async (engine, t) => {
        calls.runs.push({ engine: engine.id, ...t });
        const proc = { pid: 1 };
        t.track.start(proc);
        calls.trackedDuringRun = deps.activeProcesses.get(t.sessionId)?.proc === proc;
        t.track.end(proc);
        return result;
      },
    },
    pathPolicy: { resolve: (p) => (pathOk ? { ok: true, path: `/real${p}` } : { ok: false, error: "Proje dizini izin verilen alanın dışında" }) },
    cliGate: { acquire: async () => admitted, release: () => { calls.released += 1; } },
    activeProcesses: new Map(),
    cancelledSessions: new Set(),
    sanitize: (m) => m,
    logError: (...a) => calls.logs.push(a),
    defaultTimeoutMs: 1000,
    maxTimeoutMs: 5000,
  };
  registerEngineRoutes(app, deps);
  const handler = routes["/engine/query"].at(-1);
  const send = async (body) => {
    const res = fakeRes();
    await handler({ body, socket: { destroyed: false } }, res);
    return res;
  };
  return { routes, deps, calls, send };
}

const BODY = { engine: "codex", session_id: "executor_SEC-1", message: "görev", project_path: "/p/proj", model: "gpt-5", effort: "high", timeout_ms: 2000 };

describe("POST /engine/query", () => {
  it("kimlik doğrulaması zincirde (authenticate ilk işleyici)", () => {
    const { routes, deps } = setup();
    assert.equal(routes["/engine/query"][0], deps.authenticate);
  });

  it("başarı: motor, model, effort, süre ve cwd runner'a gider; yuva bırakılır", async () => {
    const { send, calls, deps } = setup();
    const res = await send(BODY);
    assert.equal(res.statusCode, 200);
    assert.deepEqual(res.body, { answer: "iş bitti\nSTATUS: ok", session_id: "executor_SEC-1", usage: null, model_id: "m", engine: "codex" });
    const run = calls.runs[0];
    assert.equal(run.engine, "codex");
    assert.equal(run.cwd, "/real/p/proj");
    assert.equal(run.model, "gpt-5");
    assert.equal(run.effort, "high");
    assert.equal(run.timeoutMs, 2000);
    assert.equal(calls.released, 1);
    assert.equal(calls.trackedDuringRun, true);   // /cancel süreci bulabilir
    assert.equal(deps.activeProcesses.size, 0);
  });

  it("tavan üstü / geçersiz süre ve bilinmeyen effort varsayılana düşer", async () => {
    const { send, calls } = setup();
    await send({ ...BODY, timeout_ms: 999999, effort: "turbo" });
    assert.equal(calls.runs[0].timeoutMs, 1000);
    assert.equal(calls.runs[0].effort, "");
  });

  it("bilinmeyen motor / eksik mesaj / kötü session_id / izinsiz dizin → 400, runner çağrılmaz", async () => {
    for (const [body, pathOk] of [
      [{ ...BODY, engine: "claude-code" }, true],
      [{ ...BODY, message: "" }, true],
      [{ ...BODY, session_id: "../x" }, true],
      [BODY, false],
    ]) {
      const { send, calls } = setup({ pathOk });
      const res = await send(body);
      assert.equal(res.statusCode, 400, JSON.stringify(body));
      assert.equal(calls.runs.length, 0);
      assert.equal(calls.released, 0);
    }
  });

  it("kapak dolu → 429 + Retry-After", async () => {
    const { send, calls } = setup({ admitted: false });
    const res = await send(BODY);
    assert.equal(res.statusCode, 429);
    assert.equal(res.headers["Retry-After"], "30");
    assert.equal(calls.runs.length, 0);
  });

  for (const [kind, status] of Object.entries(STATUS_BY_KIND)) {
    it(`motor hatası ${kind} → ${status} + engine_error`, async () => {
      const { send, calls } = setup({ result: { ok: false, kind, detail: "ayrıntı" } });
      const res = await send(BODY);
      assert.equal(res.statusCode, status);
      assert.equal(res.body.engine_error, kind);
      assert.equal(res.body.engine, "codex");
      assert.equal(res.body.cli_tail, "ayrıntı");
      assert.equal(calls.released, 1);
      assert.equal(calls.logs[0][1], `ENGINE_${kind.toUpperCase()}`);
    });
  }

  it("kota ve kimlik koşu düzeyinde ayrı durum kodlarıyla döner", () => {
    assert.equal(STATUS_BY_KIND[FailureKind.AUTH], 401);
    assert.equal(STATUS_BY_KIND[FailureKind.QUOTA], 503);
  });

  it("/cancel ile durdurulan oturum cancelled döner", async () => {
    const { send, deps } = setup({ result: { ok: false, kind: FailureKind.CLI_ERROR, detail: "SIGTERM" } });
    deps.cancelledSessions.add("executor_SEC-1");
    const res = await send(BODY);
    assert.equal(res.statusCode, 200);
    assert.equal(res.body.cancelled, true);
    assert.equal(deps.cancelledSessions.size, 0);
  });
});

describe("ProjectPathPolicy (C2 / G1)", () => {
  const fs = (real) => ({ exists: () => true, realpath: (p) => real ?? p, isDirectory: () => true });

  it("izinli kök altındaki dizin kabul, gerçek yol döner", () => {
    const policy = new ProjectPathPolicy({ rootDir: "/srv/root", projectsDir: "/srv/projects", fs: fs() });
    assert.deepEqual(policy.resolve("/srv/projects/app"), { ok: true, path: "/srv/projects/app" });
  });

  it("'..' segmenti, kök dışı symlink hedefi, benzer adlı kardeş dizin, boş yol reddedilir", () => {
    const policy = new ProjectPathPolicy({ rootDir: "/srv/root", projectsDir: "/srv/projects", fs: fs() });
    assert.equal(policy.resolve("/srv/projects/../etc").ok, false);
    assert.equal(policy.resolve("/srv/root-evil/x").ok, false);
    assert.equal(policy.resolve("").ok, false);
    const symlinked = new ProjectPathPolicy({ rootDir: "/srv/root", fs: fs("/etc") });
    assert.equal(symlinked.resolve("/srv/root/link").ok, false);
  });

  it("PROJECTS_DIR boşsa yalnız ROOT_DIR", () => {
    const policy = new ProjectPathPolicy({ rootDir: "/srv/root", fs: fs() });
    assert.equal(policy.resolve("/srv/projects/app").ok, false);
    assert.equal(policy.resolve("/srv/root/sub").ok, true);
  });
});
