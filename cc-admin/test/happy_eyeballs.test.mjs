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

import { describe, it, after } from "node:test";
import assert from "node:assert/strict";
import net from "node:net";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import {
  applyConnectStrategy,
  STRATEGY_HAPPY_EYEBALLS,
  STRATEGY_IPV4_FIRST,
  STRATEGY_UNAVAILABLE,
} from "../src/net/happy_eyeballs.mjs";
import { cliEnvFor, loadConfig } from "../src/config.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");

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

// ══════════════════════════════════════════════════════════════════════
// REGRESYON — stratejiyi uygulaması gereken İKİNCİ süreç: hook
// ══════════════════════════════════════════════════════════════════════
//
// 2026-08-19 arızası: `applyConnectStrategy` yalnızca `src/server.mjs`te
// çağrılıyordu. Oysa BLOCK/CONFIRM bildirimini GÖNDEREN süreç servis değil,
// her araç çağrısında doğan `hooks/pre_tool_use.mjs` sürecidir. Hook, ölü
// IPv6 yolunda zaman aşımına düşüyor; mesaj kuyruğa yazılırken onay jetonu
// maskeleniyordu (`queue_mask.mjs`) — yani owner'e giden kopyada JETON YOKTU
// ve BLOCK fiilen onaylanamıyordu.
//
// Bu testler kaynak metnine değil, HOOK SÜRECİNİN GERÇEK DURUMUNA bakar:
// alt süreç başlatılır, çıkışında `net.getDefaultAutoSelectFamily()` okunur.
// Çağrı silinirse/yeri kayarsa test kırılır.

const tempDirs = [];
after(() => { for (const d of tempDirs) rmSync(d, { recursive: true, force: true }); });

function tempDir() {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-hook-"));
  tempDirs.push(dir);
  return dir;
}

/**
 * Hook'u ayrı bir süreçte koşturur ve o sürecin autoSelectFamily durumunu
 * döndürür. Sonuç dosyaya SENKRON yazılır: `process.stdout` boru hattında
 * asenkrondur ve `exit` işleyicisinden yapılan yazma kaybolabilir.
 */
function runHook(command) {
  const dir = tempDir();
  const resultPath = join(dir, "autoselect.txt");
  const hookPath = join(ROOT, "hooks", "pre_tool_use.mjs");

  const wrapper = `
    import net from "node:net";
    import { writeFileSync } from "node:fs";
    process.on("exit", () => {
      writeFileSync(${JSON.stringify(resultPath)}, String(net.getDefaultAutoSelectFamily()));
    });
    await import(${JSON.stringify(hookPath)});
  `;

  const payload = JSON.stringify({
    session_id: "happy-eyeballs-testi",
    tool_name: "Bash",
    tool_input: { command },
    cwd: dir,
  });

  let status = 0;
  try {
    execFileSync(process.execPath, ["--input-type=module", "-e", wrapper], {
      input: payload,
      stdio: ["pipe", "pipe", "pipe"],
      env: {
        PATH: process.env.PATH ?? "/usr/bin:/bin",
        // Telegram AYARI YOK → NullNotifier → test hiçbir ağ isteği yapmaz.
        CC_ADMIN_CONFIRM_SECRET: "test-onay-sirri-32-karakterden-uzun",
        CC_ADMIN_STATE_DIR: dir,
        CC_ADMIN_LOG_DIR: dir,
        CC_ADMIN_PATTERNS_PATH: join(ROOT, "lockout_patterns.json"),
        CC_ADMIN_DISABLED_FLAG: join(dir, "DISABLED"),
        // Journal aynası kapalı: test `systemd-cat` çağırmasın.
        CC_ADMIN_AUDIT_JOURNAL: "false",
        // BLOCK'ta hook artık onay BEKLER (CCA-CONFIRM-WAIT); test 1 sn
        // bekleyip süre dolumu reddiyle (exit 2) çıksın.
        CC_ADMIN_CONFIRM_WAIT_SECONDS: "1",
        CC_ADMIN_CONFIRM_POLL_MS: "50",
      },
    });
  } catch (err) {
    status = err.status ?? 1;
  }

  return { autoSelect: readFileSync(resultPath, "utf-8"), status };
}

describe("PreToolUse hook — bildirimi GÖNDEREN süreçte strateji açık mı", () => {
  it("hook süreci autoSelectFamily'yi açar (FREE karar yolunda)", () => {
    const { autoSelect, status } = runHook("echo merhaba");
    assert.equal(status, 0, "FREE komut hook'tan geçmeliydi");
    assert.equal(
      autoSelect, "true",
      "hook süreci varsayılan `verbatim` DNS sırasında kaldı — Telegram bildirimi ölü IPv6 yolunda zaman aşımına düşer",
    );
  });

  it("BLOCK kararı verilirken de açık (bildirimin GERÇEKTEN atıldığı yol)", () => {
    // Asıl önemli yol budur: burada `TelegramNotifier.send` çağrılır.
    const { autoSelect, status } = runHook("systemctl stop cloudflared");
    assert.equal(status, 2, "BLOCK komutu reddedilmeliydi");
    assert.equal(autoSelect, "true", "BLOCK yolunda strateji uygulanmamış");
  });
});

describe("cliEnvFor — ayar, ona ihtiyacı olan sürece ULAŞIYOR mu", () => {
  it("bağlantı bekleme süresi hook alt sürecine aktarılır", () => {
    // Aktarılmazsa hook koddaki varsayılanı kullanır ve owner'in
    // /etc/cc-admin.env'de yaptığı ayar yalnızca servise uygulanır —
    // tam da işe yaramadığı yerde.
    const config = loadConfig({ CC_ADMIN_CONNECT_ATTEMPT_TIMEOUT_MS: "400" });
    assert.equal(cliEnvFor(config).CC_ADMIN_CONNECT_ATTEMPT_TIMEOUT_MS, "400");
  });
});
