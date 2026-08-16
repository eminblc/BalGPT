/**
 * Giden bağlantı stratejisi — HER İKİ DALIN da seçilebildiğinin kanıtı.
 *
 * Bu dosyanın varlık sebebi, düzeltilen arızanın doğasıdır: strateji yanlış
 * seçilirse hiçbir şey PATLAMAZ — yalnızca Telegram bildirimleri sessizce
 * gitmez. Sessiz arızayı ancak açık bir test yakalar.
 *
 * Sahte `net`/`dns` modülleriyle çalışılır (DIP): gerçek süreç genelindeki
 * ayarı değiştirmek, testleri birbirine bağlar ve koşum sırasına bağımlı
 * kılardı.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";
import net from "node:net";

import {
  applyConnectStrategy,
  STRATEGY_HAPPY_EYEBALLS,
  STRATEGY_IPV4_FIRST,
  STRATEGY_UNAVAILABLE,
} from "../src/net/happy_eyeballs.mjs";

/** `setDefaultAutoSelectFamily` DESTEKLEYEN node (18.13+) taklidi. */
function modernNet() {
  const calls = { family: [], timeout: [] };
  return {
    calls,
    setDefaultAutoSelectFamily(value) { calls.family.push(value); },
    setDefaultAutoSelectFamilyAttemptTimeout(value) { calls.timeout.push(value); },
  };
}

/** API'si OLMAYAN eski node taklidi. */
function legacyNet() {
  return {};
}

function fakeDns() {
  const calls = [];
  return { calls, setDefaultResultOrder(order) { calls.push(order); } };
}

describe("applyConnectStrategy — tercih edilen dal (Happy Eyeballs)", () => {
  it("API varsa autoSelectFamily açılır, ipv4first'e DÜŞÜLMEZ", () => {
    const netModule = modernNet();
    const dnsModule = fakeDns();

    const result = applyConnectStrategy({ netModule, dnsModule, attemptTimeoutMs: 250 });

    assert.equal(result.strategy, STRATEGY_HAPPY_EYEBALLS);
    assert.equal(result.fallback, false);
    assert.deepEqual(netModule.calls.family, [true]);
    assert.deepEqual(
      dnsModule.calls, [],
      "Happy Eyeballs seçildiyse DNS sırasına DOKUNULMAMALI — ipv4first IPv6'yı kalıcı olarak gömerdi",
    );
  });

  it("aileler arası bekleme süresi uygulanır", () => {
    const netModule = modernNet();
    const result = applyConnectStrategy({ netModule, dnsModule: fakeDns(), attemptTimeoutMs: 400 });
    assert.deepEqual(netModule.calls.timeout, [400]);
    assert.equal(result.attemptTimeoutMs, 400);
  });

  it("çok küçük bekleme süresi node'u patlatmadan alt sınıra çekilir", () => {
    const netModule = modernNet();
    const result = applyConnectStrategy({ netModule, dnsModule: fakeDns(), attemptTimeoutMs: 1 });
    assert.ok(result.attemptTimeoutMs >= 10, "node < 10 ms değerini reddeder");
    assert.equal(result.strategy, STRATEGY_HAPPY_EYEBALLS);
  });

  it("bekleme süresi ayarlanamasa bile strateji AKTİF kalır", () => {
    const netModule = {
      setDefaultAutoSelectFamily() { /* ok */ },
      setDefaultAutoSelectFamilyAttemptTimeout() { throw new Error("desteklenmiyor"); },
    };
    const result = applyConnectStrategy({ netModule, dnsModule: fakeDns() });
    assert.equal(result.strategy, STRATEGY_HAPPY_EYEBALLS, "ikincil ayar, birincil stratejiyi düşürmemeli");
    assert.equal(result.attemptTimeoutMs, null);
  });
});

describe("applyConnectStrategy — geçici çare dalı (ipv4first)", () => {
  it("API yoksa ipv4first'e düşer ve bunu AÇIKÇA bildirir", () => {
    const dnsModule = fakeDns();

    const result = applyConnectStrategy({ netModule: legacyNet(), dnsModule });

    assert.equal(result.strategy, STRATEGY_IPV4_FIRST);
    assert.equal(result.fallback, true, "geçici çare olduğu ize yazılmalı");
    assert.deepEqual(dnsModule.calls, ["ipv4first"]);
    assert.match(result.detail, /GEÇİCİ ÇARE/, "gerekçe metni geçiciliği söylemeli");
    assert.match(result.detail, /router/i, "üst kaynak sorunun nerede olduğu yazılmalı");
  });

  it("hiçbir API yoksa sessiz kalmaz — unavailable bildirilir", () => {
    const result = applyConnectStrategy({ netModule: {}, dnsModule: {} });
    assert.equal(result.strategy, STRATEGY_UNAVAILABLE);
    assert.equal(result.fallback, true);
  });

  it("ayar fırlatsa bile ASLA istisna sızdırmaz (servis başlamamazlık etmemeli)", () => {
    const netModule = { setDefaultAutoSelectFamily() { throw new Error("boom"); } };
    const result = applyConnectStrategy({ netModule, dnsModule: {} });
    assert.equal(result.strategy, STRATEGY_UNAVAILABLE);
    assert.match(result.detail, /boom/);
  });
});

describe("çalışma zamanı tespiti — HEDEF makinedeki gerçek node", () => {
  it("bu node Happy Eyeballs'u destekliyor (yoksa dağıtım geçici çareye düşer)", () => {
    // Bilgi amaçlı DEĞİL, sözleşme: hedef makine 18.19.1 ve API oradadır.
    // Bu iddia bozulursa (node düşürülürse) uyarı testten gelir.
    assert.equal(
      typeof net.setDefaultAutoSelectFamily, "function",
      `node ${process.version}: setDefaultAutoSelectFamily yok — servis ipv4first'e düşecek`,
    );

    const result = applyConnectStrategy({ attemptTimeoutMs: 250 });
    assert.equal(result.strategy, STRATEGY_HAPPY_EYEBALLS);
    assert.equal(result.nodeVersion, process.version);

    // Gerçekten süreç genelinde uygulandı mı?
    if (typeof net.getDefaultAutoSelectFamily === "function") {
      assert.equal(net.getDefaultAutoSelectFamily(), true, "ayar süreç genelinde etkili olmalı");
    }
  });
});
