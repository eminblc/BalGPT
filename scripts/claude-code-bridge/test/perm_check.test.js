/**
 * SEC-SKILL-P16A-028 — /perm_check kanca token'ı ve oturum bazlı kip.
 * Çalıştırma: node --test scripts/claude-code-bridge/test/
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { PermCheckPolicy } from "../_perm_check.js";

describe("PermCheckPolicy", () => {
  it("her örnek farklı, yeterince uzun token üretir", () => {
    const a = new PermCheckPolicy();
    const b = new PermCheckPolicy();
    assert.ok(a.token.length >= 32);
    assert.notEqual(a.token, b.token);
  });

  it("yalnız doğru token'ı kabul eder", () => {
    const p = new PermCheckPolicy({ token: "abc123" });
    assert.equal(p.tokenMatches("abc123"), true);
    assert.equal(p.tokenMatches("abc124"), false);
    assert.equal(p.tokenMatches("abc12"), false);
    assert.equal(p.tokenMatches(undefined), false);
    assert.equal(p.tokenMatches(["abc123"]), false);
  });

  it("kip başlığı bilinen değerse küresel kipe baskındır", () => {
    const p = new PermCheckPolicy();
    assert.equal(p.resolveMode("default", "bypassPermissions"), "default");
    assert.equal(p.resolveMode("acceptEdits", "bypassPermissions"), "acceptEdits");
  });

  it("başlık yok ya da bilinmiyorsa küresel kipe düşer", () => {
    const p = new PermCheckPolicy();
    assert.equal(p.resolveMode(undefined, "default"), "default");
    assert.equal(p.resolveMode("rastgele", "default"), "default");
  });
});
