"""Claude Code Bridge istemcisi — iletim mantığını whatsapp_router'dan ayırır (REF-1/REF-3).

Sorumluluk (SRP / REFAC-9):
  - Mesajı Bridge'e veya beta modunda projenin FastAPI'sine iletmek
  - ConnectError için retry (BR-3)
  - Başarı / hata durumlarını loglamak
  - Hata mesajını kullanıcıya göndermek

Bölünmüş sorumluluklar:
  _bridge_helpers.py — dosya adı sanitizasyonu (PI-FIX-3) + CLAUDE.md önbelleği (K8)

Dışa açık API:
  forward(sender, text, session)        — lock dışarıda alınmış olmalı
  forward_locked(sender, text, session) — session kilidini kendisi alır
"""
from __future__ import annotations

import asyncio
import json as _json
import logging
import time

import httpx

from ..config import settings
from ..store.message_logger import log_bridge_call, log_outbound, _mask_phone
from ..adapters.messenger.messenger_factory import get_messenger, get_web_messenger
from ..guards.runtime_state import (
    get_active_web_session_id,
    register_bridge_query,
    finish_bridge_query,
)
from ..i18n import t
from ..store.sqlite_wrapper import store as _store  # DIP-V3: StoreProtocol uyumlu wrapper
from ._bridge_helpers import sanitize_filename as _sanitize_filename
from ._policy_fallback import FALLBACK_MODEL_LABEL, policy_fallback
from ..adapters.messenger import TypingMessenger

logger = logging.getLogger(__name__)

_TYPING_INTERVAL = 4.0  # Telegram typing action ~5 sn aktif; 4 sn'de yenile

# Part C: Bridge yanıtındaki `usage.input_tokens` (cumulative context — CLI
# --resume ile oturumun tamamını temsil eder) bu eşiği aşarsa web chat'e
# "compact edeyim mi?" sorusu gönderilir. Güncel Claude modellerinin çoğu
# ~200k bağlam penceresine sahip; %80'i pratik bir uyarı eşiği (CLI kendi
# native /compact'ını henüz zorunlu kılmadan önce kullanıcıya haber verir).
_CONTEXT_COMPACT_THRESHOLD_TOKENS = 160_000

# D4: Persistent connection pool — her forward() çağrısında yeni TCP bağlantısı açmaz.
# bridge_client_timeout uzun (varsayılan 7200 s, TIMEOUT-BUMP-2) olduğundan pool'un
# read_timeout'u da buna uygun.
_http_pool = httpx.AsyncClient(
    timeout=httpx.Timeout(
        connect=10.0,
        read=float(settings.bridge_client_timeout),
        write=30.0,
        pool=5.0,
    ),
    limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
)


async def _typing_loop(to: str) -> None:
    """Messenger TypingMessenger ise her _TYPING_INTERVAL saniyede typing action gönder."""
    messenger = get_messenger()
    if not isinstance(messenger, TypingMessenger):
        return
    while True:
        await messenger.send_typing(to)
        await asyncio.sleep(_TYPING_INTERVAL)


# ── SOLID-v2-3: Port keşfi helper ────────────────────────────────────
async def _discover_project_api_port(project_id: str) -> int | None:
    """Proje metadata'sından API servis portunu keşfeder. Bulunamazsa None döner."""
    project = await _store.project_get(project_id)
    if not project:
        return None
    try:
        meta = _json.loads(project.get("metadata") or "{}")
        api_svc = next((s for s in meta.get("services", []) if s.get("name") == "api"), None)
        return api_svc.get("port") if api_svc else None
    except Exception:
        return None


# BR-3: ConnectError retry parametreleri
_BRIDGE_CONNECT_RETRIES = 3
_BRIDGE_RETRY_WAITS = [2, 4]  # deneme arası bekleme (saniye)


