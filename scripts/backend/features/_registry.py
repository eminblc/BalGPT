"""Feature manifest registry — OCP-uyumlu plugin sistemi (MOD-10).

Yeni bir feature eklemek için yalnızca bu dosyaya FEATURE_REGISTRY listesine
bir FeatureManifest girdisi eklemek yeterlidir; main.py'ye dokunulmaz.

Her FeatureManifest şu alanları destekler:
  name            — İnsan-okunur isim (loglama için zorunlu)
  enabled         — Callable[[], bool]; feature aktif mi? (varsayılan: lambda: True)
  router_module   — Absolute dotted module yolu, ör. "backend.routers.desktop_router"
  router_attr     — Router nesnesi attribute adı (varsayılan: "router")
  router_prefix   — URL prefix ör. "/whatsapp"; boş string = prefix yok
  host            — Host header'a göre mount (ör. "git.example.invalid"); doluysa
                    router_prefix yok sayılır ve router `app.host()` ile bağlanır
  startup         — async () → None; uygulama başlarken çağrılır
  shutdown        — async () → None; uygulama kapanırken çağrılır (LIFO sırası)
  capability_rule — dict; ileride capability_guard otomasyonu için ayrılmış
"""
from __future__ import annotations

import importlib
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)


# TypedDict yerine basit dict kullanıyoruz — Python 3.9 compat + total=False
# Tip dokümantasyonu yukarıdaki docstring'de.
FeatureManifest = dict[str, Any]


# ── Feature Registry ──────────────────────────────────────────────────────────
# Sıra önemlidir: startup önce → shutdown LIFO (son başlayan ilk durur).

def _build_registry() -> list[FeatureManifest]:
    """Registry'yi settings'e bağlı olmadan tanımla; enabled lambda'ları geç-değerlendirilir."""
    from ..adapters import http_pool
    from ..config import settings
    from ..features import webhook_proxy, scheduler, browser, git_gate, remote_cc

    return [
        # ── Paylaşımlı giden HTTP havuzu (IMP-4) ───────────────────────────
        # Listenin BAŞINDA: shutdown LIFO olduğu için en son kapanır; kapanış
        # sırasında mesaj gönderen diğer hook'lar hâlâ çalışan bir client bulur.
        {
            "name": "http_pool",
            "enabled": lambda: True,
            "shutdown": http_pool.lifecycle_shutdown,
        },
        # ── Her zaman aktif router'lar ─────────────────────────────────────
        {
            "name": "agent",
            "enabled": lambda: True,
            "router_module": "backend.routers.personal_agent_router",
            "router_prefix": "/agent",
        },
        {
            "name": "internal",
            "enabled": lambda: True,
            "router_module": "backend.routers.internal_router",
            "router_prefix": "",
        },
        # REMOTE-7: honeypot endpoint'leri — her zaman aktif, kanal/mod'dan bağımsız
        {
            "name": "honeypot",
            "enabled": lambda: True,
            "router_module": "backend.routers.honeypot_router",
            "router_prefix": "",
        },
        {
            "name": "schedule",
            "enabled": lambda: True,
            "router_module": "backend.routers._schedule_router",
            "router_prefix": "",
        },
        # OWNER-APPROVAL-1: yerel süreçlerin sahibe Evet/Hayır sorusu (yalnız localhost)
        {
            "name": "owner_approval",
            "enabled": lambda: True,
            "router_module": "backend.routers.internal_approval_router",
            "router_prefix": "",
        },
        # ── Webhook proxy (her zaman aktif, startup/shutdown var) ──────────
        {
            "name": "webhook_proxy",
            "enabled": lambda: True,
            "startup": webhook_proxy.lifecycle_startup,
            "shutdown": webhook_proxy.lifecycle_shutdown,
        },
        # ── Messenger router'ları ──────────────────────────────────────────
        {
            "name": "whatsapp",
            "enabled": lambda: settings.messenger_type.lower() == "whatsapp",
            "router_module": "backend.routers.whatsapp_router",
            "router_prefix": "/whatsapp",
        },
        {
            "name": "telegram",
            "enabled": lambda: settings.messenger_type.lower() == "telegram",
            "router_module": "backend.routers.telegram_router",
            "router_prefix": "/telegram",
        },
        # ── İsteğe bağlı özellikler ───────────────────────────────────────
        {
            "name": "desktop",
            "enabled": lambda: settings.desktop_enabled,
            "router_module": "backend.routers.desktop_router",
            "router_prefix": "",
        },
        {
            "name": "terminal",
            "enabled": lambda: not settings.restrict_shell,
            "router_module": "backend.routers.terminal_router",
            "router_prefix": "",
        },
        {
            "name": "browser",
            "enabled": lambda: settings.browser_enabled,
            "router_module": "backend.routers.browser_router",
            "router_prefix": "",
            "shutdown": browser.lifecycle_shutdown,
        },
        {
            "name": "remote_client",
            "enabled": lambda: settings.remote_client_enabled,
            "router_module": "backend.routers.remote",
            "router_prefix": "",
        },
        # RCC-2: uzak Claude Code makinesi ↔ 99-root HTTP yüzeyi. Varsayılan
        # kapalı (remote_cc_enabled=false); açıkken de `/cc-on` ile gate
        # açılana kadar tüm route'lar 503 döner (bkz. routers/remote_cc/).
        {
            "name": "remote_cc",
            "enabled": lambda: settings.remote_cc_enabled,
            "router_module": "backend.routers.remote_cc",
            "router_prefix": "/remote-cc",
            "startup": remote_cc.lifecycle_startup,
            "shutdown": remote_cc.lifecycle_shutdown,
        },
        {
            "name": "scheduler",
            "enabled": lambda: settings.scheduler_enabled,
            "startup": scheduler.lifecycle_startup,
            "shutdown": scheduler.lifecycle_shutdown,
        },
        # GITGATE-4: git.example.invalid → Gitea reverse-proxy. Path prefix DEĞİL,
        # Host-bazlı mount (cloudflared aynı porta hem agent hem git hostname'ini
        # gönderir; ikisi Host header'ıyla ayrılır — bkz. router_module docstring).
        {
            "name": "git_gate_proxy",
            "enabled": lambda: settings.git_gate_enabled and bool(settings.git_gate_public_hostname),
            "router_module": "backend.routers.git_gate_proxy_router",
            "host": settings.git_gate_public_hostname,
            "shutdown": git_gate.lifecycle_shutdown,
        },
    ]


