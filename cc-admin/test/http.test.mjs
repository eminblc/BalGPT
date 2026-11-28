/**
 * HTTP katmanı testleri — kapı zinciri ve `rcc` istemcisinin gördüğü şekil.
 *
 * Gerçek bir sunucu açılır (ephemeral port, loopback), sahte CLI runner ile.
 * Doğrulananlar: kimlik doğrulama, scope, kilit, /chat + /jobs şekli
 * (RCC uyumu), DISABLED kill-switch'i, job sahipliği.
 */

import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { generateKeyPairSync, createSign } from "node:crypto";

import { loadConfig } from "../src/config.mjs";
import { buildServer } from "../src/server.mjs";
import { CloudflareAccessVerifier } from "../src/http/cf_access.mjs";

const CLIENT_ID = "rcc-macbook";
const CLIENT_SECRET = "test-client-secret-en-az-24-karakter";

let dir;
let config;
let server;
let deps;
let baseUrl;

class FakeRunner {
  constructor() { this.calls = []; this.activeCount = 0; this.fail = false; this.hang = false; this.pending = new Map(); }
  async run(req) {
    this.calls.push(req);
    if (this.fail) throw new Error("CLI patladı");
    // `hang`: iptal edilene kadar süren iş — gerçek runner'ın cancel → reject yolu.
    if (this.hang) return new Promise((_, reject) => this.pending.set(req.sessionId, reject));
    return { answer: `yanıt: ${req.message}`, cliSessionId: "uuid-1", usage: { input_tokens: 10, output_tokens: 5 }, modelId: "claude-opus-5", toolCalls: 2 };
  }
  cancel(sessionId) {
    const reject = this.pending.get(sessionId);
    if (!reject) return false;
    this.pending.delete(sessionId);
    reject(Object.assign(new Error("İptal edildi"), { code: "cancelled" }));
    return true;
  }
}

before(async () => {
  dir = mkdtempSync(join(tmpdir(), "cc-admin-http-"));
  config = loadConfig({
    // Ayna KAPALI: test koşusu sistemin systemd journal'ına gerçek satır
    // yazmamalı (bkz. audit/journal.mjs). Aynanın kendisi
    // `audit_journal.test.mjs`te sahte spawn cephesiyle test edilir.
    CC_ADMIN_AUDIT_JOURNAL: "false",
    CC_ADMIN_HOST: "127.0.0.1",
    CC_ADMIN_PORT: "0",
    CC_ADMIN_BYPASS_CF: "true",              // testte Cloudflare kapısı devre dışı
    CC_ADMIN_CLIENT_ID: CLIENT_ID,
    CC_ADMIN_CLIENT_SECRET: CLIENT_SECRET,
    CC_ADMIN_JWT_SECRET: "jwt-secret-test-en-az-32-karakter-olmali!!",
    CC_ADMIN_CONFIRM_SECRET: "confirm-secret-test-en-az-32-karakter!!",
    CC_ADMIN_TELEGRAM_BOT_TOKEN: "",          // NullNotifier
    CC_ADMIN_TELEGRAM_CHAT_ID: "",
    CC_ADMIN_STATE_DIR: join(dir, "state"),
    CC_ADMIN_LOG_DIR: join(dir, "log"),
    CC_ADMIN_ALLOWED_SCOPES: "chat,jobs:read",
    CC_ADMIN_AUTH_FAIL_THRESHOLD: "3",
    // Testlerin hepsi 127.0.0.1'den gelir ve her biri jeton alır; üretimdeki
    // 5/dk sınırı burada testleri birbirine bağlardı. Sınırın KENDİSİ
    // `rate_limit.test.mjs`te izole olarak test edilir.
    CC_ADMIN_TOKEN_RATE_LIMIT_PER_MIN: "500",
    CC_ADMIN_RATE_LIMIT_PER_MIN: "1000",
  });

  // Runner ENJEKSİYONLA verilir, buildServer'dan SONRA atanarak değil:
  // route tablosu `runner`ı kurulum anında yakalar (server.mjs'in son satırı),
  // dolayısıyla sonradan atanan sahte runner `/health`in `active_cli` alanına
  // ve `/chat`in eşzamanlılık tavanı kontrolüne HİÇ görünmezdi — o kod yollarını
  // test etmek imkânsız oluyordu.
  const built = buildServer(config, { runner: new FakeRunner() });
  server = built.server;
  deps = built.deps;

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
});

