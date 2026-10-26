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

EXEC-NET-RESILIENCE-1: koşu hatası artık nedenini de taşır
(:class:`FailureCause`). Bağlantı kopması gibi GEÇİCİ nedenlerde koşu hemen
iptal edilmez, bağlantının dönmesi beklenir (`_fault_wait.py`); kimlik, kota ve
süre aşımı gibi nedenlerde eskisi gibi hemen iptal edilir.

SRP: Bu modül yalnızca sınıflandırma + koşu-iptali bayrağını taşır; dosya
yazma, bildirim veya HTTP işi burada yapılmaz.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

import httpx

# EXEC-LIMIT-GUARD-1: Bilinen Claude kota/limit duyurusu kalıpları.
# CLI kotası bitince STATUS satırı olmayan, 40+ karakterlik bir limit mesajı
# dönebiliyor; uzunluk-eşiği fallback'i bunu "done" sayıyordu
# (2026-07-10 ARCH-DIP-PRISMA-002 sahte-done vakası). STATUS: ok yoksa bu
# kalıplarla eşleşen yanıt failed kabul edilir. EXEC-NET-RESILIENCE-1: aynı
# kalıplar Bridge'in 5xx hata metninde de aranır (kota → beklenmez).
LIMIT_MESSAGE_RE = re.compile(
    r"usage limit reached"
    r"|\b(?:5-hour|session|weekly|monthly|daily) limit reached"
    r"|you'?(?:ve| have) reached your"
    # EXEC-LIMIT-DETECT-002: CLI'nin güncel biçimi — "You've hit your 5-hour limit · resets 3am".
    r"|\bhit your (?:[\w-]+ )?limit"
    r"|credit balance is too low"
    r"|out of extra usage"
    r"|limit will reset"
    r"|upgrade to (?:pro|max)",
    re.IGNORECASE,
)

# Bridge 5xx gövdesindeki `error` metninde (CLI'nin hata çıktısı, en çok ~200
# karakter) kimlik hatasını ele veren kalıplar. Eşleşirse beklenmez: bozuk
# kimlik bağlantı dönünce de düzelmez.
_AUTH_ERROR_RE = re.compile(
    r"authentication_error|permission_error"
    r"|invalid (?:x-)?api[ -]?key"
    r"|oauth token"
    r"|/login\b|not logged in"
    r"|unauthori[sz]ed|forbidden"
    r"|\b40[13]\b",
    re.IGNORECASE,
)

# Bridge kendi süre sınırını "Zaman aşımı (…ms)" diye bildirir (server.js). Bu,
# maddenin süresini doldurmasıdır; beklemek/yeniden dağıtmak aynı süreyi baştan
# harcatır — eskisi gibi hemen iptal edilir.
_TIMEOUT_ERROR_RE = re.compile(r"zaman aşımı", re.IGNORECASE)


class FailureKind(str, Enum):
    """Bir başarısızlığın kime ait olduğu."""

    ITEM = "item"   # item'ın kendi hatası → retry sayacı artar
    RUN = "run"     # altyapı hatası → koşu iptal, item'a dokunulmaz
    # EXEC-ITEM-MODEL-1: ajan `STATUS: blocked — <neden>` döndü — ön koşul / tetikleyici
    # sağlanmamış. Başarısızlık DEĞİL: sayaç artmaz, madde `[ ]`'e döner, neden not edilir,
    # koşu sürer (`_blocked.py`).
    BLOCKED = "blocked"


class FailureCause(str, Enum):
    """EXEC-NET-RESILIENCE-1: koşu (altyapı) hatasının nedeni."""

    UNSPECIFIED = "unspecified"    # sınıflandırılmadı → eski davranış (hemen iptal)
    AUTH = "auth"                  # 401/402/403 ya da hata metninde kimlik izi
    QUOTA = "quota"                # kota / kullanım sınırı duyurusu
    TIMEOUT = "timeout"            # Bridge'in madde süre sınırı doldu
    BUSY = "busy"                  # Bridge doygun (408/429 — yuva/kuyruk dolu)
    BRIDGE_ERROR = "bridge_error"  # ayırt edilemeyen 5xx (bağlantı kopması buraya düşer)
    UNREACHABLE = "unreachable"    # Bridge'e hiç ulaşılamadı
    # EXEC-ENGINE-PLUGGABLE-001: seçili kodlama motoru kullanılamıyor (CLI kurulu değil,
    # Bridge motoru tanımıyor, proje dizini Bridge'e gönderilemiyor). Kendiliğinden düzelmez.
    ENGINE_UNAVAILABLE = "engine_unavailable"


#: Beklenebilir (geçici) nedenler: bağlantı dönünce kendiliğinden düzelebilir.
#: Listede OLMAYAN her neden hemen iptaldir — kimlik bozukken beklemek bir şey
#: düzeltmez, kota saatlerce sürebilir, süre aşımı maddenin kendi süresidir.
TRANSIENT_CAUSES: frozenset[FailureCause] = frozenset({
    FailureCause.BUSY, FailureCause.BRIDGE_ERROR, FailureCause.UNREACHABLE,
})


