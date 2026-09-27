"""AUDIT-004 — Backlog executor hata sınıflandırması.

Bir item'ın Bridge çağrısı başarısız olduğunda iki tamamen farklı durum söz
konusudur ve bunlar aynı şekilde ele alınamaz:

* **Item hatası** (:attr:`FailureKind.ITEM`) — görev metninin/işin kendisiyle
  ilgili: model ``STATUS: failed`` döndürdü, boş/eksik yanıt geldi, item'ı
  işlerken beklenmedik bir istisna oluştu. Bu durumda item'ın retry sayacı
  artırılır ve ``MAX_RETRIES``'a ulaşınca ``[!]`` ile kilitlenir — doğru
  davranış budur, çünkü hata item'a özgüdür.

* **Koşu (altyapı) hatası** (:attr:`FailureKind.RUN`) — kota/limit duyurusu,
  Bridge'e hiç ulaşılamaması, HTTP 401 (bozuk OAuth/API key) veya 5xx. Bunlar
  item'la ilgisizdir; sayaca yazılırsa tek bir bozuk koşuda sırayla birden çok
  item kalıcı ``[!]`` kilidine düşer (yaşandı: OAuth bozukken tüm koşu çöpe
  gitti). Bu durumda item'a dokunulmaz, koşu iptal edilir ve kalan item'lar
  ``skipped`` sayılır.

SRP: Bu modül yalnızca sınıflandırma + koşu-iptali bayrağını taşır; dosya
yazma, bildirim veya HTTP işi burada yapılmaz.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

import httpx


class FailureKind(str, Enum):
    """Bir başarısızlığın kime ait olduğu."""

    ITEM = "item"   # item'ın kendi hatası → retry sayacı artar
    RUN = "run"     # altyapı hatası → koşu iptal, item'a dokunulmaz


@dataclass(frozen=True)
class FailureVerdict:
    """Sınıflandırma sonucu — tür + insan-okunur gerekçe."""

    kind: FailureKind
    reason: str

    @property
    def aborts_run(self) -> bool:
        """Bu hata tüm koşuyu iptal ettirmeli mi?"""
        return self.kind is FailureKind.RUN


class FailureClassifier:
    """HTTP durum kodu / istisna / kota mesajını :class:`FailureVerdict`'e çevirir.

    OCP: Yeni bir altyapı hatası türü eklemek için sınıf sabitlerine giriş
    eklemek yeterli; çağıran taraftaki dallanma büyümez.
    """

    # 401/403 → bozuk kimlik doğrulama (OAuth/API key), 408/429 → Bridge doygun,
    # 5xx → Bridge/CLI tarafında sistemik hata. Hiçbiri item'ın suçu değil.
    _RUN_LEVEL_STATUSES: frozenset[int] = frozenset({401, 402, 403, 408, 429})

    # Bridge'e hiç ulaşılamadı (servis kapalı, port kapalı, soket hatası).
    # ReadTimeout kasten DIŞARIDA: o, item'ın kendi süre sınırını aşmasıdır.
    _RUN_LEVEL_EXCEPTIONS: tuple[type[BaseException], ...] = (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
        ConnectionError,
    )

    def classify_http_status(self, status_code: int) -> FailureVerdict:
        """Bridge'in döndürdüğü HTTP durum kodunu sınıflandır."""
        if status_code in self._RUN_LEVEL_STATUSES or status_code >= 500:
            return FailureVerdict(FailureKind.RUN, f"Bridge HTTP {status_code}")
        return FailureVerdict(FailureKind.ITEM, f"HTTP {status_code}")

    def classify_exception(self, exc: BaseException) -> FailureVerdict:
        """İstek sırasında oluşan istisnayı sınıflandır."""
        if isinstance(exc, self._RUN_LEVEL_EXCEPTIONS):
            return FailureVerdict(
                FailureKind.RUN, f"Bridge ulaşılamıyor: {type(exc).__name__}"
            )
        return FailureVerdict(FailureKind.ITEM, f"{type(exc).__name__}: {exc}")

    def classify_limit_message(self) -> FailureVerdict:
        """Kota/limit duyurusu — her zaman koşu düzeyinde."""
        return FailureVerdict(FailureKind.RUN, "Claude kota/limit sınırına ulaşıldı")


class RunAbort:
    """Koşu düzeyinde iptal bayrağı — ilk altyapı hatasında set edilir.

    Kuyrukta bekleyen item'lar Semaphore'dan geçtiklerinde bu bayrağı okur ve
    BACKLOG.md'ye hiç dokunmadan atlanır (``skipped``). Tek yazar/çok okur
    senaryosunda await içermeyen basit atama kullanıldığı için ek kilide
    ihtiyaç yoktur.
    """

    __slots__ = ("_reason",)

    def __init__(self) -> None:
        self._reason: str | None = None

    @property
    def triggered(self) -> bool:
        return self._reason is not None

    @property
    def reason(self) -> str:
        return self._reason or ""

    def trigger(self, reason: str) -> None:
        """İlk gerekçeyi kaydet; sonrakiler yok sayılır (kök neden korunur)."""
        if self._reason is None:
            self._reason = reason


@dataclass(frozen=True)
class BridgeOutcome:
    """EXEC-WT-1: Tek bir Bridge `/query` çağrısının sınıflandırılmış sonucu.

    Bridge çağrısı (HTTP + yanıt doğrulama) ile sonucun BACKLOG'a nasıl
    yansıyacağı (eski yol: `[x]`; worktree: birleştirme) artık ayrı adımlardır.
    `verdict` None ise çağrı başarılıdır.
    """

    verdict: FailureVerdict | None = None
    payload: dict | None = None
    answer: str = ""
    status_ok: bool = False

    @property
    def ok(self) -> bool:
        return self.verdict is None

    @classmethod
    def failed(cls, verdict: FailureVerdict, payload: dict | None = None) -> "BridgeOutcome":
        return cls(verdict=verdict, payload=payload)