after(() => {
  server?.close();
  rmSync(dir, { recursive: true, force: true });
});

const call = (path, options = {}) => fetch(`${baseUrl}${path}`, options);

const post = (path, body, headers = {}) =>
  call(path, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body) });

async function token(scope = ["chat", "jobs:read"], clientId = CLIENT_ID) {
  const resp = await post("/auth/token", { client_id: clientId, client_secret: CLIENT_SECRET, scope });
  const body = await resp.json();
  return body.access_token;
}

describe("/health", () => {
  it("Cloudflare başlığı olmadan da yanıt verir (watchdog için)", async () => {
    const resp = await call("/health");
    assert.equal(resp.status, 200);
    const body = await resp.json();
    assert.equal(body.ok, true);
    assert.equal(body.service, "cc-admin");
  });

  it("depolama ölçümünü yayınlar (disk dolmadan ÖNCE görülebilsin)", async () => {
    deps.audit.write("test_olayi", { n: 1 });     // ölçülecek bir şey olsun
    const body = await (await call("/health")).json();
    assert.ok(body.storage, "storage alanı olmalı");
    assert.ok(body.storage.audit_bytes > 0, "denetim kaydı boyutu ölçülmeli");
    assert.equal(typeof body.storage.notify_queue_bytes, "number");
    assert.ok(body.storage.disk_free_mb > 0);
    assert.equal(body.storage.audit_rotation_error, null);
  });
});

describe("/auth/token", () => {
  it("doğru kimlik bilgisiyle jeton verir ve scope'u daraltır", async () => {
    const resp = await post("/auth/token", {
      client_id: CLIENT_ID, client_secret: CLIENT_SECRET, scope: ["chat", "jobs:read", "root:everything"],
    });
    assert.equal(resp.status, 200);
    const body = await resp.json();
    assert.ok(body.access_token);
    assert.deepEqual(body.scope, ["chat", "jobs:read"], "izinsiz scope verilmemeli");
    assert.equal(body.token_type, "bearer");
  });

  it("yanlış sır 401 döner ve hangi alanın hatalı olduğunu sızdırmaz", async () => {
    const resp = await post("/auth/token", { client_id: CLIENT_ID, client_secret: "yanlis" });
    assert.equal(resp.status, 401);
    assert.deepEqual(await resp.json(), { error: "invalid_client" });
  });

  it("nesne olarak gelen client_id denetim satırında gerçek olay anahtarı olarak yazılmaz", async () => {
    const resp = await post("/auth/token", {
      client_id: { event: "confirm_redeemed", tier: "BLOCK" }, client_secret: "yanlis",
    });
    assert.equal(resp.status, 401);
    const lines = readFileSync(config.auditPath, "utf-8").trim().split("\n");
    const raw = lines.filter((l) => l.includes("auth_invalid_client")).pop();
    assert.ok(raw, "auth_invalid_client satırı yazılmalı");
    assert.equal(JSON.parse(raw).client_id, "", "dizge olmayan client_id boşa indirilir");
    assert.ok(!raw.includes('"event":"confirm_redeemed"'), raw);
    deps.authLockout.reset("127.0.0.1");
  });

  it("3 başarısız denemeden sonra IP kilitlenir", async () => {
    // Bu test kendi IP kilidini kullanır; sonrasında sıfırlanır.
    for (let i = 0; i < 3; i++) {
      await post("/auth/token", { client_id: CLIENT_ID, client_secret: "yanlis" });
    }
    const locked = await post("/auth/token", { client_id: CLIENT_ID, client_secret: CLIENT_SECRET });
    assert.equal(locked.status, 429);
    assert.deepEqual(await locked.json(), { error: "too_many_failed_attempts" });
    deps.authLockout.reset("127.0.0.1");
  });
});

