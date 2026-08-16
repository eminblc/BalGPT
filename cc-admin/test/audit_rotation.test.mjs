/**
 * Denetim kaydı rotasyonu + depolama ölçümü testleri.
 *
 * Korunan iddia tek cümle: **guardrail'siz bir kanalın audit'i, diski
 * doldurup makineyi düşüren şey olmamalı** — ve bunu yaparken audit YAZMAYI
 * da engellememeli. İkisi çelişir gibi görünür; testler ikisinin birden
 * geçerli olduğunu kanıtlar:
 *
 *   • eşik aşılınca döndürülür, N yedek tutulur, en eskisi silinir
 *   • rotasyon PATLASA bile satır yazılır (kayıp yok) ve hata kendisi bir
 *     olay olarak kaydedilir + `rotationError` üzerinden yayınlanır
 *   • bildirim kuyruğu satır VE bayt sınırıyla çevrilidir
 */

import { describe, it, after } from "node:test";
import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { AuditLog } from "../src/audit/audit_log.mjs";
import { NullRotator, SizeRotator } from "../src/audit/rotation.mjs";
import { StorageStats } from "../src/audit/storage_stats.mjs";
import { TelegramNotifier } from "../src/notify/telegram.mjs";

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

function tmp(prefix = "cc-admin-rot-") {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  dirs.push(dir);
  return dir;
}

function lines(path) {
  return readFileSync(path, "utf-8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
}

// ══════════════════════════════════════════════════════════════════════
describe("SizeRotator — eşik", () => {
  it("eşik altındaki dosya döndürülmez", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    writeFileSync(path, "x".repeat(100));
    const result = new SizeRotator({ maxBytes: 1000, keep: 3 }).rotate(path);
    assert.equal(result.rotated, false);
    assert.equal(result.error, null);
    assert.ok(existsSync(path));
  });

  it("eşiği aşan dosya .1'e döndürülür ve canlı dosya boşalır", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    writeFileSync(path, "x".repeat(1500));
    const result = new SizeRotator({ maxBytes: 1000, keep: 3 }).rotate(path);
    assert.equal(result.rotated, true);
    assert.equal(result.error, null);
    assert.equal(existsSync(path), false, "canlı dosya yeniden oluşturulmak üzere gitmeli");
    assert.equal(statSync(`${path}.1`).size, 1500);
  });

  it("olmayan dosya hata DEĞİLDİR", () => {
    const result = new SizeRotator({ maxBytes: 10, keep: 2 }).rotate(join(tmp(), "yok.jsonl"));
    assert.deepEqual(result, { rotated: false, error: null, size: 0 });
  });

  it("maxBytes=0 → rotasyon kapalı", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    writeFileSync(path, "x".repeat(9999));
    const rotator = new SizeRotator({ maxBytes: 0, keep: 3 });
    assert.equal(rotator.enabled, false);
    assert.equal(rotator.rotate(path).rotated, false);
    assert.ok(existsSync(path));
  });
});

describe("SizeRotator — yedek kaydırma", () => {
  it("N yedek tutulur, N+1'inci silinir", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    const rotator = new SizeRotator({ maxBytes: 10, keep: 2 });

    writeFileSync(path, "birinci-nesil-veri");
    rotator.rotate(path);                       // → .1
    writeFileSync(path, "ikinci-nesil-veri");
    rotator.rotate(path);                       // .1 → .2, → .1
    writeFileSync(path, "ucuncu-nesil-veri");
    rotator.rotate(path);                       // .2 SİLİNİR, .1 → .2, → .1

    assert.equal(readFileSync(`${path}.1`, "utf-8"), "ucuncu-nesil-veri");
    assert.equal(readFileSync(`${path}.2`, "utf-8"), "ikinci-nesil-veri");
    assert.equal(existsSync(`${path}.3`), false, "keep=2 iken üçüncü yedek olmamalı");
  });

  it("keep=0 → yedek tutulmaz, eşiği aşan dosya silinir", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    writeFileSync(path, "x".repeat(50));
    new SizeRotator({ maxBytes: 10, keep: 0 }).rotate(path);
    assert.equal(existsSync(path), false);
    assert.equal(existsSync(`${path}.1`), false);
  });

  it("toplam boyut maxBytes × (keep+1) ile sınırlıdır", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    const maxBytes = 512;
    const keep = 3;
    const audit = new AuditLog(path, { rotator: new SizeRotator({ maxBytes, keep }) });

    for (let i = 0; i < 400; i++) audit.write("yuk_testi", { i, dolgu: "d".repeat(200) });

    let total = statSync(path).size;
    for (let i = 1; i <= keep + 2; i++) {
      if (existsSync(`${path}.${i}`)) total += statSync(`${path}.${i}`).size;
    }
    assert.equal(existsSync(`${path}.${keep + 1}`), false, "keep sınırının ötesinde dosya kalmamalı");
    // Her satır eşikten küçük olduğu sürece canlı dosya en fazla
    // maxBytes + birSatır kadar olur; toplam üst sınır bu yüzden bolca alınır.
    assert.ok(total < maxBytes * (keep + 2), `toplam ${total} bayt — sınır aşıldı`);
    assert.ok(audit.rotationCount > 0, "en az bir rotasyon olmalıydı");
  });
});

