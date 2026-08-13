"""RCC-DIAG-1 — `logs` / `log_files` / `health` tool testleri.

Ağırlık bilinçli olarak **maskelemede**: bu tool'un güvenlik sözleşmesi
"log okuma yetkisi, sır okuma yetkisine dönüşmez" cümlesidir ve testlerin
çoğu o cümleyi savunur. `test_redactor_*` senaryolarının girdileri, özellik
yazılmadan önce `outputs/logs/` üzerinde yapılan gerçek taramada bulunan
sızıntı BİÇİMLERİDİR (değerler temsili) — bkz. `features/remote_cc/
log_access.py` modül docstring'i.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from backend.features.remote_cc.health import (
    HealthProbeRegistry,
    HealthService,
    ServicesProbe,
)
from backend.features.remote_cc.log_access import (
    LogFileRegistry,
    LogLineFilter,
    LogRedactor,
    LogTailReader,
    RemoteCcLogError,
    RemoteCcLogService,
)
from backend.routers.remote_cc._tools import registry


# ══════════════════════════════════════════════════════════════════
# LogRedactor — sır maskeleme (güvenlik sözleşmesi)
# ══════════════════════════════════════════════════════════════════


@pytest.fixture
def redactor() -> LogRedactor:
    return LogRedactor()


@pytest.mark.parametrize(
    "label,line,leak",
    [
        # Gerçek log'larda bulunan biçimler (değerler temsili)
        ("git_remote_pat",
         "origin\thttps://user:github_pat_11ABCDE0abcdefghijklmnopqrstuvwxyz12@github.com/a/b.git",
         "github_pat_11ABCDE0abcdefghijklmnopqrstuvwxyz12"),
        ("pty_minio_password",
         "line='MINIO_ROOT_PASSWORD=0123456789abcdef0123456789abcdef0123456789abcde'",
         "0123456789abcdef0123456789abcdef0123456789abcde"),
        ("export_github_token",
         "export GITHUB_ACCESS_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789",
         "ghp_abcdefghijklmnopqrstuvwxyz0123456789"),
        ("postgres_password",
         "POSTGRES_PASSWORD=sup3rs3cr3tvalue", "sup3rs3cr3tvalue"),
        # Bilinen önekli kimlik bilgileri
        ("anthropic_key",
         '{"anthropic_api_key": "sk-ant-api03-AbCdEf12345678901234567890"}',
         "sk-ant-api03-AbCdEf12345678901234567890"),
        ("aws_key", "AWS key AKIAIOSFODNN7EXAMPLE used", "AKIAIOSFODNN7EXAMPLE"),
        ("cf_access_secret",
         '-H "CF-Access-Client-Secret: 9f8e7d6c5b4a39281706fedcba9876543210abcd"',
         "9f8e7d6c5b4a39281706fedcba9876543210abcd"),
        ("jwt_bearer",
         "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig12345",
         "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig12345"),
        ("telegram_bot_token_in_url",
         "POST https://api.telegram.org/bot8123456789:AAEabcdefghijklmnopqrstuvwxyz012345/sendMessage",
         "8123456789:AAEabcdefghijklmnopqrstuvwxyz012345"),
        ("private_key_header",
         "-----BEGIN OPENSSH PRIVATE KEY-----", "-----BEGIN OPENSSH PRIVATE KEY-----"),
    ],
)
def test_redactor_masks_real_leak_shapes(redactor, label, line, leak):
    """Diskte gerçekten bulunan sızıntı biçimlerinin hiçbiri çıktıya geçmemeli."""
    out, count = redactor.redact(line)
    assert leak not in out, f"{label}: sır maskelenmedi"
    assert count >= 1


@pytest.mark.parametrize(
    "line",
    [
        '-H "CF-Access-Client-Secret: $CF_SECRET"',       # env referansı, değer değil
        '{"secret_feature_enabled": false}',                  # anlamsız sabit
        "jq '.result | {id, client_id, client_secret}'",   # alan ADI, değer yok
        '{"author": "owner", "authorized": true}',          # AUTH sözcüğü listede yok
        '{"levelname": "ERROR", "message": "pyngrok kurulu degil"}',
        '{"input_tokens": 33, "output_tokens": 1200}',     # SAYAÇ — sır değil
        '{"total_tokens":5,"duration_ms":12345}',
    ],
)
def test_redactor_leaves_harmless_lines_alone(redactor, line):
    """Yanlış-pozitif kontrolü: teşhis için gereken bilgi maskelenip yok edilmemeli."""
    out, count = redactor.redact(line)
    assert count == 0, f"gereksiz maskeleme: {out}"
    assert out == line


def test_redactor_masks_secret_even_when_value_is_numeric(redactor):
    """Sayaç muafiyeti gerçek sırra genişlemez — anahtar sayaç biçiminde değilse maskelenir."""
    out, count = redactor.redact("GITHUB_TOKEN=12345678")
    assert "12345678" not in out
    assert count == 1


def test_redactor_masks_phone_but_keeps_last_four(redactor):
    """Sahibin telefonu PII — son 4 hane teşhis için bırakılır (message_logger deseni)."""
    out, count = redactor.redact("TOTP istendi: sender=5101083815")
    assert "5101083815" not in out
    assert out.endswith("3815")
    assert count == 1


def test_redactor_handles_empty_and_plain_text(redactor):
    assert redactor.redact("") == ("", 0)
    assert redactor.redact("düz bir satır") == ("düz bir satır", 0)


# ══════════════════════════════════════════════════════════════════
# LogFileRegistry — allowlist (yol geçişi imkânsız)
# ══════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "evil",
    [
        "../../../etc/passwd", "/etc/passwd", "app/../../.env", "..", ".env",
        "app.log", "app;rm -rf /", "", "APP", "personal_agent.db",
    ],
)
def test_registry_rejects_anything_outside_allowlist(evil):
    """İstemci dizesi yola HİÇ girmez — allowlist dışı her ad reddedilir."""
    with pytest.raises(RemoteCcLogError) as exc:
        LogFileRegistry().resolve(evil)
    assert exc.value.code == "unknown_log"


def test_registry_resolves_known_names_under_log_dir():
    from backend.logging_config import LOG_DIR

    registry_ = LogFileRegistry()
    for name in registry_.names():
        path = registry_.resolve(name)
        assert path.parent == LOG_DIR
        assert path.name == f"{name}.log"


def test_registry_rotation_bounds():
    registry_ = LogFileRegistry()
    assert registry_.resolve("app", 3).name == "app.log.3"
    for bad in (-1, 11, 999):
        with pytest.raises(RemoteCcLogError) as exc:
            registry_.resolve("app", bad)
        assert exc.value.code == "invalid_rotation"


def test_registry_marks_sensitive_logs():
    registry_ = LogFileRegistry()
    assert registry_.is_sensitive("root_actions") is True
    assert registry_.is_sensitive("remote_audit") is True
    assert registry_.is_sensitive("error") is False


# ══════════════════════════════════════════════════════════════════
# LogTailReader / LogLineFilter
# ══════════════════════════════════════════════════════════════════


def test_tail_reader_yields_newest_first(tmp_path: Path):
    target = tmp_path / "t.log"
    target.write_text("\n".join(f"line{i}" for i in range(500)), encoding="utf-8")
    got = list(LogTailReader().iter_reverse(target))
    assert got[0] == "line499"
    assert got[-1] == "line0"
    assert len(got) == 500


def test_tail_reader_spans_chunk_boundaries(tmp_path: Path):
    """Parça sınırına denk gelen satırlar bölünmemeli (256 KB'lık okuma penceresi)."""
    target = tmp_path / "big.log"
    target.write_text("\n".join(f"{i:06d}" + "x" * 200 for i in range(5000)), encoding="utf-8")
    got = list(LogTailReader().iter_reverse(target))
    assert len(got) == 5000
    assert all(len(line) == 206 for line in got)
    assert got[0].startswith("004999")


def test_tail_reader_respects_scan_budget(tmp_path: Path):
    target = tmp_path / "big.log"
    target.write_text("\n".join("y" * 500 for _ in range(5000)), encoding="utf-8")
    got = list(LogTailReader().iter_reverse(target, max_scan_bytes=100_000))
    assert 0 < len(got) < 5000


def test_line_filter_level_is_minimum_severity():
    warn = LogLineFilter(level="WARNING")
    assert warn.matches('{"levelname": "ERROR"}') is True
    assert warn.matches('{"levelname": "CRITICAL"}') is True
    assert warn.matches('{"levelname": "WARNING"}') is True
    assert warn.matches('{"levelname": "INFO"}') is False


def test_line_filter_drops_levelless_lines_when_level_requested():
    """`root_actions.log` seviyesizdir — ERROR arayan istemci yanıltılmamalı."""
    assert LogLineFilter(level="ERROR").matches('{"ts":"2026-08-12T10:00:00Z"}') is False
    assert LogLineFilter().matches('{"ts":"2026-08-12T10:00:00Z"}') is True


def test_line_filter_grep_is_plain_text_not_regex():
    """`grep` düz metin — regex meta karakterleri literal aranır (ReDoS yüzeyi yok)."""
    assert LogLineFilter(grep=".*").matches("hepsi") is False
    assert LogLineFilter(grep=".*").matches("bir .* içeren") is True
    assert LogLineFilter(grep="HATA").matches("burada hata var") is True   # büyük/küçük duyarsız


def test_line_filter_parses_both_timestamp_formats():
    assert LogLineFilter.parse_timestamp('{"asctime": "2026-08-13 02:04:39,957"}') is not None
    assert LogLineFilter.parse_timestamp('{"ts":"2026-08-12T23:59:33.869Z"}') is not None
    assert LogLineFilter.parse_timestamp("zaman damgası yok") is None


def test_line_filter_invalid_level_rejected():
    with pytest.raises(RemoteCcLogError) as exc:
        LogLineFilter(level="LOUD")
    assert exc.value.code == "invalid_level"


# ══════════════════════════════════════════════════════════════════
# RemoteCcLogService — uçtan uca
# ══════════════════════════════════════════════════════════════════


@pytest.fixture
def fake_log_service(tmp_path: Path, monkeypatch) -> RemoteCcLogService:
    """Gerçek `LOG_DIR` yerine geçici dizin — testler canlı logdan bağımsız."""
    monkeypatch.setattr("backend.features.remote_cc.log_access.LOG_DIR", tmp_path)
    return RemoteCcLogService()


def _write(tmp_path: Path, name: str, lines: list[str]) -> None:
    (tmp_path / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_service_read_returns_chronological_order(fake_log_service, tmp_path):
    _write(tmp_path, "app.log", [f'{{"levelname": "INFO", "message": "m{i}"}}' for i in range(20)])
    result = asyncio.run(fake_log_service.read("app", lines=5))
    assert result["returned"] == 5
    assert "m15" in result["lines"][0] and "m19" in result["lines"][-1]


def test_service_read_redacts_before_returning(fake_log_service, tmp_path):
    _write(tmp_path, "app.log", ['{"message": "GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789"}'])
    result = asyncio.run(fake_log_service.read("app", lines=10))
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in json.dumps(result)
    assert result["redacted"] >= 1


def test_grep_cannot_be_used_as_a_secret_oracle(fake_log_service, tmp_path):
    """KRİTİK: maskeleme grep'ten ÖNCE çalışır, yoksa grep sır kehanetine dönerdi."""
    secret = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    _write(tmp_path, "app.log", [f'{{"message": "GITHUB_TOKEN={secret}"}}'])

    # İstemci sırrın bir parçasını arıyor — maskelenmiş metinde bulunamaz.
    probe = asyncio.run(fake_log_service.read("app", lines=10, grep=secret[:14]))
    assert probe["returned"] == 0

    # Buna karşılık maskelenmiş biçim aranabilir (satırın var olduğu gizli değil).
    visible = asyncio.run(fake_log_service.read("app", lines=10, grep="redacted"))
    assert visible["returned"] == 1


def test_service_truncates_very_long_lines(fake_log_service, tmp_path):
    from backend.features.remote_cc.log_access import MAX_LINE_CHARS

    _write(tmp_path, "root_actions.log", ['{"ts":"2026-08-12T10:00:00Z","output":"' + "A" * 50_000 + '"}'])
    result = asyncio.run(fake_log_service.read("root_actions", lines=1))
    assert result["truncated_lines"] == 1
    assert len(result["lines"][0]) <= MAX_LINE_CHARS + 40


def test_service_missing_file_raises_log_missing(fake_log_service):
    with pytest.raises(RemoteCcLogError) as exc:
        asyncio.run(fake_log_service.read("media", lines=5))
    assert exc.value.code == "log_missing"


def test_service_since_filter_stops_at_cutoff(fake_log_service, tmp_path):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%S")
    new = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")
    _write(tmp_path, "root_actions.log", [
        f'{{"ts":"{old}.000Z","m":"eski"}}', f'{{"ts":"{new}.000Z","m":"yeni"}}',
    ])
    result = asyncio.run(fake_log_service.read("root_actions", lines=50, since_minutes=60))
    assert result["returned"] == 1
    assert "yeni" in result["lines"][0]
    assert result["reached_cutoff"] is True


def test_service_catalog_lists_allowlist(fake_log_service):
    catalog = fake_log_service.catalog()
    names = {entry["name"] for entry in catalog["logs"]}
    assert {"app", "error", "bridge", "root_actions"} <= names
    assert catalog["redaction"] == "always-on"


def test_summarize_errors_groups_and_redacts(fake_log_service, tmp_path):
    from datetime import datetime

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _write(tmp_path, "error.log", [
        f'{{"asctime": "{stamp},000", "name": "backend.x", "levelname": "ERROR",'
        f' "message": "bağlantı {i} koptu, TOKEN=ghp_abcdefghijklmnopqrstuvwxyz01234"}}'
        for i in range(4)
    ])
    summary = fake_log_service.summarize_errors("error")
    assert summary["available"] is True
    assert summary["counts"]["last_60m"] == 4
    # Değişken sayı `<n>` ile sabitlendiği için 4 satır TEK imzada toplanır
    assert len(summary["top"]) == 1
    assert summary["top"][0]["count"] == 4
    assert "ghp_abcdefghijklmnopqrstuvwxyz01234" not in json.dumps(summary)


def test_summarize_errors_when_log_absent(fake_log_service):
    assert fake_log_service.summarize_errors("error")["available"] is False


# ══════════════════════════════════════════════════════════════════
# HealthService
# ══════════════════════════════════════════════════════════════════


class _StubProbe:
    def __init__(self, name: str, payload: dict) -> None:
        self.name = name
        self._payload = payload

    async def collect(self) -> dict:
        return self._payload


class _BoomProbe:
    name = "boom"

    async def collect(self) -> dict:
        raise RuntimeError("prob patladı")


class _HangProbe:
    name = "hang"

    async def collect(self) -> dict:
        await asyncio.sleep(30)
        return {}


def test_health_one_failing_probe_does_not_break_report():
    registry_ = HealthProbeRegistry()
    registry_.register(_StubProbe("services", {"all_active": True}))
    registry_.register(_BoomProbe())
    report = asyncio.run(HealthService(registry_).collect())
    assert report["services"] == {"all_active": True}
    assert report["boom"] == {"error": "RuntimeError"}


def test_health_hanging_probe_times_out():
    registry_ = HealthProbeRegistry()
    registry_.register(_HangProbe())
    report = asyncio.run(HealthService(registry_).collect())
    assert report["hang"] == {"error": "timeout"}
    assert report["elapsed_ms"] < 5000


@pytest.mark.parametrize(
    "payloads,expected_ok",
    [
        ({"services": {"all_active": True}, "bridge": {"alive": True}}, True),
        ({"services": {"all_active": False}, "bridge": {"alive": True}}, False),
        ({"services": {"all_active": True}, "bridge": {"alive": False}}, False),
        ({"services": {"all_active": True}, "errors": {"counts": {"last_60m": 2}}}, False),
        ({"services": {"all_active": True}, "disk": {"filesystem": {"used_pct": 95.0}}}, False),
        ({"services": {"all_active": True}, "disk": {"filesystem": {"used_pct": 50.0}}}, True),
    ],
)
def test_health_overall_ok_flag(payloads, expected_ok):
    registry_ = HealthProbeRegistry()
    for name, payload in payloads.items():
        registry_.register(_StubProbe(name, payload))
    assert asyncio.run(HealthService(registry_).collect())["ok"] is expected_ok


def test_health_probe_registry_rejects_non_protocol():
    class NotAProbe:
        name = "nope"        # collect() yok

    with pytest.raises(TypeError):
        HealthProbeRegistry().register(NotAProbe())


@pytest.mark.parametrize(
    "timestamp,expected_none",
    [
        ("Thu 2026-08-13 02:04:38 +03", False),     # systemd: 2 haneli offset
        ("Per 2026-08-13 02:04:38 +03", False),     # Türkçe locale gün adı
        ("Thu 2026-08-13 02:04:38 +0300", False),
        ("", True),
        ("garbage", True),
    ],
)
def test_services_probe_uptime_parsing(timestamp, expected_none):
    assert (ServicesProbe._uptime(timestamp) is None) is expected_none


def test_health_returns_no_secrets_live():
    """Canlı sağlık raporu hiçbir sır biçimi içermemeli."""
    import re

    report = json.dumps(asyncio.run(registry.dispatch("health", {})))
    for pattern in (r"sk-ant-\w", r"github_pat_\w", r"gh[pousr]_\w{20}", r"eyJ\w+\.\w+\.",
                    r"(?i)(password|secret)[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9]{8,}"):
        assert re.search(pattern, report) is None, f"sağlık çıktısında sır biçimi: {pattern}"


# ══════════════════════════════════════════════════════════════════
# Tool kaydı + şema sözleşmesi
# ══════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "tool_id,scope",
    [("logs", "logs:read"), ("log_files", "logs:read"), ("health", "health:read")],
)
def test_tools_registered_with_expected_scope(tool_id, scope):
    tool = registry.get(tool_id)
    assert tool is not None, f"{tool_id} registry'ye kaydedilmemiş"
    assert tool.required_scope == scope


def test_logs_tool_rejects_unknown_field():
    """`extra="forbid"` — istemci desteklenmeyen alan gönderirse sessizce yutulmaz."""
    from backend.routers.remote_cc._tools import RemoteCcToolError

    with pytest.raises(RemoteCcToolError) as exc:
        asyncio.run(registry.dispatch("logs", {"name": "app", "path": "/etc/passwd"}))
    assert exc.value.code == "invalid_params"


@pytest.mark.parametrize(
    "params",
    [
        {"name": "app", "lines": 0},
        {"name": "app", "lines": 5000},
        {"name": "app", "rotation": 99},
        {"name": "app", "since": 0},
        {},
    ],
)
def test_logs_tool_param_bounds(params):
    from backend.routers.remote_cc._tools import RemoteCcToolError

    with pytest.raises(RemoteCcToolError) as exc:
        asyncio.run(registry.dispatch("logs", params))
    assert exc.value.code == "invalid_params"


def test_logs_tool_unknown_name_is_client_error():
    from backend.routers.remote_cc._tools import RemoteCcToolError

    with pytest.raises(RemoteCcToolError) as exc:
        asyncio.run(registry.dispatch("logs", {"name": "../../etc/passwd"}))
    assert exc.value.code == "unknown_log"


def test_health_tool_takes_no_params():
    from backend.routers.remote_cc._tools import RemoteCcToolError

    with pytest.raises(RemoteCcToolError) as exc:
        asyncio.run(registry.dispatch("health", {"verbose": True}))
    assert exc.value.code == "invalid_params"


def test_health_tool_shape_and_speed():
    import time

    started = time.perf_counter()
    report = asyncio.run(registry.dispatch("health", {}))
    elapsed = time.perf_counter() - started

    assert elapsed < 5.0        # CI marjı; canlı ölçüm ~0.2 sn
    for key in ("ok", "checked_at", "services", "bridge", "errors", "jobs", "gates", "disk"):
        assert key in report
    assert isinstance(report["ok"], bool)
