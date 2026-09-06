"""remote_cc arka plan job'larının ortak `queued → running` sahiplenmesi (AUDIT-026).

`_chat.py::_execute_chat_job` ve `_tools.py::_run_backlog_job` aynı iki adımlı
iptal korumasını satır satır kopyalıyordu. İkisi de fire-and-forget
(`asyncio.create_task`) başlatıldığı için, gerçek iş başlamadan ÖNCE job'ın
hâlâ kendilerine ait olduğunu doğrulamak zorundalar:

1. `consume_remote_cc_job_cancel` — `POST /jobs/{id}/cancel`, görev daha event
   loop'ta hiç çalışmamışken (job `queued`) job'ı DB'de `cancelled`a çevirmiş
   olabilir. Bellek-içi işaret burada tüketilir; iş hiç başlatılmaz (aksi halde
   aşağıdaki adım DB'yi `cancelled`dan `running`a geri çevirirdi).
2. `remote_cc_job_mark_running` — AUDIT-007: bellek-içi işaret tek başına
   yetmez, `cancel_if_queued`'ın DB'ye yazmasıyla işaretin konması arasında bir
   pencere var. Geçiş bu yüzden atomik (`WHERE status='queued'`); kaybedilen
   yarışta rowcount=0 döner ve işe hiç başlanmaz.

Her iki adım da başarılıysa job artık `running` ve çağıranındır. Terminal durum
yazımı (done/failed/cancelled) ÇAĞIRANDA kalır — chat ve backlog_run'ın kapanış
yan etkileri (bildirim, callback, token kaydı, FK-retry) birbirinden farklıdır,
ortaklaştırılacak olan yalnızca bu giriş kapısıdır.
"""
from __future__ import annotations

import logging

from ...guards.runtime_state import consume_remote_cc_job_cancel

logger = logging.getLogger(__name__)


class JobRunner:
    """Tek bir remote_cc job türü için `queued → running` geçiş kapısı.

    `label` yalnızca log satırlarını ayırt etmek içindir (ör. `"remote_cc chat"`,
    `"remote_cc backlog_run"`) — davranış tüm job türleri için aynıdır.
    """

    def __init__(self, label: str) -> None:
        self._label = label

    async def claim(self, job_id: str) -> bool:
        """Job'ı `running`a al; iptal/terminal olduğu için alınamadıysa `False`."""
        from ...store.repositories import remote_cc_job_repo

        if consume_remote_cc_job_cancel(job_id):
            logger.info(
                "%s: job %s queued sırasında iptal edildi, işe hiç başlanmıyor",
                self._label, job_id,
            )
            return False

        if not await remote_cc_job_repo.remote_cc_job_mark_running(job_id):
            logger.info(
                "%s: job %s artık queued değil (iptal/terminal), işe hiç başlanmıyor",
                self._label, job_id,
            )
            return False

        return True


__all__ = ["JobRunner"]
