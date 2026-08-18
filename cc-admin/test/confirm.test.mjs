/**
 * Onay jetonu + onay kaydı testleri.
 *
 * Kritik davranışlar: jeton komuta bağlıdır, tek kullanımlıktır, süre dolar,
 * BLOCK iki bağımsız jeton ister, imza kurcalanamaz.
 */

import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  ApprovalStore, ConfirmError, ConfirmTicketService, RequestFingerprint, requiredTokens,
} from "../src/guard/confirm.mjs";

const SECRET = "test-confirm-secret-en-az-16-karakter";

let dir;
before(() => { dir = mkdtempSync(join(tmpdir(), "cc-admin-test-")); });
after(() => { rmSync(dir, { recursive: true, force: true }); });

function setup({ now = () => Date.now(), ttlSeconds = 300 } = {}) {
  const tickets = new ConfirmTicketService({ secret: SECRET, ttlSeconds, publicUrl: "https://cc-admin.example.com", now });
  const store = new ApprovalStore({ dir, ttlSeconds, now });
  return { tickets, store };
}

describe("RequestFingerprint", () => {
  it("anahtar sırası parmak izini değiştirmez", () => {
    const a = RequestFingerprint.of("Bash", { command: "ls", timeout: 5 });
    const b = RequestFingerprint.of("Bash", { timeout: 5, command: "ls" });
    assert.equal(a, b);
  });

  it("boşluk farkı parmak izini değiştirmez", () => {
    assert.equal(
      RequestFingerprint.of("Bash", { command: "systemctl  stop   cloudflared" }),
      RequestFingerprint.of("Bash", { command: "systemctl stop cloudflared" }),
    );
  });

  it("farklı komut = farklı parmak izi", () => {
    assert.notEqual(
      RequestFingerprint.of("Bash", { command: "systemctl stop cloudflared" }),
      RequestFingerprint.of("Bash", { command: "systemctl stop cc-admin" }),
    );
  });

  it("araç adı parmak izinin parçası", () => {
    assert.notEqual(
      RequestFingerprint.of("Bash", { command: "x" }),
      RequestFingerprint.of("Write", { command: "x" }),
    );
  });

  // ── Ayraç: ham bayt DEĞİL, kaçış dizisi ───────────────────────────────
  // Ham 0x00 baytı bu dosyayı git için İKİLİ yapıyordu; onay zorlamasının
  // yapıldığı dosyanın yaması ne gözden geçirilebiliyor ne birleştirilebiliyordu.
  // Kaçış dizisine çevrildi. Aşağıdaki üç iddia, çevirinin DAVRANIŞI
  // değiştirmediğini tutar: ayraç hâlâ NUL, parmak izleri hâlâ aynı.

  it("ayraç çalışma zamanında hâlâ NUL (U+0000)", () => {
    const canonical = RequestFingerprint.canonical("Bash", { command: "ls" });
    assert.equal(canonical.charCodeAt("Bash".length), 0);
  });

  it("bilinen parmak izi DEĞİŞMEDİ (kaçış dizisi öncesiyle bit-birebir)", () => {
    // Vektör, ham NUL'lu sürümden alındı. Tutmazsa ayraç sessizce değişmiş
    // demektir: bekleyen her onay kaydı ve dağıtılmış her jeton geçersizleşir.
    assert.equal(
      RequestFingerprint.of("Bash", { command: "systemctl stop cloudflared" }),
      "750e6f2c30e34cf052b083aa4e27959c6dd58d16a9efc297fb3745b565d438ad",
    );
  });

  it("kaynak dosyada ham NUL baytı YOK (git'in düz metin görmesi şart)", () => {
    const bytes = readFileSync(new URL("../src/guard/confirm.mjs", import.meta.url));
    assert.equal(bytes.includes(0), false, "ayraç kaçış dizisiyle yazılmalı, ham baytla değil");
  });
});

