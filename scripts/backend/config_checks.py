"""Başlangıç yapılandırma tutarlılık denetimleri (BRIDGE-TIMEOUT-INVARIANT-1).

`Settings.validate_for_environment()` güvenlik değerlerini doğrular (prod'da servisi durdurur).
Burası ayrı bir kayıt defteridir: birbirine bağlı iki ayarın tutarsızlığını yalnız UYARI olarak
günlüğe yazar, servisi durdurmaz. Yeni denetim = yeni `ConfigCheck` sınıfı + `_CHECKS` girdisi.
"""
from __future__ import annotations

import logging
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class ConfigCheck(Protocol):
    """Tek bir tutarlılık kuralı; ihlal varsa uyarı metni, yoksa None döner."""

    def check(self, settings: Any) -> str | None: ...


class BridgeTimeoutOrderCheck:
    """Python'un Bridge'i bekleme süresi, Bridge'in CLI süresinden kısa olmamalı.

    `bridge_client_timeout` (sn) < `claude_code_timeout_ms` (ms) ise sohbet, tarama ve PDF analizi
    Bridge'den önce vazgeçer; CLI arkada sahipsiz çalışıp kota yakar.
    """

    def check(self, settings: Any) -> str | None:
        client_ms = int(settings.bridge_client_timeout) * 1000
        cli_ms = int(settings.claude_code_timeout_ms)
        if client_ms >= cli_ms:
            return None
        return (
            f"BRIDGE_CLIENT_TIMEOUT ({settings.bridge_client_timeout} sn) CLAUDE_CODE_TIMEOUT_MS "
            f"({cli_ms} ms) değerinden kısa — Python Bridge'i beklemeden vazgeçer, Claude CLI "
            "arkada sahipsiz çalışıp kota yakar; BRIDGE_CLIENT_TIMEOUT * 1000 >= "
            "CLAUDE_CODE_TIMEOUT_MS olmalı."
        )


_CHECKS: tuple[ConfigCheck, ...] = (BridgeTimeoutOrderCheck(),)


def run_config_checks(settings: Any, checks: tuple[ConfigCheck, ...] = _CHECKS) -> list[str]:
    """Tüm denetimleri koşar, her ihlali WARNING olarak günlüğe yazar ve uyarı listesini döner."""
    warnings: list[str] = []
    for item in checks:
        message = item.check(settings)
        if message:
            logger.warning("YAPILANDIRMA: %s", message)
            warnings.append(message)
    return warnings
