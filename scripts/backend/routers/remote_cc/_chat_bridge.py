"""`/remote-cc/chat`'in Bridge `/query` çağrısı ve hata çevirisi (AUDIT-026).

`_chat.py`'den ayrıldı: bu modülün tek sorumluluğu "mesajı Bridge'e götür,
başarısız olursa ne yazacağımıza karar ver". Job yaşam döngüsü, bildirim ve
istek doğrulaması burada yoktur.
"""
from __future__ import annotations

import logging

import httpx

from ...config import settings
from ...security.secret_redactor import redact

logger = logging.getLogger(__name__)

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
    artık `str` değil ham Bridge yanıtı: `_execute_chat_job`'ın `answer`'ın
    yanında `usage`/`model_id`'ye de ihtiyacı var (token kaydı için).

    RCC-CHAT-PROJECT-1: `project_path` her zaman doludur (çağıran taraf
    `chat()` proje verilmemişse `_ROOT_DIR`'a düşer) — bkz. `_chat.py`
    içindeki `_ROOT_DIR` yorumu. `body["project_path"]` bilerek koşulsuz
    eklenir; boş string gönderilirse server.js'nin CMD-PROJ-MERGE-1
    fallback'i devreye girer, tam da önlemek istediğimiz şey budur.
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


__all__ = ["_query_bridge", "_bridge_error_message", "_bridge_error_detail"]
