/**
 * SEC-SKILL-P16A-028 — `/perm_check` kimlik doğrulaması ve oturum bazlı kip (SRP).
 *
 * `hooks/pre_tool_use.sh` CLI'nin ortamından çalışır; Bridge'in `API_KEY`'i o
 * ortama bilerek verilmez (`_spawn_env.js`). Eskiden kanca anahtarsız çağırıp
 * 401 alıyor, boş yanıtı da "onay" sayıyordu (açık başarısız). Şimdi Bridge
 * süreç başına rastgele bir KANCA TOKEN'ı üretir ve spawn ortamına verir; bu
 * token yalnız `/perm_check`'i açar (API anahtarı değildir, /query'ye yetmez).
 * Kip de küresel `CLAUDE_CODE_PERMISSIONS` yerine kancanın kendi oturumundan
 * (spawn'da set edilen env) başlıkla gelir.
 */

import { randomBytes, timingSafeEqual } from "node:crypto";

export const HOOK_TOKEN_HEADER = "x-bridge-hook-token";
export const HOOK_MODE_HEADER = "x-bridge-perm-mode";

const KNOWN_MODES = new Set(["default", "acceptEdits", "plan", "bypassPermissions"]);

export class PermCheckPolicy {
  /** @param {{ token?: string }} [opts] */
  constructor({ token = randomBytes(32).toString("hex") } = {}) {
    this._token = token;
    this._tokenBuf = Buffer.from(token, "utf8");
  }

  /** Spawn ortamına verilecek token. */
  get token() {
    return this._token;
  }

  /** @param {unknown} candidate */
  tokenMatches(candidate) {
    if (typeof candidate !== "string") return false;
    const buf = Buffer.from(candidate, "utf8");
    if (buf.length !== this._tokenBuf.length) return false;
    return timingSafeEqual(buf, this._tokenBuf);
  }

  /**
   * Kancanın bildirdiği oturum kipi; bilinmiyorsa küresel kipe düşer.
   * @param {unknown} headerValue
   * @param {string} globalMode
   */
  resolveMode(headerValue, globalMode) {
    return typeof headerValue === "string" && KNOWN_MODES.has(headerValue) ? headerValue : globalMode;
  }
}
