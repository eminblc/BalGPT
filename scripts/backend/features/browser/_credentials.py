"""Kayıtlı credential'ı değeri modele döndürmeden forma doldurur (SEC-SKILL-P16A-029)."""
from __future__ import annotations

import logging

from ..credential_origin import get_credential_origin_policy
from ..credential_store import get_credential
from ._lifecycle import _get_or_create_session
from ._validation import _make_locator

logger = logging.getLogger(__name__)


async def browser_fill_credential(
    selector: str,
    site_slug: str,
    field: str,
    session_id: str = "default",
    headless: bool = True,
    timeout: int = 10_000,
) -> tuple[bool, str]:
    """
    Oturumun geçerli kökeni slug'ın izinli kökenlerindeyse credential'ı `selector` alanına
    yazar. Değer yalnızca sunucuda kalır; yanıt/log'a girmez.
    """
    try:
        sess = await _get_or_create_session(session_id, headless=headless)
        page = sess["page"]
        ok, msg = get_credential_origin_policy().check(site_slug, page.url)
        if not ok:
            return False, msg
        ok, msg, value = get_credential(site_slug, field)
        if not ok or value is None:
            return False, msg
        await _make_locator(page, selector).fill(value, timeout=timeout)
        logger.info(
            "browser/fill_credential: site=%r field=%r selector=%r (session=%r)",
            site_slug, field, selector, session_id,
        )
        return True, f"✅ Credential dolduruldu: {site_slug}/{field} → {selector}"
    except Exception as e:
        logger.warning("browser/fill_credential hata: selector=%r, %s", selector, type(e).__name__)
        return False, f"❌ Credential doldurulamadı ({selector})."
