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

RCC-DETECT-1: aynı taşıyıcı kaynak IP'yi de götürür — tool bildirimlerinin
"nereden geldi?" satırı (`_request_meta.py::client_ip`) tool imzalarını
değiştirmeden erişilebilir olsun diye.
"""
from __future__ import annotations

import contextvars
from dataclasses import dataclass


@dataclass(frozen=True)
class CallerInfo:
    """Aktif `/remote-cc/*` isteğinin kimlik + köken bilgisi (değişmez)."""

    client_id: str | None = None
    ip: str | None = None


_EMPTY = CallerInfo()

_caller: contextvars.ContextVar[CallerInfo] = contextvars.ContextVar(
    "remote_cc_caller", default=_EMPTY
)


class caller_scope:
    """`with caller_scope(client_id, ip):` — blok içinde çalışan tool'lara bağlamı taşır."""

    def __init__(self, client_id: str | None, ip: str | None = None) -> None:
        self._info = CallerInfo(client_id=client_id, ip=ip)
        self._token: contextvars.Token | None = None

    def __enter__(self) -> "caller_scope":
        self._token = _caller.set(self._info)
        return self

    def __exit__(self, *exc_info) -> None:
        if self._token is not None:
            _caller.reset(self._token)
            self._token = None


def current_caller() -> CallerInfo:
    """Aktif isteğin bağlamı; kurulmadıysa boş `CallerInfo`."""
    return _caller.get()


def current_caller_id() -> str | None:
    """Aktif isteğin `client_id`'si; bağlam kurulmadıysa None."""
    return _caller.get().client_id


def current_caller_ip() -> str | None:
    """Aktif isteğin kaynak IP metni; bağlam kurulmadıysa None."""
    return _caller.get().ip


__all__ = ["CallerInfo", "caller_scope", "current_caller", "current_caller_id", "current_caller_ip"]