# Modül yüklendiğinde registry oluşturulur (settings singleton hazır olmalı).
# main.py bu modülü app nesnesi oluşturulduktan sonra import eder → sorun yok.
FEATURE_REGISTRY: list[FeatureManifest] = []


def _ensure_registry() -> list[FeatureManifest]:
    """Registry henüz oluşturulmamışsa oluştur ve döndür."""
    global FEATURE_REGISTRY
    if not FEATURE_REGISTRY:
        FEATURE_REGISTRY = _build_registry()
    return FEATURE_REGISTRY


# ── Yardımcı fonksiyonlar — main.py tarafından çağrılır ──────────────────────

def _mount_order(registry: list[FeatureManifest]) -> list[FeatureManifest]:
    """Router manifest'lerini kayıt sırasına diz: Host-mount'lar path router'larından ÖNCE.

    SEC-SKILL-P16A-002: Starlette rota tablosunu sırayla gezer ve ilk tam eşleşmeyi
    seçer; Host kısıtı olmayan path router'ı (`/internal/*`, `/agent/*` …) her Host'ta
    eşleşir. Host-mount'lar sonra eklenirse ajan rotaları kamuya açık site ve git alan
    adlarında da çözülür. Önce eklenince o alan adına gelen her istek yalnız kendi
    sub-app'ine düşer (orada yoksa 404); diğer Host'larda davranış değişmez. Sıralama
    kararlıdır — her grubun kendi içindeki registry sırası korunur.
    """
    routable = [m for m in registry if "router_module" in m]
    return [m for m in routable if m.get("host")] + [m for m in routable if not m.get("host")]


def register_routers(app: Any) -> None:
    """Tüm aktif feature router'larını FastAPI app'e kaydet (Host-mount'lar önce)."""
    registry = _ensure_registry()
    for manifest in _mount_order(registry):
        enabled_fn: Callable[[], bool] = manifest.get("enabled", lambda: True)
        if not enabled_fn():
            continue
        module_path: str = manifest["router_module"]
        attr: str = manifest.get("router_attr", "router")
        prefix: str = manifest.get("router_prefix", "")
        host: str = manifest.get("host", "")
        name: str = manifest.get("name", module_path)
        try:
            mod = importlib.import_module(module_path)
            router_obj = getattr(mod, attr)
            if host:
                # Path prefix değil, Host header'a göre mount (GITGATE-4) —
                # aynı porta gelen farklı hostname'ler ayrı ASGI app'lere gider.
                app.host(host, router_obj)
                logger.info("Feature router kaydedildi: %s → host=%s", name, host)
                continue
            if prefix:
                app.include_router(router_obj, prefix=prefix)
            else:
                app.include_router(router_obj)
            logger.info("Feature router kaydedildi: %s → %s", name, prefix or "/")
        except Exception as exc:
            logger.error("Feature router kayıt hatası [%s]: %s", name, exc, exc_info=True)
            raise


async def run_startup_hooks() -> None:
    """Tüm aktif feature'ların startup hook'larını sırayla çalıştır."""
    registry = _ensure_registry()
    for manifest in registry:
        enabled_fn: Callable[[], bool] = manifest.get("enabled", lambda: True)
        if not enabled_fn():
            continue
        startup_fn = manifest.get("startup")
        if startup_fn is None:
            continue
        name: str = manifest.get("name", "?")
        try:
            logger.info("Feature startup: %s", name)
            await startup_fn()
        except Exception as exc:
            logger.error("Feature startup hatası [%s]: %s", name, exc, exc_info=True)
            raise


async def run_shutdown_hooks() -> None:
    """Tüm aktif feature'ların shutdown hook'larını LIFO sırasıyla çalıştır."""
    registry = _ensure_registry()
    for manifest in reversed(registry):
        enabled_fn: Callable[[], bool] = manifest.get("enabled", lambda: True)
        if not enabled_fn():
            continue
        shutdown_fn = manifest.get("shutdown")
        if shutdown_fn is None:
            continue
        name: str = manifest.get("name", "?")
        try:
            logger.info("Feature shutdown: %s", name)
            await shutdown_fn()
        except Exception as exc:
            logger.warning("Feature shutdown hatası [%s]: %s", name, exc)
            # Shutdown'da hata diğer shutdown'ları bloklamaz — devam et