def _derive_session_id(session: dict) -> str:
    """Bridge session_id'sini session state'ten türetir (forward() ile aynı mantık).

    RWEB-CONC-2: forward_locked/forward_document_locked bu değeri kilit anahtarının
    (sender:session_id) bir parçası olarak kullanır — aynı owner_id sender'ı paylaşan
    farklı Bridge session'ları (voice/Telegram/web chat) artık birbirini bloklamaz.
    """
    context = session.get("active_context", "main")
    web_session_id = get_active_web_session_id()
    return web_session_id or ("main" if context == "main" else context.replace(":", "_"))


async def send_permission_response(request_id: str, session_id: str, allowed: bool) -> bool:
    """Bridge'e araç onay/red kararını ilet (FEAT-4).

    Returns:
        True  — Bridge kararı kabul etti (bekleyen izin isteği çözüldü).
        False — Karar Bridge'e ulaşmadı: 404 (o session'da bekleyen istek yok —
                yanlış session_id ya da istek çoktan zaman aşımına düşmüş), 400
                veya bağlantı hatası.

    BUG-RTE-2: httpx 4xx'te exception atmaz; eskiden status hiç okunmuyordu ve
    çağıran taraf 404 aldığında bile kullanıcıya "araç onaylandı" diyordu —
    oysa Bridge onayı hiç görmediği için araç izin zaman aşımıyla otomatik
    reddediliyordu. Sonuç caller'a bildirilir ki kullanıcıya doğru bilgi gitsin.
    """
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"{settings.claude_bridge_url}/permission_response",
                headers={"X-Api-Key": settings.api_key.get_secret_value()},
                json={"session_id": session_id, "tool_use_id": request_id, "allowed": allowed},
            )
    except Exception as exc:
        logger.error("send_permission_response hatası: req=%s err=%s", request_id, exc)
        return False

    if r.status_code >= 400:
        logger.error(
            "send_permission_response Bridge tarafından işlenmedi: req=%s session_id=%s "
            "status=%d body=%s",
            request_id, session_id, r.status_code, r.text[:200],
        )
        return False
    return True


async def forward_locked(sender: str, text: str, session: dict) -> None:
    """Session kilidini alarak bridge'e ilet (dışarıdan lock alınmamışsa kullan).

    SEC-SCAN2-R17: Bridge down olduğunda sonsuz lock bekleme önlenir.
    Kilit alımına timeout uygulanır; süre aşılırsa hata mesajı döner.

    RWEB-CONC-2: Kilit anahtarı sender-only yerine sender:session_id — voice/
    Telegram/web chat gibi kanallar aynı owner_id sender'ı paylaşabilir ama
    farklı Bridge session'larında paralel çalışır (örn. paralel web_voice_*
    görevleri); sender-bazlı kilit bunları gereksiz yere serileştiriyordu.
    Aynı session_id'ye çift istek yine serileşir. Auth/session-state kilitleri
    (session_mgr.lock(sender) diğer çağrı yerlerinde) sender-bazlı kalır.
    """
    from ..guards import session_mgr

    # Timeout değeri olarak bridge_client_timeout'un %5'i veya min 30 saniye kullanılır.
    lock_timeout: float = max(30.0, settings.bridge_client_timeout * 0.05)
    lang = session.get("lang", "tr")
    lock_key = f"{sender}:{_derive_session_id(session)}"

    try:
        lock = session_mgr.lock(lock_key)
        await asyncio.wait_for(lock.acquire(), timeout=lock_timeout)
    except asyncio.TimeoutError:
        logger.error(
            "forward_locked: session lock zaman aşımı sender=%s timeout=%.0fs",
            sender[:6], lock_timeout,
        )
        # RWEB-FALSE-NEG-1: bu, önceki isteğin session kilidini hâlâ elinde
        # tutması demektir (bridge meşgul) — bir bağlantı/çökme hatası değil.
        # "connection_error" ("servis çökmüş olabilir, /restart et") yanlış
        # alarm veriyordu; doğru mesaj "unavailable" ("şu an yanıt vermiyor,
        # birazdan tekrar dene") — bkz. _error_message() fallback'i, satır ~484.
        await get_messenger().send_text(sender, t("bridge.unavailable", lang))
        return

    try:
        await forward(sender, text, session)
    finally:
        lock.release()


