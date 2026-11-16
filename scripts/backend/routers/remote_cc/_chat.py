"""`POST /remote-cc/chat` — soru VEYA serbest görev talimatı → Bridge köprüsü (RCC-5).

Uzak makinedeki Claude Code bu uç noktayla 99-root'un root ajanına (Bridge)
hem soru sorabilir hem serbest metin bir görev yaptırabilir — ikisi de aynı
Bridge `/query` çağrısıdır, ayrım yalnızca cevabın nasıl beklendiğidir (bkz.
research/remote-cc-api_2026-08-10.md §3.1). `_jobs.py` (RCC-3) ile aynı ince-
REST-katmanı deseni: job kalıcılığı `remote_cc_job_repo` (`_tools.py`'nin
`backlog_run` job'ıyla aynı create/update_status akışı), long-poll
`RemoteCcJobService` (RCC-3) — tekrar yazılmaz.

AUDIT-026 — bu dosya yalnızca REST katmanıdır; iş mantığı dört komşu modüle
bölünmüştür (her biri kendi docstring'inde gerekçelidir):

| Modül                 | Sorumluluk                                          |
|-----------------------|-----------------------------------------------------|
| `_chat_validation.py` | `_ChatRequest`/`_ChatResponse` + alan doğrulayıcıları |
| `_chat_bridge.py`     | Bridge `/query` çağrısı + hata çevirisi              |
| `_chat_job.py`        | Arka plan job yürütücüsü (kilit, terminal durum)     |
| `_chat_notify.py`     | Owner bildirimleri (rutin + güvenlik)                |
| `_job_runner.py`      | `queued → running` kapısı — `_tools.py` ile ORTAK    |

Oturum sürekliliği: `conversation_id` (istemci verir ya da sunucu üretir) →
Bridge session_id = `remote_cc_<client>_<conversation_id>`. WhatsApp'ın `main`
oturumundan tamamen ayrı bir Bridge session namespace'i — ana sohbet geçmişini
kirletmez (aynı ayrım gerekçesi `_bridge_client.py::_derive_session_id`'deki
web/Telegram/voice session'ları için de geçerli).

Guardrail sınırı: uzaktan gelen görevlerde TOTP akışı YOK. Bridge'e giden
mesaja `_chat_bridge.py::_REMOTE_TASK_SUFFIX` eklenir — CLAUDE.md'nin Guardrail
kontrolü kapsamına giren bir adımla karşılaşan Claude'a o adımı atlayıp
yanıtının son satırına `NEEDS_OWNER: <gerekçe>` yazmasını söyler;
`_chat_job.py::_extract_needs_owner` bunu ayrıştırır. needs_owner tetiklenince
owner'a Telegram bilgisi HER ZAMAN gider — bu, `remote_cc_notify_owner`'ın
kapsadığı *rutin* başlangıç/bitiş bildiriminden (RCC-6) ayrı, ertelenemez bir
güvenlik uyarısıdır.

RCC-7: `_ChatRequest.callback_url` verilirse job done/failed olduğunda
  `features/remote_cc/job_callback.py::fire_job_callback` ile HMAC-imzalı
  webhook POST'u tetiklenir — polling (`GET /remote-cc/jobs/{id}`) birincil
  erişim yolu olarak kalır, bu tamamen opsiyonel bir ek bildirimdir.

RCC-6:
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

import json
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request

from ...app_types import ACTIVE_CONTEXT_PATH
from ...features.remote_cc.concurrency import get_remote_cc_chat_limiter
from ...features.remote_cc.job_service import get_remote_cc_job_service
from ...features.remote_cc.session_naming import build_chat_session_id as _build_session_id
from ...guards.remote_cc_auth import RemoteCcTokenClaims
from ...store import message_logger
from ...task_lifecycle import background_tasks
from ._audit_state import stash_audit_state
from ._chat_job import _run_chat_job
from ._chat_notify import _notify_owner_job_started
from ._chat_validation import _ChatRequest, _ChatResponse
from ._jwt_guard import remote_cc_jwt_guard
from ._request_meta import client_ip

logger = logging.getLogger(__name__)

_REQUIRED_SCOPE = "chat"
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


async def _require_chat_scope(
    claims: RemoteCcTokenClaims = Depends(remote_cc_jwt_guard),
) -> RemoteCcTokenClaims:
    if _REQUIRED_SCOPE not in claims.scope:
        raise _INSUFFICIENT_SCOPE
    return claims


router = APIRouter()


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

        background_tasks().spawn(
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
