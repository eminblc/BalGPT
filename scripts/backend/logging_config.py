"""Loglama konfigürasyonu — her katman için ayrı log dosyası (SRP).

Dosyalar:
  app.log      — genel uygulama logları (INFO+)
  webhook.log  — WhatsApp webhook gelen/giden (DEBUG+)
  bridge.log   — Bridge çağrıları, promptlar, yanıtlar (DEBUG+)
  media.log    — medya indirme/yükleme (DEBUG+)
  history.log  — session açılış/kapanış, özet kayıtları (INFO+)
  error.log    — sadece ERROR+ (tüm modüllerden)
  security.log — güvenlik olayları WARNING+ (TOTP başarısızlıkları, kilitlenmeler,
                 yetkisiz erişim denemeleri; guards + auth katmanından)
  desktop.log  — desktop/terminal endpoint işlemleri DEBUG+ (internal router çağrıları)
  remote_audit.log — tüm remote oturum olayları INFO+: `/remote/terminal` WS
                 üzerinden çalıştırılan komutların denetimi (REMOTE-6; komut,
                 dangerous flag, returncode, timed_out) + IP rate limit/ban ve
                 honeypot tetiklemeleri (REMOTE-7) + PTY terminal oturum
                 aç/kapa/kill olayları ve stdin satır audit'i (RWEB-TERM-1)
  remote_cc.log — `/remote-cc/*`'a düşen HER istek INFO+ (RCC-6): başarılılar
                 kadar reddedilenler de (gate kapalı 403, geçersiz JWT 401,
                 rate limit 429, geçersiz client_credentials). `routers/
                 remote_cc/_audit_middleware.py::RemoteCcAuditMiddleware`
                 yazar; chat kanalının tam metni burada DEĞİL, `messages`
                 tablosundadır (bkz. `store/message_logger.py`)

webhook.log ayrıca şunları içerir:
  _dispatcher    — platform-agnostik mesaj yönlendirme (DEBUG+)
  _auth_flows    — TOTP/math challenge akışları (DEBUG+; security.log WARNING+ ile örtüşür)

Her dosya: JSON Lines, 10 MB rotate, 10 backup (100 MB toplam).

Güvenlik:
  SensitiveHeaderFilter — x-api-key ve authorization header değerleri ile
  URL içine gömülü Telegram bot token'larını (SEC-L2: httpx INFO request
  logları api.telegram.org/bot<token>/... URL'sini olduğu gibi yazar)
  loglardan gizler. Filtre tüm handler'lara (root dahil) uygulanır.
  Redacting*Formatter — istisna izi (exc_info) ve stack_info çıktısını da aynı
  kalıplardan geçirir (SEC-SKILL-P16A-024): filtre yalnız msg/args'a dokunur,
  oysa `logger.exception` ile yazılan httpx.HTTPStatusError izi URL'deki
  bot token'ını taşır.
"""
from __future__ import annotations

import logging
import logging.config
import re
from pathlib import Path

from pythonjsonlogger.jsonlogger import JsonFormatter

# Logda değeri gizlenecek header adları (küçük harf)
SENSITIVE_HEADERS: frozenset[str] = frozenset({"x-api-key", "authorization"})

# Eşleşme kalıpları:
#   "x-api-key: abc123"                    → HTTP header satırı / unquoted
#   "'x-api-key': 'abc123'"                → Python repr (tek tırnak)
#   '"x-api-key": "abc123"'                → JSON (çift tırnak)
#   '"authorization": "Bearer tok123"'     → Bearer token (boşluklu değer, çift tırnak içinde)
#   "authorization: Bearer tok123"         → Bearer token, düz metin
_HEADER_PATTERN = re.compile(
    r"(?i)(" + "|".join(re.escape(h) for h in SENSITIVE_HEADERS) + r")"
    r"""(["']?\s*[:=]\s*)"""
    r"""("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^,}\]\n"']+)""",
    re.IGNORECASE,
)


# Telegram bot token biçimi: "<bot_id>:<secret>" (ör. 8123456789:AAE...).
# httpx'in INFO seviyesindeki "HTTP Request: POST https://api.telegram.org/
# bot<token>/sendMessage" satırı token'ı URL içinde açık taşır (SEC-L2).
# 6+ rakam + ':' + 30+ base64url karakteri meşru log içeriğinde geçmez.
_BOT_TOKEN_PATTERN = re.compile(r"(?<!\d)\d{6,}:[A-Za-z0-9_-]{30,}")  # (?<!\d): doğrusal (S8786)


