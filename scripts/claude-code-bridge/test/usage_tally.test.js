/**
 * EXEC-TOKEN-USAGE-SUM-1 — Bridge, bir oturumdaki BÜTÜN `result` olaylarının
 * usage'ını toplar; maliyet biriken toplamdır (son değer, toplanmaz).
 * Çalıştırma: node --test scripts/claude-code-bridge/test/
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { UsageTally, usageFieldsOf } from "../_usage_tally.js";

function assistant(id, usage, extra = {}) {
  return { type: "assistant", message: { id, model: "claude-x", usage, content: [] }, ...extra };
}

function result(usage, totalCostUsd, numTurns, modelUsage = undefined) {
  return { type: "result", result: "tamam", usage, total_cost_usd: totalCostUsd, num_turns: numTurns, modelUsage };
}

describe("UsageTally", () => {
  it("iki result olaylı akışta usage'ı toplar, maliyeti son değerden alır", () => {
    const tally = new UsageTally();
    // 1. parça: ana tur (arka plan görevi başlatıldı)
    tally.add(assistant("m1", { input_tokens: 3, cache_read_input_tokens: 10_000, cache_creation_input_tokens: 5_000, output_tokens: 40 }));
    tally.add(assistant("m2", { input_tokens: 2, cache_read_input_tokens: 15_000, cache_creation_input_tokens: 300, output_tokens: 60 }));
    tally.add(result({ input_tokens: 5, cache_read_input_tokens: 25_000, cache_creation_input_tokens: 5_300, output_tokens: 100 }, 0.12, 2));
    // 2. parça: <task-notification> devamı
    tally.add(assistant("m3", { input_tokens: 1, cache_read_input_tokens: 15_300, cache_creation_input_tokens: 700, output_tokens: 20 }));
    tally.add(result({ input_tokens: 1, cache_read_input_tokens: 15_300, cache_creation_input_tokens: 700, output_tokens: 20 }, 0.15, 1,
      { "claude-x": { inputTokens: 6, costUSD: 0.15 } }));

    assert.deepEqual(tally.usage, {
      input_tokens: 6,
      output_tokens: 120,
      cache_read_input_tokens: 40_300,
      cache_creation_input_tokens: 6_000,
    });
    const stats = tally.stats();
    assert.equal(stats.cost_usd, 0.15, "total_cost_usd biriken toplamdır; 0.27 çift sayım olurdu");
    assert.equal(stats.num_turns, 3);
    assert.equal(stats.result_count, 2);
    assert.equal(stats.api_calls, 3);
    assert.equal(stats.ctx_first, 15_003);
    assert.equal(stats.ctx_last, 16_001);
    assert.deepEqual(stats.model_usage, { "claude-x": { inputTokens: 6, costUSD: 0.15 } });
  });

  it("tek result'ta eski davranışla aynı usage'ı döndürür", () => {
    const tally = new UsageTally();
    const usage = { input_tokens: 2, output_tokens: 5, cache_read_input_tokens: 7, cache_creation_input_tokens: 9 };
    tally.add(result(usage, 0.01, 1));
    assert.deepEqual(tally.usage, usage);
  });

  it("result yoksa usage null; bağlam ölçümü yine de assistant olaylarından gelir", () => {
    const tally = new UsageTally();
    tally.add(assistant("m1", { input_tokens: 1, cache_read_input_tokens: 100, cache_creation_input_tokens: 10, output_tokens: 3 }));
    assert.equal(tally.usage, null);
    const stats = tally.stats();
    assert.equal(stats.ctx_first, 111);
    assert.equal(stats.cost_usd, null);
    assert.equal(stats.result_count, 0);
  });

  it("aynı mesaj kimliği tek çağrı sayılır; alt ajan ve sentetik olaylar bağlam ölçümüne girmez", () => {
    const tally = new UsageTally();
    tally.add(assistant("m1", { input_tokens: 1, cache_read_input_tokens: 100, cache_creation_input_tokens: 0, output_tokens: 1 }));
    tally.add(assistant("m1", { input_tokens: 1, cache_read_input_tokens: 100, cache_creation_input_tokens: 0, output_tokens: 9 }));
    tally.add(assistant("s1", { input_tokens: 1, cache_read_input_tokens: 90_000, cache_creation_input_tokens: 0, output_tokens: 1 },
      { parent_tool_use_id: "toolu_1" }));
    tally.add({ type: "assistant", message: { id: "x", model: "<synthetic>", usage: { input_tokens: 0 } } });
    const stats = tally.stats();
    assert.equal(stats.api_calls, 1);
    assert.equal(stats.ctx_last, 101);
  });

  it("usageFieldsOf: ölçüm iliştirilmemiş hata gövdeyi değiştirmez", () => {
    assert.deepEqual(usageFieldsOf(new Error("x")), {});
    const err = new Error("y");
    err.usage = { input_tokens: 1 };
    err.usageStats = { cost_usd: 0.5 };
    assert.deepEqual(usageFieldsOf(err), { usage: { input_tokens: 1 }, usage_stats: { cost_usd: 0.5 } });
  });
});
