"""FastAPI uygulama giriş noktası.

Sorumluluk: app oluşturma, middleware, router kayıt, startup/shutdown.
İş mantığı bu dosyada olmaz — router ve feature modüllerine ait.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from .config import settings
from .logging_config import configure_logging
from .task_lifecycle import cancel_and_wait

logger = logging.getLogger(__name__)


async def _startup_message() -> str:
    """Proxy URL'sini okuyup açılış mesajı oluştur."""
    from .features import webhook_proxy
    from .i18n import t
    public_url = webhook_proxy.get_public_url()
    if public_url:
        return t("main.started_with_url", "tr", url=f"{public_url}/whatsapp/webhook")
    return t("main.started", "tr")


async def _notify(text: str) -> None:
    """Owner'a bildirim gönder. Hata olursa sessizce geç — lifecycle'ı bloklamaz."""
    if not settings.owner_id:
        return
    try:
        from .adapters.messenger import get_messenger
        await get_messenger().send_text(settings.owner_id, text)
    except Exception as e:
        logger.warning("Lifecycle bildirimi gönderilemedi: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup ve shutdown hook'ları."""
    configure_logging(level=settings.log_level)
    logger.info("BalGPT başlatılıyor (port %d)", settings.port)

    # Güvenlik doğrulaması — SRP: tüm mantık Settings.validate_for_environment()'ta
    settings.validate_for_environment()

    # Birbirine bağlı ayarların tutarlılığı (yalnız uyarı) — BRIDGE-TIMEOUT-INVARIANT-1
    from .config_checks import run_config_checks
    run_config_checks(settings)

    # FEAT-3: Aktif yetenek kısıtlamalarını logla
    from .guards import get_capability_guard
    get_capability_guard().log_active_restrictions()

    # DB şemasını oluştur / güncelle
    from .store.sqlite_store import init_db, init_db_migrations
    init_db()
    init_db_migrations()
    logger.info("SQLite DB hazır")

    # FEAT-6: Kalıcı model tercihini yükle — restart sonrası korunur
    try:
        from .store.repositories.settings_repo import _sync_user_setting_get
        from .guards.runtime_state import set_active_model
        saved_model = _sync_user_setting_get(settings.owner_id, "model")
        if saved_model:
            set_active_model(saved_model)
            logger.info("Kullanıcı model tercihi yüklendi: %s", saved_model)
    except Exception as exc:
        logger.warning("Model tercihi yüklenemedi: %s", exc)

    # Kalıcı effort tercihini yükle — Claude Code CLI --effort flag'i için
    try:
        from .store.repositories.settings_repo import _sync_user_setting_get
        from .guards.runtime_state import set_active_effort
        saved_effort = _sync_user_setting_get(settings.owner_id, "effort")
        if saved_effort:
            set_active_effort(saved_effort)
            logger.info("Kullanıcı effort tercihi yüklendi: %s", saved_effort)
    except Exception as exc:
        logger.warning("Effort tercihi yüklenemedi: %s", exc)

    # Kalıcı Extended Thinking toggle tercihini yükle
    try:
        from .store.repositories.settings_repo import _sync_user_setting_get
        from .guards.runtime_state import set_active_thinking
        saved_thinking = _sync_user_setting_get(settings.owner_id, "thinking")
        if saved_thinking is not None:
            set_active_thinking(saved_thinking == "1")
            logger.info("Kullanıcı thinking tercihi yüklendi: %s", saved_thinking == "1")
    except Exception as exc:
        logger.warning("Thinking tercihi yüklenemedi: %s", exc)

    # RVOICE-3 §5.9: Kalıcı voice runtime switch'ini yükle — .env VOICE_ENABLED
    # varsayılanı belirler, DB'de kayıtlı web tercihi varsa onu ezer.
    try:
        from .store.repositories.settings_repo import _sync_user_setting_get
        from .guards.runtime_state import set_voice_runtime_enabled
        set_voice_runtime_enabled(settings.voice_enabled)
        saved_voice_enabled = _sync_user_setting_get(settings.owner_id, "voice_enabled")
        if saved_voice_enabled is not None:
            set_voice_runtime_enabled(saved_voice_enabled == "1")
        logger.info(
            "Voice runtime switch yüklendi: %s",
            saved_voice_enabled == "1" if saved_voice_enabled is not None else settings.voice_enabled,
        )
    except Exception as exc:
        logger.warning("Voice runtime switch yüklenemedi: %s", exc)

    # RVOICE-5 §5.6: Kalıcı "sormadan paralel başlat" tercihini yükle — varsayılan
    # False (teyitli); DB'de kayıt yoksa öntanımlı kapalı kalır.
    try:
        from .store.repositories.settings_repo import _sync_user_setting_get
        from .guards.runtime_state import set_voice_auto_parallel_enabled
        saved_auto_parallel = _sync_user_setting_get(settings.owner_id, "voice_auto_parallel")
        if saved_auto_parallel is not None:
            set_voice_auto_parallel_enabled(saved_auto_parallel == "1")
            logger.info("Voice 'sormadan paralel başlat' tercihi yüklendi: %s", saved_auto_parallel == "1")
    except Exception as exc:
        logger.warning("Voice auto-parallel tercihi yüklenemedi: %s", exc)

    # REMOTE-CF-4: Public gate (kill-switch) her zaman kapalı başlar — DB'deki
    # son durum (yalnızca denetim amaçlı) kasıtlı olarak geri yüklenmez;
    # burada "0" ile ezilerek runtime state ile senkron tutulur.
    try:
        from .store.repositories.settings_repo import _sync_user_setting_set
        _sync_user_setting_set(settings.owner_id, "public_gate_open", "0")
    except Exception as exc:
        logger.warning("Public gate durumu sıfırlanamadı: %s", exc)

    # Stale "running" agent run'larını temizle — önceki servis çökmesinden kalabilir
    try:
        from .store._connection import _conn as _db_conn
        with _db_conn() as _con:
            _cur = _con.execute(
                "UPDATE agent_runs SET status='failed', output='Servis yeniden başlatıldı'"
                " WHERE status IN ('running', 'pending')"
            )
            _stale = _cur.rowcount
        if _stale:
            logger.warning("Başlangıç temizliği: %d stale agent_run 'failed' olarak işaretlendi", _stale)
    except Exception as _cleanup_exc:
        logger.warning("Stale agent_run temizliği başarısız: %s", _cleanup_exc)

    # AUDIT-001: Aynı temizlik remote_cc_jobs için de gerekli — restart'ta
    # 'queued'/'running' kalan job'lar aksi halde sonsuza dek öyle kalır ve
    # `rcc job <id>` long-poll'u hiç terminal duruma ulaşmayan bir kaydı
    # sürekli sorgulayarak kapıyı (idle auto-close) beslemeye devam eder.
    try:
        import json as _json
        import time as _time
        from .store._connection import _conn as _db_conn
        _result = _json.dumps({"error": "service_restarted"}, ensure_ascii=False)
        with _db_conn() as _con:
            _cur = _con.execute(
                "UPDATE remote_cc_jobs SET status='failed', result=?, finished_at=?"
                " WHERE status IN ('queued', 'running')",
                (_result, _time.time()),
            )
            _stale_jobs = _cur.rowcount
        if _stale_jobs:
            logger.warning(
                "Başlangıç temizliği: %d stale remote_cc_job 'failed' olarak işaretlendi", _stale_jobs
            )
    except Exception as _cleanup_exc:
        logger.warning("Stale remote_cc_job temizliği başarısız: %s", _cleanup_exc)

    # MOD-10: Feature registry startup hook'ları (scheduler, webhook_proxy, ...)
    from .features._registry import run_startup_hooks
    await run_startup_hooks()

    # Telegram komut menüsünü senkronize et — her restart'ta otomatik güncellenir
    if settings.messenger_type == "telegram":
        from .services.telegram_command_sync import TelegramCommandSyncer
        try:
            await TelegramCommandSyncer().sync()
        except Exception as exc:
            logger.warning("Telegram komut menüsü senkronizasyonu başarısız: %s", exc)

    # Açılış bildirimi — proxy URL'sini de içerir (webhook_proxy start sonrası)
    await _notify(await _startup_message())

    # Periyodik session temizliği başlat (her saat)
    async def _session_cleanup_loop():
        from .guards import get_session_mgr
        from .whatsapp.cloud_api import evict_outbound_cache
        while True:
            await asyncio.sleep(3600)
            try:
                cleaned = await get_session_mgr().cleanup_expired()
                if cleaned:
                    logger.info("Session temizlendi: %d adet", cleaned)
                evict_outbound_cache()  # R6: uzun inaktifte outbound lock sızıntısını önle
            except Exception as exc:
                # BUG-A4: loop ölmeden devam et — bir sonraki saatte tekrar dener
                logger.error("Session cleanup döngüsünde beklenmedik hata: %s", exc, exc_info=True)

    cleanup_task = asyncio.create_task(_session_cleanup_loop())

    # REMOTE-CF-4: Public gate 60 dk activity-idle-timeout döngüsü
    # REMOTE-CF-5: kapanmadan PUBLIC_GATE_WARNING_LEAD_SECONDS (5 dk) önce owner'a
    # bir kerelik uyarı gönderilir ("/public-extend ile uzat"); uzatma/aktivite
    # gelirse warning flag'i sıfırlanır ve döngü tekrar bekler.
    async def _public_gate_idle_loop():
        from .guards.runtime_state import (
            PUBLIC_GATE_IDLE_TIMEOUT_SECONDS,
            PUBLIC_GATE_WARNING_LEAD_SECONDS,
            get_public_gate_idle_seconds,
            is_public_gate_open,
            is_public_gate_warning_sent,
            mark_public_gate_warning_sent,
            pop_active_remote_sockets,
            set_public_gate_open,
        )
        from .i18n import t as _t
        from .store.repositories.settings_repo import user_setting_set
        while True:
            await asyncio.sleep(60)
            try:
                if not is_public_gate_open():
                    continue
                idle = get_public_gate_idle_seconds()
                if idle < PUBLIC_GATE_IDLE_TIMEOUT_SECONDS - PUBLIC_GATE_WARNING_LEAD_SECONDS:
                    continue
                if idle < PUBLIC_GATE_IDLE_TIMEOUT_SECONDS:
                    if not is_public_gate_warning_sent():
                        mark_public_gate_warning_sent()
                        logger.info("Public gate 5 dk içinde kapanacak — owner'a uyarı gönderildi")
                        await _notify(_t("remote.gate_closing_soon_warning", "tr"))
                    continue
                set_public_gate_open(False)
                await user_setting_set(settings.owner_id, "public_gate_open", "0")
                for ws in pop_active_remote_sockets():
                    try:
                        await ws.close(code=1001)
                    except Exception:
                        pass
                logger.info("Public gate 60 dk activity-idle-timeout nedeniyle otomatik kapatıldı")
                await _notify(_t("remote.gate_idle_closed", "tr"))
            except Exception as exc:
                logger.error("Public gate idle-timeout döngüsünde beklenmedik hata: %s", exc, exc_info=True)

    gate_idle_task = asyncio.create_task(_public_gate_idle_loop())

    # SRP-1: Bridge izleme BridgeMonitor sınıfına taşındı
    from .services.bridge_monitor import BridgeMonitor
    bridge_monitor = BridgeMonitor(settings.claude_bridge_url, _notify)
    await bridge_monitor.start()

    # Otomatik güncel model kataloğu: yalnızca Anthropic backend + API key varsa
    # (Ollama/Gemini kullanan biri Claude model bildirimi almasın) ve owner_id
    # tanımlıysa (bildirim gidecek biri yoksa çalıştırmanın anlamı yok).
    # BUG-DATA-3: log tablolarını (messages/bridge_calls/token_usage/agent_runs)
    # periyodik buda — aksi halde DB sınırsız büyür.
    db_retention = None
    if settings.db_retention_days > 0:
        from .services.db_retention import DbRetentionService
        db_retention = DbRetentionService(
            settings.db_retention_days, settings.db_retention_interval_hours,
        )
        await db_retention.start()

    model_catalog_refresher = None
    if settings.llm_backend.lower() == "anthropic" and settings.anthropic_api_key.get_secret_value() and settings.owner_id:
        from .services.model_catalog_refresher import ModelCatalogRefresher
        model_catalog_refresher = ModelCatalogRefresher(
            _notify, settings.model_catalog_refresh_hours * 3600,
        )
        await model_catalog_refresher.start()

    yield

    # Kapatma bildirimi — her şeyden ÖNCE gönderilmeli
    from .i18n import t as _t
    await _notify(_t("main.stopping", "tr"))

    # Aktif scan varsa iptal et — uvicorn background task beklemeye takılmasın
    try:
        from .guards.runtime_state import request_scan_cancel
        request_scan_cancel()
    except Exception:
        pass

    # Arka plan görevlerini durdur
    await cancel_and_wait(cleanup_task)
    await cancel_and_wait(gate_idle_task)
    await bridge_monitor.stop()
    if db_retention is not None:
        await db_retention.stop()
    if model_catalog_refresher is not None:
        await model_catalog_refresher.stop()

    # MOD-10: Feature registry shutdown hook'ları — LIFO sırası
    from .features._registry import run_shutdown_hooks
    await run_shutdown_hooks()
    logger.info("Ajan kapatılıyor")


app = FastAPI(
    title="BalGPT API",
    docs_url=None,       # Swagger kapalı (güvenlik)
    redoc_url=None,
    lifespan=lifespan,
)

# SEC-H2: X-Forwarded-For yalnızca 127.0.0.1 (local proxy) kaynağında güvenilir;
# dış kaynaklı sahte header'lar yok sayılır → rate limiter IP spoofing bypass engellenir
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=["127.0.0.1"])
# REMOTE-CF-2-FIX-2: ProxyHeadersMiddleware, X-Forwarded-For güvenilir olduğunda
# request.client.host'u ziyaretçinin gerçek IP'siyle değiştirir — cf_guard'ın ham
# TCP peer'a ihtiyacı olduğundan, bu middleware ProxyHeadersMiddleware'den SONRA
# eklenerek daha dış katmanda çalışır ve mutasyondan önceki değeri saklar.
from .routers._cf_guard import RawPeerCaptureMiddleware  # noqa: E402
app.add_middleware(RawPeerCaptureMiddleware)