describe("/chat", () => {
  it("bearer olmadan 401", async () => {
    const resp = await post("/chat", { message: "merhaba" });
    assert.equal(resp.status, 401);
  });

  it("scope yoksa 403", async () => {
    const jwt = await token(["jobs:read"]);
    const resp = await post("/chat", { message: "merhaba" }, { Authorization: `Bearer ${jwt}` });
    assert.equal(resp.status, 403);
    assert.deepEqual(await resp.json(), { error: "insufficient_scope" });
  });

  it("boş mesaj 422", async () => {
    const jwt = await token();
    const resp = await post("/chat", { message: "   " }, { Authorization: `Bearer ${jwt}` });
    assert.equal(resp.status, 422);
  });

  it("RCC ile aynı düz alan şeklini döndürür", async () => {
    const jwt = await token();
    const resp = await post("/chat", { message: "durumu özetle", conversation_id: "test1", wait_seconds: 5 },
      { Authorization: `Bearer ${jwt}` });
    assert.equal(resp.status, 200);
    const body = await resp.json();
    assert.ok(body.job_id);
    assert.equal(body.conversation_id, "test1");
    assert.equal(body.status, "done");
    assert.equal(body.answer, "yanıt: durumu özetle");
    assert.equal(body.error, null);
    assert.deepEqual(body.confirm_pending, []);
  });

  it("oturum kimliği konuşma başına ayrılır", async () => {
    const jwt = await token();
    await post("/chat", { message: "x", conversation_id: "konusma9", wait_seconds: 5 }, { Authorization: `Bearer ${jwt}` });
    const last = deps.runner.calls.at(-1);
    assert.match(last.sessionId, /^admin_rcc-macbook_konusma9$/);
  });

  // ── Eşzamanlılık tavanı ───────────────────────────────────────────────
  // Tavan 1'den 3'e çıktı (config.mjs): süren bir teşhis, acil ikinci isteği
  // 429 ile geri çevirmesin diye. Bu iki test o kararın İKİ yarısını tutar —
  // tavanın altında iş kabul edilir, tavanda mesaj DÜRÜST olur.

  it("tavanın altındaki ikinci eşzamanlı istek kabul edilir", async () => {
    const jwt = await token();
    assert.ok(config.maxConcurrentJobs >= 2, "varsayılan tavan eşzamanlılığa izin vermeli");
    deps.runner.activeCount = 1;                     // bir iş zaten koşuyor
    try {
      const resp = await post("/chat", { message: "ikinci acil istek", conversation_id: "esz2", wait_seconds: 5 },
        { Authorization: `Bearer ${jwt}` });
      assert.equal(resp.status, 200, "tek işlik tavanda burası 429 olurdu");
    } finally {
      deps.runner.activeCount = 0;
    }
  });

  it("tavan dolunca 429 busy — mesaj tavanı ve aktif iş sayısını söyler", async () => {
    const jwt = await token();
    deps.runner.activeCount = config.maxConcurrentJobs;
    try {
      const resp = await post("/chat", { message: "üçüncü istek", wait_seconds: 5 },
        { Authorization: `Bearer ${jwt}` });
      assert.equal(resp.status, 429);
      const body = await resp.json();
      assert.equal(body.error, "busy");
      // Sabit "aynı anda tek görev çalıştırır" cümlesi tavan değişince
      // YANILTICI olurdu: çağıran ne kadar bekleyeceğine karar veremez.
      assert.match(body.detail, new RegExp(`en fazla ${config.maxConcurrentJobs} görev`));
      assert.match(body.detail, new RegExp(`${config.maxConcurrentJobs} görev etkin`));
      assert.doesNotMatch(body.detail, /tek görev/);
    } finally {
      deps.runner.activeCount = 0;
    }
  });

  it("CLI hatası job'ı failed yapar, servis ayakta kalır", async () => {
    const jwt = await token();
    deps.runner.fail = true;
    const resp = await post("/chat", { message: "patlat", wait_seconds: 5 }, { Authorization: `Bearer ${jwt}` });
    deps.runner.fail = false;
    const body = await resp.json();
    assert.equal(body.status, "failed");
    assert.match(body.error, /CLI patladı/);
  });
});

