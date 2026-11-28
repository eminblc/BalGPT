"""Terminal alt süreçleri için sırlardan arındırılmış ortam (SEC-SKILL-P16A-003).

Backend servisi sırlarını systemd `EnvironmentFile=` ile ortamında taşır;
`execute_command` ile doğan her kabuk bunları miras alır. Böylece
`/internal/terminal`'e `printenv SYSTEM_PSSWRD` gönderen herhangi bir loopback
çağıranı sudo parolasını — komutta "sudo" geçmediği için TOTP kapısına hiç
takılmadan — okuyabilirdi.

Kara liste kullanılır, beyaz liste değil: terminal komutları masaüstü
oturumunun değişkenlerine (`DISPLAY`, `XAUTHORITY`, `DBUS_SESSION_BUS_ADDRESS`)
ve kullanıcının araç zincirine muhtaçtır; beyaz liste bunları kırardı. Kara
listenin "yeni sır unutuldu" zayıflığı iki katmanla kapatılır: (1) `Settings`
içindeki her `SecretStr` alanı adıyla süzülür — yeni sır alanı eklendiğinde
liste kendiliğinden güncellenir; (2) ada dayalı desenler `Settings` dışından
okunan sırları (`CREDENTIAL_<SITE>_PASS`, `NGROK_AUTHTOKEN`) yakalar.

Sınır: aynı uid'deki bir süreç `/proc/<backend pid>/environ`'u ya da sır
dosyasını doğrudan okuyabilir; bu süzgeç yalnız miras yolunu kapatır. Gerçek
ayrım ayrı uid / LoadCredential= gerektirir (SEC-SKILL-P16A-010).
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from pydantic import SecretStr

# Ada dayalı yedek desenler — `Settings` dışından okunan sırlar için.
_SECRET_NAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"SECRET", re.IGNORECASE),
    re.compile(r"TOKEN", re.IGNORECASE),
    re.compile(r"PASSW", re.IGNORECASE),
    re.compile(r"PSSWRD", re.IGNORECASE),
    re.compile(r"_PASS$", re.IGNORECASE),
    re.compile(r"_KEY$", re.IGNORECASE),
    re.compile(r"^CREDENTIAL_", re.IGNORECASE),
    re.compile(r"^ANTHROPIC_", re.IGNORECASE),
)


class SecretEnvFilter:
    """Ortam eşlemesinden sır taşıyan değişkenleri çıkarır.

    SRP: yalnız "bu değişken sır mı?" kararını ve süzmeyi yapar.
    DIP: sır adları ve desenler constructor'dan gelir; `settings` okunmaz.
    """

    def __init__(
        self,
        secret_names: Iterable[str],
        patterns: Iterable[re.Pattern[str]] = _SECRET_NAME_PATTERNS,
    ) -> None:
        self._names: frozenset[str] = frozenset(n.upper() for n in secret_names)
        self._patterns: tuple[re.Pattern[str], ...] = tuple(patterns)

    def is_secret(self, name: str) -> bool:
        return name.upper() in self._names or any(p.search(name) for p in self._patterns)

    def filter(self, source: Mapping[str, str]) -> dict[str, str]:
        """Sır olmayan değişkenlerin kopyası."""
        return {k: v for k, v in source.items() if not self.is_secret(k)}


def _settings_secret_names() -> frozenset[str]:
    """`Settings` içindeki `SecretStr` alanlarının ortam değişkeni adları."""
    from ..config import Settings

    return frozenset(
        name.upper()
        for name, field in Settings.model_fields.items()
        if field.annotation is SecretStr or SecretStr in getattr(field.annotation, "__args__", ())
    )


class _FilterHolder:
    """Süreç geneli tek `SecretEnvFilter` — ilk kullanımda kurulur."""

    def __init__(self) -> None:
        self._filter: SecretEnvFilter | None = None

    def get(self) -> SecretEnvFilter:
        if self._filter is None:
            self._filter = SecretEnvFilter(_settings_secret_names())
        return self._filter


_holder = _FilterHolder()


def get_terminal_env_filter() -> SecretEnvFilter:
    """Terminal alt süreçlerinin kullandığı `SecretEnvFilter` singleton'u."""
    return _holder.get()
