/**
 * `deploy/cc-admin-egress.sh` + egress systemd unit'leri testleri.
 *
 * ══════════════════════════════════════════════════════════════════════
 * BU TESTLERİN VAR OLMA SEBEBİ
 * ══════════════════════════════════════════════════════════════════════
 * Bu betik ROOT olarak, güvenlik duvarı kuralı yazarak çalışır — yani en
 * pahalı hata biçimi "yanlış kural, fark edilmeyen kopukluk"tur. Kuralların
 * kendisini burada koşamayız (root + iptables gerekir), ama betiğin KARAR
 * veren saf parçaları (allowlist ayrıştırma, çözücü ayıklama, mod
 * doğrulama, root kontrolü) tamamen test edilebilir ve bozulduklarında
 * belirti sessizdir.
 *
 * Ayrıca unit dosyalarının **aşamalı uygulama sözleşmesini** koruruz:
 * `cc-admin-egress.service` deposunda DAİMA `install log` ile gelmelidir.
 * Birisi onu `drop`a çevirip commit ederse, kuralları hiç izlemeden DROP'a
 * geçen bir kurulum doğar ve hangi meşru bağlantının koptuğu ancak kanal
 * çalışmadığında anlaşılır — bkz. deploy/egress-firewall.md §4.
 */

import { describe, it, after } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SCRIPT = join(ROOT, "deploy", "cc-admin-egress.sh");
// Mutlak yol: testin çalıştırdığı kabuk PATH sırasına bağlı kalmasın (Sonar S4036).
const BASH = "/bin/bash";
const DOC = join(ROOT, "deploy", "egress-firewall.md");

const dirs = [];
after(() => { for (const d of dirs) rmSync(d, { recursive: true, force: true }); });

function tmp() {
  const dir = mkdtempSync(join(tmpdir(), "cc-admin-egress-"));
  dirs.push(dir);
  return dir;
}

/**
 * Betiğin fonksiyonlarını, en sondaki `case` dağıtıcısı OLMADAN yükler.
 * Böylece hiçbir iptables/ipset çağrısı yapılmadan saf mantık çağrılabilir.
 */
function callFunctions(snippet, { allowFile, resolvConf } = {}) {
  const dir = tmp();
  const lib = join(dir, "lib.sh");
  const src = readFileSync(SCRIPT, "utf-8");
  const cut = src.indexOf("\ncase \"${1:-}\" in");
  assert.ok(cut > 0, "case dağıtıcısı bulunamadı — betiğin yapısı değişmiş");
  writeFileSync(lib, src.slice(0, cut));

  return execFileSync(BASH, ["-c", `source ${JSON.stringify(lib)}\n${snippet}`], {
    encoding: "utf-8",
    env: {
      ...process.env,
      ...(allowFile ? { CC_ADMIN_EGRESS_ALLOWLIST: allowFile } : {}),
      ...(resolvConf ? { CC_ADMIN_EGRESS_RESOLV_CONF: resolvConf } : {}),
    },
  });
}

describe("cc-admin-egress.sh — sözdizimi ve arayüz", () => {
  it("bash sözdizimi geçerli", () => {
    execFileSync(BASH, ["-n", SCRIPT]);
  });

  it("bilinmeyen alt komut kullanım metni gösterip hata döner", () => {
    assert.throws(() => execFileSync(BASH, [SCRIPT, "sacmalik"], { stdio: "pipe" }));
  });

  it("argümansız çağrı hata döner (kazara çalıştırmayı önler)", () => {
    assert.throws(() => execFileSync(BASH, [SCRIPT], { stdio: "pipe" }));
  });

  // Root olarak koşulursa gerçek iptables çağrısı yapılırdı — o yüzden atla.
  if (process.getuid && process.getuid() !== 0) {
    it("root olmadan hiçbir şey yapmadan reddeder", () => {
      for (const cmd of ["install", "refresh", "remove", "status"]) {
        assert.throws(
          () => execFileSync(BASH, [SCRIPT, cmd], { stdio: "pipe" }),
          undefined,
          `${cmd} root olmadan geçti`,
        );
      }
    });
  }
});