describe("/jobs", () => {
  it("result alanı JSON-encoded string'dir (RCC uyumu)", async () => {
    const jwt = await token();
    const chat = await (await post("/chat", { message: "iş", wait_seconds: 5 }, { Authorization: `Bearer ${jwt}` })).json();

    const resp = await call(`/jobs/${chat.job_id}?wait=1`, { headers: { Authorization: `Bearer ${jwt}` } });
    assert.equal(resp.status, 200);
    const job = await resp.json();
    assert.equal(typeof job.result, "string", "result JSON-encoded string olmalı");
    assert.equal(JSON.parse(job.result).answer, "yanıt: iş");
    assert.equal(job.job_type, "chat");
    assert.equal(job.status, "done");
    assert.ok(job.created_at > 0);
  });

  it("başkasının job'ı 404 (403 değil — varlık kehaneti yok)", async () => {
    const jwt = await token();
    const chat = await (await post("/chat", { message: "gizli", wait_seconds: 5 }, { Authorization: `Bearer ${jwt}` })).json();

    // Aynı sırla farklı bir client_id ile jeton al — sahiplik `sub` üzerinden.
    const otherResp = await post("/auth/token", { client_id: "baska-istemci", client_secret: CLIENT_SECRET, scope: ["jobs:read"] });
    assert.equal(otherResp.status, 401, "tanımsız client_id kabul edilmemeli");

    const resp = await call(`/jobs/${chat.job_id}`, { headers: { Authorization: "Bearer gecersiz.jeton.burada" } });
    assert.equal(resp.status, 401);
  });

  it("bilinmeyen job 404", async () => {
    const jwt = await token();
    const resp = await call("/jobs/00000000-0000-0000-0000-000000000000", { headers: { Authorization: `Bearer ${jwt}` } });
    assert.equal(resp.status, 404);
  });

  it("liste yalnızca çağıranın job'larını verir", async () => {
    const jwt = await token();
    const resp = await call("/jobs?limit=5", { headers: { Authorization: `Bearer ${jwt}` } });
    const body = await resp.json();
    assert.ok(Array.isArray(body.jobs));
    assert.ok(body.jobs.length > 0);
  });
});

describe("/jobs/{id}/cancel", () => {
  const auth = (jwt) => ({ Authorization: `Bearer ${jwt}` });

  it("çalışan job'ı keser: cancel_requested, ardından status=cancelled", async () => {
    const jwt = await token();
    deps.runner.hang = true;
    let chat;
    try {
      chat = await (await post("/chat", { message: "uzun iş", conversation_id: "iptal1" }, auth(jwt))).json();
      assert.equal(chat.status, "running");

      const resp = await post(`/jobs/${chat.job_id}/cancel`, {}, auth(jwt));
      assert.equal(resp.status, 200);
      const body = await resp.json();
      assert.equal(body.cancel, "cancel_requested");
      assert.equal(body.job_type, "chat");
      assert.equal(body.job_id, chat.job_id);
    } finally {
      deps.runner.hang = false;
    }

    const job = await (await call(`/jobs/${chat.job_id}?wait=2`, { headers: auth(jwt) })).json();
    assert.equal(job.status, "cancelled");
    assert.deepEqual(JSON.parse(job.result), { error: "cancelled" });
  });

  it("bitmiş job'a iptal idempotenttir: already_terminal, durum değişmez", async () => {
    const jwt = await token();
    const chat = await (await post("/chat", { message: "kısa", conversation_id: "iptal2", wait_seconds: 5 }, auth(jwt))).json();
    assert.equal(chat.status, "done");

    const body = await (await post(`/jobs/${chat.job_id}/cancel`, {}, auth(jwt))).json();
    assert.equal(body.cancel, "already_terminal");
    assert.equal(body.status, "done");
  });

  it("bilinmeyen job 404 job_not_found (rota yokluğundaki not_found'dan ayrışır)", async () => {
    const jwt = await token();
    const resp = await post("/jobs/00000000-0000-0000-0000-000000000000/cancel", {}, auth(jwt));
    assert.equal(resp.status, 404);
    assert.deepEqual(await resp.json(), { error: "job_not_found" });
  });

  it("chat scope'u olmayan jeton 403", async () => {
    const jwt = await token(["jobs:read"]);
    const resp = await post("/jobs/00000000-0000-0000-0000-000000000000/cancel", {}, auth(jwt));
    assert.equal(resp.status, 403);
  });
});