async def forward_document_locked(
    sender: str, media_id: str, filename: str, mime: str, session: dict
) -> None:
    """Yapısal belge verisini session kilidiyle ilet (injection scanner tetiklememek için).

    SEC-SCAN2-R17: forward_locked ile aynı timeout koruması uygulanır.
    RWEB-CONC-2: forward_locked ile aynı sender:session_id kilit anahtarı kullanılır.
    """
    from ..guards import session_mgr

    lock_timeout: float = max(30.0, settings.bridge_client_timeout * 0.05)
    lang = session.get("lang", "tr")
    lock_key = f"{sender}:{_derive_session_id(session)}"

    try:
        lock = session_mgr.lock(lock_key)
        await asyncio.wait_for(lock.acquire(), timeout=lock_timeout)
    except asyncio.TimeoutError:
        logger.error(
            "forward_document_locked: session lock zaman aşımı sender=%s timeout=%.0fs",
            sender[:6], lock_timeout,
        )
        # RWEB-FALSE-NEG-1: forward_locked ile aynı gerekçe — bridge meşgul,
        # çökmüş değil.
        await get_messenger().send_text(sender, t("bridge.unavailable", lang))
        return

    try:
        await forward_document(sender, media_id, filename, mime, session)
    finally:
        lock.release()


async def forward_document(
    sender: str, media_id: str, filename: str, mime: str, session: dict
) -> None:
    """Belge meta verisini proje API'sine veya ana bridge'e ilet.

    Proje bağlamında: /whatsapp/internal/message'a yapısal `document` alanıyla gönderir
    (text formatında göndermek injection scanner'ı tetikler — bkz. BR-DOC-1).
    Ana bridge'de: text açıklaması olarak iletir (Bridge metin tabanlı çalışır).
    """
    project_id = session.get("beta_project_id")

    if not project_id:
        # Ana mod — bridge metin tabanlı; açıklama metni kabul edilebilir
        # PI-FIX-3: filename üçüncü taraf içerik içerebilir — güvenli karakterler dışını temizle
        safe_filename = _sanitize_filename(filename)
        desc = f"[Kullanıcı dosya gönderdi: {safe_filename} ({mime}) media_id={media_id}]"
        await forward(sender, desc, session)
        return

    api_port = await _discover_project_api_port(project_id)
    if not api_port:
        lang = session.get("lang", "tr")
        await get_messenger().send_text(sender, t("bridge.doc_port_error", lang, id=project_id))
        return

    try:
        r = await _http_pool.post(
            f"http://localhost:{api_port}/whatsapp/internal/message",
            json={
                "sender":   sender,
                "text":     "",
                "document": {"media_id": media_id, "filename": filename, "mime_type": mime},
            },
        )
        r.raise_for_status()
    except Exception as exc:
        logger.error(
            "Belge iletim hatası: sender=%s error=%s", _mask_phone(sender), exc
        )
        lang = session.get("lang", "tr")
        await get_messenger().send_text(sender, t("bridge.doc_send_error", lang))


