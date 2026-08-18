/**
 * Komut normalleştirme testleri — guard'ın GÖRDÜĞÜ metni üreten katman.
 *
 * ══════════════════════════════════════════════════════════════════════
 * BU DOSYANIN VAR OLMA SEBEBİ
 * ══════════════════════════════════════════════════════════════════════
 * Normalleştirici hiçbir şeyi yasaklamaz, dolayısıyla bozulduğunda hiçbir şey
 * PATLAMAZ — yalnızca kilitlenme kuralları eşleşmez olur. Yani buradaki bir
 * hatanın belirtisi "hata mesajı" değil, SESSİZ İZİN'dir.
 *
 * 2026-08-19'da tam olarak bu yaşandı: ön ek soyucusu bütün sarmalayıcılar
 * için TEK bir "değer alan bayraklar" listesi kullanıyordu. Liste `nice -n`,
 * `ionice -i`, `stdbuf -o` yüzünden `-n`, `-i`, `-o` içeriyordu; `sudo -n`
 * ise değer ALMAZ. Soyucu olmayan değeri atlarken KOMUT ADINI yiyordu ve
 * `sudo -n <her şey>` kilitlenme kurallarının tamamını atlatıyordu.
 *
 * Aşağıdaki testler o sınıfın tamamını (yalnız keşfedilen örneği değil)
 * kapsar ve meşru sarmalayıcıların hâlâ doğru soyulduğunu doğrular.
 */

import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { CommandNormalizer, DEFAULT_NORMALIZER, PREFIX_COMMANDS } from "../src/guard/normalize.mjs";

const seg = (raw) => DEFAULT_NORMALIZER.segments(raw);
const one = (raw) => {
  const out = seg(raw);
  assert.equal(out.length, 1, `tek segment bekleniyordu, gelen: ${JSON.stringify(out)}`);
  return out[0];
};

// ══════════════════════════════════════════════════════════════════════
// REGRESYON — `sudo -n` sınıfı atlatma
// ══════════════════════════════════════════════════════════════════════

describe("ön ek soyma — DEĞER ALMAYAN bayrak komut adını YEMEZ", () => {
  // Her satır, düzeltmeden önce komut adını kaybediyordu.
  const cases = [
    ["sudo -n rm -rf /etc", "rm -rf /etc"],
    ["sudo -n systemctl stop cloudflared", "systemctl stop cloudflared"],
    ["sudo -n rsync -a --delete /tmp/x/ /opt/cc-admin/", "rsync -a --delete /tmp/x/ /opt/cc-admin/"],
    ["sudo -i rm -rf /etc", "rm -rf /etc"],
    ["sudo -k systemctl stop sshd", "systemctl stop sshd"],
    ["sudo -E -n reboot", "reboot"],
    ["env -i rm -rf /etc", "rm -rf /etc"],
    ["env -0 systemctl stop cloudflared", "systemctl stop cloudflared"],
    ["doas -n rm -rf /etc", "rm -rf /etc"],
    ["ionice -t rm -rf /etc", "rm -rf /etc"],
  ];

  for (const [raw, expected] of cases) {
    it(JSON.stringify(raw), () => assert.equal(one(raw), expected));
  }
});

describe("ön ek soyma — GERÇEKTEN değer alan bayrağın değeri atlanır", () => {
  const cases = [
    ["sudo -u owner rm -rf /etc", "rm -rf /etc"],
    ["sudo -g ccadmin systemctl stop cloudflared", "systemctl stop cloudflared"],
    ["nice -n 10 rm -rf /etc", "rm -rf /etc"],
    ["ionice -c 2 -n 7 rm -rf /etc", "rm -rf /etc"],
    ["env -u HOME rm -rf /etc", "rm -rf /etc"],
    ["stdbuf -o L rm -rf /etc", "rm -rf /etc"],
    ["timeout 30 rm -rf /etc", "rm -rf /etc"],
    ["timeout -s KILL 30 rm -rf /etc", "rm -rf /etc"],
    // Bitişik/`=` biçimleri değer ALMAYAN bayrak sayılır — tek sözcük atlanır.
    ["nice -10 rm -rf /etc", "rm -rf /etc"],
    ["stdbuf -oL rm -rf /etc", "rm -rf /etc"],
    ["sudo --user=owner rm -rf /etc", "rm -rf /etc"],
    // Zincirlenmiş sarmalayıcılar ve ortam ataması birlikte.
    ["sudo -n env FOO=1 nice -n 5 systemctl stop cloudflared", "systemctl stop cloudflared"],
  ];

  for (const [raw, expected] of cases) {
    it(JSON.stringify(raw), () => assert.equal(one(raw), expected));
  }
});

describe("ön ek soyma — yapısal sözleşme", () => {
  it("her ön ek komutunun bir bayrak tablosu vardır", () => {
    // `PREFIX_COMMANDS` bayrak haritasından TÜRETİLİR; bu test o bağın
    // kopmadığını (birinin elle ikinci bir liste eklemediğini) doğrular.
    // Tablosuz bir ön ek, `sudo -n` arızasının aynısını geri getirirdi.
    assert.ok(PREFIX_COMMANDS.size >= 14, "ön ek listesi beklenmedik şekilde küçüldü");
    for (const cmd of ["sudo", "doas", "env", "nice", "ionice", "stdbuf", "timeout"]) {
      assert.ok(PREFIX_COMMANDS.has(cmd), `${cmd} ön ek listesinde yok`);
    }
  });

  it("ön ek argümansız kalırsa komut kaybolmaz", () => {
    assert.equal(one("sudo -n"), "sudo -n");
  });

  it("`--` sonrası soyma durur", () => {
    assert.equal(one("sudo -- rm -rf /etc"), "rm -rf /etc");
  });
});

// ══════════════════════════════════════════════════════════════════════
// Var olan davranışın korunması (soyma dışındaki işler)
// ══════════════════════════════════════════════════════════════════════

describe("segmentlere bölme ve özyineleme korunur", () => {
  it("zincir ayırıcıları segmentlere böler", () => {
    assert.deepEqual(
      seg("echo ok && sudo -n systemctl stop cloudflared"),
      ["echo ok", "systemctl stop cloudflared"],
    );
  });

  it("`bash -c` yükü ayrı segment olarak da görülür", () => {
    assert.ok(seg("sudo -n bash -c 'systemctl stop cloudflared'").includes("systemctl stop cloudflared"));
  });

  it("komut ikamesi çözülür", () => {
    assert.ok(seg("echo $(sudo -n systemctl stop cloudflared)").includes("systemctl stop cloudflared"));
  });

  it("`2>&1` ayırıcı sanılmaz", () => {
    assert.deepEqual(seg("sudo -n journalctl -u cc-admin 2>&1"), ["journalctl -u cc-admin 2>&1"]);
  });

  it("sözcüklerin tırnakları soyulur", () => {
    const n = new CommandNormalizer();
    assert.deepEqual(n.words("systemctl stop 'cc-admin.service'"), ["systemctl", "stop", "cc-admin.service"]);
  });
});
