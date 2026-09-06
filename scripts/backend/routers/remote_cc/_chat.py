"""`POST /remote-cc/chat` — soru VEYA serbest görev talimatı → Bridge köprüsü (RCC-5).

Uzak makinedeki Claude Code bu uç noktayla 99-root'un root ajanına (Bridge)
hem soru sorabilir hem serbest metin bir görev yaptırabilir — ikisi de aynı
Bridge `/query` çağrısıdır, ayrım yalnızca cevabın nasıl beklendiğidir (bkz.
research/remote-cc-api_2026-08-10.md §3.1). `_jobs.py` (RCC-3) ile aynı ince-
REST-katmanı deseni: iş mantığı burada (Bridge çağrısı + guardrail/needs_owner
ayrıştırma), job kalıcılığı `remote_cc_job_repo` (`_tools.py`'nin `backlog_run`
job'ıyla aynı create/update_status akışı), long-poll `RemoteCcJobService`
(RCC-3) — tekrar yazılmaz.

Oturum sürekliliği: `conversation_id` (istemci verir ya da sunucu üretir) →
Bridge session_id = `remote_cc_<client>_<conversation_id>`. WhatsApp'ın `main`
oturumundan tamamen ayrı bir Bridge session namespace'i — ana sohbet geçmişini
kirletmez (aynı ayrım gerekçesi `_bridge_client.py::_derive_session_id`'deki
web/Telegram/voice session'ları için de geçerli).

Guardrail sınırı: uzaktan gelen görevlerde TOTP akışı YOK. Bridge'e giden
mesaja `_REMOTE_TASK_SUFFIX` eklenir — CLAUDE.md'nin Guardrail kontrolü
kapsamına giren bir adımla karşılaşan Claude'a o adımı atlayıp yanıtının son
satırına `NEEDS_OWNER: <gerekçe>` yazmasını söyler; `_extract_needs_owner()`
bunu ayrıştırır (`backlog_executor/runner.py::_extract_status` ile aynı
tolere-edici son-satır tarama deseni). needs_owner tetiklenince owner'a
Telegram bilgisi HER ZAMAN gider — bu, `remote_cc_notify_owner`'ın kapsadığı
*rutin* başlangıç/bitiş bildiriminden (RCC-6) ayrı, ertelenemez bir güvenlik
uyarısıdır.

RCC-7 (bu dosyada tamamlandı): `_ChatRequest.callback_url` verilirse job
  done/failed olduğunda `features/remote_cc/job_callback.py::fire_job_callback`
  ile HMAC-imzalı webhook POST'u tetiklenir — polling (`GET /remote-cc/jobs/{id}`)
  birincil erişim yolu olarak kalır, bu tamamen opsiyonel bir ek bildirimdir.

RCC-6 (bu dosyada tamamlandı):
  - Chat soru/cevabının TAM metni `messages` tablosuna kaydedilir
    (`store/message_logger.py` mevcut deseniyle: `context_id="remote_cc"`,
    `sender=client_id`, direction in/out, `raw_json`'da conversation_id+job_id).
    `data/conv_history/remote_cc_*` (Bridge) yalnızca çalışma belleğidir (son 8
    tur) — kalıcı tam kayıt burasıdır.
  - Her job başlangıç/bitişinde rutin owner Telegram bildirimi
    (`settings.remote_cc_notify_owner` ile kapatılabilir) — needs_owner
    uyarısından AYRI, ertelenebilir bir bilgilendirmedir.
  - `request.state` üzerinden job_id/param özeti stash'i (`_audit_state.py`) —
    `outputs/logs/remote_cc.log`'a `RemoteCcAuditMiddleware` yazar (main.py'de
    global middleware, bu dosyaya dokunmaz). `request` parametresi BİLEREK
    `Request | None = None` — `test_remote_cc_chat.py` bu handler'ı FastAPI
    DI'ı bypass ederek request'siz doğrudan çağırıyor.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from ...app_types import ACTIVE_CONTEXT_PATH
from ...config import settings
from ...features.remote_cc.concurrency import get_remote_cc_chat_limiter
from ...features.remote_cc.job_callback import fire_job_callback
from ...features.remote_cc.job_service import get_remote_cc_job_service
from ...features.remote_cc.notify import get_remote_cc_notifier
from ...features.remote_cc.process_stamp import server_started_at
from ...features.remote_cc.session_naming import build_chat_session_id as _build_session_id
from ...guards.remote_cc_auth import RemoteCcTokenClaims
from ...guards.runtime_state import consume_remote_cc_job_cancel
from ...i18n import t
from ...security.secret_redactor import redact
from ...store import message_logger
from ._audit_state import stash_audit_state
from ._jwt_guard import remote_cc_jwt_guard
from ._request_meta import client_ip

logger = logging.getLogger(__name__)

_REQUIRED_SCOPE = "chat"
_MAX_WAIT_SECONDS = 120.0
# AUDIT-012: `message` için üst sınır. Bridge gövde limiti 2 MB (server.js
# `BODY_LIMIT`); 1 M karakter UTF-8'de bunun altında kalır. Sınır aşılırsa
# istemci sessiz bir 413/`failed` job yerine açıklayıcı bir 422 alır.
_MAX_MESSAGE_CHARS = 1_000_000
_INSUFFICIENT_SCOPE = HTTPException(status_code=403, detail="insufficient_scope")
# RCC-CAP-1: kapak + kuyruk doluyken. `Retry-After` bilerek var — `rcc`
# istemcisinin sözleşmesi: job OLUŞTURULMADI, bu süre sonra aynı isteği
# yeniden göndermek güvenlidir (bkz. features/remote_cc/concurrency.py).
_CHAT_RETRY_AFTER_SECONDS = 30
_CHAT_OVERLOADED = HTTPException(
    status_code=429,
    detail="chat_capacity_full",
    headers={"Retry-After": str(_CHAT_RETRY_AFTER_SECONDS)},
)

# RCC-CHAT-PROJECT-1: `project_id` verilmeyen çağrılarda Bridge'e gönderilecek
# açık cwd — `_bridge_client.py::_forward_to_main_bridge`'in "ROOT-PROJECT-CTX"
# yorumuyla aynı türetme (`ACTIVE_CONTEXT_PATH.parent.parent`). server.js'nin
# `/query`'sinde `project_path` boş gelirse CMD-PROJ-MERGE-1 fallback'i devreye
# girip `active_context.json`daki global `active_project`i kullanır — WhatsApp
# tarafında owner `/project X` seçtiğinde bu, remote_cc konuşmasının sessizce
# X'e kaymasına yol açardı. Burada HER ZAMAN açık bir `project_path` gönderilir
# (proje verilmişse onun yolu, verilmemişse bu kök) — server.js'nin fallback
# bloğuna hiç girilmez (explicit değer zaten öncelikli, bkz. server.js:1189).
_ROOT_DIR = str(ACTIVE_CONTEXT_PATH.parent.parent)

_NEEDS_OWNER_RE = re.compile(r"^NEEDS_OWNER:\s*(.+)$", re.IGNORECASE)

# RCC-CHAT-MODEL-1: model/effort — `_tools.py::_validate_effort`/server.js'in
# `--model` regex'iyle aynı desen, bilinçli olarak kopyalanmış (bkz. o
# dosyanın "Effort whitelist" yorumu — route dosyaları arası paylaşılan util
# modülü yok). Bridge'e alias DEĞİL tam model ID'si gider: server.js yalnızca
# bu regex'i kontrol eder, alias çözümlemesi yapmaz (`resolve_model_alias`
# yalnızca 99-root'un kendi `/model` komutu + backlog_run tool'un
# `BacklogExecutorAgent._resolve_model`'ı gibi iç çağrı yollarında devreye
# girer) — bu yüzden burada da alias çözümlenmez, yalnızca format doğrulanır.
_VALID_EFFORT_VALUES = frozenset({"low", "medium", "high", "xhigh", "max"})
_MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9_\-.]{1,64}$")


def _validate_effort(value: str | None) -> str | None:
    """Effort string'ini whitelist'e karşı doğrula; 'off'/boş → None."""
    if value is None:
        return None
    v = value.strip().lower()
    if not v or v == "off":
        return None
    if v not in _VALID_EFFORT_VALUES:
        raise ValueError(
            f"Geçersiz effort seviyesi: {value!r}. "
            f"Kabul edilenler: {sorted(_VALID_EFFORT_VALUES)} | off"
        )
    return v


def _validate_model(value: str | None) -> str | None:
    """Model ID'sini server.js'nin `--model` regex'ine karşı doğrula; boş → None."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if not _MODEL_ID_RE.match(v):
        raise ValueError(
            f"Geçersiz model ID formatı: {value!r}. "
            "Yalnızca alfanumerik, '_', '-', '.' karakterleri — 1-64 karakter."
        )
    return v