// ══════════════════════════════════════════════════════════════════════
describe("AuditLog — rotasyon yazmayı ENGELLEMEZ", () => {
  /** Her çağrıda patlayan sahte rotator (bozuk dizin izni gibi). */
  const explodingRotator = () => ({
    rotate() { throw new Error("bu asla çağıranın yüzüne patlamamalı"); },
  });

  it("rotasyon hata DÖNDÜRSE bile satır yazılır", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    const errors = [];
    const audit = new AuditLog(path, {
      onError: (m) => errors.push(m),
      rotator: { rotate: () => ({ rotated: false, error: "disk salt okunur", size: 99 }) },
    });

    audit.write("job_started", { job_id: "j1" });
    const written = lines(path);

    assert.equal(written[0].event, "job_started");
    assert.equal(written[1].event, "audit_rotation_failed", "hata kendisi olay olarak işaretlenmeli");
    assert.equal(written[1].error, "disk salt okunur");
    assert.equal(audit.rotationError, "disk salt okunur");
    assert.equal(errors.length, 1, "stderr'e de düşmeli");
  });

  it("aynı hata her satırda TEKRARLANMAZ (hata kaydı diski doldurmasın)", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    const audit = new AuditLog(path, {
      onError: () => {},
      rotator: { rotate: () => ({ rotated: false, error: "hep aynı hata", size: 0 }) },
    });

    for (let i = 0; i < 20; i++) audit.write("olay", { i });

    const failures = lines(path).filter((l) => l.event === "audit_rotation_failed");
    assert.equal(failures.length, 1, `tek kez yazılmalıydı, ${failures.length} kez yazıldı`);
  });

  it("hata düzelince toparlanma da kaydedilir", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    let broken = true;
    const audit = new AuditLog(path, {
      onError: () => {},
      rotator: { rotate: () => ({ rotated: false, error: broken ? "geçici hata" : null, size: 0 }) },
    });

    audit.write("olay", { n: 1 });
    broken = false;
    audit.write("olay", { n: 2 });

    const events = lines(path).map((l) => l.event);
    assert.ok(events.includes("audit_rotation_failed"));
    assert.ok(events.includes("audit_rotation_recovered"));
    assert.equal(audit.rotationError, null);
  });

  it("rotator FIRLATIRSA servis yine de çalışır (yazma kaybolur ama süreç ölmez)", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    const audit = new AuditLog(path, { onError: () => {}, rotator: explodingRotator() });
    // Sözleşme gereği `rotate()` fırlatmaz; fırlatan bir uygulama gelirse
    // bunun bedeli en fazla O YAZMA olmalı, süreç çökmesi DEĞİL.
    assert.throws(() => audit.write("olay", {}), /asla çağıranın yüzüne/);
    // Bu yüzden üretimdeki SizeRotator asla fırlatmaz — bir sonraki test.
  });

  it("SizeRotator gerçek hata durumunda FIRLATMAZ, döndürür", () => {
    const rotator = new SizeRotator({
      maxBytes: 1,
      keep: 2,
      fs: {
        statSync: () => ({ size: 100 }),
        existsSync: () => true,
        rmSync: () => {},
        renameSync: () => { throw new Error("EACCES: izin yok"); },
      },
    });
    const result = rotator.rotate("/var/log/cc-admin/audit.jsonl");
    assert.equal(result.rotated, false);
    assert.match(result.error, /EACCES/);
  });

  it("varsayılan rotator NullRotator — mevcut çağıranlar davranış değiştirmez", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    writeFileSync(path, "x".repeat(1000));
    const audit = new AuditLog(path);
    audit.write("olay", {});
    assert.equal(existsSync(`${path}.1`), false);
    assert.equal(audit.rotationError, null);
    assert.equal(new NullRotator().enabled, false);
  });
});

