"""Uygulama geneli statik sabitler.

Deployment'tan bağımsız, ortam değişkeninden okunmaz.
Yalnızca platform spec'leri, API limitleri ve uygulama politikası sabitleri buraya girer.
Konfigüre edilebilir değerler → config.py (Settings).
"""

# ── WhatsApp Cloud API limitleri ──────────────────────────────────────────────
# Meta tarafından tanımlı; değiştirilemez.
WA_MAX_LEN            = 4096          # send_text: otomatik bölme eşiği (karakter)
WA_OUTBOUND_TTL       = 3600.0        # saniye — outbound dedup girişi TTL'i
WA_IBTN_BODY_MAX      = 1024          # interactive button body.text max karakter
WA_LIST_BODY_MAX      = 4096          # interactive list body.text max karakter
WA_LIST_BTN_MAX       = 20            # send_list action.button label max karakter
WA_BTN_TITLE_MAX      = 20            # send_buttons reply button title max karakter
WA_SECTION_TITLE_MAX  = 24            # section title max karakter
WA_ROW_TITLE_MAX      = 24            # row title max karakter
WA_ROW_DESC_MAX       = 72            # row description max karakter
WA_MAX_MEDIA_BYTES    = 50 * 1024 * 1024  # 50 MB — medya indirme bellek koruması

# ── Telegram Bot API limitleri ────────────────────────────────────────────────
# Telegram tarafından tanımlı; değiştirilemez.
TG_MAX_LEN = 4096   # sendMessage: otomatik bölme eşiği (karakter)
TG_MAX_UPLOAD_BYTES = 20 * 1024 * 1024   # 20 MB — Bot API dosya indirme üst sınırı (UPLOAD-1)

# ── Uygulama çıktı limitleri ──────────────────────────────────────────────────
TERMINAL_MAX_OUTPUT_CHARS = 3500   # terminal: kullanıcıya iletilen çıktı üst sınırı
TERMINAL_CMD_TIMEOUT      = 900    # /terminal WhatsApp komutu varsayılan zaman aşımı (saniye)
PDF_MAX_PAGES             = 30     # pdf_importer: işlenen maksimum sayfa sayısı
LLM_MAX_TOKENS_DEFAULT    = 4096   # anthropic_provider: varsayılan maksimum çıktı token sayısı

# ── Gelen mesaj dedup penceresi ───────────────────────────────────────────────
# BUG-RTE-4: Meta, 200 alamadığı webhook teslimatlarını artan aralıklarla
# saatler boyunca yeniden dener (Telegram de benzer şekilde retry uygular).
# Eski 5 dakikalık pencere bu retry'ların büyük kısmını kaçırıyor, aynı mesaj
# ikinci kez işlenip Bridge'e tekrar iletiliyordu.
INBOUND_DEDUP_TTL = 3600.0   # saniye — gelen mesaj ID'sinin duplicate sayıldığı süre

# ── Kimlik doğrulama güvenlik limitleri ───────────────────────────────────────
# SEC-AUTH-1: OwnerPermissionGuard zinciri RateLimitMessageGuard'dan önce kestiği
# için yetkisiz gönderen hiç sınırlanmıyor, her mesajı owner'a 1:1 bildirim
# üretiyordu (bildirim/maliyet flood'u). Bildirim gönderimi ayrı bir limiter ile
# gönderen başına kısılır; log kaydı her denemede tutulmaya devam eder.
UNAUTHORIZED_NOTIFY_PER_MINUTE = 1   # yetkisiz erişim bildirimi: gönderen başına dakikalık üst sınır

TOTP_MAX_ATTEMPTS = 3   # art arda başarısız TOTP denemesi → kilit
MATH_MAX_ATTEMPTS = 3   # art arda başarısız matematik sorusu denemesi → iptal
TOTP_MSG_MAX_AGE_SECONDS = 60   # webhook timestamp ile işlenme anı farkı bu değeri aşarsa "gecikti" say (RWEB-CONC-4)

# AUDIT-009: replay reddi (SEC-AUTH-3) brute-force sayacından ayrı tutulur —
# tekrar gönderilen doğru kod "yanlış kod" sayılıp 15 dk kilit üretmemeli.
TOTP_REPLAY_MAX             = 5     # kayan pencerede tolere edilen replay reddi sayısı
TOTP_REPLAY_WINDOW_SECONDS  = 300   # kayan pencere (5 dk)
TOTP_REPLAY_LOCKOUT_SECONDS = 900   # eşik aşılırsa uygulanan replay kilidi (15 dk)

# ── Bridge izleme parametreleri ───────────────────────────────────────────────
BRIDGE_CHECK_INTERVAL_SEC  = 60    # saniye — sağlık kontrolü aralığı
BRIDGE_AUTO_RESTART_AFTER  = 3     # art arda başarısızlık eşiği → otomatik restart
BRIDGE_RESTART_TIMEOUT_SEC = 15    # systemctl restart maksimum bekleme süresi (saniye)

# SEC-SKILL-P16A-030: Bridge /query `perm_mode` verilmezse bypassPermissions'a düşer.
# Güvenilmeyen metin işleyen dahili çağrılar (PDF içe aktarma, tarama/inceleme LLM
# sağlayıcısı) araç yetkisi istemez; bu kip yalnız salt-okunur araçlara izin verir
# (CLI `--permission-mode plan` + pre_tool_use.sh kancası).
BRIDGE_PERM_MODE_RESTRICTED = "plan"

# ── Desktop otomasyonu ────────────────────────────────────────────────────────
DESKTOP_BATCH_MAX_ACTIONS = 20   # tek batch isteğinde maksimum aksiyon sayısı