describe("cc-admin-egress.sh — allowlist ayrıştırma", () => {
  function hosts(content) {
    const dir = tmp();
    const file = join(dir, "allow");
    writeFileSync(file, content);
    return callFunctions("allow_hosts", { allowFile: file }).split("\n").filter(Boolean);
  }

  it("yorumları, boş satırları ve boşlukları eler", () => {
    assert.deepEqual(
      hosts("# başlık\napi.anthropic.com\n\n   api.telegram.org   \n#github.com\n"),
      ["api.anthropic.com", "api.telegram.org"],
    );
  });

  it("satır sonu yorumunu adın parçası saymaz", () => {
    // `registry.npmjs.org # npm` → ad "registry.npmjs.org#npm" olsaydı
    // getent onu çözemez, kural sessizce eksik kalırdı.
    assert.deepEqual(hosts("registry.npmjs.org # npm deposu\n"), ["registry.npmjs.org"]);
  });

  it("tamamen yorumlu dosya boş liste verir (çıktı hatası değil)", () => {
    assert.deepEqual(hosts("# hepsi kapalı\n#github.com\n"), []);
  });

  it("varsayılan allowlist kanalın YAŞAMASI için gerekenleri içerir", () => {
    const out = callFunctions("default_allowlist");
    for (const host of ["api.anthropic.com", "api.telegram.org", "registry.npmjs.org"]) {
      assert.ok(out.includes(host), `${host} varsayılan listede yok — kanal kopardı`);
    }
  });

  it("github.com varsayılanda KAPALI gelir (veri yazılabilir hedef)", () => {
    const dir = tmp();
    const file = join(dir, "allow");
    writeFileSync(file, callFunctions("default_allowlist"));
    const active = callFunctions("allow_hosts", { allowFile: file }).split("\n").filter(Boolean);
    assert.ok(!active.includes("github.com"), "github.com varsayılan olarak açık gelmiş");
    assert.ok(!active.includes("git.example.invalid"));
  });
});

describe("cc-admin-egress.sh — çözücü ayıklama", () => {
  // IPv4 kuralına IPv6 adres (ya da tersi) verilirse `iptables` komutu hata
  // verir ve `set -e` yüzünden KURULUMUN TAMAMI yarıda kalır — zincir yarım,
  // koruma yok, kimse fark etmez. Ayrımın testi bu yüzden var.
  function resolvers(family, content) {
    const dir = tmp();
    const file = join(dir, "resolv.conf");
    writeFileSync(file, content);
    // Betiğin GERÇEK fonksiyonu çağrılır; yalnız okuduğu dosya yönlendirilir.
    // `|| true` KULLANILMAZ — kullanılsaydı `set -e` ile erken çıkan bir
    // fonksiyon maskelenir, aşağıdaki regresyon testi hiç kırılmazdı.
    return callFunctions(`resolvers_for ${family}`, { resolvConf: file })
      .split("\n").filter(Boolean);
  }

  const CONF = [
    "# yorum",
    "nameserver 127.0.0.53",
    "nameserver 192.0.2.1",
    "nameserver 2001:db8::1111",
    "options edns0",
    "search lan",
  ].join("\n");

  it("iptables yalnız IPv4 çözücüleri alır", () => {
    assert.deepEqual(resolvers("iptables", CONF), ["127.0.0.53", "192.0.2.1"]);
  });

  it("ip6tables yalnız IPv6 çözücüleri alır", () => {
    assert.deepEqual(resolvers("ip6tables", CONF), ["2001:db8::1111"]);
  });

  it("çözücü yoksa boş döner (kurulum yine de sürmeli)", () => {
    assert.deepEqual(resolvers("iptables", "options edns0\n"), []);
  });

  it("REGRESYON: eşleşmeyen İLK satır döngüyü kesmez", () => {
    // Gerçek bug: gövdenin son komutu `[ … ] && printf` idi. `set -e`
    // altında test başarısız olunca kabuk KOMPLE çıkıyordu — yani IPv6
    // çözücü listede önce yazılıysa IPv4 kuralı HİÇ çözücü görmüyor, DNS
    // kuralları eksik kuruluyor ve `drop` modunda cc_admin ad çözemiyordu.
    const conf = "nameserver 2001:db8::1111\nnameserver 192.0.2.1\nnameserver 198.51.100.9\n";
    assert.deepEqual(resolvers("iptables", conf), ["192.0.2.1", "198.51.100.9"]);
    assert.deepEqual(resolvers("ip6tables", conf), ["2001:db8::1111"]);
  });

  it("REGRESYON: eşleşmeyen SON satır da döngüyü kesmez", () => {
    const conf = "nameserver 192.0.2.1\nnameserver 2001:db8::1111\n";
    assert.deepEqual(resolvers("iptables", conf), ["192.0.2.1"]);
  });

  it("set_count her koşulda SAYI döndürür (olmayan set dahil)", () => {
    // Boş dize dönerse `[ "$(set_count …)" -lt 1 ]` sözdizimi hatası verir
    // ve kurulum zinciri yarıda kalırdı.
    const out = callFunctions('set_count yok_boyle_bir_set_2026').trim();
    assert.match(out, /^\d+$/);
  });
});

