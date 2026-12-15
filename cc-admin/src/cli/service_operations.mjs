import { execFile } from "node:child_process";
import { promisify } from "node:util";

const invoke = promisify(execFile);
const SYSTEMCTL = "/usr/bin/systemctl";
const SUDO = "/usr/bin/sudo";
const CHECK = "/home/user/projects/workspace/99-root/scripts/ops/executor-state.sh";
const STATES = new Set(["active", "inactive", "failed", "activating", "deactivating", "reloading"]);

function restart(unit, minimum, impact) {
  const args = Object.freeze(["-n", SYSTEMCTL, "restart", unit]);
  return Object.freeze({ unit, minimum, impact, args, command: [SUDO, ...args].join(" ") });
}

// İzin verilen her işlemin tam hedefi ve bağımsız asgari onay şartı sabittir.
// Modelden veya HTTP gövdesinden komut, dosya yolu ve bağımsız argüman alınmaz.
const catalog = new Map([
  ["restart-bridge", restart("personal-agent-bridge.service", "CONFIRM",
    "Süren sohbet ve model çağrıları kesilebilir.")],
  ["restart-backend", restart("personal-agent.service", "BLOCK",
    "Ana bot geçici olarak durur. Uzak erişim kapısı ve bekleyen istekler sıfırlanabilir.")],
]);

export function operation(id) {
  const op = catalog.get(id);
  if (!op) throw new Error("İzin verilmeyen işlem");
  return op;
}

export function guardedMatcher(matcher, op) {
  return { evaluate(call) {
    if (call.tool_name !== "Bash" || call.tool_input.command !== op.command) throw new Error("İşlem değişti");
    const result = matcher.evaluate(call);
    if (!["FREE", "WARN", "CONFIRM", "BLOCK"].includes(result.tier)) throw new Error("Geçersiz kural");
    const tier = result.tier === "BLOCK" ? "BLOCK" : op.minimum;
    const rule = { id: "MANAGED-RESTART", title: op.unit, why_lockout: op.impact };
    return { tier, matches: [rule, ...result.matches] };
  }};
}

export class ServiceOperations {
  #busy = false;
  constructor(run = invoke) { this.run = run; }
  async #call(file, args, timeout = 5000) {
    const { stdout } = await this.run(file, args, {
      cwd: "/", env: { PATH: "/usr/bin:/bin", LANG: "C" }, shell: false, timeout, maxBuffer: 4096,
    });
    return stdout.trim();
  }

  async state(op) {
    try {
      const state = await this.#call(SYSTEMCTL, ["show", "--property=ActiveState", "--value", op.unit]);
      return STATES.has(state) ? state : "unknown";
    } catch { return "unknown"; }
  }
  async snapshot() {
    return Object.fromEntries(await Promise.all([...catalog.values()].map(async op => [op.unit, await this.state(op)])));
  }

  async restart(op, ensureAllowed) {
    if (this.#busy || ![...catalog.values()].includes(op)) throw new Error("İşlem meşgul veya tanımsız");
    this.#busy = true;
    try {
      let state;
      try {
        state = await this.#call(SUDO, ["-n", "-u", "owner", "--", CHECK, "--local"]);
      } catch { state = "unknown"; }
      if (state !== "idle") throw new Error("Executor boşta olduğu doğrulanamadı. İşlem yapılmadı.");
      ensureAllowed();
      try { await this.#call(SUDO, op.args, 30000); }
      catch { throw new Error("Yeniden başlatma sonucu doğrulanamadı. Otomatik tekrar yok."); }
      return this.state(op);
    } finally { this.#busy = false; }
  }
}