describe("ConfirmTicketService", () => {
  it("ürettiği jetonu doğrular", () => {
    const { tickets } = setup();
    const fp = RequestFingerprint.of("Bash", { command: "systemctl stop cloudflared" });
    const { token, nonce } = tickets.mint({ fingerprint: fp, sessionId: "s1", tier: "BLOCK", index: 0 });
    const payload = tickets.verify(token);
    assert.equal(payload.fp, fp);
    assert.equal(payload.sid, "s1");
    assert.equal(payload.n, nonce);
  });

  it("onay bağlantısı public URL ile üretilir", () => {
    const { tickets } = setup();
    const { token, url } = tickets.mint({ fingerprint: "a".repeat(64), sessionId: "s1", tier: "CONFIRM", index: 0 });
    assert.equal(url, `https://cc-admin.example.com/confirm/${token}`);
  });

  it("imza kurcalanırsa reddeder", () => {
    const { tickets } = setup();
    const { token } = tickets.mint({ fingerprint: "b".repeat(64), sessionId: "s1", tier: "CONFIRM", index: 0 });
    const [body] = token.split(".");
    assert.throws(() => tickets.verify(`${body}.AAAA`), (e) => e instanceof ConfirmError && ["bad_signature", "malformed_token"].includes(e.code));
  });

  it("başka anahtarla üretilmiş jetonu reddeder", () => {
    const { tickets } = setup();
    const other = new ConfirmTicketService({ secret: "bambaska-bir-secret-16+", publicUrl: "" });
    const { token } = other.mint({ fingerprint: "c".repeat(64), sessionId: "s1", tier: "CONFIRM", index: 0 });
    assert.throws(() => tickets.verify(token), (e) => e.code === "bad_signature");
  });

  it("süresi dolmuş jetonu reddeder", () => {
    let clock = 1_000_000_000_000;
    const { tickets } = setup({ now: () => clock, ttlSeconds: 300 });
    const { token } = tickets.mint({ fingerprint: "d".repeat(64), sessionId: "s1", tier: "CONFIRM", index: 0 });
    clock += 301_000;
    assert.throws(() => tickets.verify(token), (e) => e.code === "expired");
  });

  it("zayıf secret ile kurulamaz", () => {
    assert.throws(() => new ConfirmTicketService({ secret: "kısa" }));
  });
});

describe("ApprovalStore — CONFIRM (tek jeton)", () => {
  it("jeton kullanılınca onay tamamlanır ve tek kullanımlıktır", () => {
    const { tickets, store } = setup();
    const fp = RequestFingerprint.of("Bash", { command: "systemctl restart cloudflared" });
    const ticket = tickets.mint({ fingerprint: fp, sessionId: "s-confirm", tier: "CONFIRM", index: 0 });

    store.createPending({
      fingerprint: fp, sessionId: "s-confirm", tier: "CONFIRM",
      required: requiredTokens("CONFIRM"), nonces: [ticket.nonce],
      toolName: "Bash", commandPreview: "systemctl restart cloudflared",
    });

    assert.equal(store.consume(fp, "s-confirm"), null, "onaysız tüketilememeli");

    const { satisfied } = store.redeem(tickets.verify(ticket.token));
    assert.equal(satisfied, true);

    const approved = store.consume(fp, "s-confirm");
    assert.ok(approved, "onaylanmış kayıt tüketilebilmeli");
    assert.equal(store.consume(fp, "s-confirm"), null, "ikinci kez tüketilememeli (replay)");
  });

  it("aynı jeton iki kez kullanılamaz", () => {
    const { tickets, store } = setup();
    const fp = RequestFingerprint.of("Bash", { command: "crontab -r" });
    const ticket = tickets.mint({ fingerprint: fp, sessionId: "s2", tier: "CONFIRM", index: 0 });
    store.createPending({ fingerprint: fp, sessionId: "s2", tier: "CONFIRM", required: 1, nonces: [ticket.nonce], toolName: "Bash", commandPreview: "crontab -r" });

    store.redeem(tickets.verify(ticket.token));
    assert.throws(() => store.redeem(tickets.verify(ticket.token)), (e) => e.code === "already_redeemed");
  });

  // 2026-08-16 davranış değişikliği: ilerleme parmak izine bağlı, oturuma
  // değil. Eskiden burada `session_mismatch` beklenirdi ve canlıda şu arızayı
  // üretti — aynı komut farklı bir `-c` ile tekrarlandığında verilmiş onaylar
  // sayılmıyordu (bkz. confirm.mjs "oturum bağı neden kaldırıldı").
  it("farklı oturumda üretilmiş jeton da AYNI parmak izinde sayılır", () => {
    const { tickets, store } = setup();
    const fp = RequestFingerprint.of("Bash", { command: "useradd x" });
    const ticket = tickets.mint({ fingerprint: fp, sessionId: "oturum-A", tier: "CONFIRM", index: 0 });
    store.createPending({ fingerprint: fp, sessionId: "oturum-B", tier: "CONFIRM", required: 1, nonces: [ticket.nonce], toolName: "Bash", commandPreview: "useradd x" });

    const { satisfied } = store.redeem(tickets.verify(ticket.token));
    assert.equal(satisfied, true);
    assert.ok(store.consume(fp, "oturum-C"), "üçüncü bir oturum da tüketebilmeli");
  });

  it("kaydın ÜRETİLDİĞİ oturum saklanır (denetim izi)", () => {
    const { tickets, store } = setup();
    const fp = RequestFingerprint.of("Bash", { command: "usermod -L owner" });
    const ticket = tickets.mint({ fingerprint: fp, sessionId: "koken", tier: "CONFIRM", index: 0 });
    store.createPending({ fingerprint: fp, sessionId: "koken", tier: "CONFIRM", required: 1, nonces: [ticket.nonce], toolName: "Bash", commandPreview: "usermod -L owner" });
    store.redeem(tickets.verify(ticket.token));

    const consumed = store.consume(fp, "baska-oturum");
    assert.equal(consumed.origin_session, "koken");
    assert.equal(consumed.consumed_by_session, "baska-oturum");
  });

  it("bekleyen istek yoksa jeton işe yaramaz", () => {
    const { tickets, store } = setup();
    const ticket = tickets.mint({ fingerprint: "e".repeat(64), sessionId: "s3", tier: "CONFIRM", index: 0 });
    assert.throws(() => store.redeem(tickets.verify(ticket.token)), (e) => e.code === "no_pending_request");
  });
});

