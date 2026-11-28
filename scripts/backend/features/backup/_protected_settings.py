"""ProtectedSettings — arşivden geri yüklenmeyen güvenlik durumu anahtarları.

SRP: Yalnızca "hangi `user_settings` anahtarı yedekten yazılamaz" sorusunu
     yanıtlar; SQL yazımı DbImporter'da kalır.

Neden (SEC-SKILL-P16A-033): `user_settings` hem tercihleri (/lang, /model)
hem de güvenlik durumunu taşır. Yedek, anahtarları dışa aktarım anındaki
değerle `INSERT OR REPLACE` ederse iptal edilmiş bir rcc MCP jetonunun
generation sayacı/`active` bayrağı geri döner ve jeton yeniden geçerli olur;
kapatılmış public gate de açık işaretlenebilir. Bu anahtarlar çalışan
sistemin güncel kararıdır, arşivin değil.
"""
from __future__ import annotations

from typing import ClassVar


class ProtectedSettings:
    """Import'ta atlanan (ve REPLACE'te silinmeyen) ayar anahtarları."""

    # SQL LIKE'a da gömüldüğü için yalnız sabit, kontrollü değerler.
    EXACT_KEYS: ClassVar[frozenset[str]] = frozenset({"public_gate_open"})
    PREFIXES: ClassVar[tuple[str, ...]] = ("remote_cc_mcp_token_",)

    @classmethod
    def is_protected(cls, key: object) -> bool:
        """Anahtar korumalı mı? Metin olmayan değer korumasız sayılır."""
        if not isinstance(key, str):
            return False
        return key in cls.EXACT_KEYS or key.startswith(cls.PREFIXES)

    @classmethod
    def keep_clause(cls) -> str:
        """REPLACE'te silinmeyecek satırları dışlayan SQL koşulu (`key` kolonu).

        Değerler sınıf sabitidir (kullanıcı girdisi değil); `_` LIKE'ta
        joker olduğundan ESCAPE ile kaçırılır.
        """
        parts = [f"key != '{k}'" for k in sorted(cls.EXACT_KEYS)]
        for prefix in cls.PREFIXES:
            escaped = prefix.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")
            parts.append(f"key NOT LIKE '{escaped}%' ESCAPE '\\'")
        return " AND ".join(parts)