# server.js `/query` handler'ının Claude'a ilettiği ek talimat — scheduler.py'nin
# `_SCHEDULER_SUFFIX`'iyle aynı "bağlama göre davranışı geçici olarak override et"
# deseni. Guardrail bölümü CLAUDE.md'nin "Pre-Execution Guardrail Check"ini bu
# kanal için geçersiz kılar: orada tarif edilen TOTP akışı canlı bir WhatsApp/
# Telegram kullanıcısı varsayar, remote_cc job'larında böyle biri yoktur.
_REMOTE_TASK_SUFFIX = (
    "\n\n[UZAK GÖREV — REMOTE_CC]\n"
    "Bu istek owner'den WhatsApp/Telegram üzerinden DEĞİL, başka bir makinedeki "
    "Claude Code oturumundan REST API ile geldi; canlı bir kullanıcı beklemiyor. "
    "Araç bildirimi için WhatsApp/Telegram'a doğrudan mesaj GÖNDERME — yanıtın "
    "zaten çağırana iletilecek.\n"
    "TOTP doğrulama akışı bu kanalda YOKTUR. CLAUDE.md'nin Guardrail kontrolü "
    "veya GUARDRAILS.md kapsamına giren bir adımla (owner TOTP gerektiren işlem) "
    "karşılaşırsan o adımı YAPMA, TOTP isteme. Bunun yerine yanıtını normal "
    "şekilde tamamla ve yanıtının EN SON SATIRINA tam olarak "
    "`NEEDS_OWNER: <kısa gerekçe>` yaz (hangi adımı neden atladığını tek "
    "cümlede açıkla). Guardrail'e hiç takılmadıysan bu satırı EKLEME.\n"
    "Dosya oluşturduysan/değiştirdiysen yanıtında etkilenen dosyaların kısa "
    "bir özetini ver."
)