describe("ApprovalStore — BLOCK (iki bağımsız jeton)", () => {
  it("tek jeton yetmez, ikisi birden gerekir", () => {
    const { tickets, store } = setup();
    const fp = RequestFingerprint.of("Bash", { command: "systemctl stop cloudflared" });
    const t1 = tickets.mint({ fingerprint: fp, sessionId: "s-block", tier: "BLOCK", index: 0 });
    const t2 = tickets.mint({ fingerprint: fp, sessionId: "s-block", tier: "BLOCK", index: 1 });

    store.createPending({
      fingerprint: fp, sessionId: "s-block", tier: "BLOCK", required: requiredTokens("BLOCK"),
      nonces: [t1.nonce, t2.nonce], toolName: "Bash", commandPreview: "systemctl stop cloudflared",
    });

    const first = store.redeem(tickets.verify(t1.token));
    assert.equal(first.satisfied, false, "tek jetonla onay tamamlanmamalı");
    assert.equal(store.consume(fp, "s-block"), null);

    const second = store.redeem(tickets.verify(t2.token));
    assert.equal(second.satisfied, true);
    assert.ok(store.consume(fp, "s-block"));
  });

  it("jetonlar bağımsızdır — nonce'lar farklı", () => {
    const { tickets } = setup();
    const fp = "f".repeat(64);
    const t1 = tickets.mint({ fingerprint: fp, sessionId: "s", tier: "BLOCK", index: 0 });
    const t2 = tickets.mint({ fingerprint: fp, sessionId: "s", tier: "BLOCK", index: 1 });
    assert.notEqual(t1.nonce, t2.nonce);
    assert.notEqual(t1.token, t2.token);
  });

  it("requiredTokens kademe eşlemesi", () => {
    assert.equal(requiredTokens("BLOCK"), 2);
    assert.equal(requiredTokens("CONFIRM"), 1);
    assert.equal(requiredTokens("WARN"), 0);
    assert.equal(requiredTokens("FREE"), 0);
  });
});

describe("ApprovalStore — süre ve temizlik", () => {
  it("süresi dolmuş onay tüketilemez", () => {
    let clock = 2_000_000_000_000;
    const { tickets, store } = setup({ now: () => clock, ttlSeconds: 300 });
    const fp = RequestFingerprint.of("Bash", { command: "reboot" });
    const ticket = tickets.mint({ fingerprint: fp, sessionId: "s-ttl", tier: "CONFIRM", index: 0 });
    store.createPending({ fingerprint: fp, sessionId: "s-ttl", tier: "CONFIRM", required: 1, nonces: [ticket.nonce], toolName: "Bash", commandPreview: "reboot" });
    store.redeem({ fp, sid: "s-ttl", n: ticket.nonce, t: "CONFIRM", i: 0, exp: 0 });

    clock += 301_000;
    assert.equal(store.consume(fp, "s-ttl"), null, "süre dolduktan sonra onay kullanılamaz");
  });

  it("purgeExpired süresi geçmiş kayıtları siler", () => {
    let clock = 3_000_000_000_000;
    const { store } = setup({ now: () => clock, ttlSeconds: 60 });
    store.createPending({ fingerprint: "a1".repeat(32), sessionId: "s", tier: "CONFIRM", required: 1, nonces: ["n"], toolName: "Bash", commandPreview: "x" });
    clock += 61_000;
    assert.ok(store.purgeExpired() >= 1);
  });
});