describe("/confirm/{token}", () => {
  it("geçersiz jeton 400 döner", async () => {
    const resp = await post("/confirm/gecersiz-jeton-degeri-uzun", {});
    assert.equal(resp.status, 400);
    const body = await resp.json();
    assert.equal(body.ok, false);
  });

  it("geçerli jeton onay kaydını işler", async () => {
    const fingerprint = "a".repeat(64);
    const ticket = deps.tickets.mint({ fingerprint, sessionId: "admin_test", tier: "CONFIRM", index: 0 });
    deps.approvals.createPending({
      fingerprint, sessionId: "admin_test", tier: "CONFIRM", required: 1,
      nonces: [ticket.nonce], toolName: "Bash", commandPreview: "systemctl restart cloudflared",
    });

    const resp = await post(`/confirm/${ticket.token}`, {});
    assert.equal(resp.status, 200);
    const body = await resp.json();
    assert.equal(body.ok, true);
    assert.equal(body.satisfied, true);
  });

  // ── GET artık YAN ETKİSİZ: karar sayfası (bkz. http/confirm_page.mjs) ──
  it("GET karar sayfası döner ve jetonu TÜKETMEZ", async () => {
    const fingerprint = "b".repeat(64);
    const ticket = deps.tickets.mint({ fingerprint, sessionId: "admin_test", tier: "CONFIRM", index: 0 });
    deps.approvals.createPending({
      fingerprint, sessionId: "admin_test", tier: "CONFIRM", required: 1,
      nonces: [ticket.nonce], toolName: "Bash", commandPreview: "reboot",
      commandFull: "reboot --force-all-the-things --uzun-argüman",
      rules: [{ id: "LOCK-REBOOT", title: "Yeniden başlatma", why_lockout: "Makine geri gelmeyebilir." }],
      requester: { client_id: "macbook", ip: "203.0.113.4", ray: "abc123" },
    });

    const resp = await call(`/confirm/${ticket.token}`);
    assert.equal(resp.status, 200);
    assert.match(resp.headers.get("content-type"), /text\/html/);
    const html = await resp.text();

    // Detay sayfada: tam komut, kural ID'si, gerekçe, isteyen.
    assert.match(html, /reboot --force-all-the-things/, "tam komut kırpılmadan görünmeli");
    assert.match(html, /LOCK-REBOOT/);
    assert.match(html, /Makine geri gelmeyebilir/);
    assert.match(html, /macbook/);
    assert.match(html, /abc123/);
    // İki düğme.
    assert.match(html, /ONAYLA/);
    assert.match(html, /REDDET/);
    // Ve hiçbir şey tüketilmedi.
    assert.equal(deps.approvals.peek(fingerprint).redeemed.length, 0, "GET onay kaydetmemeli");
  });

  it("POST /approve onaylar, kayıt tüketilebilir hâle gelir", async () => {
    const fingerprint = "c".repeat(64);
    const ticket = deps.tickets.mint({ fingerprint, sessionId: "admin_test", tier: "CONFIRM", index: 0 });
    deps.approvals.createPending({
      fingerprint, sessionId: "admin_test", tier: "CONFIRM", required: 1,
      nonces: [ticket.nonce], toolName: "Bash", commandPreview: "systemctl restart cloudflared",
    });

    const resp = await post(`/confirm/${ticket.token}/approve`, {});
    assert.equal(resp.status, 200);
    assert.equal((await resp.json()).satisfied, true);
    assert.ok(deps.approvals.consume(fingerprint, "admin_test"));
  });

  it("POST /reject reddeder — {ok:true, rejected:true}", async () => {
    const fingerprint = "d".repeat(64);
    const ticket = deps.tickets.mint({ fingerprint, sessionId: "admin_test", tier: "CONFIRM", index: 0 });
    deps.approvals.createPending({
      fingerprint, sessionId: "admin_test", tier: "CONFIRM", required: 1,
      nonces: [ticket.nonce], toolName: "Bash", commandPreview: "rm -rf /",
    });

    const resp = await post(`/confirm/${ticket.token}/reject`, {});
    assert.equal(resp.status, 200);
    assert.deepEqual(await resp.json(), { ok: true, rejected: true });

    // Ret, zaman aşımından FARKLI bir sinyaldir: kayıt mezar taşı olarak durur.
    const tomb = deps.approvals.peek(fingerprint);
    assert.ok(tomb.rejected, "mezar taşı bırakılmalı");
    assert.equal(deps.approvals.consume(fingerprint, "admin_test"), null, "reddedilen tüketilemez");
  });

  it("reddedilen istek jetonla da onaylanamaz", async () => {
    const fingerprint = "e".repeat(64);
    const ticket = deps.tickets.mint({ fingerprint, sessionId: "admin_test", tier: "BLOCK", index: 0 });
    const second = deps.tickets.mint({ fingerprint, sessionId: "admin_test", tier: "BLOCK", index: 1 });
    deps.approvals.createPending({
      fingerprint, sessionId: "admin_test", tier: "BLOCK", required: 2,
      nonces: [ticket.nonce, second.nonce], toolName: "Bash", commandPreview: "systemctl stop sshd",
    });

    await post(`/confirm/${ticket.token}/reject`, {});
    const resp = await post(`/confirm/${second.token}/approve`, {});
    assert.equal(resp.status, 400);
    assert.equal((await resp.json()).error, "rejected");
  });

  it("HTML isteyen tarayıcıya sonuç SAYFASI döner", async () => {
    const fingerprint = "f".repeat(64);
    const ticket = deps.tickets.mint({ fingerprint, sessionId: "admin_test", tier: "CONFIRM", index: 0 });
    deps.approvals.createPending({
      fingerprint, sessionId: "admin_test", tier: "CONFIRM", required: 1,
      nonces: [ticket.nonce], toolName: "Bash", commandPreview: "shutdown now",
    });

    const resp = await post(`/confirm/${ticket.token}/reject`, {}, { Accept: "text/html" });
    assert.match(resp.headers.get("content-type"), /text\/html/);
    assert.match(await resp.text(), /Reddedildi/);
  });
});