# RCC-6: `/remote-cc/*`'a düşen HER isteği (reddedilenler dahil) audit logla —
# global eklenir çünkü reddedilen istekler (cf_guard/gate/JWT/rate-limit)
# route handler'ına hiç ulaşmadan HTTPException fırlatır; yalnızca bu path
# prefix'i için aktif olur, diğer trafik için no-op'tur (bkz. o dosyanın
# docstring'i). RawPeerCaptureMiddleware'den SONRA eklenir — scope["raw_client"]
# okunuyor, ondan önce set edilmiş olmalı.
from .routers.remote_cc._audit_middleware import RemoteCcAuditMiddleware  # noqa: E402
app.add_middleware(RemoteCcAuditMiddleware)

# RWEB-SESS-1: kayan oturum — geçerli `remote_session` cookie'si taşıyan her
# `/remote/*` isteğinde token'ın `last_activity` damgası yenilenir (mutlak 8
# saatlik tavan değişmez). Route dependency'si yerine middleware kullanılmasının
# gerekçesi o dosyanın docstring'inde; yalnızca `/remote` prefix'i için aktif,
# diğer tüm trafik (ve `/remote-cc/*`) için no-op'tur.
from .routers.remote._sliding_session import RemoteSlidingSessionMiddleware  # noqa: E402
app.add_middleware(RemoteSlidingSessionMiddleware)

