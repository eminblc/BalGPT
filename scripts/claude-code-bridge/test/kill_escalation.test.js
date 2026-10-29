/**
 * BUG-BR-3 / AUDIT-003 — SIGTERM → grace → SIGKILL yükseltme testleri.
 *
 * Çalıştırma:  node --test scripts/claude-code-bridge/test/
 * Bağımlılık yok (yalnızca node:test + node:assert).
 *
 * Odak: grace dolduğunda direnen sürecin GERÇEKTEN SIGKILL aldığı, grace içinde
 * kendiliğinden ölen sürece DOKUNULMADIĞI (pid geri dönüşümünde yanlış süreci
 * öldürmek buradaki en ciddi risk) ve timer'ın `unref()` edildiği.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { scheduleKillEscalation } from "../_kill_escalation.js";

/** Node ChildProcess'in bu modülün kullandığı yüzeyini taklit eder. */
function fakeProc({ alive = true, pid = 4242, killThrows = false } = {}) {
  return {
    pid,
    exitCode: alive ? null : 0,
    signalCode: null,
    signals: [],
    kill(sig) {
      if (killThrows) throw new Error("ESRCH");
      this.signals.push(sig);
      this.signalCode = sig;
    },
    die(code = 143) { this.exitCode = code; },
  };
}

/** Zamanlayıcıyı elle tetikleyebilmek için sahte setTimeout. */
function manualTimer() {
  const state = { fire: null, delay: null, unrefCount: 0 };
  const factory = (fn, delay) => {
    state.fire = fn;
    state.delay = delay;
    return { unref() { state.unrefCount += 1; } };
  };
  return { state, factory };
}

describe("scheduleKillEscalation", () => {
  it("grace dolduğunda hâlâ yaşayan sürece SIGKILL gönderir ve onKill'i çağırır", () => {
    const proc = fakeProc();
    const { state, factory } = manualTimer();
    const killed = [];

    const timer = scheduleKillEscalation({
      proc, graceMs: 10000, onKill: (pid) => killed.push(pid), timerFactory: factory,
    });

    assert.ok(timer, "yaşayan süreç için timer kurulmalı");
    assert.equal(state.delay, 10000);
    assert.deepEqual(proc.signals, [], "timer dolmadan sinyal gönderilmemeli");

    state.fire();
    assert.deepEqual(proc.signals, ["SIGKILL"]);
    assert.deepEqual(killed, [4242], "onKill pid ile çağrılmalı (log satırı için)");
  });

  it("grace içinde kendiliğinden ölen sürece SIGKILL göndermez", () => {
    const proc = fakeProc();
    const { state, factory } = manualTimer();
    const killed = [];

    scheduleKillEscalation({ proc, graceMs: 10000, onKill: (pid) => killed.push(pid), timerFactory: factory });
    proc.die();          // SIGTERM'e uyup çıktı
    state.fire();

    assert.deepEqual(proc.signals, [], "ölü pid'e sinyal atmak yanlış süreci öldürebilir");
    assert.deepEqual(killed, []);
  });

  it("signalCode dolmuşsa (zaten sinyalle ölmüş) yükseltme yapmaz", () => {
    const proc = fakeProc();
    proc.signalCode = "SIGTERM";
    const { state, factory } = manualTimer();

    const timer = scheduleKillEscalation({ proc, graceMs: 10000, timerFactory: factory });
    assert.equal(timer, null, "ölü süreç için timer hiç kurulmamalı");
    assert.equal(state.fire, null);
  });

  it("timer unref edilir — bekleyen yükseltme Bridge'in kapanmasını geciktirmez", () => {
    const { state, factory } = manualTimer();
    scheduleKillEscalation({ proc: fakeProc(), graceMs: 10000, timerFactory: factory });
    assert.equal(state.unrefCount, 1);
  });

  it("onKill fırlatırsa yükseltme yine de tamamlanmış sayılır (log hatası kill'i bozmaz)", () => {
    const proc = fakeProc();
    const { state, factory } = manualTimer();

    scheduleKillEscalation({
      proc, graceMs: 10000, timerFactory: factory,
      onKill: () => { throw new Error("bridge.log yazılamadı"); },
    });

    assert.doesNotThrow(() => state.fire());
    assert.deepEqual(proc.signals, ["SIGKILL"]);
  });

  it("kill() ESRCH fırlatırsa yutulur (süreç arada kaybolmuş olabilir)", () => {
    const proc = fakeProc({ killThrows: true });
    const { state, factory } = manualTimer();

    scheduleKillEscalation({ proc, graceMs: 10000, timerFactory: factory });
    assert.doesNotThrow(() => state.fire());
  });

  it("gerçek setTimeout ile de çalışır (varsayılan timerFactory)", async () => {
    const proc = fakeProc();
    const timer = scheduleKillEscalation({ proc, graceMs: 5 });
    await new Promise((r) => setTimeout(r, 30));
    assert.deepEqual(proc.signals, ["SIGKILL"]);
    clearTimeout(timer);
  });
});

describe("killProcessTree (EXEC-FORCE-CANCEL-1)", () => {
  it("killGroup işaretli süreçte sinyal gruba (-pid) gider, süreç kendisi ayrıca sinyal almaz", async () => {
    const { killProcessTree } = await import("../_kill_escalation.js");
    const proc = fakeProc({ pid: 777 });
    proc.killGroup = true;
    const sent = [];
    killProcessTree(proc, "SIGTERM", (pid, sig) => sent.push([pid, sig]));
    assert.deepEqual(sent, [[-777, "SIGTERM"]]);
    assert.deepEqual(proc.signals, []);
  });

  it("grup sinyali düşerse tek sürece düşer", async () => {
    const { killProcessTree } = await import("../_kill_escalation.js");
    const proc = fakeProc({ pid: 778 });
    proc.killGroup = true;
    killProcessTree(proc, "SIGKILL", () => { throw new Error("ESRCH"); });
    assert.deepEqual(proc.signals, ["SIGKILL"]);
  });

  it("işaretsiz süreçte yalnız süreç öldürülür (grup sinyali hiç denenmez)", async () => {
    const { killProcessTree } = await import("../_kill_escalation.js");
    const proc = fakeProc({ pid: 779 });
    const sent = [];
    killProcessTree(proc, "SIGTERM", (pid, sig) => sent.push([pid, sig]));
    assert.deepEqual(sent, []);
    assert.deepEqual(proc.signals, ["SIGTERM"]);
  });

  it("yükseltme işaretli süreçte SIGKILL'i gruba gönderir", () => {
    const proc = fakeProc({ pid: 780 });
    proc.killGroup = true;
    const t = manualTimer();
    const sent = [];
    scheduleKillEscalation({ proc, graceMs: 10, timerFactory: t.factory, processKill: (pid, sig) => sent.push([pid, sig]) });
    t.state.fire();
    assert.deepEqual(sent, [[-780, "SIGKILL"]]);
  });
});