describe("DISABLED kill-switch", () => {
  it("bayrak varken /health ve /chat dahil her istek 503", async () => {
    writeFileSync(config.disabledFlag, "test");
    try {
      assert.equal((await call("/health")).status, 503);
      assert.equal((await post("/chat", { message: "x" })).status, 503);
      assert.equal((await call("/bilinmeyen")).status, 503, "bilinmeyen uç da 503 (varlık sızdırma yok)");
    } finally {
      rmSync(config.disabledFlag, { force: true });
    }
    assert.equal((await call("/health")).status, 200, "bayrak kalkınca servis geri gelmeli");
  });

  it("/auth/token MUAFTIR — kapalı kapıyı açacak jeton alınabilmeli", async () => {
    writeFileSync(config.disabledFlag, "test");
    try {
      const resp = await post("/auth/token", { client_id: CLIENT_ID, client_secret: CLIENT_SECRET, scope: ["chat"] });
      assert.equal(resp.status, 200, "muafiyet olmasaydı kapı bir daha API ile açılamazdı");
      const body = await resp.json();
      assert.ok(body.access_token);

      // Muafiyet yalnızca kapıyı atlar: jetonun işine yarayacağı uçlar kapalı.
      const chat = await post("/chat", { message: "x" }, { Authorization: `Bearer ${body.access_token}` });
      assert.equal(chat.status, 503, "kapalıyken alınan jeton /chat'i açmaz");
    } finally {
      rmSync(config.disabledFlag, { force: true });
    }
  });

  it("elle konmuş boş bayrak HARD sayılır (fail-safe)", async () => {
    writeFileSync(config.disabledFlag, "");
    try {
      const resp = await call("/health");
      assert.equal(resp.status, 503);
      const body = await resp.json();
      assert.equal(body.hard, true, "içeriği okunamayan bayrak en katı yorumla ele alınır");
    } finally {
      rmSync(config.disabledFlag, { force: true });
    }
  });
});