# S8414: CORS EN SON eklenir → en dış katman. İçeride kalsaydı dış katmanların ürettiği
# yanıtlar (ret, hata) CORS başlığı almaz, ön uçuş istekleri bütün zinciri gereksiz geçerdi.
_cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()] or ["http://localhost:5678"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Api-Key"],
)

# ── Router kayıtları — MOD-10: Feature registry üzerinden ───────────────────
from .features._registry import register_routers  # noqa: E402

register_routers(app)


def _get_public_url() -> str:
    try:
        from .features import webhook_proxy
        return webhook_proxy.get_public_url() or ""
    except Exception:
        return ""


@app.get("/health")
async def health():
    import httpx
    bridge_ok = False
    bridge_detail: str | None = None
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(f"{settings.claude_bridge_url}/health")
        bridge_ok = r.status_code == 200
        if bridge_ok:
            try:
                bridge_detail = r.json().get("status")
            except (ValueError, Exception):
                bridge_detail = "parse_error"
        else:
            bridge_detail = f"http_{r.status_code}"
    except Exception as exc:
        bridge_detail = str(exc)[:80]

    from .store.sqlite_store import db_ping
    db_ok = await db_ping()

    if not settings.scheduler_enabled:
        scheduler_ok = True  # devre dışı = sorun yok
    else:
        from .features.scheduler import _scheduler
        scheduler_ok = _scheduler.running

    # R5: alt servis hatalarında "degraded" döndür
    overall = "ok" if (bridge_ok and db_ok and scheduler_ok) else "degraded"
    return {
        "status": overall,
        "service": "personal-agent",
        "bridge": "ok" if bridge_ok else "down",
        "bridge_detail": bridge_detail,
        "db": "ok" if db_ok else "down",
        "scheduler": "disabled" if not settings.scheduler_enabled else ("ok" if scheduler_ok else "down"),
        "public_url": _get_public_url(),
    }