def _redact(text: str) -> str:
    """Log mesajındaki hassas header ve token değerlerini <redacted> ile değiştirir."""

    def _replace(m: re.Match) -> str:
        header, sep, val = m.group(1), m.group(2), m.group(3)
        # Alıntılı değer ise aynı tırnak türünü koru
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            return f'{header}{sep}{val[0]}<redacted>{val[-1]}'
        return f'{header}{sep}<redacted>'

    text = _HEADER_PATTERN.sub(_replace, text)
    return _BOT_TOKEN_PATTERN.sub("<redacted>", text)


def _redact_value(value):
    """Tek bir log argümanını maskeler — str olmayanlar dahil (SEC-L2).

    httpx, URL'yi log argümanına `httpx.URL` OBJESİ olarak geçirir; yalnızca
    str kontrolü token'ı kaçırırdı. Desen eşleşmezse orijinal obje aynen
    korunur — %d/%r gibi format alanlarının davranışı değişmez.
    """
    if isinstance(value, str):
        return _redact(value)
    try:
        text = str(value)
    except Exception:
        return value
    redacted = _redact(text)
    return redacted if redacted != text else value


class SensitiveHeaderFilter(logging.Filter):
    """Tüm log kayıtlarındaki hassas değerleri gizler (SEC-L1 + SEC-L2).

    Kapsam: hassas header değerleri (x-api-key, authorization) ve URL içine
    gömülü Telegram bot token'ları. Hem ``record.msg`` hem ``record.args``
    temizlenir (str olmayan argümanlar dahil — ör. httpx.URL); bu sayede
    JSON formatter gibi farklı formatter'lar da korunur.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        record.msg = _redact_value(record.msg)

        # args tuple/dict ise her elemanı temizle
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_value(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _redact_value(v) for k, v in record.args.items()}

        return True

class _RedactTracebackMixin:
    """Formatter'ın istisna izi / stack çıktısını `_redact`'tan geçirir (SEC-SKILL-P16A-024).

    `JsonFormatter` `record.exc_info`'yu doğrudan biçimlendirir (`exc_text`
    önbelleğini ezmez), bu yüzden izin maskelenmesi filtrede değil formatter'da
    yapılmalıdır.
    """

    def format(self, record: logging.LogRecord) -> str:
        # Önceki bir handler izi biçimlendirdiyse formatException çağrılmaz.
        if record.exc_text:
            record.exc_text = _redact(record.exc_text)
        return super().format(record)

    def formatException(self, ei) -> str:  # noqa: N802 (logging API adı)
        return _redact(super().formatException(ei))

    def formatStack(self, stack_info: str) -> str:  # noqa: N802 (logging API adı)
        return _redact(super().formatStack(stack_info))


class RedactingJsonFormatter(_RedactTracebackMixin, JsonFormatter):
    """JSON Lines formatter — iz ve stack çıktısı maskelenir."""


class RedactingConsoleFormatter(_RedactTracebackMixin, logging.Formatter):
    """Konsol formatter'ı — iz ve stack çıktısı maskelenir."""


LOG_DIR = Path(__file__).parent.parent.parent / "outputs" / "logs"


