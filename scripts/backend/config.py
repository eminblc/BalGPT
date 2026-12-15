"""Uygulama konfigürasyonu — tüm ayarlar tek yerden (SRP).

.env dosyasından okunur. Başka modüller doğrudan os.environ'a erişmez.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Any

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_ENV_FILE = Path(__file__).parent / ".env"

# RCC-11: MCP token'lar hiçbir zaman serbest görev/soru (chat) scope'unu taşımaz.
_REMOTE_CC_MCP_EXCLUDED_SCOPES: frozenset[str] = frozenset({"chat"})


def split_csv_list(value: Any) -> Any:
    """Ortamdan gelen liste alanını çözer: `a,b,c` ya da JSON dizisi `["a","b"]`.

    pydantic-settings `list[str]` alanını varsayılan olarak JSON diye çözer;
    belgelenen virgüllü biçim (`SUDO_CMD_WHITELIST=apt,dpkg`) açılışı
    `SettingsError` ile düşürüyordu (SEC-SKILL-P16A-012). Alan `NoDecode` ile
    işaretlenir, ham metin buraya gelir. Liste değilse dokunulmaz.
    """
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text.startswith("["):
        return json.loads(text)
    return [part.strip() for part in text.split(",") if part.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── WhatsApp Cloud API ────────────────────────────────────────
    whatsapp_phone_id: str = ""
    whatsapp_token: SecretStr = SecretStr("")
    whatsapp_verify_token: str = ""
    whatsapp_app_secret: SecretStr = SecretStr("")
    whatsapp_owner: str = ""          # Tek kullanıcı numarası (E.164 format)
    whatsapp_api_version: str = "v19.0"

    # ── API güvenliği ─────────────────────────────────────────────
    api_key: SecretStr = SecretStr("")           # X-Api-Key header
    totp_secret: SecretStr = SecretStr("")       # Owner TOTP doğrulaması için (tüm komutlar)
    totp_secret_admin: SecretStr = SecretStr("") # Remote web login TOTP (boşsa totp_secret kullanılır)

    # ── Claude Code Bridge ────────────────────────────────────────
    claude_bridge_url: str = "http://127.0.0.1:8013"
    claude_code_permissions: str = "bypassPermissions"
    bridge_client_timeout: int = 7200  # saniye — uzun işlemler için (varsayılan 2 saat, TIMEOUT-BUMP-2)
    # AUDIT-002: iptal/kontrol amaçlı kısa Bridge çağrıları (POST /cancel) için ayrı,
    # kısa timeout. bridge_client_timeout uzun işin SONUCUNU bekler; iptal sinyali ise
    # anında yanıtlanmalı — Bridge takılıysa iptal isteği 2 saat bloklanmamalı.
    bridge_cancel_timeout: int = 10  # saniye
    # S2612: API root koşarken (Docker) yeni proje dizinleri bu kullanıcıya devredilir
    # (Dockerfile.bridge `claude` = 1001:1001); root değilken kullanılmaz.
    bridge_container_uid: int = 1001
    bridge_container_gid: int = 1001

    # ── LLM ──────────────────────────────────────────────────────
    anthropic_api_key: SecretStr = SecretStr("")
    default_model: str = "claude-sonnet-4-6"
    intent_classifier_model: str = "claude-haiku-4-5-20251001"  # Niyet sınıflandırma için hız/maliyet optimizasyonu
    wizard_llm_model: str = "claude-haiku-4-5-20251001"         # Wizard scaffold mimari önizlemesi için (WIZ-LLM-2)
    model_catalog_refresh_hours: int = 24  # ModelCatalog canlı Anthropic Models API yenileme aralığı (saat)

    # LLM adaptör seçimi
    llm_backend: str = "anthropic"          # "anthropic" | "ollama" | "gemini"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3"

    # Google Gemini
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = "gemini-2.0-flash"

    # ── Depolama ─────────────────────────────────────────────────
    # Not: db_path, scheduler_db_path, sessions_dir, conv_history_dir,
    # active_context_path, media_dir alanları şu an kod tarafından okunmuyor
    # (yollar sqlite_store.py ve server.js içinde doğrudan tanımlı).
    # İleride merkezi yol yönetimi için bu alanlar aktif hale getirilecek (K6).
    projects_dir: str = ""   # Boş bırakılırsa DEFAULT_PROJECTS_DIR (projects/) kullanılır
    # EXEC-BRIDGE-ROOTS-1: Bridge'in ek izinli proje kökleri (`:` ya da `,` ile ayrılmış liste);
    # PROJECTS_DIR ile birleşir. Yalnız Bridge izin kuralı ve aynası okur (proje oluşturma değil).
    projects_dirs: str = ""
    pdf_tmp_dir: str = ""    # PDF indirme geçici dizini; boş = süreç sahibine özel geçici dizin altında pdf/ (S5443)
    data_dir: str = ""       # Boş bırakılırsa repo kökündeki data/ dizini kullanılır (BACKUP-8)
    backup_encryption_key: SecretStr = SecretStr("")  # AES-256-GCM şifreleme anahtarı; boş = şifreleme devre dışı (BACKUP-9)
    auto_backup_enabled: bool = False    # True = günlük otomatik yedekleme aktif (BACKUP-10)
    auto_backup_cron: str = "0 2 * * *"  # Varsayılan: her gün 02:00 local time (BACKUP-10)
    backup_retention_days: int = 7       # data/backups/ altında tutulacak maksimum gün sayısı (BACKUP-11)
    # BUG-DATA-3: messages/bridge_calls/token_usage/agent_runs log tabloları için saklama süresi.
    db_retention_days: int = 180          # 0 veya negatif = budama devre dışı (sınırsız büyüme)
    db_retention_interval_hours: int = 24  # Budama döngüsünün çalışma aralığı (saat)
    # AUDIT-008: remote_cc_jobs kendi (daha kısa) penceresiyle budanır — satır ve
    # cevap metni ayrı ayrı. `result` job'ın TAM cevap metnidir ve aynı metin
    # `messages` tablosunda da durduğu için satırdan çok önce boşaltılabilir.
    # Her ikisi de yalnızca db_retention_days > 0 iken (budama açıkken) işler.
    remote_cc_job_retention_days: int = 90        # terminal (done/failed/cancelled) job satırı ömrü
    remote_cc_job_result_retention_days: int = 7  # `result` kolonunun NULL'lanma yaşı

    # ── Backlog executor (EXEC-WT-1) ─────────────────────────────
    # Paralel > 1 koşularda her işçiyi ayrı git worktree'sinde çalıştır. False →
    # paralel koşular eski yoldan (tek ana checkout) yürür. Paralel = 1 etkilenmez.
    backlog_worktree_enabled: bool = True
    # Worktree slot tavanı: slot = min(paralel, madde sayısı, bu değer). Her slot bir
    # checkout + projenin setup kancası (ör. pnpm install + DB kopyası) demek; aynı
    # makinede prod konteynerleri varken yanlışlıkla paralel=16 sunucuyu OOM'a sokmasın.
    # EXEC-PARALLEL-HW-1 (2026-10-27): 0 → seçilebilir üst sınırın kendisi
    # (parallel_policy.current_limits().max — donanımdan hesaplanır). > 0 yalnız ek kısıt.
    backlog_worktree_max_slots: int = 0
    # EXEC-PARALLEL-HW-1: paralel sınırının elle sabitlenmesi; 0 → donanımdan hesap
    # (RAM/iş parçacığı, parallel_policy). Yalnız MAX verilirse diğer ikisi ondan türer.
    backlog_parallel_max: int = 0
    backlog_parallel_confirm_above: int = 0
    backlog_parallel_recommended: int = 0
    # EXEC-MEM-1 (olay 2026-09-28 22:57, global OOM): slot ajanları `npx jest`i
    # --maxWorkers vermeden koşunca jest çekirdek-1 = 15 işçi açar; 3 slot × 15 ×
    # ~450 MB = 45 node süreci, 13 GB RAM + 10 GB swap. Prompt bu sayıyı ajana
    # her test/derleme komutu için dikte eder (slot başına işçi tavanı). 0 → kural yok.
    backlog_test_max_workers: int = 2
    # EXEC-ORPHAN-1: önceki (yarıda kalan) koşuların birleşmemiş `exec/<run8>/<ID>`
    # dalları + takılı `[~]` satırları. "report" (varsayılan): yalnız tespit — koşu
    # özeti, progress ve backlog_status'ta sayılır, hiçbir dala/satıra dokunulmaz.
    # "recover": worktree koşusu bu dalları normal birleştirme fazından geçirir;
    # birleşmeyen madde `[ ]` + "önceki deneme <dal> dalında, commit <sha>" notu
    # alır, dal silinmez. "off": tarama yok.
    backlog_orphan_recovery: str = "report"
    # EXEC-TIMEOUT-2 (Tasarım notu: tek item'ın (ve koşu sonu birleştirme
    # ajanının) Bridge'de koşabileceği azami süre — saniye. Bridge `timeout_ms` +
    # httpx istemcisi (+60 sn) buna göre ayarlanır.
    backlog_item_timeout_seconds: int = 10800
    # EXEC-AUTO-CONTINUE-1 (Tasarım notu: maddeler yeni madde açabiliyor. Koşu
    # (birleştirme fazı dahil) bitince BACKLOG yeniden okunur; açık işlenebilir madde
    # varsa executor ilk koşunun ayarlarıyla (paralel, model/efor/düşünme, prefix,
    # adet, dosya) kendiliğinden yeni koşu başlatır. Kaç kez devam edileceği koşu
    # BAŞLATILIRKEN seçilir: sihirbaz sorar (Hayır · 1 … bu değer), soru sorulamayan
    # yollar (`backlog_run` aracı, iç uç, zamanlayıcı) `auto_continue` parametresi alır.
    # Bu ayar üç şeydir: sorudaki önerilen seçenek + parametresiz çağrının değeri +
    # seçilebilecek üst tavan. Aralık 0–3 (owner: "maksimum 3 kere"; 3 → bir zincirde
    # toplam en çok 4 koşu). 0 → soru sorulmaz, otomatik devam yok. Kuru çalışma
    # hiçbir zaman zincirlenmez.
    backlog_auto_continue_max: int = 3
    # EXEC-UNFINISHED-LEDGER-1: ajanı `STATUS: blocked` dönen madde zincirler arası defterde tutulur ve yeni
    # koşular onu seçmez (satırı değişene, öncülü birleşene, açıkça dahil edilene dek). Gerekçede ileri bir tarih
    # yoksa bu kadar gün sonra bir kez daha denenir; 0 → zamanla serbest kalmaz.
    backlog_unfinished_retry_days: int = 7
    # EXEC-CLOSING-1 (Tasarım notu: koşu (zincir) TEMİZ bitince ana klonun izlenen değişiklikleri
    # commit'lenir, dal yalnız ileri sarma ile uzağa gönderilir, kardeş depolar eşitlenir. Proje başına
    # `metadata.executor_closing` ile açılır (remote / branch / siblings); metadata yoksa iş yok.
    # Bu ayar yalnız genel kapatma anahtarıdır.
    backlog_closing_enabled: bool = True
    # EXEC-POSTRUN-NOTES-1: koşu sonu not analizi oturumunun modeli / effort'u (thinking her zaman açık).
    # EXEC-NOTES-MODEL-FAMILY-1: aile adı (`opus`) ailenin GÜNCEL sürümüne çözülür (bugün Opus 5.5) —
    # madde etiketleriyle aynı kural; sabit sürüm için `opus55` gibi yazılır.
    backlog_notes_model: str = "opus"
    backlog_notes_effort: str = "high"
    # EXEC-MINIMAL-CONTEXT-1: madde / birleştirme oturumları skill listesi, claude.ai MCP ve Workflow
    # aracı olmadan koşar (Agent açık); proje `metadata.executor_context.minimal` ile değiştirebilir.
    backlog_minimal_context: bool = True
    # EXEC-EXCLUDE-DYNAMIC-1: `--exclude-dynamic-system-prompt-sections` hangi worktree yuvalarında açık
    # (virgüllü, ör. "w1,w2,w3,w4" — bir gecelik A/B). Boş = kapalı. Proje
    # `metadata.executor_context.exclude_dynamic_slots` (liste) ezer. Sonda kazancı ~0,8k token/oturum.
    backlog_exclude_dynamic_slots: str = ""
    # EXEC-NET-RESILIENCE-1 (olay 2026-10-13 gecesi: ~5 dk internet kopması koşuyu
    # iptal etti, 33 madde denenmedi): Bridge çağrısı GEÇİCİ bir altyapı hatasıyla
    # (ayırt edilemeyen 5xx, Bridge'e ulaşılamama, Bridge doygun) dönünce koşu iptal
    # olmaz; yeni madde dağıtmadan bekler, bağlantıyı yoklar (Bridge sağlık ucu +
    # motorun ucuna TLS el sıkışması — claude-code'da api.anthropic.com:443,
    # EXEC-ENGINE-PROBE-1) ve dönünce hatayı alan maddeleri
    # sayaca yazmadan yeniden dener. Bu değer koşu başına TOPLAM bekleme bütçesidir
    # (saniye). Dolarsa — ya da koşuda 5 kez beklendiyse / aynı madde bağlantı
    # döndükten sonra 2 kez daha hata aldıysa — koşu eskisi gibi iptal edilir.
    # Kimlik (401/403), kota ve süre aşımı hataları HİÇ beklenmez. 0 → bekleme yok.
    backlog_fault_wait_seconds: int = 900
    # EXEC-LIMIT-DETECT-002 (olay 2026-10-15/16: 5 saatlik kota doldu, Bridge 502 döndü, koşu
    # iptal oldu — 48 madde denenmedi): Claude kotası dolunca koşu iptal olmaz; yeni madde
    # dağıtmadan iletideki sıfırlanma saatine ("resets 3am") kadar bekler, sonra hatayı alan
    # maddeleri sayaca yazmadan yeniden dener. Saat okunamazsa 15 dk'da bir yeniden dener.
    # Bu değer koşu başına TOPLAM kota beklemesinin tavanıdır (saniye); sıfırlanma bunun
    # ötesindeyse (haftalık kota) koşu iptal edilir, gerekçe ne zaman yeniden başlatılacağını
    # yazar. 0 → bekleme yok.
    backlog_quota_wait_max_seconds: int = 21600
    # EXEC-ENGINE-PLUGGABLE-001: backlog sihirbazında sunulan kodlama motorları (virgüllü;
    # kimlikler `features/backlog_executor/engines/builtin.py`). Birden çok motor varsa
    # sihirbaz paralel seçiminden sonra motoru sorar; tek motor (varsayılan) → soru yok,
    # akış bugünküyle aynı. Koşu başına `engine` parametresi (iç uç, rcc `backlog_run`) ve
    # projenin varsayılanı (`metadata.executor_engine`) bu listeden bağımsız çalışır.
    backlog_engines: str = "claude-code"
    # Bridge `/query` timeout_ms üst sınırının AYNASI (server.js MAX_QUERY_TIMEOUT_MS,
    # aynı .env anahtarı). Bridge bu sınırı aşan isteği KIRPMAZ, sessizce
    # CLAUDE_CODE_TIMEOUT_MS'e düşer — runner bu yüzden süreyi kendisi kırpar ve uyarır.
    claude_code_max_query_timeout_ms: int = 7200000
    # Bridge CLI süresinin (server.js CLAUDE_CODE_TIMEOUT_MS, aynı .env anahtarı) AYNASI.
    # `bridge_client_timeout * 1000 >= claude_code_timeout_ms` olmalı; aksi halde başlangıçta
    # uyarılır (BRIDGE-TIMEOUT-INVARIANT-1, `config_checks.py`).
    claude_code_timeout_ms: int = 7200000

    @property
    def resolved_projects_dir(self) -> Path:
        """Proje kök dizini — PROJECTS_DIR env var'ı veya varsayılan projects/."""
        if self.projects_dir:
            return Path(self.projects_dir)
        from .app_types import DEFAULT_PROJECTS_DIR
        return DEFAULT_PROJECTS_DIR

    @property
    def resolved_data_dir(self) -> Path:
        """Yedek/medya/geçmiş veri dizini — DATA_DIR env var'ı veya repo kökü altındaki data/."""
        if self.data_dir:
            return Path(self.data_dir)
        # scripts/backend/config.py → ×2 → scripts/ → ×1 → repo kökü → / "data"
        return Path(__file__).parent.parent.parent / "data"

    # ── Oturum ───────────────────────────────────────────────────
    session_ttl_hours: int = 24       # Oturum inaktivite süresi

    # ── Servis ───────────────────────────────────────────────────
    port: int = 8010
    log_level: str = "INFO"
    environment: str = "development"   # "production" | "development"
    cors_origins: str = "http://localhost:5678"  # Virgülle ayrılmış origin listesi

    # ── Webhook Proxy ─────────────────────────────────────────────
    webhook_proxy: str = "none"        # ngrok | cloudflared | external | none
    public_url: str = ""               # WEBHOOK_PROXY=external ise zorunlu (https://...)
    ngrok_authtoken: str = ""          # NGROK_AUTHTOKEN — ngrok auth token (opsiyonel)
    ngrok_domain: str = ""             # NGROK_DOMAIN — static domain (e.g. yourname.ngrok-free.app)

    # ── Messenger adaptörü ───────────────────────────────────────
    messenger_type: str = "whatsapp"   # "whatsapp" | "telegram"

    # ── Lokalizasyon ─────────────────────────────────────────────
    default_language: str = "tr"       # "tr" | "en" — varsayılan arayüz dili
    timezone: str = "Europe/Istanbul"  # APScheduler ve cron ifadeleri için saat dilimi (IANA)

    # ── Telegram Bot API ──────────────────────────────────────────
    telegram_bot_token: SecretStr = SecretStr("")         # BotFather token (ör. 123456:ABC-DEF...)
    telegram_chat_id: str = ""                            # Varsayılan hedef chat_id (owner)
    telegram_webhook_secret: SecretStr = SecretStr("")    # setWebhook secret_token (X-Telegram-Bot-Api-Secret-Token)

    # ── Git operasyonları (/worktree, /git_push — GITOPS-1) ──────────
    # HTTPS remote push/pull için kimlik; boşsa yalnızca SSH/gömülü-credential remote'lar çalışır.
    github_username: str = ""
    github_access_token: SecretStr = SecretStr("")

    # ── Yetenek kısıtlamaları — FEAT-3 ──────────────────────────────
    # Pattern A — restrict_* (ters mantık): False = aktif (varsayılan), True = kısıtlı.
    # Mesaj düzeyinde capability guard tarafından uygulanır. Mevcut flagler — geriye uyumlu,
    # değiştirilmez. Yeni capability kuralı eklemek için bu listeye yeni restrict_* field ekle
    # + capability_guard.register_capability_rule().
    restrict_fs_outside_root:   bool = False   # Proje kökü dışı dosya yolu erişimi
    restrict_network:           bool = False   # Dış ağ / HTTP istekleri
    restrict_shell:             bool = False   # Kabuk komutu çalıştırma
    restrict_service_mgmt:      bool = False   # Systemd/tmux servis yönetimi
    restrict_media:             bool = False   # Medya mesajları (image/video/document/audio)
    restrict_calendar:          bool = False   # Takvim ve zamanlanmış görevler
    restrict_project_wizard:    bool = False   # Proje oluşturma wizard'ı
    restrict_screenshot:        bool = False   # Headless browser / ekran görüntüsü
    restrict_scheduler:         bool = False   # APScheduler alt sistemi — bkz. scheduler_enabled property
    restrict_pdf_import:        bool = False   # PDF içe aktarma ve proje dönüştürme hattı
    restrict_conv_history:      bool = False   # Konuşma geçmişi SQLite kaydı (gizlilik)
    restrict_plans:             bool = False   # İş planı oluşturma ve yönetimi (/plan komutları)
    restrict_intent_classifier: bool = False   # LLM tabanlı niyet tespiti (mesaj başına API çağrısı)
    restrict_wizard_llm_scaffold: bool = False # Wizard LLM scaffold (otomatik mimari önizlemesi)

    # ── Feature Toggle'ları ───────────────────────────────────────────
    # Pattern B — <feature>_enabled (düz mantık): True = aktif (varsayılan), False = devre dışı.
    # Startup veya router düzeyinde kontrol edilir. YENİ feature toggle'ları bu pattern'i kullanır.

    # ── Desktop Otomasyon ────────────────────────────────────────
    desktop_enabled:  bool = True   # False → tüm /internal/desktop aksiyonları devre dışı
    system_psswrd: SecretStr = SecretStr("")  # sudo -S ve ekran kilidi açma için (loglara yazılmaz)
    # SEC-SCAN2-R15: sudo izin listesi — boş liste = tümüne izin ver (geriye dönük uyumlu).
    # Dolu ise yalnızca bir girdiyle başlayan argv çalışır; girdi tek komut adı
    # (`apt`) ya da boşlukla ayrılmış argv öneki (`systemctl restart nginx`) olabilir.
    # Kontrol sudo sink'inde (features/desktop/desktop_privileged.py) yapılır:
    # sudo_exec ve run (.deb/.rpm) aynı listeye tabidir (SEC-SKILL-P16A-011/012).
    # Örn: SUDO_CMD_WHITELIST=apt,dpkg,systemctl restart nginx
    sudo_cmd_whitelist: Annotated[list[str], NoDecode] = []
    desktop_recording: bool = False     # True → record_screen aksiyonu etkin (FEAT-DESK-REC-1)
    desktop_recording_max_mb: int = 16  # WhatsApp video boyut limiti MB; büyükse yalnızca path döner
    desktop_screenshot_max_width: int = 1280  # Screenshot'lar bu genişliğe resize edilir (0 = kapalı)
    desktop_vision_max_per_session: int = 15  # 5 dk sliding window içinde max vision_query
    desktop_totp_ttl_seconds: int = 900  # Desktop TOTP unlock TTL (saniye); süre dolunca tekrar TOTP istenir

    # ── Tarayıcı Otomasyonu (FEAT-13 / FEAT-15) ─────────────────
    browser_enabled:  bool = True   # False → tüm /internal/browser aksiyonları devre dışı
    browser_headless: bool = True  # True → Chromium headless modda çalışır
    browser_sessions_dir: str = "data/browser_sessions"  # Disk kalıcı storage state dosyaları
    browser_max_sessions: int = 5  # Eş zamanlı açık browser session limiti

    # ── Kod Tarama (SCAN-SUSPEND-1) ─────────────────────────────
    scan_enabled: bool = False  # False → /scan askıda: menü/komut gizli, başlatan uçlar 503 (features/scan_feature_gate.py)

    # ── Cloudflare Tunnel / Remote Client (REMOTE-CF-1/2/3) ─────────
    remote_client_enabled: bool = False  # True → public tunnel etkin; cloudflared servisi çalışmalı
    remote_public_hostname: str = ""     # Örn: agent.example.invalid
    remote_cf_aud: str = ""              # Cloudflare Access AUD token
    remote_cf_team_domain: str = ""      # Örn: myteam.cloudflareaccess.com
    remote_cf_ips_refresh_hours: int = 24  # Cloudflare yayınlanmış IP listesi yenileme aralığı (saat)
    remote_user: str = ""               # Web login kullanıcı adı
    remote_password_hash: str = ""      # Argon2id hash
    remote_session_secret: SecretStr = SecretStr("")  # Session imzalama secret
    remote_bypass_check: bool = False   # True → CF IP kontrolü atla (sadece dev)
    remote_login_approval_timeout_seconds: int = 100  # REMOTE-CF-6: Telegram onay bekleme süresi
    remote_upload_max_mb: int = 25      # RWEB-MEDIA-3: POST /remote/api/upload boyut limiti (MB)
    remote_term_max_sessions: int = 6   # RWEB-TERM-1: eş zamanlı açık PTY terminal oturumu limiti
    remote_term_buffer_kb: int = 256    # RWEB-TERM-1: PTY oturumu başına ring buffer scrollback boyutu (KB)

    # ── Git Gate — Gitea internet erişimi aç/kapat (GITGATE-4) ──
    git_gate_enabled: bool = False        # True → git_gate_public_hostname için proxy aktif
    git_gate_public_hostname: str = ""    # Örn: git.example.invalid (Host-based mount hedefi)
    gitea_local_url: str = "http://localhost:3000"  # Gitea'nın yerel adresi (proxy hedefi)
    gitea_ssh_port: int = 2222            # Gitea SSH portu (ngrok dinamik tünel hedefi)
    ngrok_local_api: str = "http://localhost:4040"  # ngrok yerel REST API (tünel aç/kapat)

    # ── Remote Claude Code API — uzak makineden JWT ile erişim (RCC-1) ──
    # false → /remote-cc/* router'ı devre dışı (RCC-2 henüz yazılmadı); true → aktif.
    remote_cc_enabled: bool = False
    remote_cc_cf_aud: str = ""                           # /remote-cc/* için ayrı Cloudflare Access Application AUD'u — boşsa remote_cf_aud'a düşer (tek Application paylaşan kurulumlar)
    remote_cc_client_id: str = ""                        # client_credentials — sabit client kimliği
    remote_cc_client_secret: SecretStr = SecretStr("")   # client_credentials — paylaşılan sır
    remote_cc_jwt_secret: SecretStr = SecretStr("")      # HS256 imzalama anahtarı (≥64 rastgele karakter)
    remote_cc_token_ttl_minutes: int = 30                # Access token ömrü (dakika)
    remote_cc_allowed_scopes: str = ""                   # Virgülle ayrılmış izinli scope listesi (örn: chat,jobs:read)
    remote_cc_gate_idle_minutes: int = 60                # RemoteCcGate (RCC-2) boşta-kapanma süresi; 0 = sürekli açık
    remote_cc_notify_owner: bool = True                  # Uzak chat/görev job başlangıç+bitişinde Telegram bildirimi
    remote_cc_git_push_allowed_projects: str = ""        # git_push allowlist — virgülle ayrılmış proje ID'leri (RCC-4)
    remote_cc_callback_secret: SecretStr = SecretStr("")  # job callback webhook HMAC-SHA256 anahtarı (RCC-7); boş = gönderim atlanır
    remote_cc_callback_allowed_hosts: str = ""            # callback_url host allowlist — virgülle ayrılmış (RCC-7)
    remote_cc_mcp_token_ttl_days: int = 90                # Uzun ömürlü MCP token ömrü (gün) — /cc-token-new (RCC-11)
    remote_cc_files_roots: str = ""                       # Dosya aktarımı ek kökleri — "ad:/mutlak/yol[:ro]" virgülle ayrılmış (RCC-FILES-1); yerleşik `inbox` her zaman var
    remote_cc_files_max_bytes: int = 8 * 1024 * 1024      # file_put/file_get çağrısı başına çözülmüş bayt sınırı (RCC-FILES-1)

    # RCC-CAP-1 — `/chat` eşzamanlılık kapağı. Gerekçe ve "429 mı kuyruk mu"
    # kararı: features/remote_cc/concurrency.py docstring'i. Varsayılanlar
    # bilinçli olarak güvenli tarafta: bu kanalda canlı kullanıcı beklemiyor,
    # gecikme ucuz; OOM (kurbanı personal-agent + Bridge = /restart zinciri) pahalı.
    remote_cc_chat_max_concurrent: int = 2                # aynı anda Bridge'e giden /chat sorgusu
    remote_cc_chat_max_queued: int = 8                    # çalışanların üstüne beklemeye alınan job (aşılırsa 429)

    @field_validator("sudo_cmd_whitelist", mode="before")
    @classmethod
    def _parse_sudo_cmd_whitelist(cls, value: Any) -> Any:
        return split_csv_list(value)

    @property
    def remote_cc_allowed_scopes_set(self) -> set[str]:
        """`remote_cc_allowed_scopes` CSV alanını set'e çevirir (RCC-1 scope daraltma)."""
        return {s.strip() for s in self.remote_cc_allowed_scopes.split(",") if s.strip()}

    @property
    def remote_cc_mcp_allowed_scopes_set(self) -> set[str]:
        """MCP token (RCC-11) için izinli scope kümesi — `chat` HARİÇ.

        `remote_cc_allowed_scopes_set` ile aynı admin allowlist'ini temel alır
        (DRY — ayrı bir `.env` alanı yok); yalnızca serbest görev/soru scope'u
        (`chat`) çıkarılır: uzun ömürlü MCP token'a asla free-form görev
        yeteneği verilmez (research/remote-cc-mcp-wrapper_2026-08-11.md
        §7.1.4) — yalnızca `_tools.py` registry tool'ları (backlog:run,
        backlog:read, git:push, agents:read, ...) kalır.
        """
        return self.remote_cc_allowed_scopes_set - _REMOTE_CC_MCP_EXCLUDED_SCOPES

    @property
    def remote_cc_git_push_allowed_projects_set(self) -> set[str]:
        """`remote_cc_git_push_allowed_projects` CSV alanını set'e çevirir.

        RCC-4 `git_push` tool'u yalnızca DB'de kayıtlı proje İLE bu set'in
        kesişiminde çalışır — boş set (varsayılan) = hiçbir proje push edilemez.
        """
        return {s.strip() for s in self.remote_cc_git_push_allowed_projects.split(",") if s.strip()}

    @property
    def remote_cc_callback_allowed_hosts_set(self) -> set[str]:
        """`remote_cc_callback_allowed_hosts` CSV alanını set'e çevirir.

        `remote_cc_git_push_allowed_projects_set` ile aynı kural: boş set
        (varsayılan) = hiçbir host izinli değil (RCC-7,
        `features/remote_cc/job_callback.py::RemoteCcJobCallbackNotifier`).
        """
        return {s.strip() for s in self.remote_cc_callback_allowed_hosts.split(",") if s.strip()}

    honeypot_notify_owner: bool = False

    voice_enabled: bool = True   # False → /remote/voice/ws bağlantıları reddedilir

    # ── Sesli Asistan — STT (RVOICE-1) ──────────────────────────
    voice_stt_model: str = "small"          # faster-whisper model boyutu (small/medium)
    voice_stt_device: str = "auto"          # auto → CUDA dene, olmazsa CPU int8 fallback
    voice_stt_lang: str = "tr"              # Sabit dil (auto-detect ileride opsiyonel)
    voice_stt_idle_unload_s: int = 600      # Boşta kalınca model bellekten atılır (sn)
    voice_stt_max_utterance_s: int = 60     # Tek söz segmenti maksimum süresi (sn)
    voice_stt_prewarm_on_connect: bool = True  # Sesli sayfa bağlanınca STT modeli arka planda ısınsın (RVOICE-STT-PREWARM-1)
    voice_stt_load_timeout_s: int = 600     # Model yükleme/indirme zaman aşımı (sn) — sözce süresinden ayrı (RVOICE-STT-COLD-START-1)
    voice_stt_max_bytes: int = 2 * 1024 * 1024  # Tek söz segmenti maksimum boyutu (byte, ~2MB)

    # ── Sesli Asistan — TTS (RVOICE-2) ──────────────────────────
    voice_tts_backend: str = "xtts"             # "xtts" (varsayılan, RVOICE-XTTS-7 — izole venv) | "piper" (hafif, tek-dil fallback)
    voice_tts_voice: str = "tr_TR-dfki-medium"  # Piper ses modeli adı
    voice_tts_model_dir: str = "data/voice_models"     # .onnx + .onnx.json model dosyaları dizini
    voice_tts_cache_dir: str = "data/voice_tts_cache"  # Sentezlenen cümlelerin LRU disk önbelleği
    voice_tts_cache_max_files: int = 200               # Önbellekte tutulacak maksimum wav dosyası
    voice_tts_idle_unload_s: int = 600                 # Model bu kadar sn boşta kalınca bellekten atılır
    voice_tts_token_ttl_s: int = 300                   # GET /remote/api/voice/tts/{token} kısa ömür (sn)

    # ── Sesli Asistan — XTTS v2 (RVOICE-XTTS-3/7, voice_tts_backend=xtts iken) ──
    voice_tts_xtts_model_dir: str = "data/voice_models/xtts"        # config.json + model.pth + vocab.json + speakers_xtts.pth
    voice_tts_xtts_speaker_wav: str = "data/voice_models/xtts/tr_sample.wav"  # Ses klonlama referans kaydı (>3sn)
    voice_tts_xtts_device: str = "auto"          # auto → CUDA dene, olmazsa CPU'ya düşer (bkz. xtts_provider.py)
    voice_tts_xtts_lang: str = "tr"              # XTTS checkpoint'inin desteklediği dil kodu
    # RVOICE-XTTS-7: XTTS worker'ı torch/coqui-tts'in kendi izole venv'inde çalışır
    # (ana venv'deki nvidia-cudnn-cu12 (STT) ile çakışmaması için — bkz. xtts_provider.py
    # docstring'i). install.sh --reconfigure-capabilities bu venv'i otomatik kurar.
    voice_tts_xtts_venv_python: str = "scripts/backend/xtts_venv/bin/python"
    # RVOICE-AUDIT-003: XTTS worker'ı yüklenemez/çökerse otomatik düşülecek yedek
    # motor. "piper" → PiperTTSProvider (VOICE_TTS_VOICE modeli gerekir); "" → yedek
    # yok, hata frontend'in speechSynthesis fallback'ine kalır. Yedek aktifken
    # birincil motor VOICE_TTS_FALLBACK_RETRY_S sn sonra yeniden denenir.
    voice_tts_fallback_backend: str = "piper"
    voice_tts_fallback_retry_s: int = 300

    # ── Sesli Asistan — Concierge (RVOICE-4 §5.5) ────────────────
    # "Ne durumdasın" gibi durum sorularını ana Bridge turn'ünü beklemeden
    # cevaplayan VoiceConcierge'in kullandığı model (alias veya tam ad).
    voice_concierge_model: str = "haiku"   # get_scan_llm()/resolve_model_alias() ile çözülür

    # ── Site-özel credential store (FEAT-16) ─────────────────────
    # Format: CREDENTIAL_<SITE_SLUG>_USER / CREDENTIAL_<SITE_SLUG>_PASS
    # Örnek: CREDENTIAL_EXAMPLE_SITE_USER=owner  CREDENTIAL_EXAMPLE_SITE_PASS=sifre
    # Erişim: settings.get_site_credential("example_site", "user")

    def get_site_credential(self, site_slug: str, field: str) -> str | None:
        """
        CREDENTIAL_<SITE_SLUG>_<FIELD> env var değerini döndürür.
        Bulunamazsa None. site_slug ve field büyük/küçük harf duyarsız.
        """
        key = f"CREDENTIAL_{site_slug.upper()}_{field.upper()}"
        val = os.environ.get(key, "")
        return val if val else None

    def get_site_credential_origins(self, site_slug: str) -> list[str]:
        """
        CREDENTIAL_<SITE_SLUG>_ORIGINS (virgülle ayrık) izinli kökenleri döndürür
        (SEC-SKILL-P16A-029). Tanımsızsa boş liste.
        """
        raw = os.environ.get(f"CREDENTIAL_{site_slug.upper()}_ORIGINS", "")
        return [part.strip() for part in raw.split(",") if part.strip()]

    def list_site_credentials(self) -> list[str]:
        """
        Tanımlı credential slug'larını küçük harfle döndürür.
        Örn: ["example_site", "github"]
        """
        slugs: set[str] = set()
        prefix = "CREDENTIAL_"
        for key in os.environ:
            if key.startswith(prefix):
                rest = key[len(prefix):]        # ör. "EXAMPLE_SITE_USER"
                parts = rest.rsplit("_", 1)      # ["EXAMPLE_SITE", "USER"]
                if len(parts) == 2:
                    slugs.add(parts[0].lower())  # "example_site"
        return sorted(slugs)

    # ── Feature Toggle property'leri (MOD-9) ─────────────────────
    # Pattern-B alias'ları: restrict_* (Pattern-A) env var'ları geriye uyumlu korunur.
    # Router/feature kod içinde bu property'leri kullan — `restrict_*` alanlarına doğrudan
    # erişme. Capability guard (mesaj düzeyi) hâlâ `restrict_*` alanlarını doğrudan okur.
    @property
    def scheduler_enabled(self) -> bool:
        """APScheduler alt sistemi etkin mi? Env: RESTRICT_SCHEDULER=true → False."""
        return not self.restrict_scheduler

    @property
    def conv_history_enabled(self) -> bool:
        """Konuşma geçmişi SQLite kaydı etkin mi? Env: RESTRICT_CONV_HISTORY=true → False."""
        return not self.restrict_conv_history

    @property
    def intent_classifier_enabled(self) -> bool:
        """LLM niyet tespiti etkin mi? Env: RESTRICT_INTENT_CLASSIFIER=true → False."""
        return not self.restrict_intent_classifier

    @property
    def pdf_import_enabled(self) -> bool:
        """PDF içe aktarma hattı etkin mi? Env: RESTRICT_PDF_IMPORT=true → False."""
        return not self.restrict_pdf_import

    @property
    def plans_enabled(self) -> bool:
        """İş planı yönetimi etkin mi? Env: RESTRICT_PLANS=true → False."""
        return not self.restrict_plans

    # ── Güvenlik doğrulaması (SRP: startup mantığı config'e ait) ─────────────
    def validate_for_environment(self) -> None:
        """Ortama göre güvenlik gereksinimlerini doğrular.

        Production: eksik kritik değerler RuntimeError fırlatır — servis başlamaz.
        Development: yalnızca uyarı loglanır.

        Raises:
            RuntimeError: Production'da kritik güvenlik değeri eksikse.
        """
        import logging as _logging
        _logger = _logging.getLogger(__name__)
        is_prod = self.environment == "production"
        errors: list[str] = []

        # API Key — /agent/* endpoint'leri
        if not self.api_key.get_secret_value():
            # SEC-AUTH-5: artık dev'de de guard atlanmıyor — istek doğrulanamadığı için reddedilir
            msg = "api_key tanımlı değil — /agent/* istekleri reddedilecek!"
            if is_prod:
                errors.append(msg)
            else:
                _logger.warning("GÜVENLIK: %s", msg)

        # TOTP secret — rutin komutlar
        if not self.totp_secret.get_secret_value():
            msg = "totp_secret tanımlı değil — TOTP koruması devre dışı!"
            if is_prod:
                # Production'da TOTP korumasız çalışmak kritik güvenlik açığıdır
                _logger.warning("GÜVENLIK [KRITIK]: %s", msg)
            else:
                _logger.warning("GÜVENLIK: %s", msg)

        # WhatsApp HMAC
        if not self.whatsapp_app_secret.get_secret_value():
            # SEC-AUTH-2: artık dev'de de atlanmıyor — imza doğrulanamadığı için istek reddedilir
            msg = "whatsapp_app_secret tanımlı değil — WhatsApp webhook istekleri reddedilecek!"
            if is_prod:
                errors.append(msg)
            else:
                _logger.warning("GÜVENLIK: %s", msg)

        # Telegram webhook secret
        if self.messenger_type == "telegram" and not self.telegram_webhook_secret.get_secret_value():
            msg = "telegram_webhook_secret tanımlı değil — Telegram webhook istekleri reddedilecek!"
            if is_prod:
                errors.append(msg)
            else:
                _logger.warning("GÜVENLIK: %s", msg)

        # CORS origins
        _parsed_cors = [o.strip() for o in self.cors_origins.split(",") if o.strip()]
        if not _parsed_cors:
            msg = "cors_origins boş — CORS yalnızca http://localhost:5678 için etkin!"
            if is_prod:
                errors.append(msg)
            else:
                _logger.warning("GÜVENLIK: %s", msg)

        if errors:
            raise RuntimeError(
                "GÜVENLIK: Production ortamında kritik değerler eksik — servis başlatılmadı.\n"
                + "\n".join(f"  • {e}" for e in errors)
            )

    # ── Compat aliases (cloud_api.py uyumu) ──────────────────────
    @property
    def whatsapp_phone_number_id(self) -> str:
        return self.whatsapp_phone_id

    @property
    def whatsapp_access_token(self) -> str:
        return self.whatsapp_token.get_secret_value()

    @property
    def owner_id(self) -> str:
        """Aktif messenger'a göre owner kimliği (WhatsApp numarası veya Telegram chat_id)."""
        if self.messenger_type == "telegram":
            return self.telegram_chat_id
        return self.whatsapp_owner


settings = Settings()


def get_settings() -> Settings:
    """DIP-V2: Feature modülleri settings singleton'ına doğrudan değil bu accessor üzerinden erişir.

    Singleton döndürür — `settings` ile aynı nesne; test ortamında monkeypatching ile
    kolayca değiştirilebilir.
    """
    return settings
