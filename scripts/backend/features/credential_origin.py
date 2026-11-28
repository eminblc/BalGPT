"""
Credential → köken (origin) bağlama politikası (SEC-SKILL-P16A-029).

Kayıtlı site kimlik bilgisi yalnızca kendi sitesinin köken(ler)inde kullanılabilir.
Slug'ın izinli kökenleri `CREDENTIAL_<SLUG>_ORIGINS` (virgülle ayrık; `https://host[:port]`
ya da yalın `host` = https) ile tanımlanır. Tanımsız liste = reddet (güvenli varsayılan):
sayfa içeriğinden gelen bir talimat, modeli başka sitenin kimlik bilgisini yabancı bir
kökene doldurmaya yönlendiremez.
"""
from __future__ import annotations

import logging
from typing import Callable
from urllib.parse import urlparse

from ..config import settings

logger = logging.getLogger(__name__)

_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_origin(value: str) -> str | None:
    """`https://Host:443/yol` → `https://host`. Geçersiz / http(s) dışı → None."""
    raw = (value or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if port is None or port == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


class CredentialOriginPolicy:
    """Slug'ın izinli kökenleriyle oturumun geçerli kökenini karşılaştırır."""

    def __init__(self, origins_provider: Callable[[str], list[str]]) -> None:
        self._origins_provider = origins_provider

    def check(self, site_slug: str, current_url: str | None) -> tuple[bool, str]:
        allowed = {
            o for o in (normalize_origin(v) for v in self._origins_provider(site_slug)) if o
        }
        if not allowed:
            return False, (
                f"❌ '{site_slug}' için izinli köken tanımlı değil; "
                f"CREDENTIAL_{site_slug.upper()}_ORIGINS ayarlanmalı."
            )
        current = normalize_origin(current_url or "")
        if current is None or current not in allowed:
            logger.warning(
                "credential_origin: reddedildi site=%r current=%r", site_slug, current,
            )
            return False, (
                f"❌ Credential bu sayfa kökeninde kullanılamaz: {site_slug} "
                f"(geçerli köken: {current or 'yok'})."
            )
        return True, "✅ Köken doğrulandı."


def get_credential_origin_policy() -> CredentialOriginPolicy:
    """Factory — somut ayar kaynağı tek yerde bağlanır (DIP)."""
    return CredentialOriginPolicy(settings.get_site_credential_origins)
