/**
 * CCA-HOOK-ONFAILURE-1 — cc_admin hook sözleşmesi: CLI tarafında da fail-closed.
 *
 * Ölçüm (2026-12-14, gerçek ikililer, sahte API sunucusu — `tools/cli_hook_probe.mjs`):
 *   • 2.1.282 / 2.1.296 / 2.1.332'de `onFailure` yoksa zaman aşımına düşen ya da
 *     çöken (exit 1) PreToolUse hook'u araç çağrısını ENGELLEMEZ → araç çalışır.
 *   • `onFailure: "block"` 2.1.295+ sürümlerinde zaman aşımı ve çökmeyi RED yapar.
 *   • 2.1.282 bilinmeyen alanı sessizce yok sayar (ayarı reddedip hook'ları
 *     düşürmez) — alan eklemek eski CLI'da zararsızdır, koruma yalnız pin ile gelir.
 * Bu yüzden iki şey BİRLİKTE doğru olmalı: settings.json'daki her PreToolUse
 * hook'u `onFailure: "block"` taşır VE pinlenen CLI ≥ 2.1.295'tir.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const MIN_CLI = [2, 1, 295];

const readJson = (...parts) => JSON.parse(readFileSync(join(ROOT, ...parts), "utf-8"));
const parseVersion = (v) => String(v).split(".").map(Number);
const atLeast = (v, min) => {
  const a = parseVersion(v);
  for (let i = 0; i < min.length; i += 1) {
    if (a[i] !== min[i]) return a[i] > min[i];
  }
  return true;
};

describe("claude/settings.json — hook başarısızlığı CLI'da da RED", () => {
  const settings = readJson("claude", "settings.json");
  const preToolUse = settings.hooks?.PreToolUse ?? [];
  const hooks = preToolUse.flatMap((m) => m.hooks ?? []);

  it("en az bir PreToolUse hook'u tanımlı", () => {
    assert.ok(hooks.length > 0);
  });

  it("her PreToolUse hook'u onFailure: \"block\" taşır (zaman aşımı/çökme araç çalıştırmaz)", () => {
    for (const hook of hooks) {
      assert.equal(hook.onFailure, "block", `onFailure eksik/yanlış: ${hook.command}`);
    }
  });

  it("hook asenkron değildir (async/asyncRewake onFailure'ı geçersiz kılar)", () => {
    for (const hook of hooks) {
      assert.notEqual(hook.async, true);
      assert.notEqual(hook.asyncRewake, true);
    }
  });

  it("matcher her aracı kapsar (\".*\")", () => {
    for (const m of preToolUse) assert.equal(m.matcher, ".*");
  });
});

describe("package.json — CLI pini onFailure'ı tanıyan sürüm", () => {
  const pkg = readJson("package.json");
  const pin = pkg.dependencies?.["@anthropic-ai/claude-code"];

  it("caret/aralıksız sabit sürümdür", () => {
    assert.match(pin, /^\d+\.\d+\.\d+$/, `pin sabit olmalı: ${pin}`);
  });

  it(`≥ ${MIN_CLI.join(".")} (onFailure alanını tanıyan ilk sürüm)`, () => {
    assert.ok(atLeast(pin, MIN_CLI), `CLI pini ${pin} < ${MIN_CLI.join(".")}: onFailure yok sayılır, kanal fail-open kalır`);
  });
});
