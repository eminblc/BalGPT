"""AUDIT-018 — `/remote-cc/*` sır konfigürasyonunun startup doğrulaması (SRP).

`remote_cc_enabled=True` iken `remote_cc_jwt_secret` boş kalırsa hiçbir katman
şikâyet etmez: `jwt.encode(payload, "", algorithm="HS256")` geçerli bir token
üretir, dolayısıyla `POST /remote-cc/auth/token` **200** döner; ardından
`RemoteCcTokenService.verify()` boş anahtarı görüp `None` döndürdüğü için o
token'la yapılan her istek **401** alır. İstemci tarafında bu "token aldım ama
hiçbir şey çalışmıyor" görüntüsü verir — teşhisi zor.

Aynı şey `remote_cc_client_id`/`remote_cc_client_secret` için de geçerli
(sessizce 401) ve `remote_cc_allowed_scopes` boşken üretilen token'ın scope'u
daima boş kalır → her tool çağrısı scope hatasıyla döner.

Bu modül tek bir sorumluluk taşır: aktif remote_cc konfigürasyonundaki eksik
alanları tespit edip startup'ta **net** bir log satırına çevirmek. Bilerek
exception FIRLATMAZ — `features/_registry.py::run_startup_hooks` hatayı
yeniden yükseltiyor ve bu, servisi (dolayısıyla `/restart` kurtarma yolunu)
komple düşürürdü; hatalı bir opsiyonel feature'ın maliyeti gürültülü bir log
olmalı, çökmüş bir API değil.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RemoteCcConfigIssue:
    """Eksik bir ayar + boş kalmasının gözlemlenebilir sonucu."""
    setting: str
    effect: str


class RemoteCcConfigValidator:
    """`remote_cc_enabled` iken zorunlu sırların dolu olduğunu doğrular."""

    def missing_required(self) -> list[RemoteCcConfigIssue]:
        """Boş bırakılmış ZORUNLU ayarlar — hiçbiri olmadan API kullanılamaz."""
        from ...config import settings

        checks: list[tuple[str, str, str]] = [
            (
                "REMOTE_CC_JWT_SECRET",
                settings.remote_cc_jwt_secret.get_secret_value(),
                "/remote-cc/auth/token 200 döner ama üretilen token boş anahtarla "
                "imzalandığı için sonraki her istek 401 alır",
            ),
            (
                "REMOTE_CC_CLIENT_ID",
                settings.remote_cc_client_id,
                "client_credentials doğrulaması her zaman başarısız → /remote-cc/auth/token 401",
            ),
            (
                "REMOTE_CC_CLIENT_SECRET",
                settings.remote_cc_client_secret.get_secret_value(),
                "client_credentials doğrulaması her zaman başarısız → /remote-cc/auth/token 401",
            ),
        ]
        return [RemoteCcConfigIssue(name, effect) for name, value, effect in checks if not value]

    def missing_optional(self) -> list[RemoteCcConfigIssue]:
        """Boşken API ayakta kalır ama pratikte işe yaramaz olan ayarlar."""
        from ...config import settings

        if settings.remote_cc_allowed_scopes_set:
            return []
        return [
            RemoteCcConfigIssue(
                "REMOTE_CC_ALLOWED_SCOPES",
                "üretilen her token boş scope alır → tüm /remote-cc çağrıları scope hatasıyla reddedilir",
            )
        ]

    def log_report(self) -> None:
        """Bulguları startup loguna yazar; exception fırlatmaz (modül docstring'i)."""
        for issue in self.missing_required():
            logger.error(
                "remote_cc yapılandırma hatası: %s boş (REMOTE_CC_ENABLED=true iken zorunlu) — %s. "
                "scripts/backend/.env dosyasına değer ekleyip servisi yeniden başlatın.",
                issue.setting,
                issue.effect,
            )
        for issue in self.missing_optional():
            logger.warning(
                "remote_cc yapılandırma uyarısı: %s boş — %s.",
                issue.setting,
                issue.effect,
            )
