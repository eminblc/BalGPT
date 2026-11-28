"""Sohbet özelliği — Bridge'e mesaj iletir ve yanıt döndürür (SRP).

Bu modül yalnızca Bridge iletişimini yönetir. Session ve routing
whatsapp_router.py'e aittir.
"""
from __future__ import annotations

import logging

import httpx

from ..config import get_settings
from ..i18n import t

logger = logging.getLogger(__name__)

# IMP-FEAT-6: Bridge API hata prefix'i sabit olarak tanımlandı — kırılgan string literal'dan kaçın
_BRIDGE_API_ERROR_PREFIX = "API Error:"

def _bridge_timeout() -> httpx.Timeout:
    """Bridge /query çağrısı için granüler HTTP timeout.

    IMP-3: Önceki sürüm (IMP-FEAT-17) `hasattr(settings, "bridge_http_timeout")`
    dalını deniyordu; `Settings` böyle bir alan tanımlamadığı ve
    `model_config` `extra="ignore"` olduğu için bu dal hiçbir zaman çalışmıyor,
    kod her seferinde `os.environ` fallback'ine (90 s) düşüyordu — hem CLAUDE.md'nin
    "env yalnızca config.py üzerinden okunur" kuralını ihlal ediyor hem de
    Bridge'in kendi CLI timeout'undan (CLAUDE_CODE_TIMEOUT_MS) çok kısa kalıyordu:
    90 s'yi aşan bir analizde httpx vazgeçip bağlantıyı kapatıyor, CLI ise arkada
    orphan çalışmaya devam ediyordu. Artık diğer tüm Bridge çağrıcılarıyla
    (`routers/_bridge_client.py`, `adapters/llm/bridge_provider.py`,
    `features/scheduler.py`) aynı tek kaynağa bağlı: `bridge_client_timeout`.

    Skaler değil granüler timeout kullanılır — uzun süre yalnızca yanıt beklemeye
    (read) aittir; Bridge tümüyle ölüyse bağlantı 10 s'de başarısız olmalı.
    Değer çağrı anında okunur ki `.env` override'ı ve testlerdeki patch'ler geçerli olsun.
    """
    return httpx.Timeout(
        connect=10.0,
        read=float(get_settings().bridge_client_timeout),
        write=30.0,
        pool=5.0,
    )


async def send_to_bridge(
    session_id: str,
    message: str,
    init_prompt: str = "",
    lang: str = "tr",
    perm_mode: str = "",
) -> str:
    """Bridge'e mesaj gönder, metin yanıt döndür.

    perm_mode boşsa Bridge varsayılanı (bypassPermissions) geçerlidir; güvenilmeyen
    metin işleyen çağıranlar kısıtlı kip vermelidir (SEC-SKILL-P16A-030).
    """
    body = {"session_id": session_id, "message": message, "init_prompt": init_prompt}
    if perm_mode:
        body["perm_mode"] = perm_mode
    try:
        async with httpx.AsyncClient(timeout=_bridge_timeout()) as client:
            r = await client.post(
                f"{get_settings().claude_bridge_url}/query",
                headers={"X-Api-Key": get_settings().api_key.get_secret_value()},
                json=body,
            )
            r.raise_for_status()
            data = r.json()
            # IMP-FEAT-6: Önce dict üzerinden hata kontrolü; prefix karşılaştırması sabit üzerinden
            answer = data.get("answer", "")
            if data.get("error") or answer.startswith(_BRIDGE_API_ERROR_PREFIX):
                logger.error("Claude CLI API hatası (session: %s): %s", session_id, answer[:200])
                return t("chat.bridge_api_error", lang)
            return answer
    except httpx.TimeoutException:
        logger.error("Bridge timeout (session: %s)", session_id)
        return t("bridge.timeout", lang)
    except Exception as e:
        logger.error("Bridge hatası: %s", e)
        return t("bridge.unavailable", lang)


async def reset_bridge_session(session_id: str) -> bool:
    """Bridge oturumunu sıfırla. Başarılıysa True, hata olursa False döner."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(
                f"{get_settings().claude_bridge_url}/reset",
                headers={"X-Api-Key": get_settings().api_key.get_secret_value()},
                json={"session_id": session_id},
            )
            r.raise_for_status()
        return True
    except Exception as e:
        logger.error("Bridge session sıfırlama başarısız (session=%s): %s", session_id, e)
        return False
