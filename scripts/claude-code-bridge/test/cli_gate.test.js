/**
 * BUG-BR-4 — global CLI eşzamanlılık tavanı testleri.
 *
 * Çalıştırma:  node --test scripts/claude-code-bridge/test/
 * Bağımlılık yok (yalnızca node:test + node:assert).
 *
 * Odak: tavanın gerçekten bağladığı, dolunca isteğin REDDEDİLMEYİP sıraya
 * alındığı (Python istemcileri `raise_for_status()` kullanıyor), kuyruk da
 * dolduğunda hiçbir sayaç bozulmadan `false` döndüğü ve `release()`'in yuvayı
 * doğrudan sıradakine devrettiği.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { CliConcurrencyGate, GATE_DEFAULTS } from "../_cli_gate.js";

describe("CliConcurrencyGate — yapılandırma", () => {
  it("geçersiz/eksik değerlerde varsayılanlara düşer", () => {
    const gate = new CliConcurrencyGate({ maxConcurrent: NaN, maxQueued: undefined });
    assert.equal(gate.maxConcurrent, GATE_DEFAULTS.maxConcurrent);
    assert.equal(gate.maxQueued, GATE_DEFAULTS.maxQueued);
  });

  it("maxConcurrent en az 1 olur (0/negatif kabul edilmez)", () => {
    assert.equal(new CliConcurrencyGate({ maxConcurrent: 0 }).maxConcurrent, GATE_DEFAULTS.maxConcurrent);
    assert.equal(new CliConcurrencyGate({ maxConcurrent: -3 }).maxConcurrent, GATE_DEFAULTS.maxConcurrent);
  });

  it("maxQueued=0 geçerlidir — tavan dolunca doğrudan reddet", async () => {
    const gate = new CliConcurrencyGate({ maxConcurrent: 1, maxQueued: 0 });
    assert.equal(gate.maxQueued, 0);
    assert.equal(await gate.acquire(), true);
    assert.equal(await gate.acquire(), false);
  });
});

describe("CliConcurrencyGate — tavan", () => {
  it("tavana kadar anında yuva verir", async () => {
    const gate = new CliConcurrencyGate({ maxConcurrent: 3, maxQueued: 5 });
    for (let i = 0; i < 3; i++) assert.equal(await gate.acquire(), true);
    assert.equal(gate.running, 3);
    assert.equal(gate.queued, 0);
  });

  it("tavan dolduğunda reddetmez, sıraya alır", async () => {
    const gate = new CliConcurrencyGate({ maxConcurrent: 1, maxQueued: 4 });
    await gate.acquire();

    let resolved = false;
    const waiting = gate.acquire().then((ok) => { resolved = ok; });

    await Promise.resolve();
    assert.equal(resolved, false, "yuva boşalmadan çözülmemeli");
    assert.equal(gate.queued, 1);

    gate.release();
    await waiting;
    assert.equal(resolved, true);
    assert.equal(gate.queued, 0);
    assert.equal(gate.running, 1, "yuva devredildi — çalışan sayısı sabit kalmalı");
  });

  it("kuyruk da dolduğunda false döner ve sayaçlara dokunmaz", async () => {
    const gate = new CliConcurrencyGate({ maxConcurrent: 1, maxQueued: 1 });
    await gate.acquire();
    gate.acquire();                       // kuyruğa girer (bilerek await edilmiyor)
    assert.equal(gate.queued, 1);

    assert.equal(await gate.acquire(), false);
    assert.equal(gate.running, 1);
    assert.equal(gate.queued, 1, "reddedilen istek kuyruğa eklenmemeli");
  });

  it("FIFO sırayla devreder", async () => {
    const gate = new CliConcurrencyGate({ maxConcurrent: 1, maxQueued: 8 });
    await gate.acquire();

    const order = [];
    const a = gate.acquire().then(() => order.push("a"));
    const b = gate.acquire().then(() => order.push("b"));
    const c = gate.acquire().then(() => order.push("c"));

    gate.release(); await a;
    gate.release(); await b;
    gate.release(); await c;
    assert.deepEqual(order, ["a", "b", "c"]);
  });
});

describe("CliConcurrencyGate — release dayanıklılığı", () => {
  it("fazladan release() sayacı negatife düşürmez", () => {
    const gate = new CliConcurrencyGate({ maxConcurrent: 2, maxQueued: 2 });
    gate.release();
    gate.release();
    assert.equal(gate.running, 0);
  });

  it("acquire/release döngüsü sonrası yuvalar tekrar kullanılabilir", async () => {
    const gate = new CliConcurrencyGate({ maxConcurrent: 2, maxQueued: 0 });
    await gate.acquire();
    await gate.acquire();
    assert.equal(await gate.acquire(), false);

    gate.release();
    assert.equal(await gate.acquire(), true, "boşalan yuva yeniden verilebilmeli");
  });

  it("stats() gözlemlenebilirlik alanlarını verir", async () => {
    const gate = new CliConcurrencyGate({ maxConcurrent: 2, maxQueued: 3 });
    await gate.acquire();
    assert.deepEqual(gate.stats(), {
      running: 1, queued: 0, max_concurrent: 2, max_queued: 3,
    });
  });
});