async def _require_chat_scope(
    claims: RemoteCcTokenClaims = Depends(remote_cc_jwt_guard),
) -> RemoteCcTokenClaims:
    if _REQUIRED_SCOPE not in claims.scope:
        raise _INSUFFICIENT_SCOPE
    return claims


router = APIRouter()


class _ChatRequest(BaseModel):
    message: str
    # Bridge session_id `^[a-zA-Z0-9_\-]{1,64}$` dışını 400 ile reddeder
    # (server.js) — istemcinin serbestçe seçtiği conversation_id bu yüzden
    # baştan dar bir karakter setiyle sınırlanır (slugify yerine reddet).
    conversation_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,32}$")
    # RCC-CHAT-PROJECT-1: opsiyonel, per-call — `conversation_id` ile kalıcı
    # eşleme KURULMAZ, her çağrıda yeniden değerlendirilir. Varlığı `chat()`
    # içinde `project_get()` ile doğrulanır (yoksa 422); DB'deki proje ID
    # formatı `project_repo.py::_PROJECT_ID_RE` ile sınırlı olduğundan burada
    # ayrıca bir pattern zorunlu kılınmaz — `backlog_run` tool'unun
    # `BacklogRunParams.project_id`'siyle aynı yaklaşım (varlık kontrolü,
    # biçim kontrolü değil).
    project_id: str | None = None
    wait_seconds: float = Field(default=0.0, ge=0.0, le=_MAX_WAIT_SECONDS)
    # RCC-7: job done/failed olduğunda opsiyonel webhook bildirimi. Burada yalnızca
    # temel biçim (https:// öneki) doğrulanır — host allowlist gönderim anında
    # job_callback.py içinde kontrol edilir (bkz. o modülün docstring'i).
    callback_url: str | None = Field(default=None, max_length=2048)
    # RCC-CHAT-MODEL-1: opsiyonel model/effort/thinking override — `_tools.py`'nin
    # `BacklogRunParams`'ıyla aynı üç alan sözleşmesi. `model`/`effort` geçersizse
    # `field_validator`'ın attığı `ValueError` FastAPI tarafından 422'ye çevrilir
    # (önceden bu alanlar hiç yoktu, bilinmeyen JSON alanları Pydantic'in
    # varsayılan davranışıyla sessizce yutuluyordu).
    model: str | None = None
    effort: str | None = None
    thinking: bool = False

    @field_validator("message")
    @classmethod
    def _check_message(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("message boş olamaz")
        if len(v) > _MAX_MESSAGE_CHARS:
            raise ValueError(
                f"message çok uzun: {len(v)} karakter, üst sınır "
                f"{_MAX_MESSAGE_CHARS} karakter — istemci metni bölmeli ya da "
                "dosyayı `file_put` ile gönderip yolunu referans vermeli"
            )
        return v

    @field_validator("callback_url")
    @classmethod
    def _check_callback_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not v.startswith("https://"):
            raise ValueError("callback_url https:// ile başlamalı")
        return v

    @field_validator("model")
    @classmethod
    def _check_model(cls, v: str | None) -> str | None:
        return _validate_model(v)

    @field_validator("effort", mode="before")
    @classmethod
    def _check_effort(cls, v):
        return _validate_effort(v)


class _ChatResponse(BaseModel):
    job_id: str
    conversation_id: str
    status: str
    answer: str | None = None
    needs_owner: bool = False
    needs_owner_reason: str | None = None
    error: str | None = None
    # AUDIT-015: `GET /jobs/{id}` ile aynı damga — `wait_seconds` dolduğu için
    # `queued` dönen bir `/chat` çağrısında istemci, poll'a başlarken
    # karşılaştıracağı ilk değeri buradan alır (bkz. `_jobs.py`).
    server_started_at: float = Field(default_factory=server_started_at)


def _extract_needs_owner(answer: str) -> tuple[str, str | None]:
    """Cevabın son boş olmayan satırı `NEEDS_OWNER: <gerekçe>` ise ayıklar.

    `backlog_executor/runner.py::_extract_status` ile aynı tolere-edici desen:
    markdown süslemesi (`**`/`` ` ``) soyulur, yalnızca SON boş-olmayan satır
    kontrol edilir. Eşleşme yoksa cevap değişmeden, gerekçe `None` döner.
    """
    lines = answer.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].strip().strip("*_`").strip()
        if not stripped:
            continue
        m = _NEEDS_OWNER_RE.match(stripped)
        if m:
            return "\n".join(lines[:i]).rstrip(), m.group(1).strip()
        break
    return answer, None