// ══════════════════════════════════════════════════════════════════════
describe("TelegramNotifier — kuyruk üst sınırları", () => {
  const failing = async () => { throw new Error("ağ yok"); };

  it("satır sınırı: 200 kayıttan fazlası tutulmaz", async () => {
    const dir = tmp("cc-admin-queue-");
    const queuePath = join(dir, "notify_queue.jsonl");
    const n = new TelegramNotifier({ botToken: "t", chatId: "c", queuePath, fetchImpl: failing });

    for (let i = 0; i < 230; i++) await n.send(`mesaj-${i}`);

    assert.equal(n.queueLength(), 200);
    const kept = readFileSync(queuePath, "utf-8");
    assert.ok(kept.includes("mesaj-229"), "en yenisi tutulmalı");
    assert.ok(!kept.includes("mesaj-0\""), "en eskisi atılmalı");
  });

  it("bayt sınırı: satır sayısı sınırın altındayken bile dosya büyümez", async () => {
    const dir = tmp("cc-admin-queue-");
    const queuePath = join(dir, "notify_queue.jsonl");
    const n = new TelegramNotifier({
      botToken: "t", chatId: "c", queuePath, fetchImpl: failing,
      maxQueueBytes: 8000,
    });

    // 20 satır × ~3800 karakter → satır sınırının çok altında ama bayt
    // sınırının çok üstünde.
    for (let i = 0; i < 20; i++) await n.send(`${i}:` + "ç".repeat(3000));

    const size = statSync(queuePath).size;
    assert.ok(size <= 8000 + 8200, `kuyruk ${size} bayt — bayt sınırı uygulanmamış`);
    assert.ok(n.queueLength() < 20, "en eski kayıtlar atılmalıydı");
    assert.ok(readFileSync(queuePath, "utf-8").includes('"19:'), "en yeni kayıt korunmalı");
  });

  it("tek kayıt sınırı aşsa bile kuyruk boşaltılmaz", async () => {
    const dir = tmp("cc-admin-queue-");
    const queuePath = join(dir, "notify_queue.jsonl");
    const n = new TelegramNotifier({
      botToken: "t", chatId: "c", queuePath, fetchImpl: failing, maxQueueBytes: 10,
    });
    await n.send("bu tek mesaj 10 bayttan uzun");
    assert.equal(n.queueLength(), 1);
  });
});

// ══════════════════════════════════════════════════════════════════════
describe("StorageStats", () => {
  it("audit + yedek + kuyruk boyutlarını ve disk boş alanını raporlar", () => {
    const dir = tmp("cc-admin-stats-");
    const auditPath = join(dir, "audit.jsonl");
    const queuePath = join(dir, "notify_queue.jsonl");
    writeFileSync(auditPath, "a".repeat(300));
    writeFileSync(`${auditPath}.1`, "b".repeat(500));
    writeFileSync(queuePath, "c".repeat(70));

    const snap = new StorageStats({
      auditPath, notifyQueuePath: queuePath, auditMaxBytes: 1024, auditKeep: 5, diskPath: dir,
    }).snapshot();

    assert.equal(snap.audit_bytes, 300);
    assert.equal(snap.audit_backup_bytes, 500);
    assert.equal(snap.audit_backup_files, 1);
    assert.equal(snap.audit_max_bytes, 1024);
    assert.equal(snap.notify_queue_bytes, 70);
    assert.ok(snap.disk_free_bytes > 0, "boş alan ölçülebilmeli");
    assert.ok(snap.disk_free_mb >= 0);
    assert.ok(snap.disk_used_percent >= 0 && snap.disk_used_percent <= 100);
  });

  it("rotasyon hatası varsa ölçüme taşınır (sessiz kalmasın)", () => {
    const dir = tmp("cc-admin-stats-");
    const stats = new StorageStats({ auditPath: join(dir, "yok.jsonl"), notifyQueuePath: join(dir, "yok2.jsonl") });
    const snap = stats.snapshot({ rotationError: "disk salt okunur" });
    assert.equal(snap.audit_rotation_error, "disk salt okunur");
    assert.equal(snap.audit_bytes, null, "olmayan dosya null olmalı, 0 değil");
    assert.equal(snap.notify_queue_bytes, 0);
  });

  it("okunamayan yol FIRLATMAZ", () => {
    const snap = new StorageStats({
      auditPath: "/proc/olmayan/x", notifyQueuePath: "/proc/olmayan/y", diskPath: "/proc/olmayan",
    }).snapshot();
    assert.equal(snap.disk_free_bytes, null);
    assert.equal(snap.disk_free_mb, null);
  });
});
