/**
 * İkinci, bağımsız denetim izi (systemd journal aynası) testleri.
 *
 * Korunan iddia: **denetim izi, denetlenen tarafından yok edilebilir
 * olmamalı.** `audit.jsonl` `ccadmin`e ait bir dizindedir ve rotasyon o
 * dizinde yazma hakkı gerektirdiği için başka türlü olamaz — dolayısıyla
 * ajanın erişemediği İKİNCİ bir kopya şart. Testler bu kopyanın:
 *
 *   • her satır için yazıldığını (rotasyon hatası olayı dahil),
 *   • aynanın PATLAMASININ dosya yazımını ASLA engellemediğini,
 *   • ayna hatasının audit dosyasına olay olarak yazılMADIĞINI (ayna
 *     bozukken her satır bir de hata satırı doğursaydı, dolmakta olan diski
 *     dolduran şey bizzat hata kaydı olurdu),
 *   • hatanın sessiz kalmayıp `mirrorError` → `/health` yoluyla göründüğünü,
 *   • yazıcının MUTLAK yoldan çözüldüğünü (PATH'e sahte `systemd-cat`
 *     koyulup ikinci izin yutulamaması için)
 *
 * kanıtlar. Gerçek `systemd-cat` çağrılmaz: spawn cephesi enjekte edilir.
 */

