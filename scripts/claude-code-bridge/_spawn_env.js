/**
 * BUG-BR-5 — CLI child process ortamı: filtresiz kopya yerine beyaz liste (SRP).
 *
 * ## Kapatılan delik
 *
 * `runClaude()` her spawn'da `{ ...process.env }` ile Bridge'in TÜM ortamını
 * Claude Code CLI'ye devrediyordu. Bridge'in ortamı ise `scripts/backend/.env`
 * dosyasının tamamıdır: systemd tarafında `EnvironmentFile=`, Docker tarafında
 * `env_file:` ile yükleniyor, üstelik `server.js` de aynı dosyayı açılışta
 * `dotenv.config()` ile process.env'e basıyor. Yani CLI süreci — ve onun
 * doğurduğu HER alt süreç: Bash aracı, `npm install` postinstall script'leri,
 * hook'lar, MCP sunucuları — ortamında şunları görüyordu:
 *
 *   TOTP_SECRET / TOTP_SECRET_ADMIN  → `/restart` ve `/shutdown`ın tek kimlik faktörü
 *   SYSTEM_PSSWRD                    → sudo parolası
 *   GITHUB_ACCESS_TOKEN              → repo yazma yetkili PAT
 *   API_KEY / WHATSAPP_TOKEN / WHATSAPP_APP_SECRET / TELEGRAM_BOT_TOKEN /
 *   REMOTE_SESSION_SECRET / REMOTE_CC_JWT_SECRET / REMOTE_CC_CLIENT_SECRET /
 *   REMOTE_PASSWORD_HASH / NGROK_AUTHTOKEN / SECRET_EXAMPLE_KEY …
 *
 * `env` bir dosya değildir: CLAUDE.md'nin ".env dosyalarını asla okuma" kuralı
 * onu kapsamaz. `env` / `printenv` çıktısı ya da bir hata ayıklama dökümü
 * transcript'e, oradan log'lara ve modele gider; sızıntı için kötü niyet
 * gerekmez, tek bir dikkatsiz komut yeter. Kural bu yüzden kodda uygulanır.
 *
 * ## Neden kara liste değil beyaz liste
 *
 * Kara liste, adı TOKEN/SECRET/KEY kalıbına uymayan sırları kaçırır ve bu
 * projede tam olarak öyle isimler var (`SYSTEM_PSSWRD`, `REMOTE_PASSWORD_HASH`).
 * Yeni bir sır eklenip listeyi güncellemeyi unutmak = sessiz sızıntı. Beyaz
 * listede aynı unutkanlık en fazla "değişken görünmüyor" hatası verir; hata
 * yapıldığında düşülecek doğru taraf budur.
 *
 * Beklenmedik bir ihtiyaç için kaçış kapısı (kod değişikliği gerektirmesin):
 * `.env` içine `BRIDGE_ENV_PASSTHROUGH="VAR1,VAR2"` — bu adlar aynen aktarılır.
 */

// İşletim sistemi / kabuk tabanı: bunlar olmadan CLI'nin kendisi ya da Bash
// aracıyla çalıştırdığı komutlar (git, node, python) düzgün çalışmaz.
const SYSTEM_KEYS = [
  "PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "SHLVL",
  "TERM", "COLORTERM", "NO_COLOR", "FORCE_COLOR", "PAGER",
  "TMPDIR", "TMP", "TEMP", "HOSTNAME",
  "LANG", "LANGUAGE", "TZ",
  "EDITOR", "VISUAL", "GIT_EDITOR",
  // Grafik oturumu (PM2 / masaüstü oturumunda çalıştırıldığında xdotool vb.)
  "DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS",
  // ssh-agent soketi — Gitea/GitHub'a SSH ile push eden akışlar için
  "SSH_AUTH_SOCK", "SSH_AGENT_PID",
  // Ağ: proxy ve CA yapılandırması
  "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
  "http_proxy", "https_proxy", "no_proxy", "all_proxy",
  "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
  // Node/npm araç zinciri
  "NVM_DIR", "NVM_BIN", "NODE_PATH", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS",
  "NPM_CONFIG_PREFIX", "COREPACK_ENABLE_AUTO_PIN",
  // CLI'nin kendi işaretçisi (iç içe oturum tespiti)
  "CLAUDECODE",
];

