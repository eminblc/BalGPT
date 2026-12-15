"""SensitiveHeaderFilter testleri — SEC-L1 (header) + SEC-L2 (bot token).

SEC-L2 arka planı: httpx, her istek için INFO seviyesinde
``HTTP Request: POST https://api.telegram.org/bot<token>/sendMessage``
satırı üretir ve URL'yi log argümanına ``httpx.URL`` OBJESİ olarak geçirir.
Yalnızca str argümanları maskeleyen eski filtre token'ı app.log'a
olduğu gibi sızdırıyordu.
"""
import io
import logging

import httpx

from backend.logging_config import (
    RedactingConsoleFormatter,
    RedactingJsonFormatter,
    SensitiveHeaderFilter,
    _redact,
)

_TOKEN = "8123456789:" + "A" * 35
_TG_URL = f"https://api.telegram.org/bot{_TOKEN}/sendMessage"


def _record(msg, args=None) -> logging.LogRecord:
    return logging.LogRecord(
        name="httpx", level=logging.INFO, pathname=__file__, lineno=1,
        msg=msg, args=args, exc_info=None,
    )


# ── SEC-L2: bot token maskeleme ────────────────────────────────────

def test_bot_token_redacted_in_plain_string():
    out = _redact(f'HTTP Request: POST {_TG_URL} "HTTP/1.1 200 OK"')
    assert _TOKEN not in out
    assert "api.telegram.org/bot<redacted>/sendMessage" in out


def test_httpx_url_object_in_args_is_redacted():
    """httpx'in gerçek log biçimi: URL, args içinde httpx.URL objesi olarak gelir."""
    record = _record(
        'HTTP Request: %s %s "%s %d %s"',
        ("POST", httpx.URL(_TG_URL), "HTTP/1.1", 200, "OK"),
    )
    SensitiveHeaderFilter().filter(record)
    rendered = record.getMessage()
    assert _TOKEN not in rendered
    assert "<redacted>" in rendered
    assert '"HTTP/1.1 200 OK"' in rendered   # %d int argümanı bozulmadı


def test_non_matching_args_keep_identity():
    """Desen eşleşmeyen objeler aynen korunur — %d/%r formatları etkilenmez."""
    url = httpx.URL("https://example.com/health")
    record = _record("GET %s -> %d", (url, 200))
    SensitiveHeaderFilter().filter(record)
    assert record.args[0] is url
    assert record.args[1] == 200
    assert record.getMessage() == "GET https://example.com/health -> 200"


def test_token_redacted_in_msg_without_args():
    record = _record(f"Telegram webhook ayarlandı: {_TG_URL}")
    SensitiveHeaderFilter().filter(record)
    assert _TOKEN not in record.getMessage()


# ── SEC-L1 regresyonu: header maskeleme davranışı değişmedi ────────

def test_header_redaction_still_works():
    record = _record('istek başlıkları: "x-api-key": "cok-gizli-anahtar"')
    SensitiveHeaderFilter().filter(record)
    out = record.getMessage()
    assert "cok-gizli-anahtar" not in out
    assert '"x-api-key": "<redacted>"' in out


def test_plain_timestamps_not_redacted():
    """Kısa sayı:değer kalıpları (saat, oran) yanlış pozitif üretmemeli."""
    line = "job 12:30 tamamlandı, oran 1691234567:42"
    assert _redact(line) == line


# ── SEC-SKILL-P16A-024: istisna izi (exc_info) / stack_info maskeleme ──

def _http_status_error() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", _TG_URL)
    response = httpx.Response(401, request=request)
    return httpx.HTTPStatusError(
        f"Client error '401' for url '{_TG_URL}'", request=request, response=response,
    )


def _log_exception_with(formatter: logging.Formatter) -> str:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatter)
    handler.addFilter(SensitiveHeaderFilter())
    logger = logging.getLogger("test_sec_024")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        try:
            raise _http_status_error()
        except httpx.HTTPStatusError:
            logger.exception("telegram gönderimi başarısız")
    finally:
        logger.removeHandler(handler)
    return stream.getvalue()


def test_exc_info_token_redacted_in_json_formatter():
    out = _log_exception_with(RedactingJsonFormatter(
        "%(asctime)s %(name)s %(levelname)s %(message)s"))
    assert "HTTPStatusError" in out  # iz yazıldı
    assert _TOKEN not in out
    assert "<redacted>" in out


def test_exc_info_token_redacted_in_console_formatter():
    out = _log_exception_with(RedactingConsoleFormatter("%(levelname)s %(message)s"))
    assert "HTTPStatusError" in out
    assert _TOKEN not in out


def test_cached_exception_is_redacted_before_console_output():
    record = _record("failure")
    record.exc_text = f"HTTPStatusError: {_TG_URL}"
    out = RedactingConsoleFormatter("%(message)s").format(record)
    assert _TOKEN not in out
    assert "HTTPStatusError" in out and "<redacted>" in out


def test_stack_info_token_redacted():
    formatter = RedactingConsoleFormatter("%(message)s")
    assert _TOKEN not in formatter.formatStack(f"File x, bot url {_TG_URL}")

