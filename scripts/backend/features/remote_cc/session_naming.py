"""Bridge session_id üretimi — `_chat.py` (RCC-5) ve `job_cancel.py` (RCC-JOBCANCEL-1) ortak.

Eskiden `_build_session_id` yalnızca `routers/remote_cc/_chat.py` içinde
yaşıyordu. Cancel akışı, `POST /jobs/{id}/cancel` sırasında AYNI formülle
session_id'yi yeniden türetmek zorunda — job kaydı session_id'yi saklamaz,
yalnızca `conversation_id` (bkz. `store/sqlite_store.py`'nin
`remote_cc_jobs.conversation_id` yorumu). İki router modülü arasında
private import yerine (Router→Router bağımlılığı, dependency yönü ihlali)
paylaşılan saf fonksiyon burada — her ikisi de Features katmanından import
eder (Router → Features).
"""
from __future__ import annotations

import re

_SESSION_ID_UNSAFE_RE = re.compile(r"[^a-zA-Z0-9_-]")


def build_chat_session_id(client_id: str, conversation_id: str) -> str:
    """Bridge session_id'si — `remote_cc_<client>_<conv>` (research doc §3, §3.1).

    `conversation_id` çağıran tarafından zaten doğrulanmış ya da sunucu
    tarafından üretilmiştir. `client_id` (JWT `sub`) sunucu config'inden
    gelir ama savunma amaçlı burada da temizlenir.
    """
    safe_client = _SESSION_ID_UNSAFE_RE.sub("_", client_id)[:20] or "client"
    return f"remote_cc_{safe_client}_{conversation_id}"[:64]


__all__ = ["build_chat_session_id"]
