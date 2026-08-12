"""`root_actions.log` yazımı — hassas remote_cc tool çağrıları için ortak yardımcı (RCC-6).

`_tools.py::GitPushTool` bu satırları kendi private `_append_root_action_log`'u
ile yazıyordu; RCC-FILES-1'in `file_put`/`file_get` tool'ları AYNI denetim izine
ihtiyaç duyunca fonksiyon buraya taşındı (tek kopya — iki tool ailesi de bunu
çağırır). `_tools.py` geriye dönük uyum için kendi adıyla (`_append_root_action_
log`) bu fonksiyonu import edip çağırmaya devam eder.

Şema, Bridge'in `server.js::logAction()`'ı ile BİREBİR aynıdır
(`{ts, session, tool, input, output}` JSON satırı) — `/root-log` ve
`/root-check` komutları (`root_log_cmd.py`, `root_check_cmd.py`) Node ve Python
tarafının yazdıklarını ayrım yapmadan okur.

Hata sessizce loglanır: audit-log yazımı asıl tool çağrısının başarısını asla
etkilememelidir.
"""
from __future__ import annotations

import datetime
import json
import logging

logger = logging.getLogger(__name__)


def append_root_action_log(session: str, tool: str, input_summary: str, output_summary: str) -> None:
    """`outputs/logs/root_actions.log`'a tek bir JSON satırı ekler (best-effort)."""
    from ...logging_config import LOG_DIR

    line = json.dumps(
        {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "session": session,
            "tool": tool,
            "input": input_summary,
            "output": output_summary,
        },
        ensure_ascii=False,
    )
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / "root_actions.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        logger.warning("remote_cc: root_actions.log yazılamadı (tool=%s)", tool, exc_info=True)


__all__ = ["append_root_action_log"]