async def forward(sender: str, text: str, session: dict) -> None:
    """Bridge iletim iç mantığı — lock dışarıda alınmış olmalı."""
    context    = session.get("active_context", "main")
    web_session_id = get_active_web_session_id()
    session_id = _derive_session_id(session)
    project_id = session.get("beta_project_id")

    # RVOICE-15: bu sorguyu "aktif bridge sorguları" registry'sine kaydet —
    # VoiceConcierge (features/voice/concierge.py) durum sorularında bunu okur.
    register_bridge_query(session_id, sender, text, project_id)

    # RWEB-UI-4: web chat kaynaklıysa (web_session_id doluysa) tüm açık
    # sekmelere "bu sohbet meşgul" yayını yap — sidebar'da spinner göstermek için.
    if web_session_id:
        try:
            await get_web_messenger().send_query_status(session_id, True)
        except Exception as exc:
            logger.debug("query_status(running=True) gönderilemedi: %s", exc)

    t0 = time.monotonic()
    answer = ""
    typing_task = asyncio.create_task(_typing_loop(sender))
    try:
        if project_id:
            r = await _forward_to_project(_http_pool, project_id, sender, text)
        else:
            r = await _forward_to_main_bridge(_http_pool, session_id, text)

        r.raise_for_status()
        try:
            data = r.json()
        except (ValueError, Exception) as json_exc:
            logger.error(
                "Bridge JSON parse hatası: sender=%s body=%s error=%s",
                _mask_phone(sender), r.text[:200], json_exc,
            )
            raise
        answer = data.get("answer", "")

        if web_session_id:
            usage = data.get("usage") or {}
            input_tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
            if isinstance(input_tokens, int) and input_tokens >= _CONTEXT_COMPACT_THRESHOLD_TOKENS:
                try:
                    await get_web_messenger().send_compact_prompt(sender)
                except Exception as exc:
                    logger.debug("compact_prompt gönderilemedi: %s", exc)

        latency_ms = int((time.monotonic() - t0) * 1000)
        if settings.conv_history_enabled:
            log_bridge_call(
                sender=sender,
                session_id=session_id,
                prompt=text,
                response=answer,
                latency_ms=latency_ms,
                success=True,
            )

    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        logger.error(
            "Bridge hatası: sender=%s error_type=%s error=%s",
            _mask_phone(sender), type(exc).__name__, exc or repr(exc),
        )
        _resp = getattr(exc, "response", None)
        if _resp is not None:
            logger.error("Bridge yanıt gövdesi: %s", _resp.text[:500])
        if settings.conv_history_enabled:
            # PERF-OPT-6: str(exc) bazı httpx exception'larında boş dönebilir →
            # type adını öne koy; repr(exc) son çare olarak tam detay sağlar.
            _exc_str = str(exc)
            _err_detail = f"{type(exc).__name__}: {_exc_str}" if _exc_str else repr(exc)
            log_bridge_call(
                sender=sender,
                session_id=session_id,
                prompt=text,
                latency_ms=latency_ms,
                success=False,
                error_msg=_err_detail[:200],
            )
        lang = session.get("lang", "tr")
        # POLICY-FALLBACK-1: İçerik filtresi reddi → sorguyu tek seferlik Opus'a aktar.
        # Yalnızca ana bridge modunda (proje API'sinde model kavramı yok).
        if not project_id and policy_fallback.is_policy_refusal(exc):
            answer = await _attempt_policy_fallback(sender, text, session_id, lang)
        if not answer:
            msg = _error_message(exc, project_id, lang)
            await get_messenger().send_text(sender, msg)
            if settings.conv_history_enabled:
                log_outbound(sender, "text", "bridge_error_reply", context_id=context)
            return
    finally:
        typing_task.cancel()
        finish_bridge_query(session_id)
        if web_session_id:
            try:
                await get_web_messenger().send_query_status(session_id, False)
            except Exception as exc:
                logger.debug("query_status(running=False) gönderilemedi: %s", exc)

    # Bridge yanıtını gönder — send_text hataları bridge hatasıyla karışmasın
    if answer:
        # MSG-TRUNC-1: Gönderim öncesi yanıt uzunluğunu logla (truncation tespiti için).
        logger.info(
            "Yanıt gönderiliyor: sender=%s len=%d",
            _mask_phone(sender), len(answer),
        )
        try:
            await get_messenger().send_text(sender, answer)
            if settings.conv_history_enabled:
                log_outbound(sender, "text", answer, context_id=context)
        except Exception as send_exc:
            logger.error("Yanıt gönderilemedi: sender=%s error=%s", _mask_phone(sender), send_exc)
            # MSG-TRUNC-1: Kısmi gönderim sonrası kullanıcıya bildir (birden fazla parça varsa
            # ilk parça gönderilmiş olabilir; kullanıcı devam etmesi için bilgilendirilmeli).
            lang = session.get("lang", "tr")
            try:
                await get_messenger().send_text(sender, t("bridge.send_partial_error", lang))
            except Exception:
                pass