import { describe, it, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { AuditLog } from "../src/audit/audit_log.mjs";
import { JournalMirror, NullJournalMirror } from "../src/audit/journal.mjs";
import { SizeRotator } from "../src/audit/rotation.mjs";
import { StorageStats } from "../src/audit/storage_stats.mjs";
import { cliEnvFor, loadConfig } from "../src/config.mjs";

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

function tmp() {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-jrnl-"));
  dirs.push(dir);
  return dir;
}

function lines(path) {
  return readFileSync(path, "utf-8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
}

/** Başarılı `spawnSync` sonucu — varsayılan parametre her çağrıda yeni nesne kurmasın (Sonar S7737). */
const SPAWN_OK = Object.freeze({ status: 0 });

/** Çağrıları kaydeden sahte `spawnSync`. */
function fakeSpawn(result = SPAWN_OK) {
  const calls = [];
  const spawn = (file, args, options) => {
    calls.push({ file, args, options });
    return typeof result === "function" ? result(calls.length) : result;
  };
  spawn.calls = calls;
  return spawn;
}

// ══════════════════════════════════════════════════════════════════════
describe("JournalMirror — yazıcı çözümlemesi", () => {
  it("ilk MEVCUT yazıcıyı seçer", () => {
    const spawn = fakeSpawn();
    const mirror = new JournalMirror({
      writers: [
        { file: "/yok/systemd-cat", args: () => [] },
        { file: "/var/logger", args: (t, p) => ["-t", t, "-p", p] },
      ],
      spawn,
      exists: (p) => p === "/var/logger",
    });

    assert.equal(mirror.write("satır").written, true);
    assert.equal(spawn.calls[0].file, "/var/logger");
  });

  it("yazıcı yoksa devre dışı kalır ama FIRLATMAZ", () => {
    const mirror = new JournalMirror({ exists: () => false, spawn: fakeSpawn() });
    const result = mirror.write("satır");
    assert.equal(result.written, false);
    assert.match(result.error, /yazıcı bulunamadı/);
    assert.equal(mirror.available, false);
  });

  it("yazıcı yolları MUTLAK — PATH'ten çözülmez", () => {
    // Denetlenen ajan root olabildiği için PATH'ine sahte bir `systemd-cat`
    // koyup ikinci izi sessizce yutabilirdi; mutlak yol bunu kapatır.
    const probed = [];
    new JournalMirror({ exists: (p) => { probed.push(p); return false; } }).write("x");
    assert.ok(probed.length > 0);
    for (const path of probed) assert.ok(path.startsWith("/"), `mutlak yol bekleniyordu: ${path}`);
  });

  it("çözümleme bir kez yapılır (her satırda dosya sistemi yoklanmaz)", () => {
    let probes = 0;
    const mirror = new JournalMirror({ exists: () => { probes++; return true; }, spawn: fakeSpawn() });
    mirror.write("a");
    mirror.write("b");
    mirror.write("c");
    assert.equal(probes, 1);
  });
});

describe("JournalMirror — hata biçimleri", () => {
  it("sıfırdan farklı çıkış kodu hata sayılır", () => {
    const mirror = new JournalMirror({ exists: () => true, spawn: fakeSpawn({ status: 1 }) });
    const result = mirror.write("satır");
    assert.equal(result.written, false);
    assert.match(result.error, /çıkış kodu 1/);
  });

  it("zaman aşımı (signal) hata sayılır — journald asılırsa beklemeyiz", () => {
    const mirror = new JournalMirror({
      exists: () => true,
      spawn: fakeSpawn({ status: null, signal: "SIGTERM" }),
    });
    assert.match(mirror.write("satır").error, /SIGTERM/);
  });

  it("spawn'ın kendisi fırlatırsa yutulur", () => {
    const mirror = new JournalMirror({
      exists: () => true,
      spawn: () => { throw new Error("EMFILE"); },
    });
    const result = mirror.write("satır");
    assert.equal(result.written, false);
    assert.match(result.error, /EMFILE/);
  });

  it("düzelen ayna hatayı temizler", () => {
    let n = 0;
    const mirror = new JournalMirror({
      exists: () => true,
      spawn: () => (++n === 1 ? { status: 1 } : { status: 0 }),
    });
    mirror.write("a");
    assert.ok(mirror.lastError);
    mirror.write("b");
    assert.equal(mirror.lastError, null);
    assert.equal(mirror.writeCount, 1);
  });

  it("timeout değeri spawn'a geçirilir (asılan journald süreci kilitlemez)", () => {
    const spawn = fakeSpawn();
    new JournalMirror({ exists: () => true, spawn, timeoutMs: 1234 }).write("satır");
    assert.equal(spawn.calls[0].options.timeout, 1234);
  });

  it("çok uzun satır kısaltılır (journald LineMax altında kalsın)", () => {
    const spawn = fakeSpawn();
    new JournalMirror({ exists: () => true, spawn }).write("x".repeat(200_000));
    const sent = spawn.calls[0].options.input;
    assert.ok(Buffer.byteLength(sent) < 40 * 1024, "32 KB sınırının altında kalmalı");
    assert.match(sent, /ayna-kısaltıldı/);
  });
});

// ══════════════════════════════════════════════════════════════════════
describe("AuditLog + ayna", () => {
  it("her satır hem dosyaya hem aynaya gider", () => {
    const path = join(tmp(), "audit.jsonl");
    const spawn = fakeSpawn();
    const audit = new AuditLog(path, {
      mirror: new JournalMirror({ exists: () => true, spawn }),
    });

    audit.write("hook_decision", { tool: "Bash", tier: "BLOCK" });
    audit.write("job_started", { job: "abc" });

    assert.equal(lines(path).length, 2);
    assert.equal(spawn.calls.length, 2);
    assert.deepEqual(
      spawn.calls.map((c) => JSON.parse(c.options.input).event),
      ["hook_decision", "job_started"],
    );
  });

  it("aynaya giden satır dosyadaki satırla AYNIDIR (maskeleme ikisinde de uygulanmış)", () => {
    const path = join(tmp(), "audit.jsonl");
    const spawn = fakeSpawn();
    const audit = new AuditLog(path, { mirror: new JournalMirror({ exists: () => true, spawn }) });

    audit.write("hook_decision", { cmd: "export GITHUB_ACCESS_TOKEN=ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" });

    const onDisk = readFileSync(path, "utf-8").trim();
    const mirrored = spawn.calls[0].options.input.trim();
    assert.equal(mirrored, onDisk);
    assert.ok(!mirrored.includes("ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"), "ayna maskelenmemiş sır taşımamalı");
  });

  it("ayna patlasa bile DOSYAYA yazım sürer", () => {
    const path = join(tmp(), "audit.jsonl");
    const audit = new AuditLog(path, {
      onError: () => {},
      mirror: { write: () => { throw new Error("journald yok"); } },
    });

    audit.write("hook_decision", { tool: "Bash" });
    audit.write("hook_decision", { tool: "Write" });

    assert.equal(lines(path).length, 2);
    assert.match(audit.mirrorError, /journald yok/);
  });

  it("ayna hatası audit DOSYASINA olay olarak YAZILMAZ", () => {
    // Aksi hâlde ayna bozukken her satır bir de hata satırı doğururdu:
    // dolmakta olan diski dolduran şey bizzat hata kaydı olurdu.
    const path = join(tmp(), "audit.jsonl");
    const audit = new AuditLog(path, {
      onError: () => {},
      mirror: { write: () => ({ written: false, error: "journald kapalı" }) },
    });

    for (let i = 0; i < 5; i++) audit.write("hook_decision", { n: i });

    const events = lines(path).map((l) => l.event);
    assert.deepEqual(events, Array(5).fill("hook_decision"));
  });

  it("ayna hatası yalnızca DURUM DEĞİŞİMİNDE bildirilir", () => {
    const path = join(tmp(), "audit.jsonl");
    const errors = [];
    let failing = true;
    const audit = new AuditLog(path, {
      onError: (m) => errors.push(m),
      mirror: { write: () => (failing ? { written: false, error: "kapalı" } : { written: true, error: null }) },
    });

    audit.write("a", {});
    audit.write("b", {});
    audit.write("c", {});
    assert.equal(errors.length, 1, "aynı hata her satırda tekrarlanmamalı");

    failing = false;
    audit.write("d", {});
    assert.equal(errors.length, 2);
    assert.match(errors[1], /yeniden çalışıyor/);
    assert.equal(audit.mirrorError, null);
  });

  it("rotasyon hatası olayı da aynalanır (ikinci iz eksiksiz olmalı)", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    writeFileSync(path, "x".repeat(500));
    const spawn = fakeSpawn();
    const audit = new AuditLog(path, {
      onError: () => {},
      rotator: new SizeRotator({
        maxBytes: 10,
        keep: 2,
        fs: {
          statSync: () => ({ size: 500 }),
          existsSync: () => false,
          rmSync: () => {},
          renameSync: () => { throw new Error("EXDEV"); },
        },
      }),
      mirror: new JournalMirror({ exists: () => true, spawn }),
    });

    audit.write("hook_decision", { tool: "Bash" });

    const mirrored = spawn.calls.map((c) => JSON.parse(c.options.input).event);
    assert.deepEqual(mirrored, ["hook_decision", "audit_rotation_failed"]);
  });

  it("varsayılan ayna NullJournalMirror — enjekte edilmediyse hiçbir şey yapmaz", () => {
    const path = join(tmp(), "audit.jsonl");
    const audit = new AuditLog(path);
    audit.write("hook_decision", { tool: "Bash" });
    assert.equal(audit.mirrorError, null);
    assert.equal(new NullJournalMirror().write("x").written, false);
  });
});

// ══════════════════════════════════════════════════════════════════════
describe("Sağlık ucu — ayna hatası uzaktan görünür", () => {
  it("storage.audit_journal_error alanı yayınlanır", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    const audit = new AuditLog(path, {
      onError: () => {},
      mirror: { write: () => ({ written: false, error: "journal aynası devre dışı" }) },
    });
    audit.write("hook_decision", {});

    const snapshot = new StorageStats({
      auditPath: path,
      notifyQueuePath: join(dir, "notify.jsonl"),
    }).snapshot(audit);

    assert.equal(snapshot.audit_journal_error, "journal aynası devre dışı");
  });

  it("ayna sağlamsa alan null", () => {
    const dir = tmp();
    const path = join(dir, "audit.jsonl");
    const audit = new AuditLog(path, { mirror: new JournalMirror({ exists: () => true, spawn: fakeSpawn() }) });
    audit.write("hook_decision", {});

    const snapshot = new StorageStats({ auditPath: path, notifyQueuePath: join(dir, "n.jsonl") }).snapshot(audit);
    assert.equal(snapshot.audit_journal_error, null);
  });
});

