"""Internal API key guard — HTTP endpoint'leri için (SRP).

X-Api-Key header'ı settings.api_key ile karşılaştırır.
SEC-AUTH-5: api_key boş bırakılırsa guard devre dışı kalmaz — ortamdan bağımsız
olarak istek reddedilir (fail-closed).
"""
from __future__ import annotations

import logging
import secrets

from fastapi import Header, HTTPException, Request
from fastapi.security import APIKeyHeader

from ..config import settings
from .localhost_guard import is_localhost

logger = logging.getLogger(__name__)

_scheme = APIKeyHeader(name="X-Api-Key", auto_error=False)


async def require_api_key(x_api_key: str | None = Header(default=None, alias="X-Api-Key")) -> None:
    """FastAPI dependency: X-Api-Key header'ını settings.api_key ile doğrula.

    SEC-AUTH-5: api_key boşsa ortamdan **bağımsız** olarak fail-CLOSED davranılır.
    Eskiden `environment != "production"` iken guard atlanıp istek kabul ediliyordu;
    `config.py` varsayılanı (`environment = "development"`) ve gerçek kurulumun
    `.env`'i development olduğu için bu, `/agent/*` yüzeyinin (proje CRUD, zamanlama,
    PDF import, backup) api_key yanlışlıkla boş kaldığında sessizce kimlik
    doğrulamasız açılması demekti — router `/agent` prefix'iyle koşulsuz mount
    edildiğinden ve 8010 Cloudflare Tunnel üzerinden dışarı verildiğinden bu yüzey
    localhost ile sınırlı değil. Yerelde API'yi denemek için `API_KEY`'e herhangi
    bir değer verip isteği o header ile gönderin.
    """
    if not settings.api_key:
        logger.critical(
            "api_key tanımlı değil — /agent/* istekleri reddediliyor (environment=%s)",
            settings.environment,
        )
        raise HTTPException(status_code=500, detail="Sunucu yapılandırma hatası")
    if not x_api_key or not secrets.compare_digest(x_api_key, settings.api_key.get_secret_value()):
        logger.warning("Geçersiz veya eksik X-Api-Key")
        raise HTTPException(status_code=401, detail="Yetkisiz")


async def require_api_key_or_localhost(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> None:
    """FastAPI dependency: geçerli X-Api-Key VEYA loopback kaynaklı istek kabul edilir.

    TG-SEND-AUTH-1: Bridge dış ağdan da çağırabildiği için X-Api-Key zorunlu
    kalmalı; ama Claude Code CLI'nin Terminal API üzerinden yaptığı localhost
    çağrıları (owner bildirimi) `.env` içindeki api_key'e erişemiyor (CLAUDE.md
    ile okunması yasak). Bu yüzden yalnızca loopback'ten gelen istekler için
    api_key şartı düşürülür — dış ağdan gelen istekler yine `require_api_key`
    ile aynı şekilde reddedilir.
    """
    if is_localhost(request):
        return
    await require_api_key(x_api_key=x_api_key)