def configure_logging(level: str = "INFO") -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    def _rotating(filename: str, log_level: str = level) -> dict:
        return {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(LOG_DIR / filename),
            "maxBytes": 10_000_000,   # 10 MB
            "backupCount": 10,
            "formatter": "json",
            "encoding": "utf-8",
            "level": log_level,
        }

    logging.config.dictConfig({
        "version": 1,
        "disable_existing_loggers": False,

        "filters": {
            "sensitive_headers": {
                "()": SensitiveHeaderFilter,
            },
        },

        "formatters": {
            "json": {
                "()": RedactingJsonFormatter,
                "format": (
                    "%(asctime)s %(name)s %(levelname)s %(message)s "
                    "%(funcName)s %(lineno)d"
                ),
            },
            "console": {
                "()": RedactingConsoleFormatter,
                "format": "%(levelname)-8s %(name)s: %(message)s",
            },
        },

        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "console",
                "level": level,
                "filters": ["sensitive_headers"],
            },
            "app_file":      {**_rotating("app.log"),             "filters": ["sensitive_headers"]},
            "webhook_file":  {**_rotating("webhook.log",  "DEBUG"), "filters": ["sensitive_headers"]},
            "bridge_file":   {**_rotating("bridge.log",   "DEBUG"), "filters": ["sensitive_headers"]},
            "media_file":    {**_rotating("media.log",    "DEBUG"), "filters": ["sensitive_headers"]},
            "history_file":  {**_rotating("history.log",  "INFO"),  "filters": ["sensitive_headers"]},
            "error_file":    {**_rotating("error.log",    "ERROR"), "filters": ["sensitive_headers"]},
            "security_file": {**_rotating("security.log", "WARNING"), "filters": ["sensitive_headers"]},
            "desktop_file":  {**_rotating("desktop.log",  "DEBUG"), "filters": ["sensitive_headers"]},
            "remote_audit_file": {**_rotating("remote_audit.log", "INFO"), "filters": ["sensitive_headers"]},
            "remote_cc_file": {**_rotating("remote_cc.log", "INFO"), "filters": ["sensitive_headers"]},
        },

        "loggers": {
            # WhatsApp webhook — tüm gelen/giden mesajlar
            "backend.routers.whatsapp_router": {
                "handlers": ["webhook_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # Telegram webhook — tüm gelen/giden mesajlar
            "backend.routers.telegram_router": {
                "handlers": ["webhook_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # Bridge çağrıları
            "backend.features.chat": {
                "handlers": ["bridge_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # Medya
            "backend.whatsapp.cloud_api": {
                "handlers": ["media_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # Medya handler
            "backend.features.media_handler": {
                "handlers": ["media_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # History / session özet
            "backend.store.message_logger": {
                "handlers": ["history_file"],
                "level": "INFO",
                "propagate": True,
            },
            "backend.features.history": {
                "handlers": ["history_file"],
                "level": "INFO",
                "propagate": True,
            },
            # Guard katmanı — security.log'a da yazılır (WARNING+)
            "backend.guards": {
                "handlers": ["app_file", "security_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # Mesaj yönlendirme — platform-agnostik dispatch
            "backend.routers._dispatcher": {
                "handlers": ["webhook_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # Auth akışları (TOTP, math challenge, brute-force kilidi)
            # security_file: WARNING+ güvenlik olayları; webhook_file: tüm akış DEBUG+
            "backend.routers._auth_flows": {
                "handlers": ["security_file", "webhook_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # Auth dispatcher (registry tabanlı akış yönlendirme)
            "backend.routers._auth_dispatcher": {
                "handlers": ["security_file"],
                "level": "WARNING",
                "propagate": True,
            },
            # Desktop endpoint (screenshot, type, click, vision_query vb.)
            "backend.routers.desktop_router": {
                "handlers": ["desktop_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # Terminal endpoint (shell komut çalıştırma)
            "backend.routers.terminal_router": {
                "handlers": ["desktop_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # Cloudflare Access ön-kimlik katmanı (REMOTE-CF-2) — bypass girişimleri
            "backend.routers._cf_guard": {
                "handlers": ["app_file", "security_file"],
                "level": "DEBUG",
                "propagate": True,
            },
            # /remote/terminal komut denetim kaydı (REMOTE-6)
            "backend.routers.remote_terminal_audit": {
                "handlers": ["remote_audit_file"],
                "level": "INFO",
                "propagate": True,
            },
            # REMOTE-7: IP rate limit + brute-force koordinasyonu — remote_audit + security
            "backend.routers._remote_rate_limit_guard": {
                "handlers": ["remote_audit_file", "security_file"],
                "level": "WARNING",
                "propagate": True,
            },
            # REMOTE-7: honeypot tetiklemeleri — remote_audit + security
            "backend.routers.honeypot_router": {
                "handlers": ["remote_audit_file", "security_file"],
                "level": "WARNING",
                "propagate": True,
            },
            # RWEB-TERM-1: PTY terminal stdin audit + oturum aç/kapa/kill olayları
            "backend.features.pty_sessions_audit": {
                "handlers": ["remote_audit_file"],
                "level": "INFO",
                "propagate": True,
            },
            # SLEEP-1: /sleep akışı (RTC alarmı, askıya alma, uyanma) — denetim izi
            # WARNING+ security.log'a; INFO ayrıntısı root üzerinden app.log'a.
            "backend.features.system_sleep": {
                "handlers": ["security_file"],
                "level": "INFO",
                "propagate": True,
            },
            # RCC-6: `/remote-cc/*`'a düşen tüm istekler (reddedilenler dahil)
            "backend.routers.remote_cc_audit": {
                "handlers": ["remote_cc_file"],
                "level": "INFO",
                "propagate": True,
            },
        },

        # Root: app.log + error.log + console
        "root": {
            "handlers": ["app_file", "error_file", "console"],
            "level": level,
        },
    })
