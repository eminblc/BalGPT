"""`POST /remote/api/command` — merkezi komut köprüsü (RWEB-CMD-1).

`guards/commands/registry.py`'de kayıtlı TÜM `/komut`ları tek REST endpoint
üzerinden tetikler (OCP): yeni komut eklendiğinde bu dosyaya dokunulmaz,
kendiliğinden remote'tan da erişilebilir hale gelir — komut paritesi otomatik
yakalanır (RWEB-PAR-* maddelerinin önkoşulu).

`_chat.py::compact_chat_session`'daki "/compact'i REST'ten tetikle" deseninin
genellenmiş hali: `_process_remote_message` zaten WhatsApp/Telegram ile
simetrik GuardChain + `_dispatcher.handle_common_message` →
`_text_router._route_text` zincirinden geçiyor — `Perm.OWNER_TOTP` (TOTP
promptu / math challenge) ve `Perm.OWNER_CONFIRM` akışları hiç
değiştirilmeden (`SessionState.start_totp`/`start_math_challenge`/
`start_confirm_command`) burada da çalışır; çok adımlı auth state
platform-bağımsız kalır (`_dispatcher` ortak altyapısı).

Komutun ürettiği yanıt (send_text/send_buttons) REST cevabında DEĞİL,
`session_id`'ye bağlı `/remote/ws` sohbet kanalından (WebMessenger) asenkron
olarak gelir — chat kutusuna elle `/komut` yazmakla birebir aynı davranış;
tek fark UI'ın yapılandırılmış (cmd, arg) çağrı yapabilmesi (ör. wizard
adımları, buton tabanlı akışlar — RWEB-PAR-1/2/4/5/7/8/10/11/12).
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ...guards import get_session_mgr
from ...guards.commands import registry as cmd_registry
from ._chat import _WEB_SESSION_ID_RE, _process_remote_message
from ._shared import _API_GUARDS

router = APIRouter(prefix="/remote")


class _CommandRequest(BaseModel):
    cmd: str
    arg: str = ""
    session_id: str


@router.post("/api/command", dependencies=_API_GUARDS)
async def run_command(payload: _CommandRequest) -> JSONResponse:
    """Kayıtlı bir `/komut`u remote oturumdan tetikler.

    Yanıt (metin/buton/TOTP promptu/komut çıktısı) REST cevabında değil,
    `session_id`'ye bağlı `/remote/ws` kanalından gelir — istemcinin ilgili
    WS'e önceden bağlı olması gerekir (aksi halde `web_channel_context`
    yanıtı hiçbir yere teslim edemez, bkz. `runtime_state.web_channel_context`).
    """
    cmd_id = payload.cmd.strip().lower()
    if not cmd_id.startswith("/"):
        raise HTTPException(status_code=400, detail="cmd '/' ile başlamalı")
    if cmd_registry.get(cmd_id) is None:
        raise HTTPException(status_code=404, detail="unknown_command")
    if not _WEB_SESSION_ID_RE.match(payload.session_id):
        raise HTTPException(status_code=400, detail="invalid session_id")

    text = f"{cmd_id} {payload.arg}".strip()
    await _process_remote_message(
        {"type": "text", "text": text},
        s_mgr=get_session_mgr(),
        session_id=payload.session_id,
    )
    return JSONResponse({"ok": True})