describe("egress systemd unit'leri — aşamalı uygulama sözleşmesi", () => {
  const unit = (name) => readFileSync(join(ROOT, "deploy", name), "utf-8");

  it("cc-admin-egress.service depoda LOG modunda gelir", () => {
    const text = unit("cc-admin-egress.service");
    assert.match(text, /ExecStart=\S*cc-admin-egress\.sh install log\b/);
    assert.ok(
      !/ExecStart=\S*cc-admin-egress\.sh install drop\b/.test(text),
      "depoda DROP modu — LOG aşaması atlanmış olur (egress-firewall.md §4)",
    );
  });

  it("kurallar cc-admin.service'ten ÖNCE kurulur", () => {
    assert.match(unit("cc-admin-egress.service"), /^Before=cc-admin\.service$/m);
  });

  it("ağ hazır olmadan çalışmaz (allowlist çözülemez, set boş kalırdı)", () => {
    assert.match(unit("cc-admin-egress.service"), /After=.*network-online\.target/);
  });

  it("geri alma ExecStop ile tanımlı", () => {
    assert.match(unit("cc-admin-egress.service"), /ExecStop=\S*cc-admin-egress\.sh remove/);
  });

  it("tazeleme aralığı ipset kayıt ömründen çok kısa", () => {
    // Kayıtlar 2 saatte düşer; timer 2 dakikada bir koşar. Aralık ömre
    // yaklaşırsa tek bir başarısız DNS turu API erişimini koparır.
    assert.match(unit("cc-admin-egress-refresh.timer"), /OnUnitActiveSec=2min/);
    assert.match(readFileSync(SCRIPT, "utf-8"), /IP_TIMEOUT="\$\{CC_ADMIN_EGRESS_IP_TIMEOUT:-7200\}"/);
  });

  it("tazeleme, kurallar yoksa çalışmaz", () => {
    assert.match(unit("cc-admin-egress-refresh.service"), /Requisite=cc-admin-egress\.service/);
  });
});

describe("egress-firewall.md — bilinen boşluklar belgelenmiş", () => {
  // Bu kural setinin en kolay yanlış anlaşılma biçimi "artık sızdıramaz"
  // sanmaktır. Üç boşluk da belgede DURMALI; biri silinirse belge, kural
  // setini olduğundan güçlü gösterir.
  const text = readFileSync(DOC, "utf-8");

  it("sudo ile atlanabildiği yazılı", () => {
    assert.match(text, /sudo\s+curl/);
    assert.match(text, /IPAddressDeny/);
  });

  it("DNS sızıntısının kapsam dışı olduğu yazılı", () => {
    assert.match(text, /DNS sızıntısı/i);
  });

  it("izin verilen hedefin kendisinin kanal olduğu yazılı", () => {
    assert.match(text, /api\.telegram\.org/);
    assert.match(text, /github/i);
  });

  it("LOG-önce-DROP-sonra sırası yazılı", () => {
    assert.match(text, /LOG modu/);
    assert.match(text, /install drop/);
  });
});