async def _forward_to_project(
    client: httpx.AsyncClient, project_id: str, sender: str, text: str
) -> httpx.Response:
    """Beta: mesajı projenin kendi FastAPI'sine yönlendir."""
    api_port = await _discover_project_api_port(project_id)
    if not api_port:
        raise RuntimeError(f"Proje API portu bulunamadı: {project_id}")
    return await client.post(
        f"http://localhost:{api_port}/whatsapp/internal/message",
        json={"sender": sender, "text": text},
    )


async def _attempt_policy_fallback(
    sender: str, text: str, session_id: str, lang: str
) -> str:
    """Policy reddi sonrası sorguyu tek seferlik fallback modele aktar (POLICY-FALLBACK-1).

    Kullanıcıya bilgi mesajı gönderir, aynı sorguyu model override ile yeniden
    dener. Başarılıysa yanıt metnini, başarısızsa boş string döndürür (çağıran
    taraf standart hata mesajına düşer). Kalıcı /model ayarı değişmez.
    """
    from ..guards.runtime_state import get_active_model

    fb_model = policy_fallback.fallback_model_for(
        get_active_model() or settings.default_model
    )
    if not fb_model:
        return ""  # aktif model zaten fallback — tekrar denemenin anlamı yok

    try:
        await get_messenger().send_text(
            sender, t("bridge.policy_fallback_notice", lang, model=FALLBACK_MODEL_LABEL)
        )
    except Exception:
        pass  # bilgi mesajı gönderilemese de retry denenir

    t0 = time.monotonic()
    try:
        r = await _forward_to_main_bridge(_http_pool, session_id, text, model_override=fb_model)
        r.raise_for_status()
        answer = r.json().get("answer", "")
    except Exception as retry_exc:
        logger.error(
            "Policy fallback retry başarısız: sender=%s model=%s error=%s",
            _mask_phone(sender), fb_model, retry_exc,
        )
        return ""

    if answer and settings.conv_history_enabled:
        log_bridge_call(
            sender=sender,
            session_id=session_id,
            prompt=text,
            response=answer,
            latency_ms=int((time.monotonic() - t0) * 1000),
            success=True,
        )
    return answer


