/**
 * CLI alt sürecine giden ortam değişkeni beyaz listesi.
 *
 * 99-root'un `scripts/claude-code-bridge/_spawn_env.js`'siyle (BUG-BR-5) aynı
 * gerekçe: süreç ortamı filtresiz aktarılırsa, `/etc/cc-admin.env`in tamamı
 * (kimlik doğrulama sırları dahil) ajanın `env` çıktısında görünür. Ajan zaten
 * root'tur ve dosyayı okuyabilir — ama "okumak için bilinçli bir adım atmak"
 * ile "kazara log'a düşmek" arasındaki fark, sızıntı incelemesinde her şeydir.
 *
 * cc_admin'e özel iki fark:
 *   • `CC_ADMIN_CONFIRM_SECRET`, `CC_ADMIN_TELEGRAM_*` BİLEREK aktarılır —
 *     PreToolUse hook'u ayrı bir süreçtir ve bunlar olmadan onay jetonu
 *     üretemez / owner'e haber veremez (bkz. `config.mjs::cliEnvFor`).
 *   • `CC_ADMIN_CLIENT_SECRET` / `CC_ADMIN_JWT_SECRET` aktarılMAZ: ajanın
 *     API'ye kendi adına jeton basmasına gerek yok, o yol yalnızca uzak
 *     istemciye aittir.
 */

const BASE_ALLOW = [
  "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "PWD", "TMPDIR",
  "LANG", "LANGUAGE", "TZ", "HOSTNAME", "SYSTEMD_EXEC_PID",
];

const PREFIX_ALLOW = ["LC_", "XDG_", "ANTHROPIC_", "CLAUDE_", "AWS_REGION", "NODE_"];

export class SpawnEnvFilter {
  constructor({ passthrough = "" } = {}) {
    this._extra = String(passthrough || "").split(",").map((s) => s.trim()).filter(Boolean);
  }

  /**
   * @param {NodeJS.ProcessEnv} sourceEnv
   * @param {Record<string,string>} extraVars  Açıkça eklenecek değişkenler (cliEnvFor)
   * @returns {{env: Record<string,string>, dropped: number}}
   */
  build(sourceEnv, extraVars = {}) {
    const out = {};
    let dropped = 0;

    for (const [key, value] of Object.entries(sourceEnv)) {
      if (value === undefined) continue;
      const allowed =
        BASE_ALLOW.includes(key) ||
        PREFIX_ALLOW.some((p) => key.startsWith(p)) ||
        this._extra.includes(key);
      if (allowed) out[key] = value;
      else dropped++;
    }

    Object.assign(out, extraVars);
    return { env: out, dropped };
  }
}