def _bridge_error_message(exc: Exception) -> str:
    """Bridge çağrısı başarısız olduğunda job.result'a yazılacak anlaşılır mesaj."""
    if isinstance(exc, httpx.TimeoutException):
        return f"Bridge zaman aşımına uğradı (>{settings.bridge_client_timeout}s)."
    if isinstance(exc, httpx.TransportError):
        return "Bridge'e bağlanılamadı (servis çalışmıyor olabilir)."
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Bridge hata döndürdü (HTTP {exc.response.status_code})."
    return f"{type(exc).__name__}: {exc}"


# Bridge'in hata gövdesinden log'a taşınacak azami karakter. server.js'in
# doğrulama yanıtları kısa JSON'lardır (`{"error": "..."}`), ama 500 yolu
# `err.message`'ı olduğu gibi döndürür ve o CLI stderr'i taşıyabilir — üst
# sınır, log satırının teşhisi kolaylaştırıp log'u şişirmemesi içindir.
_BRIDGE_ERROR_BODY_LIMIT = 500


def _bridge_error_detail(exc: Exception) -> str:
    """Bridge'in GERÇEK hata gövdesini log satırına taşır (yalnız log, istemciye DEĞİL).

    RCC-DIAG-2: `_bridge_error_message` istemciye yalnızca durum kodunu
    döndürür ("Bridge hata döndürdü (HTTP 400)."). 2026-08-27'deki arıza tam
    olarak bu yüzden uzun sürdü: `projects` tablosunda ölü kalmış bir proje
    yolu server.js'in `existsSync` kontrolüne takılıp `{"error": "Proje
    dizini bulunamadı"}` döndürüyordu, ama log'da yalnızca "HTTP 400" vardı —
    gerçek sebep ancak Bridge elle çağrılarak bulunabildi.

    Gövde İSTEMCİYE taşınmaz, bilerek: istemci yanıtı makineden çıkıp uzak
    bir makineye gider, log ise burada kalır. `security/secret_redactor`
    ile ÖNCE maskelenir — 500 yolundaki `err.message` CLI stderr'i (env
    dökümü, token) içerebilir; projedeki kural "maskele, sonra yaz".
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return ""
    try:
        body = exc.response.text or ""
    except Exception:  # noqa: BLE001 — gövde okunamazsa log satırı kaybolmasın
        return " bridge_status=%d bridge_body=<okunamadı>" % exc.response.status_code
    body = redact(" ".join(body.split()))
    if len(body) > _BRIDGE_ERROR_BODY_LIMIT:
        body = body[:_BRIDGE_ERROR_BODY_LIMIT] + "…(kırpıldı)"
    return f" bridge_status={exc.response.status_code} bridge_body={body or '<boş>'}"


async def _query_bridge(
    session_id: str,
    message: str,
    project_path: str,
    model: str | None = None,
    effort: str | None = None,
    thinking: bool = False,
) -> dict:
    """Bridge `/query`'ye tek seferlik istek — TAM yanıt dict'ini döndürür.

    `scheduler.py::_run_bridge_query` ile aynı bağımsız-httpx deseni —
    `_bridge_client.py`'nin WhatsApp sender/session/messenger bağımlılığı
    burada yok, remote_cc kendi izole session namespace'ini kullanır.
    `silent=True`: ara "Düşünüyorum…"/ilerleme bildirimleri WhatsApp'a
    gitmez (scheduler'daki gerekçeyle aynı — burada da canlı bir sohbet yok).

    RCC-CHAT-MODEL-1: `body["model"]`/`body["effort"]` eklenişi
    `backlog_executor/runner.py::_execute_item` (runner.py:488-494) ile
    birebir aynı desen — model tek başına eklenir, effort YALNIZCA
    thinking=True iken eklenir (VS Code UX'iyle aynı davranış). Dönüş tipi
    artık `str` değil ham Bridge yanıtı: `_run_chat_job`'ın `answer`'ın
    yanında `usage`/`model_id`'ye de ihtiyacı var (token kaydı için).

    RCC-CHAT-PROJECT-1: `project_path` her zaman doludur (çağıran taraf
    `chat()` proje verilmemişse `_ROOT_DIR`'a düşer) — bkz. modül başındaki
    `_ROOT_DIR` yorumu. `body["project_path"]` bilerek koşulsuz eklenir;
    boş string gönderilirse server.js'nin CMD-PROJ-MERGE-1 fallback'i
    devreye girer, tam da önlemek istediğimiz şey budur.
    """
    timeout = float(settings.bridge_client_timeout)
    body: dict = {
        "session_id": session_id,
        "message": message + _REMOTE_TASK_SUFFIX,
        "init_prompt": "",
        "silent": True,
        "project_path": project_path,
    }
    if model:
        body["model"] = model
    if effort and thinking:
        body["effort"] = effort
        body["thinking"] = True
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            f"{settings.claude_bridge_url}/query",
            headers={"X-Api-Key": settings.api_key.get_secret_value()},
            json=body,
        )
        resp.raise_for_status()
        return resp.json()


async def _notify_owner_needs_owner(
    client_id: str, conversation_id: str, job_id: str, reason: str, source_ip: str | None = None,
) -> None:
    """Ertelenemez güvenlik uyarısı — `remote_cc_notify_owner` ayarından bağımsız gider."""
    await get_remote_cc_notifier().security(
        "remote_cc.chat_needs_owner",
        source_ip=source_ip,
        client_id=client_id, conversation_id=conversation_id,
        job_id=job_id, reason=reason,
    )


def _preview(text: str, limit: int = 80) -> str:
    text = text.strip().replace("\n", " ")
    return text[:limit] + ("…" if len(text) > limit else "")


async def _notify_owner_job_started(
    client_id: str, job_id: str, message: str, source_ip: str | None = None,
) -> None:
    """Rutin başlangıç bildirimi (RCC-6) — `remote_cc_notify_owner` ile kapatılabilir.

    `_notify_owner_needs_owner`'dan AYRI: bu ertelenebilir bir bilgilendirmedir,
    güvenlik uyarısı değildir. RCC-DETECT-1: kaynak IP satırı eklendi ve
    gönderim hatası artık `logger.warning` (bkz. `features/remote_cc/notify.py`).
    """
    await get_remote_cc_notifier().routine(
        "remote_cc.chat_job_started",
        source_ip=source_ip,
        client_id=client_id, job_id=job_id, preview=_preview(message),
    )


async def _notify_owner_job_finished(
    client_id: str, job_id: str, status: str, summary: str, source_ip: str | None = None,
) -> None:
    """Rutin bitiş bildirimi (RCC-6) — `remote_cc_notify_owner` ile kapatılabilir."""
    await get_remote_cc_notifier().routine(
        "remote_cc.chat_job_finished",
        source_ip=source_ip,
        client_id=client_id, job_id=job_id, status=status, preview=_preview(summary),
    )


async def _record_chat_token_usage(job_id: str, model_id: str | None, usage: dict | None) -> None:
    """Bridge yanıtından usage verisini `task_token_usage`'a yazar (best-effort).

    `backlog_executor/runner.py::_record_item_token_usage` ile aynı desen —
    `task_type="remote_cc_chat"` ile ayırt edilir (backlog item'ları
    `task_type="backlog_item"` kullanıyor). Usage yoksa (eski Bridge
    sürümü ya da hiç token harcanmadıysa) sessizce atlar — token kaydı
    kritik değil, `_run_chat_job`'ı asla düşürmemeli.
    """
    if not usage:
        return
    input_tokens: int = usage.get("input_tokens", 0)
    if input_tokens <= 0:
        return
    try:
        from ...store.repositories import token_stat_repo
        resolved_model_id = model_id or "(unknown)"
        await token_stat_repo.record_task_usage(
            task_id=job_id,
            task_type="remote_cc_chat",
            model_id=resolved_model_id,
            model_name=resolved_model_id,
            backend="bridge",
            input_tokens=input_tokens,
            output_tokens=usage.get("output_tokens", 0),
            cache_read=usage.get("cache_read_input_tokens", 0),
            cache_write=usage.get("cache_creation_input_tokens", 0),
        )
    except Exception:
        logger.warning("remote_cc chat: job %s token kaydı başarısız", job_id, exc_info=True)


# RCC-CHAT-LOCK-1: `_bridge_client.py::forward_locked`'daki lock-timeout
# hesabıyla birebir aynı formül — kilit anahtarının WhatsApp `sender:session_id`
# alanıyla aynı `session_mgr` registry'sinde çakışmaması için önek eklenir.
_LOCK_KEY_PREFIX = "remote_cc:"


async def _fail_chat_job(
    job_id: str, client_id: str, conversation_id: str, callback_url: str | None, error_msg: str,
    source_ip: str | None = None,
) -> None:
    """Job'ı `failed` işaretler + RCC-6/7 yan etkilerini tetikler (hata mesajı çağıran tarafta üretilir).

    Bridge hatası ve kilit zaman aşımı — iki farklı başarısızlık kaynağı,
    aynı terminal-durum kapanışı (`_run_chat_job`'daki tekrarı önler).
    """
    from ...store.repositories import remote_cc_job_repo

    result = json.dumps({"error": error_msg}, ensure_ascii=False)
    await remote_cc_job_repo.remote_cc_job_update_status(job_id, "failed", result=result)
    await fire_job_callback(callback_url, job_id)
    message_logger.log_outbound(
        sender=client_id, msg_type="chat", content=error_msg, context_id="remote_cc",
        msg_id=f"remote_cc_{job_id}_out",
        raw_payload={"conversation_id": conversation_id, "job_id": job_id},
    )
    await _notify_owner_job_finished(client_id, job_id, "failed", error_msg, source_ip)


async def _run_chat_job(
    job_id: str, session_id: str, client_id: str, conversation_id: str, message: str, project_path: str,
    callback_url: str | None = None,
    model: str | None = None, effort: str | None = None, thinking: bool = False,
    source_ip: str | None = None,
) -> None:
    """RCC-CAP-1 kapağı — koşu yuvası boşalana kadar job `queued` kalır.

    Sınırlayıcının GEREKÇESİ ve "429 mı kuyruk mu" kararı
    `features/remote_cc/concurrency.py` docstring'indedir. Kapak burada,
    `_execute_chat_job`'ın DIŞINDA duruyor: job kaydı `chat()` içinde zaten
    oluşturuldu ve `queued` durumda; yuva beklenirken istemci `GET /jobs/{id}`
    ile bu durumu görmeye devam eder — yani bekleme, mevcut polling
    sözleşmesinin içinde görünür ve istemci tarafında hiçbir değişiklik
    gerektirmez.
    """
    async with get_remote_cc_chat_limiter().run_slot():
        await _execute_chat_job(
            job_id, session_id, client_id, conversation_id, message, project_path,
            callback_url, model, effort, thinking, source_ip,
        )


async def _execute_chat_job(
    job_id: str, session_id: str, client_id: str, conversation_id: str, message: str, project_path: str,
    callback_url: str | None = None,
    model: str | None = None, effort: str | None = None, thinking: bool = False,
    source_ip: str | None = None,
) -> None:
    """Arka plan görevinin gövdesi — job'ı running → done/failed günceller.

    `_tools.py::_run_backlog_job` ile birebir aynı fire-and-forget desen
    (`asyncio.create_task`, bu süreç ayakta olduğu sürece event loop task'ı
    GC etmez). RCC-6: terminal duruma ulaşınca cevabın TAM metni `messages`
    tablosuna (`message_logger.log_outbound`) yazılır ve rutin bitiş
    bildirimi gönderilir — başarı/başarısızlık fark etmeksizin. RCC-7:
    `callback_url` verildiyse aynı terminal durum geçişinde
    `fire_job_callback` çağrılır (best-effort, hiçbir İstisna fırlatmaz).
    RCC-CHAT-MODEL-1: terminal "done" durumuna geçmeden hemen önce
    `_record_chat_token_usage` ile Bridge'in döndürdüğü usage/model_id
    `task_token_usage`'a yazılır (`/tokens` komutunun okuduğu tablo).

    RCC-CHAT-LOCK-1: aynı `session_id`'ye (client+conversation) eş zamanlı
    iki `/chat` çağrısı, aynı Bridge session dosyasını `--resume` ile aynı
    anda okuyup yazabilirdi (race). `_bridge_client.py::forward_locked`'ın
    simetriği: yalnızca `_query_bridge` çağrısı `session_mgr` kilidiyle
    sarmalanır — ikinci istek kilit arkasında BEKLER, hata dönmez (kilit
    zaman aşımı hariç — o durumda da WhatsApp'taki forward_locked ile aynı
    davranış: bounded wait + net hata mesajı).

    RCC-JOBCANCEL-1: `POST /jobs/{id}/cancel` bu görev daha `run_slot()`
    beklerken (job hâlâ `queued`) job'ı DB'de `cancelled`a çevirmiş olabilir
    — `consume_remote_cc_job_cancel` bu durumu bellek-içi tüketir, Bridge'e
    hiç gidilmez (aksi halde bu satır DB'yi `cancelled`dan `running`a geri
    çevirirdi). Job zaten `running`a geçtikten SONRA gelen bir cancel için
    ayrı bir yol var: Bridge'e gerçek `/cancel` sinyali gönderilir, bu
    fonksiyon normal akışına devam eder ve aşağıdaki `bridge_result.get(
    "cancelled")` kontrolü terminal durumu `cancelled` olarak kapatır.

    AUDIT-007: bellek-içi işaret tek başına yeterli değildi —
    `cancel_if_queued`'ın DB'ye `cancelled` yazması ile
    `mark_remote_cc_job_cancelled`'ın işareti koyması arasında bir pencere
    var. `running` geçişi bu yüzden ayrıca atomik
    (`remote_cc_job_mark_running`, `WHERE status='queued'`): kaybedilen
    yarışta Bridge'e hiç gidilmez.
    """
    from ...guards import session_mgr
    from ...store.repositories import remote_cc_job_repo

    if consume_remote_cc_job_cancel(job_id):
        logger.info("remote_cc chat: job %s queued sırasında iptal edildi, Bridge'e hiç gidilmiyor", job_id)
        return

    if not await remote_cc_job_repo.remote_cc_job_mark_running(job_id):
        # AUDIT-007: `queued → running` geçişi atomik. Rowcount=0 → job bu arada
        # (bellek-içi işaret konmadan önceki pencerede) `cancelled` yazıldı ya da
        # başka bir yolla terminal oldu; DB'yi `running`a geri çevirip Bridge'e
        # gitmek istemciye dönmüş `cancelled` yanıtıyla çelişirdi.
        logger.info("remote_cc chat: job %s artık queued değil (iptal/terminal), Bridge'e gidilmiyor", job_id)
        return

    lock_timeout = max(30.0, settings.bridge_client_timeout * 0.05)
    lock = session_mgr.lock(f"{_LOCK_KEY_PREFIX}{session_id}")
    try:
        await asyncio.wait_for(lock.acquire(), timeout=lock_timeout)
    except asyncio.TimeoutError:
        logger.error(
            "remote_cc chat: job %s session lock zaman aşımı session_id=%s timeout=%.0fs",
            job_id, session_id, lock_timeout,
        )
        await _fail_chat_job(
            job_id, client_id, conversation_id, callback_url,
            f"Bu conversation_id şu an başka bir istek tarafından kullanılıyor, "
            f"{lock_timeout:.0f}s içinde boşalmadı.",
            source_ip,
        )
        return

    try:
        bridge_result = await _query_bridge(session_id, message, project_path, model, effort, thinking)
    except Exception as exc:  # noqa: BLE001
        logger.exception(
            "remote_cc chat: job %s Bridge hatası%s", job_id, _bridge_error_detail(exc),
        )
        await _fail_chat_job(
            job_id, client_id, conversation_id, callback_url, _bridge_error_message(exc), source_ip,
        )
        return
    finally:
        lock.release()

    if bridge_result.get("cancelled"):
        # RCC-JOBCANCEL-1: Bridge FEAT-18 `/cancel`'ı (`cancelledSessions`) bu
        # session_id için tetiklenmişti — `/query` istisna FIRLATMADAN 200 +
        # `cancelled:true` döner (bkz. server.js `/query` catch bloğu). Terminal
        # durum "done" DEĞİL "cancelled" — GET /jobs/{id}'nin status alanı
        # istemcinin iptalin gerçekten uygulandığını ayırt edebilmesi için.
        logger.info("remote_cc chat: job %s Bridge tarafında iptal edildi (session_id=%s)", job_id, session_id)
        result = json.dumps({"error": "cancelled"}, ensure_ascii=False)
        await remote_cc_job_repo.remote_cc_job_update_status(job_id, "cancelled", result=result)
        await fire_job_callback(callback_url, job_id)
        await _notify_owner_job_finished(client_id, job_id, "cancelled", "İptal edildi", source_ip)
        return

    raw_answer = bridge_result.get("answer", "")
    message_logger.log_outbound(
        sender=client_id, msg_type="chat", content=raw_answer, context_id="remote_cc",
        msg_id=f"remote_cc_{job_id}_out",
        raw_payload={"conversation_id": conversation_id, "job_id": job_id},
    )

    answer, needs_owner_reason = _extract_needs_owner(raw_answer)
    result = json.dumps(
        {
            "answer": answer,
            "needs_owner": needs_owner_reason is not None,
            "needs_owner_reason": needs_owner_reason,
        },
        ensure_ascii=False,
    )
    await _record_chat_token_usage(job_id, bridge_result.get("model_id"), bridge_result.get("usage"))
    await remote_cc_job_repo.remote_cc_job_update_status(job_id, "done", result=result)
    logger.info(
        "remote_cc chat: job_id=%s conversation_id=%s needs_owner=%s",
        job_id, conversation_id, needs_owner_reason is not None,
    )
    await fire_job_callback(callback_url, job_id)
    await _notify_owner_job_finished(client_id, job_id, "done", answer, source_ip)
    if needs_owner_reason:
        await _notify_owner_needs_owner(
            client_id, conversation_id, job_id, needs_owner_reason, source_ip,
        )


def _parse_job_result(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}


def _job_to_response(job_id: str, conversation_id: str, job: dict | None) -> _ChatResponse:
    """Job kaydını `_ChatResponse`'a çevirir — terminal değilse yalnızca status."""
    if job is None or job["status"] not in ("done", "failed"):
        return _ChatResponse(
            job_id=job_id, conversation_id=conversation_id,
            status=job["status"] if job else "queued",
        )
    payload = _parse_job_result(job.get("result"))
    if job["status"] == "failed":
        return _ChatResponse(
            job_id=job_id, conversation_id=conversation_id, status="failed",
            error=payload.get("error"),
        )
    return _ChatResponse(
        job_id=job_id, conversation_id=conversation_id, status="done",
        answer=payload.get("answer"),
        needs_owner=bool(payload.get("needs_owner")),
        needs_owner_reason=payload.get("needs_owner_reason"),
    )


@router.post("/chat", response_model=_ChatResponse)
async def chat(
    payload: _ChatRequest,
    claims: RemoteCcTokenClaims = Depends(_require_chat_scope),
    request: Request = None,
) -> _ChatResponse:
    """Soru VEYA serbest görev talimatı — Bridge `/query`'ye iletilir.

    `wait_seconds` > 0 ise job bitene ya da süre dolana kadar beklenir (kısa
    sorular için senkron yol); aksi halde hemen `job_id`/`status=queued` döner
    — devamı `GET /remote-cc/jobs/{id}?wait=` ile alınır (RCC-3). Aynı
    `conversation_id` ile tekrar çağrı, aynı Bridge session'a devam eder.
    `request` BİLEREK opsiyonel — bkz. modül docstring'i.

    RCC-CHAT-PROJECT-1: `payload.project_id` per-call değerlendirilir —
    `conversation_id` ile kalıcı bir eşleme kurulmaz. Verilmezse `_ROOT_DIR`
    kullanılır (bkz. modül başındaki yorum) — `active_context.json`'daki
    global `active_project`'e asla düşülmez.
    """
    from ...store.repositories import remote_cc_job_repo
    from ...store.repositories.project_repo import project_get

    if payload.project_id:
        project = await project_get(payload.project_id)
        if project is None or not project.get("path"):
            raise HTTPException(
                status_code=422, detail=f"project_not_found: {payload.project_id!r}",
            )
        project_path = project["path"]
    else:
        project_path = _ROOT_DIR

    # RCC-CAP-1: kapasite kararı job kaydı OLUŞTURULMADAN önce verilir —
    # reddedilen istek ne DB satırı ne task bırakır.
    limiter = get_remote_cc_chat_limiter()
    if not limiter.admit():
        raise _CHAT_OVERLOADED

    try:
        conversation_id = payload.conversation_id or uuid.uuid4().hex[:16]
        session_id = _build_session_id(claims.sub, conversation_id)
        # RCC-DETECT-1: kaynak IP arka plan job'ının bildirimlerine kadar taşınır —
        # job bittiğinde `request` artık yoktur, bu yüzden burada çözülür.
        source_ip = client_ip(request)

        params_summary = f"conversation_id={conversation_id} message_len={len(payload.message)}"
        # RCC-JOBOWN-1: job sahibi = çağıran JWT'nin `sub`'ı. `GET /jobs*` bu alana
        # göre filtreler; doldurulmazsa kayıt hiçbir istemciye görünmez.
        # RCC-JOBCANCEL-1: `conversation_id` de saklanır — `POST /jobs/{id}/cancel`
        # bundan Bridge session_id'sini yeniden türetir (bkz. `session_naming.py`).
        job_id = await remote_cc_job_repo.remote_cc_job_create(
            "chat", params_summary=params_summary, client_id=claims.sub,
            conversation_id=conversation_id,
        )
        stash_audit_state(request, job_id=job_id, param_summary=params_summary)

        message_logger.log_inbound(
            msg_id=f"remote_cc_{job_id}_in", sender=claims.sub, msg_type="chat",
            content=payload.message, context_id="remote_cc",
            raw_payload={"conversation_id": conversation_id, "job_id": job_id},
        )

        asyncio.create_task(
            _run_chat_job(
                job_id, session_id, claims.sub, conversation_id, payload.message, project_path,
                payload.callback_url, payload.model, payload.effort, payload.thinking,
                source_ip,
            )
        )
    except BaseException:
        # `admit()` edilen yer bir job'a hiç dönüşemedi (ör. DB hatası) —
        # geri verilmezse kapasite her hatada kalıcı küçülür (restart'a kadar).
        # `create_task` başarılı olduktan sonrası bu bloğa GİRMEZ: yuvanın
        # sahipliği artık `_run_chat_job`'ın `run_slot()` finally'sindedir.
        limiter.discard()
        raise
    logger.info(
        "remote_cc chat: job_id=%s client=%s conversation_id=%s message_len=%d",
        job_id, claims.sub, conversation_id, len(payload.message),
    )
    await _notify_owner_job_started(claims.sub, job_id, payload.message, source_ip)

    job = await get_remote_cc_job_service().wait_for_terminal(
        job_id, payload.wait_seconds, client_id=claims.sub,
    )
    return _job_to_response(job_id, conversation_id, job)


__all__ = ["router"]
