import { it } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";

const script = readFileSync(new URL("../deploy/managed.sh", import.meta.url), "utf8");
function waiting(state) {
  const body = script.slice(script.indexOf("run_as_advisor()")).replace('case "${1:-}" in', `
executor_state() { echo "$mock_state"; }
sleep() { echo bekle; mock_state=idle; }
sudo() { exit 97; }
sha256sum() { echo dogrula; }
activate() { echo etkin; }
case "\${1:-}" in`);
  return spawnSync("/bin/bash", ["-c", "set -eu; mock_state=$2\n"+body, "test", "wait-activate", state], {encoding:"utf8"});
}

it("executor bitene kadar sudo istemez, sonrasında paketi doğrular", () => {
  const r = waiting("busy");
  assert.equal(r.status, 0, r.stderr);
  assert.match(r.stdout, /bekle\ndogrula\netkin\n$/);
});

it("bilinmeyen executor durumu geçişi engeller", () => {
  const r = waiting("unknown");
  assert.equal(r.status, 1);
  assert.doesNotMatch(r.stdout, /etkin|bekle/);
});

function probe(code) {
  const r = spawnSync("/usr/bin/python3", ["-I","-c",`
import runpy
check = runpy.run_path("deploy/managed_check.py")
${code}`], { cwd: new URL("../", import.meta.url), encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
}

it("yalnız normal kapalı kapının yanıtını kabul eder", () => probe(`
closed = check["closed"]
assert closed(503, {"error":"service_disabled","hard":False})
for status, data in [(200, {"active_cli":0}), (503, {}), (503, {"error":"service_disabled","hard":True}),
                     (503, {"error":"service_disabled","hard":0}), (503, {"error":"other","hard":False})]:
    assert not closed(status, data)
`));

it("yönetim alt süreci veya ayrı işçi varken geçiş yapmaz", () => probe(`
idle = check["idle"]
assert idle("61", ["61"], "")
assert not idle("61", ["61","62"], "")
assert not idle("61", ["61"], "cc-admin-codex@1.service")
assert not idle("61", [], "")
assert not idle("0", ["0"], "")
`));

it("yeni süreç, yönetim kipi ve işçi soketi birlikte gerekir", () => probe(`
ready = check["ready"]
cmd = "/usr/bin/node /opt/cc-admin-managed/src/server.mjs --managed-only"
assert ready("32","31",cmd,True)
assert not ready("31","31",cmd,True)
assert not ready("32","31",cmd,False)
assert not ready("32","31",cmd.replace(" --managed-only",""),True)
assert not ready("32","31","/opt/cc-admin/src/server.mjs --managed-only",True)
`));
