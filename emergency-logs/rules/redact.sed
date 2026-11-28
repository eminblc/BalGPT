# ══════════════════════════════════════════════════════════════════════════
# redact.sed — sır maskeleme, mesaj GÖNDERİLMEDEN ÖNCE uygulanır
#
# Kaynak: 99-root `scripts/backend/features/remote_cc/log_access.py`
#         (`LogRedactor` / `_PREFIXED_PATTERNS` / `_ASSIGNED_SECRET` …)
#         Python `re` desenleri GNU sed ERE'ye birebir çevrildi.
#
# NEDEN ZORUNLU (varsayım değil, bu makinede ÖLÇÜLDÜ):
#   * `docker logs` (sampleapp konteyneri, bkz. EMERGENCY_DOCKER_CONTAINERS) →
#     `x-refresh-token: eyJhbGciOi…` AÇIK METİN bir JWT taşıyor (uygulama
#     `authorization`ı maskeliyor, bunu değil).
#   * `root_actions.log` → `git remote -v` çıktısında `github_pat_…`
#   * `remote_audit.log` → `pty_stdin` her satırı kaydediyor; içinde
#     `... cc-admin-env.sh get CC_ADMIN_CLIENT_SECRET` gibi satırlar var.
# Yani maskeleme olmasaydı uyarı botu bir sır sızdırma kanalına dönüşürdü.
#
# SIRA ÖNEMLİ:
#   1. Güvenli değerleri ve sayaçları \x01 ile KORU
#   2. Sabit önekli kimlik bilgilerini maskele (en yüksek güven)
#   3. Genel `anahtar=değer` kuralı
#   4. Telefon/chat_id kısmi maskesi
#   5. \x01 korumasını kaldır
#
# Aşırı maskeleme kabul edilir: okunabilirlik kaybı geri alınabilir,
# sızan sır geri alınamaz (log_access.py ile aynı denge).
#
# NOT: `EMERGENCY_BOT_TOKEN` / `EMERGENCY_CHAT_ID` değerlerinin kendisi
# ayrıca emergency-logs.sh içinde LİTERAL olarak maskelenir (awk index()).
# Bu dosya desen tabanlıdır; oradaki kat ise değer tabanlıdır.
# ══════════════════════════════════════════════════════════════════════════

# ── 1. KORUMA — sır OLAMAYACAK değerler ──────────────────────────────────
# `enabled=false`, `hard=true`, `"permanent": null` gibi alanlar 3. adımdaki
# genel kurala takılıp maskeleniyordu; teşhis için değerliler, sır değiller.
s/([:=][[:space:]]*"?)(true|false|null|none|nil|enabled|disabled|yes|no|on|off)\b/\1\x01\2/gI

# Sayaç alanları — adı `token` içerse de değeri sır değil.
# Gerçek gürültü kaynağı: bridge.log'daki `"input_tokens":33,"output_tokens":1200`.
s/([A-Za-z_.-]*(tokens|token_count|_count|_len|_size|_bytes|_ms)"?[[:space:]]*[:=][[:space:]]*)([0-9]+)/\1\x01\3/gI

# ── 2. SABİT ÖNEKLİ KİMLİK BİLGİLERİ ─────────────────────────────────────
s/sk-ant-[A-Za-z0-9_-]{8,250}/<redacted>/g
s/\bsk-(proj-)?[A-Za-z0-9]{20,250}/<redacted>/g
s/\bgithub_pat_[A-Za-z0-9_]{20,250}/<redacted>/g
s/\bgh[pousr]_[A-Za-z0-9]{20,250}/<redacted>/g
s/\b(AKIA|ASIA)[0-9A-Z]{16}\b/<redacted>/g
s/\bxox[baprs]-[A-Za-z0-9-]{10,250}/<redacted>/g
s/\bAIza[A-Za-z0-9_-]{35}/<redacted>/g
# JWT — sampleapp konteynerinin `x-refresh-token` başlığını bu yakalar.
s/\beyJ[A-Za-z0-9_-]{6,600}\.[A-Za-z0-9_-]{6,600}\.[A-Za-z0-9_-]{4,600}/<redacted>/g
s/-----BEGIN[A-Z ]{0,40}PRIVATE KEY-----/<redacted>/g
# Telegram bot token — `\b` YOK: token URL'ye `/bot<id>:<sır>/` gömülü gelir
# ve `t` ile rakam arasında sözcük sınırı olmadığı için `\b` kaçırırdı.
s/[0-9]{6,}:[A-Za-z0-9_-]{30,250}/<redacted>/g
s/\bBearer[[:space:]]+[A-Za-z0-9._~+\/=-]{12,600}/Bearer <redacted>/gI

# ── URL'ye gömülü parola — yalnızca parola kısmı ─────────────────────────
s|\b([a-zA-Z][a-zA-Z0-9+.-]{1,15}://[^[:space:]:/@]{1,64}:)[^[:space:]@/]{1,256}@|\1<redacted>@|g

# ── 3. GENEL `anahtar = değer` ───────────────────────────────────────────
# `AUTH` tek başına BİLEREK yok: `author`/`authorized` gibi masum alanları
# maskelerdi. Tam biçimleri (`AUTHORIZATION`, `AUTH_TOKEN`) listelenir.
# Değerin İLK karakteri `$` veya \x01 olamaz → `$VAR`/`${VAR}` env referansları
# ve 1. adımda korunan güvenli değerler maskelenmez.
# NOT: önek sınıfında `[`/`]` BİLEREK yok. `[A-Za-z0-9_.\[\]-]` yazılırsa
# köşeli parantez ifadesi `\]`de ERKEN KAPANIR ve kural sessizce hiçbir şeyi
# maskelemez (bin/test.sh bu hatayı yakaladı — `CC_ADMIN_CLIENT_SECRET=…`
# ve `MINIO_ROOT_PASSWORD=…` maskesiz geçiyordu).
s/([A-Za-z0-9_.-]{0,64}(TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|API[-_]?KEY|APIKEY|ACCESS[-_]?KEY|PRIVATE[-_]?KEY|SIGNING[-_]?KEY|SESSION[-_]?KEY|AUTHORIZATION|AUTH[-_]TOKEN|PWD|PSSWRD|ENCRYPTION[-_]?KEY|_HASH)[A-Za-z0-9_.-]{0,32}\\?["']?[[:space:]]*[:=][[:space:]]*\\?["']?)[^][:space:]"'`,;)}\\$\x01][^][:space:]"'`,;)}\\]{3,511}/\1<redacted>/gI

# ── 4. TELEFON / chat_id — PII, sır değil: son 4 hane bırakılır ──────────
s/\b(sender|to|from|phone|msisdn|chat_id)(["']?[[:space:]]*[:=][[:space:]]*["']?)[0-9]{3,11}([0-9]{4})\b/\1\2****\3/gI

# ── 5. KORUMAYI KALDIR ───────────────────────────────────────────────────
s/\x01//g
