import { it } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), "managed-setup-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const script = readFileSync(new URL("../deploy/managed.sh", import.meta.url), "utf8");
  const home = join(dir, "advisor");
  mkdirSync(home, {mode: 0o700});
  const log = join(dir, "calls");
  const body = script.slice(script.indexOf("run_as_advisor()"));
  // Paket kurulumu, servis işlemleri ve kimlik sağlayıcısı bu testte hiç çağrılmaz.
  const stubs = `
set -euo pipefail
home=$1; log=$2; shift 2
account=ccadvisor; advisor=/opt/cc-advisor
id() { case "$1" in -u) echo 777 ;; -Gn) echo ccadvisor ;; esac; }
getent() { echo "ccadvisor:x:777:777::$home:/usr/sbin/nologin"; }
sudo() {
  case "$1" in
    -v) return 0 ;;
    stat) echo ccadvisor:ccadvisor:700 ;;
    -H) shift 4; if [[ "$*" == *"/opt/cc-advisor/bin/codex"* ]]; then
          [[ -d "$home/.codex" && ! -L "$home/.codex" ]] || return 42
          if [[ "$*" == *"login status"* ]]; then [[ -f "$home/logged-in" ]]; return; fi
          [[ "$*" == *"login --device-auth"* ]] || return 43
          echo login >> "$log"
          [[ ! -f "$home/deny" ]] || return 44
          touch "$home/logged-in"
        else
          "$@"
        fi ;;
    *) exit 99 ;;
  esac
}
sha256sum() { return 0; }
`;
  const mock = body.replace('case "${1:-}" in', `
prepare() { exit 98; }
activate() { [[ -f "$home/logged-in" ]]; echo activate >> "$log"; }
case "\${1:-}" in`);
  const run = step => spawnSync("/bin/bash", ["-c", stubs+mock, "fixture", home, log, step], { encoding: "utf8" });
  return { home, log, dir, run };
}

it("ilk girişten önce eksik CODEX_HOME yalnız işçi için oluşturulur", t => {
  const f = fixture(t);
  const out = f.run("login");
  assert.equal(out.status, 0, out.stderr);
  assert.equal(statSync(join(f.home, ".codex")).mode & 0o777, 0o700);
});

it("devam komutu kurulumu tekrarlamaz ve mevcut girişi korur", t => {
  const f = fixture(t);
  const result = f.run("resume");
  assert.equal(result.status, 0, result.stderr);
  assert.equal(f.run("resume").status, 0);
  assert.equal(readFileSync(f.log, "utf8"), "login\nactivate\nactivate\n");
});

it("başarısız cihaz girişi hizmeti değiştirmez", t => {
  const f = fixture(t);
  writeFileSync(join(f.home, "deny"), "");
  assert.notEqual(f.run("resume").status, 0);
  assert.equal(readFileSync(f.log, "utf8"), "login\n");
});

it("başka dizine giden CODEX_HOME bağlantısı reddedilir", t => {
  const f = fixture(t);
  symlinkSync(f.dir, join(f.home, ".codex"));
  assert.notEqual(f.run("login").status, 0);
  assert.throws(() => readFileSync(f.log), { code: "ENOENT" });
});