// ══════════════════════════════════════════════════════════════════════
describe("Yapılandırma", () => {
  it("varsayılan AÇIK — tek izi denetlenenin eline bırakmak bilinçli olmalı", () => {
    assert.equal(loadConfig({}).auditJournal, true);
    assert.equal(loadConfig({}).auditJournalTag, "cc-admin-audit");
  });

  it("kapatılabilir", () => {
    assert.equal(loadConfig({ CC_ADMIN_AUDIT_JOURNAL: "false" }).auditJournal, false);
  });

  it("ayna ayarı HOOK sürecine de geçer", () => {
    // Engellenen tool çağrısının kaydını yazan taraf hook'tur: ayarı ona
    // geçirmezsek ikinci izde eksik kalacak satır tam olarak o olurdu.
    const env = cliEnvFor(loadConfig({ CC_ADMIN_AUDIT_JOURNAL_TAG: "ozel-etiket" }));
    assert.equal(env.CC_ADMIN_AUDIT_JOURNAL, "true");
    assert.equal(env.CC_ADMIN_AUDIT_JOURNAL_TAG, "ozel-etiket");
  });

  it("kapalıyken hook'a da kapalı geçer", () => {
    const env = cliEnvFor(loadConfig({ CC_ADMIN_AUDIT_JOURNAL: "0" }));
    assert.equal(env.CC_ADMIN_AUDIT_JOURNAL, "false");
  });
});
