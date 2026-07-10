"""Anthropic Usage Policy reddi için model fallback kararı (POLICY-FALLBACK-1).

Sorumluluk (SRP): Yalnızca iki soruyu yanıtlar —
  1. Bu istisna bir Usage Policy içerik filtresi reddi mi?
  2. Aktif model için tek seferlik hangi fallback modele aktarılmalı?

HTTP iletimi ve kullanıcı mesajlaşması _bridge_client.py'de kalır.

Bağlam: Fable 5 gibi modellerde içerik filtresi bazı meşru soruları
(ör. SSH/uzak erişim) "violative cyber content" olarak bloklayabiliyor.
CLI hata metninde model değiştirmeyi öneriyor — bu modül, sorguyu
kullanıcının kalıcı /model ayarına dokunmadan tek seferlik Opus'a
aktarma kararını verir.
"""
from __future__ import annotations

FALLBACK_MODEL_ID = "claude-opus-4-8"
FALLBACK_MODEL_LABEL = "Opus 4.8"

_REFUSAL_MARKERS = ("usage policy", "anthropic.com/legal/aup")


class PolicyRefusalFallback:
    """Policy reddi tespiti + fallback model seçimi."""

    def is_policy_refusal(self, exc: Exception) -> bool:
        """İstisnanın HTTP gövdesi Usage Policy reddi içeriyor mu?"""
        resp = getattr(exc, "response", None)
        if resp is None:
            return False
        try:
            body = resp.text[:1000].lower()
        except Exception:
            return False
        return any(marker in body for marker in _REFUSAL_MARKERS)

    def fallback_model_for(self, active_model: str | None) -> str | None:
        """Tek seferlik aktarılacak model ID'si; aktif model zaten fallback ise None."""
        if active_model and FALLBACK_MODEL_ID in active_model:
            return None
        return FALLBACK_MODEL_ID


policy_fallback = PolicyRefusalFallback()