// Projeye ait, sır İÇERMEYEN yapılandırma. Ajan bunlara belgelenmiş biçimde
// dayanıyor — ör. CLAUDE.md "Runtime Environments": `echo $ROOT_DIR` → Docker
// tespiti. Sır barındıran hiçbir anahtar bu listeye eklenmez.
const PROJECT_KEYS = [
  "ROOT_DIR", "PROJECTS_DIR", "SESSIONS_DIR", "CONV_HISTORY_DIR",
  "ACTIVE_CONTEXT_PATH", "BROWSER_SESSIONS_DIR",
  "FASTAPI_URL", "FASTAPI_PORT", "BRIDGE_PORT",
  "MESSENGER_TYPE", "LLM_BACKEND", "DEFAULT_MODEL", "DEFAULT_LANGUAGE",
  "TIMEZONE", "ENVIRONMENT", "LOG_LEVEL", "HOST_FS_ACCESS",
  "DESKTOP_ENABLED", "BROWSER_ENABLED", "BROWSER_HEADLESS",
];

// Önek eşleşmesi: LC_* (locale), XDG_* (dizin standardı), ANTHROPIC_* (CLI'nin
// kendi kimlik/uç nokta ayarları — ANTHROPIC_API_KEY dahil), CLAUDE_* (CLI ve
// Bridge'in enjekte ettiği oturum değişkenleri).
const PREFIXES = ["LC_", "XDG_", "ANTHROPIC_", "CLAUDE_"];

const NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

export const SPAWN_ENV_DEFAULTS = Object.freeze({
  keys: Object.freeze([...SYSTEM_KEYS, ...PROJECT_KEYS]),
  prefixes: Object.freeze([...PREFIXES]),
});

/**
 * Kaynak ortamdan yalnızca beyaz listedeki değişkenleri kopyalar.
 *
 * Listeler constructor'dan enjekte edilebilir (test + DIP); varsayılanlar
 * `SPAWN_ENV_DEFAULTS`.
 */
export class SpawnEnvFilter {
  /**
   * @param {object}   [opts]
   * @param {string[]} [opts.keys]        tam ad eşleşmesi
   * @param {string[]} [opts.prefixes]    önek eşleşmesi
   * @param {string}   [opts.passthrough] `BRIDGE_ENV_PASSTHROUGH` — virgüllü ek adlar
   */
  constructor({ keys, prefixes, passthrough } = {}) {
    this._keys = new Set(Array.isArray(keys) ? keys : SPAWN_ENV_DEFAULTS.keys);
    this._prefixes = Array.isArray(prefixes) ? [...prefixes] : [...SPAWN_ENV_DEFAULTS.prefixes];
    this.passthrough = String(passthrough || "")
      .split(",")
      .map((s) => s.trim())
      .filter((s) => NAME_RE.test(s));
    for (const name of this.passthrough) this._keys.add(name);
  }

  /** Verilen değişken adı CLI'ye aktarılıyor mu? */
  allows(key) {
    if (this._keys.has(key)) return true;
    return this._prefixes.some((p) => key.startsWith(p));
  }

  /**
   * Beyaz listeye indirgenmiş ortam kopyası. Değerler olduğu gibi taşınır;
   * spawn'a özgü değişkenler (CLAUDE_BRIDGE_SESSION_ID vb.) çağıranın işidir.
   */
  build(sourceEnv = {}) {
    const env = {};
    for (const key of Object.keys(sourceEnv)) {
      if (this.allows(key)) env[key] = sourceEnv[key];
    }
    return env;
  }

  /** Açılışta tek seferlik teşhis için: aktarılmayan değişken adları. */
  dropped(sourceEnv = {}) {
    return Object.keys(sourceEnv).filter((key) => !this.allows(key));
  }
}
