"""Çağıran istemci kimliğinin tool'lara taşınması — istek kapsamlı (RCC-JOBOWN-1).

`RemoteCcTool` Protocol'ü (`_tools.py`) bilerek dar tutuldu: `execute(params)`.
Ama `backlog_run` gibi job AÇAN tool'ların, açtıkları kaydı sahibiyle
(`claims.sub`) etiketlemesi gerekiyor — yoksa `GET /remote-cc/jobs*`'ın
sahiplik filtresi o job'ları hiç kimseye göstermez.

Üç seçenek vardı:
  1. Protocol'e `claims` parametresi eklemek → mevcut TÜM tool imzalarını
     değiştirir (ISP: tool'ların çoğunun çağırana ihtiyacı yok) ve
     `dispatch()`'in sözleşmesini genişletir.
  2. Her tool'a opsiyonel ikinci parametre → LSP açısından çatallı imzalar.
  3. (seçilen) `contextvars` ile istek kapsamlı bağlam: `dispatch()` çağıran
     kimliğini set eder, ihtiyacı olan tool okur.

`contextvars.ContextVar` modül düzeyinde *mutable global state* DEĞİLDİR —
her asyncio task'ı kendi kopyasını taşır, eşzamanlı iki isteğin değerleri
birbirine karışmaz (bu yüzden `guards/runtime_state.py`'ye ait değil: orası
süreç geneli PAYLAŞILAN durum içindir, burası ise isteğe özel bağlam).

Varsayılan `None`'dır: bağlam kurulmadan çağrılan tool (örn. doğrudan
`registry.dispatch()` çağıran bir test) sahipsiz job üretir — fail-closed.
"""
from __future__ import annotations

import contextvars

_caller_client_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "remote_cc_caller_client_id", default=None
)


class caller_scope:
    """`with caller_scope(client_id):` — blok içinde çalışan tool'lara kimliği taşır."""

    def __init__(self, client_id: str | None) -> None:
        self._client_id = client_id
        self._token: contextvars.Token | None = None

    def __enter__(self) -> "caller_scope":
        self._token = _caller_client_id.set(self._client_id)
        return self

    def __exit__(self, *exc_info) -> None:
        if self._token is not None:
            _caller_client_id.reset(self._token)
            self._token = None


def current_caller_id() -> str | None:
    """Aktif isteğin `client_id`'si; bağlam kurulmadıysa None."""
    return _caller_client_id.get()


__all__ = ["caller_scope", "current_caller_id"]