@dataclass(frozen=True)
class FailureVerdict:
    """Sınıflandırma sonucu — tür + insan-okunur gerekçe (+ koşu hatasında neden)."""

    kind: FailureKind
    reason: str
    cause: FailureCause = FailureCause.UNSPECIFIED
    #: EXEC-LIMIT-DETECT-002: hatanın ham metni (Bridge gövdesi / CLI'nin son sözü). Kota
    #: beklemesi sıfırlanma saatini buradan okur; mesajlara ve gerekçeye girmez.
    detail: str = ""

    @property
    def aborts_run(self) -> bool:
        """Bu hata tüm koşuyu iptal ettirmeli mi?"""
        return self.kind is FailureKind.RUN

    @property
    def blocked(self) -> bool:
        """EXEC-ITEM-MODEL-1: madde engelli (başarısızlık değil)."""
        return self.kind is FailureKind.BLOCKED

    @property
    def transient(self) -> bool:
        """EXEC-NET-RESILIENCE-1: beklenebilir bir altyapı hatası mı?"""
        return self.kind is FailureKind.RUN and self.cause in TRANSIENT_CAUSES


class FailureClassifier:
    """HTTP durum kodu / istisna / kota mesajını :class:`FailureVerdict`'e çevirir.

    OCP: Yeni bir altyapı hatası türü eklemek için sınıf sabitlerine giriş
    eklemek yeterli; çağıran taraftaki dallanma büyümez.
    """

    # 401/403 → bozuk kimlik doğrulama (OAuth/API key), 408/429 → Bridge doygun,
    # 5xx → Bridge/CLI tarafında sistemik hata. Hiçbiri item'ın suçu değil.
    _RUN_LEVEL_STATUSES: frozenset[int] = frozenset({401, 402, 403, 408, 429})
    _AUTH_STATUSES: frozenset[int] = frozenset({401, 402, 403})

    # Bridge'e hiç ulaşılamadı (servis kapalı, port kapalı, soket hatası).
    # ReadTimeout kasten DIŞARIDA: o, item'ın kendi süre sınırını aşmasıdır.
    _RUN_LEVEL_EXCEPTIONS: tuple[type[BaseException], ...] = (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
        ConnectionError,
    )

    def classify_http_status(self, status_code: int, detail: str = "") -> FailureVerdict:
        """Bridge'in döndürdüğü HTTP durum kodunu sınıflandır.

        Args:
            detail: Yanıt gövdesindeki `error` metni (varsa). 5xx'te neden bundan
                okunur: Bridge, CLI'nin hata çıktısını 500 gövdesinde taşır.
        """
        if status_code in self._RUN_LEVEL_STATUSES or status_code >= 500:
            return FailureVerdict(
                FailureKind.RUN, f"Bridge HTTP {status_code}", self._http_cause(status_code, detail),
                detail,
            )
        return FailureVerdict(FailureKind.ITEM, f"HTTP {status_code}")

    def _http_cause(self, status_code: int, detail: str) -> FailureCause:
        """Koşu düzeyindeki HTTP hatasının nedeni (EXEC-NET-RESILIENCE-1).

        5xx'te gövde metni kota / kimlik / süre aşımı izi taşımıyorsa hata
        ayırt edilemez ve GEÇİCİ sayılır (`BRIDGE_ERROR`): internet koptuğunda
        Bridge tam olarak böyle bir 500 döner.
        """
        if status_code in self._AUTH_STATUSES:
            return FailureCause.AUTH
        if status_code < 500:
            return FailureCause.BUSY
        if LIMIT_MESSAGE_RE.search(detail):
            return FailureCause.QUOTA
        if _AUTH_ERROR_RE.search(detail):
            return FailureCause.AUTH
        if _TIMEOUT_ERROR_RE.search(detail):
            return FailureCause.TIMEOUT
        return FailureCause.BRIDGE_ERROR

    def classify_exception(self, exc: BaseException) -> FailureVerdict:
        """İstek sırasında oluşan istisnayı sınıflandır."""
        if isinstance(exc, self._RUN_LEVEL_EXCEPTIONS):
            return FailureVerdict(
                FailureKind.RUN, f"Bridge ulaşılamıyor: {type(exc).__name__}",
                FailureCause.UNREACHABLE,
            )
        return FailureVerdict(FailureKind.ITEM, f"{type(exc).__name__}: {exc}")

    def classify_limit_message(self, message: str = "") -> FailureVerdict:
        """Kota/limit duyurusu — her zaman koşu düzeyinde. `message`: CLI'nin ilettiği metin."""
        return FailureVerdict(
            FailureKind.RUN, "Claude kota/limit sınırına ulaşıldı", FailureCause.QUOTA, message,
        )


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