async def _forward_to_main_bridge(
    client: httpx.AsyncClient, session_id: str, text: str, model_override: str = ""
) -> httpx.Response:
    """Ana mod: 99-root bridge — ConnectError'da retry.

    model_override: POLICY-FALLBACK-1 — dolu ise aktif /model ayarı yerine
    bu model tek seferlik kullanılır (runtime_state'e yazılmaz).
    """
    from ..guards.runtime_state import get_active_effort, get_active_model, get_active_thinking
    from ..app_types import ACTIVE_CONTEXT_PATH
    active_model = model_override or get_active_model() or settings.default_model
    active_effort = get_active_effort()
    active_thinking = get_active_thinking()
    # CTX-LOSS-1: CLAUDE.md gönderilmiyor — Claude Code CLI cwd'deki CLAUDE.md'yi
    # otomatik yüklüyor; init_prompt'a tekrar koymak çift bağlam (~6800 token/sorgu) yaratıyordu.
    body: dict = {"session_id": session_id, "message": text, "init_prompt": ""}
    if active_model:
        body["model"] = active_model
    # Thinking iki bağımsız ayar: effort seviyesi + on/off. Thinking off iken
    # effort gönderilmez (VS Code UX'iyle birebir aynı davranış).
    if active_thinking and active_effort:
        body["effort"] = active_effort
        body["thinking"] = True
    # RVOICE-10: sesli görev açıkça bir projeye bağlıysa (features/voice/
    # project_context.py + guards/runtime_state.py::voice_task_project_context),
    # global active_context.json fallback'i BAŞTAN atlanır — paralel farklı-
    # proje sesli görevlerde çapraz bağlam sızmasının önlenmesi bunun tek
    # amacı. Bridge tarafı allowedRoots (ROOT_DIR/PROJECTS_DIR) doğrulamasını
    # bu path için de normal project_path akışıyla AYNI şekilde uygular
    # (server.js query endpoint'i) — burada ek bir kök kısıtı uygulanmaz.
    from ..guards.runtime_state import get_active_voice_task_project
    _voice_project = get_active_voice_task_project()
    if _voice_project and _voice_project.get("path"):
        body["project_path"] = _voice_project["path"]
    else:
        # ROOT-PROJECT-CTX: aktif proje cascading lookup (active_root_project →
        # active_project fallback). Bridge allowedRoots yalnızca ROOT_DIR +
        # PROJECTS_DIR'ı kabul eder; yalnızca ROOT_DIR altındaki path'leri açıkça
        # gönder — harici projeler için Bridge kendi active_context.json
        # fallback'ini kullanır.
        try:
            from ..app_types import ACTIVE_CONTEXT_PATH as _CTX_PATH
            from ..guards.commands._root_project_helpers import get_active_root_project
            _root_dir = _CTX_PATH.parent.parent  # 99-root dizini
            _active = get_active_root_project() or {}
            _project_path = _active.get("path", "")
            if _project_path:
                from pathlib import Path as _Path
                _pp = _Path(_project_path).resolve()
                if str(_pp).startswith(str(_root_dir) + "/") or _pp == _root_dir:
                    body["project_path"] = str(_pp)
        except Exception:
            pass  # helper veya dosya hatası — sessizce devam et
    # Her ana sohbet sorgusu için aktif model/effort/thinking ayarlarını logla;
    # kullanıcı /model, /effort, /thinking değişikliklerinin Bridge'e gerçekten
    # yansıdığını doğrulayabilsin (scan/backlog trigger log'larıyla aynı pattern).
    logger.info(
        "bridge/query: session_id=%s len=%d model=%s effort=%s thinking=%s project_path=%s",
        session_id, len(text),
        active_model, active_effort, active_thinking,
        body.get("project_path", "—"),
    )
    r: httpx.Response | None = None
    for _attempt in range(_BRIDGE_CONNECT_RETRIES):
        try:
            r = await client.post(
                f"{settings.claude_bridge_url}/query",
                headers={"X-Api-Key": settings.api_key.get_secret_value()},
                json=body,
            )
            return r
        except httpx.TransportError as transport_exc:
            # TransportError: ConnectError, TimeoutException, ReadError ve diğer aktarım hatalarını kapsar.
            if _attempt < _BRIDGE_CONNECT_RETRIES - 1:
                wait = _BRIDGE_RETRY_WAITS[min(_attempt, len(_BRIDGE_RETRY_WAITS) - 1)]
                logger.warning(
                    "Bridge %s — %ds sonra tekrar deneniyor (deneme %d/%d)",
                    type(transport_exc).__name__, wait, _attempt + 1, _BRIDGE_CONNECT_RETRIES,
                )
                await asyncio.sleep(wait)
            else:
                raise  # tüm denemeler başarısız


def _error_message(exc: Exception, project_id: str | None, lang: str = "tr") -> str:
    """İstisna türüne göre kullanıcıya gösterilecek hata metnini üretir."""
    # Anthropic Usage Policy reddi: CLI "unable to respond ... Usage Policy"
    # hatası döner, Bridge bunu HTTP 500 gövdesinde iletir. Genel "ajan yanıt
    # vermiyor" mesajı yanıltıcı olur — kullanıcıya yeniden ifade etmesini söyle.
    # (Fallback denemesi de başarısız olduysa buraya düşülür — POLICY-FALLBACK-1.)
    if policy_fallback.is_policy_refusal(exc):
        return t("bridge.policy_refusal", lang)
    err_str = str(exc).lower()
    if "timeout" in err_str:
        return t("bridge.timeout", lang)
    if project_id and ("connection refused" in err_str or "connect" in err_str):
        project_name = project_id
        try:
            from ..store.repositories.project_repo import _sync_project_get
            _p = _sync_project_get(project_id)
            if _p:
                project_name = _p["name"]
        except (OSError, ValueError, KeyError):
            pass
        return t("bridge.project_offline", lang, name=project_name)
    if "connection" in err_str or "connect" in err_str:
        return t("bridge.connection_error", lang)
    return t("bridge.unavailable", lang)