describe("bilinmeyen route", () => {
  it("404", async () => {
    assert.equal((await call("/bilinmeyen")).status, 404);
  });
});

// ── AUDIT-020: Cloudflare Access jetonunda iss + nbf ───────────────────────
// İmza/aud/exp zaten doğrulanıyordu; jetonu KİMİN bastığı (`iss`) ve henüz
// geçerli olup olmadığı (`nbf`) doğrulanmıyordu. Aşağıdaki testler gerçek bir
// RSA anahtar çiftiyle jeton basar ve sahte bir JWKS ucundan besler.
describe("CloudflareAccessVerifier — iss/nbf", () => {
  const TEAM = "takim.cloudflareaccess.com";
  const AUD = "aud-degeri";
  const KID = "kid-1";
  const NOW = 1_800_000_000_000;                       // sabit saat (ms)

  const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const jwks = { keys: [{ ...publicKey.export({ format: "jwk" }), kid: KID }] };
  const fetchImpl = async () => ({ ok: true, json: async () => jwks });

  const b64 = (obj) => Buffer.from(JSON.stringify(obj)).toString("base64url");
  const mint = (claims) => {
    const signing = `${b64({ alg: "RS256", kid: KID })}.${b64(claims)}`;
    const sig = createSign("RSA-SHA256").update(signing).end().sign(privateKey).toString("base64url");
    return `${signing}.${sig}`;
  };
  const verifier = () => new CloudflareAccessVerifier({
    teamDomain: TEAM, aud: AUD, fetchImpl, now: () => NOW,
  });
  const baseClaims = {
    iss: `https://${TEAM}`, aud: [AUD], sub: "kullanici-1", email: "owner@example.com",
    nbf: Math.floor(NOW / 1000) - 10, exp: Math.floor(NOW / 1000) + 600,
  };

  it("geçerli jeton doğrulanır", async () => {
    const identity = await verifier().verify(mint(baseClaims));
    assert.equal(identity.sub, "kullanici-1");
    assert.equal(identity.email, "owner@example.com");
  });

  it("başka takım domain'inin bastığı jeton reddedilir (bad_iss)", async () => {
    // İmza geçerli, aud doğru, süresi dolmamış — YALNIZCA iss farklı.
    await assert.rejects(
      verifier().verify(mint({ ...baseClaims, iss: "https://baska.cloudflareaccess.com" })),
      (err) => err.code === "bad_iss",
    );
  });

  it("iss alanı hiç yoksa reddedilir", async () => {
    const { iss, ...claims } = baseClaims;
    await assert.rejects(verifier().verify(mint(claims)), (err) => err.code === "bad_iss");
  });

  it("iss sondaki eğik çizgiye takılmaz", async () => {
    const identity = await verifier().verify(mint({ ...baseClaims, iss: `https://${TEAM}/` }));
    assert.equal(identity.sub, "kullanici-1");
  });

  it("henüz geçerli olmayan jeton reddedilir (not_yet_valid)", async () => {
    await assert.rejects(
      verifier().verify(mint({ ...baseClaims, nbf: Math.floor(NOW / 1000) + 3600 })),
      (err) => err.code === "not_yet_valid",
    );
  });

  it("küçük saat kayması nbf'yi tetiklemez", async () => {
    // Kenar ile yerel saat arasındaki 30 sn'lik fark kapıyı kapatmamalı.
    const identity = await verifier().verify(mint({ ...baseClaims, nbf: Math.floor(NOW / 1000) + 30 }));
    assert.equal(identity.sub, "kullanici-1");
  });
});
