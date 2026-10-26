"""Anthropic model kataloğu — tek kaynak model metadata + capability sorgusu.

Amaç (BACKLOG: otomatik güncel model kataloğu): `/model`, `/remote/api/models`
ve `AnthropicProvider`'ın thinking-payload seçimi artık tek bir yerden
(bu modül) besleniyor — önceden `model_cmd.py` ve `llm_factory.py`'de elle
senkronize edilen iki ayrı alias sözlüğü vardı.

Katman sırası: statik (insan tarafından atanmış, test edilmiş) veri HER ZAMAN
öncelikli; canlı Anthropic Models API (`GET /v1/models`) yalnızca (a) statik
sözlükte olmayan YENİ modelleri otomatik alias'layıp listeye eklemek, (b)
tanınmayan bir model_id için thinking capability'sini best-effort tahmin etmek
için kullanılır. Canlı API'ye hiç erişilemezse (network yok, key yok) bu modül
sessizce statik veriye düşer — asla boş/patlamış davranış üretmez.

`ModelCatalogRefresher` (services/model_catalog_refresher.py) günde bir kere
`refresh(force=True)` çağırıp cache'i tazeler; bu modülün kendisi de herhangi
bir metod çağrıldığında cache süresi dolmuşsa (TTL:
`settings.model_catalog_refresh_hours`) tembel biçimde yeniler.

CLI `--effort` flag gate'lemesi (`adapters/llm/bridge_provider.py`,
`features/menu.py`) BİLEREK bu modüle taşınmadı — o bilgi Anthropic'in hiçbir
API'sinde yok, yalnızca bu repodaki dondurulmuş Claude Code CLI paketinin
kaynağında var (bkz. CLAUDE.md /effort, /thinking bölümleri).
"""
from __future__ import annotations

import logging
import re
import time

import httpx

from ...config import settings

logger = logging.getLogger(__name__)

_API_MODELS_URL = "https://api.anthropic.com/v1/models"
_API_VERSION = "2023-06-01"

# ── Statik fallback — insan tarafından atanmış kısa alias'lar. Bunlar HER
# ZAMAN canlı katalogtan auto-derive edilen alias'lardan önceliklidir; canlı
# API erişilemezse tek kaynak bunlardır.
# Sıra ÖNEMLİ: picker satırları bu sözlüğün sırasını korur (kademe içinde
# ayrıca aile+sürüme göre sıralanır, bkz. `_model_sort_key`).
_STATIC_ALIASES: dict[str, str] = {
    "haiku":    "claude-haiku-4-5-20251001",
    "sonnet":   "claude-sonnet-4-6",
    "sonnet5":  "claude-sonnet-5",
    "sonnet55": "claude-sonnet-5-5",  # 2026-10-13; CLI 2.1.296 kataloğu (2.1.283 tanımıyor — köprü CLI'ı güncel olmalı)
    "opus":     "claude-opus-4-8",
    "opus5":    "claude-opus-5",
    "opus55":   "claude-opus-5-5",   # 2026-09-22 çıktı; CLI 2.1.280 kataloğu + canlı erişim testi 2026-09-23
    "fable":    "claude-fable-5",
    "fable51":  "claude-fable-5-1",
    # EXEC-MODEL-TIER-1: erişilebilir ama güncel olmayan modeller. Daha önce
    # hiçbir alias'ları yoktu, yani hiçbir seçicide görünmüyorlardı; artık
    # "Diğer" kademesinden seçilebiliyorlar.
    "sonnet45": "claude-sonnet-4-5",
    "opus4":    "claude-opus-4-0",
    "opus41":   "claude-opus-4-1",
    "opus45":   "claude-opus-4-5",
    "opus46":   "claude-opus-4-6",
    "opus47":   "claude-opus-4-7",
}

# ── EXEC-ITEM-MODEL-1: aile → güncel sürüm (backlog madde etiketi `[@opus/high]`) ──
# Madde etiketinde ve executor'ın kural/yükseltme katmanlarında AİLE adı yazılır;
# hangi sürüme gideceği YALNIZ burada, aile başına tek satırda belirlenir.
# Yeni model çıkınca (ör. Opus 5.6): `_STATIC_ALIASES`'a sürüm satırı
# (`"opus56": "claude-opus-5-6"`) + burada ailenin satırı (`"opus": "opus56"`).
# BACKLOG etiketleri ve kural tablosu değişmez. Not: buradaki aile adı yalnız
# backlog etiketinde bu anlamı taşır — `/model opus` hâlâ `_STATIC_ALIASES["opus"]`'tur.
FAMILY_CURRENT_ALIASES: dict[str, str] = {
    "haiku":  "haiku",
    "sonnet": "sonnet55",
    "opus":   "opus55",
    "fable":  "fable51",
}

_PINNED_ALIAS_RE = re.compile(r"^([a-z]+)\d+$")


def family_of_alias(alias: str | None) -> str:
    """Takma adın ailesi: "opus55" → "opus", "sonnet" → "sonnet"; aile tanınmıyorsa ""."""
    value = (alias or "").strip().lower()
    if value in FAMILY_CURRENT_ALIASES:
        return value
    match = _PINNED_ALIAS_RE.match(value)
    if match and match.group(1) in FAMILY_CURRENT_ALIASES:
        return match.group(1)
    # Tam model kimliği ("claude-sonnet-4-6") — sihirbazın zorlaması bunu gönderir.
    return _model_family(value) if value.startswith("claude-") else ""

# EXEC-MODEL-TIER-1: `claude-3-5-haiku-20241022` -> "Haiku 4.5" ve
# `claude-3-5-sonnet-20241022` -> "Sonnet 4.6" eşlemeleri BURADAN KALDIRILDI.
# Yanlıştılar (bu ID'ler gerçekte Haiku 3.5 / Sonnet 3.5) ve doğru isimle
# tutmanın da anlamı yok: canlı erişim testinde ikisi de bu hesapta
# reddediliyor (bkz. `_NO_ACCESS_MODEL_IDS`). Mythos 5/5.1 aynı sebeple düştü.
_STATIC_MODEL_NAMES: dict[str, str] = {
    "claude-haiku-4-5": "Haiku 4.5",
    "claude-haiku-4-5-20251001": "Haiku 4.5",
    "claude-sonnet-4-5": "Sonnet 4.5",
    "claude-sonnet-4-6": "Sonnet 4.6",
    "claude-sonnet-5": "Sonnet 5",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-opus-4-0": "Opus 4",
    "claude-opus-4-1": "Opus 4.1",
    "claude-opus-4-5": "Opus 4.5",
    "claude-opus-4-6": "Opus 4.6",
    "claude-opus-4-7": "Opus 4.7",
    "claude-opus-4-8": "Opus 4.8",
    "claude-opus-5": "Opus 5",
    "claude-opus-5-5": "Opus 5.5",
    "claude-fable-5": "Fable 5",
    "claude-fable-5-1": "Fable 5.1",
}


# ── Erişim doğrulaması ────────────────────────────────────────────
# EXEC-MODEL-TIER-1 (2026-09-02): aşağıdaki ID'lerin her biri için canlı
# `claude --print --model <id> --max-turns 1 'hi'` çalıştırıldı; hepsi
# "may not exist or you may not have access to it" ile reddedildi.
# Katalogda görünmek erişilebilir olmak DEĞİLDİR — Mythos 5/5.1 CLI
# kataloğunda tam capability taşıdığı hâlde bu hesaba kapalı.
# Çalışmayan seçenek sunmamak için hiçbir kademede listelenmezler.
_NO_ACCESS_MODEL_IDS: frozenset[str] = frozenset({
    "claude-3-5-haiku", "claude-3-5-haiku-20241022",
    "claude-3-5-sonnet", "claude-3-5-sonnet-20241022",
    "claude-3-7-sonnet",
    "claude-sonnet-4-0",
    "claude-mythos-5", "claude-mythos-5-1",
})

# ── "Güncel" kademe tanımı ────────────────────────────────────────
# Kaynak: CLI 2.1.258 gömülü model kataloğu (`family` alanı + ID'de kodlanan
# sürüm). Anthropic /v1/models bu makinede kullanılamıyor (ANTHROPIC_API_KEY
# tanımlı değil), bu yüzden tek kaynak CLI kataloğu. Katalogda model başına
# deprecated/retired/hidden bayrağı ARANDI, YOK — bu yüzden kural sürüm+aile
# üzerinden türetildi:
#
#   Bir model GÜNCEL sayılır eğer erişilebilirse VE
#     (a) Claude 5 neslindense (sürümün ilk bileşeni >= 5), VEYA
#     (b) kendi ailesinin erişilebilir EN YENİ üyesiyse — Haiku gibi henüz
#         5 nesli olmayan aileler birinci kademede temsilsiz kalmasın diye.
#
# Sonuç (2026-09-02): güncel = Haiku 4.5, Sonnet 5, Opus 5, Fable 5, Fable 5.1.
# 2026-09-23: Opus 5.5 (`claude-opus-5-5`) eklendi — CLI 2.1.280 kataloğunda
# effort/max_effort/xhigh_effort/adaptive_thinking taşıyor (Opus 5 ile aynı desen
# + `rejects_disabled_thinking`); mevcut "opus-5" alt-dize kontrolleri onu da kapsar.
# 2026-10-13: Sonnet 5.5 (`claude-sonnet-5-5`) eklendi — CLI 2.1.296 kataloğunda
# effort seçenekleri low/medium/high/xhigh/max (Sonnet 5 ile aynı desen); mevcut
# "sonnet-5" alt-dize kontrolleri (xhigh, adaptive-only, bilinen model) onu da kapsar.
# Sonnet 5 gibi `thinking: disabled` kabul ETMEZ (API 400) — bu projede zaten adaptive.
# Diğer = Sonnet 4.5/4.6, Opus 4/4.1/4.5/4.6/4.7/4.8.
_CURRENT_GENERATION = 5
_FAMILY_ORDER: tuple[str, ...] = ("haiku", "sonnet", "opus", "fable", "mythos")
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")


def _model_family(model_id: str) -> str:
    """Model ID'sinden aile adı ('opus', 'sonnet', ...); bilinmiyorsa ''."""
    m = (model_id or "").lower()
    for fam in _FAMILY_ORDER:
        if fam in m:
            return fam
    return ""


def _model_version(model_id: str) -> tuple[int, ...]:
    """ID'deki sürüm bileşenleri: 'claude-opus-4-8' -> (4, 8), 'claude-opus-5' -> (5,).

    Tarih son eki ('-20251001') sürüm sanılmasın diye önce atılır. Eski
    'claude-3-5-sonnet' deseninde sürüm aile adından ÖNCE geldiği için
    konuma değil, yalnızca sayısal parçalara bakılır.
    """
    m = _DATE_SUFFIX_RE.sub("", (model_id or "").lower())
    return tuple(int(p) for p in m.split("-") if p.isdigit())


def _version_sort_key(version: tuple[int, ...], width: int = 3) -> tuple[int, ...]:
    """Sürümü sabit genişliğe pedleyip TERS sıralama anahtarı üretir (yeni önce).

    Pedleme şart: pedlemeden (5,) < (5,1) olur ve Fable 5, Fable 5.1'in önüne
    geçerdi.
    """
    padded = tuple(version) + (0,) * (width - len(version))
    return tuple(-x for x in padded[:width])


def _model_sort_key(model_id: str) -> tuple:
    fam = _model_family(model_id)
    fam_order = _FAMILY_ORDER.index(fam) if fam in _FAMILY_ORDER else len(_FAMILY_ORDER)
    return (fam_order, _version_sort_key(_model_version(model_id)))


def is_model_accessible(model_id: str) -> bool:
    """Model bu hesapta çağrılabiliyor mu? (canlı doğrulanmış deny-list)"""
    return bool(model_id) and (model_id or "").lower() not in _NO_ACCESS_MODEL_IDS


def is_current_model(model_id: str, known_ids: "set[str] | None" = None) -> bool:
    """Model birinci kademede ('Güncel') gösterilmeli mi?

    `known_ids`: aile içi "en yeni" karşılaştırmasının yapılacağı evren;
    verilmezse statik katalog kullanılır.
    """
    if not is_model_accessible(model_id):
        return False
    version = _model_version(model_id)
    if version and version[0] >= _CURRENT_GENERATION:
        return True
    family = _model_family(model_id)
    if not family or not version:
        return False
    universe = known_ids if known_ids is not None else set(_STATIC_MODEL_NAMES)
    peers = [
        _model_version(i) for i in universe
        if _model_family(i) == family and is_model_accessible(i) and _model_version(i)
    ]
    return bool(peers) and version == max(peers)


def static_display_name(model_id: str) -> str:
    """Statik katalogdaki görünen ad; yoksa ID'nin kendisi (sync — fetch tetiklemez)."""
    return _STATIC_MODEL_NAMES.get(model_id, model_id)

# Effort seviyesi → extended thinking budget_tokens (Anthropic Messages API
# `thinking.enabled` payload formatı). Bu OUR OWN eşleme — Anthropic'in
# capability API'si "kaç token" sorusuna cevap vermez, yalnızca "destekliyor
# mu" bilgisini verir; bu yüzden canlı veriyle güncellenmez.
_EFFORT_BUDGETS: dict[str, int] = {
    "low":    1024,
    "medium": 4000,
    "high":   16000,
    "xhigh":  24000,
    "max":    32000,
}

# CLI 2.1.258 gomulu model katalogunda `xhigh_effort` capability'si tasiyan
# model desenleri (EXEC-EFFORT-XHIGH-1, 2026-09-02). Kanit iki kaynakli:
#   (a) bin/claude.exe string dump'indan cikarilan model katalogu
#       (capabilities:["effort","max_effort","xhigh_effort",...])
#   (b) canli `--model X --effort xhigh` cagrisi; UYGULANAN seviye CLI'nin
#       Bash'e verdigi `$CLAUDE_EFFORT` degiskeninden okundu.
# Canli sonuclar:
#   sonnet-5 / opus-4-7 / opus-4-8 / opus-5 / fable-5 / fable-5-1 -> xhigh
#   sonnet-4-6 / opus-4-6 -> CLI sessizce 'high'a dusurur  => xhigh SUNULMAZ
#   haiku-4-5 -> --effort hic uygulanmaz (CLAUDE_EFFORT bos doner)
# Mythos 5 / 5.1 katalogda xhigh_effort tasir ama bu hesapta erisim yok
# ("model may not exist or you may not have access"), bu yuzden listede degil.
_XHIGH_EFFORT_PATTERNS: tuple[str, ...] = (
    "sonnet-5", "opus-4-7", "opus-4-8", "opus-5", "fable-5",
)


def is_valid_effort_level(level: str | None) -> bool:
    return level in _EFFORT_BUDGETS


def supports_xhigh_effort(model_id: str) -> bool:
    """Model `xhigh` effort seviyesini gercekten uyguluyor mu?

    False donen modellerde CLI seviyeyi sessizce 'high'a dusurur — bu yuzden
    menu o modellerde xhigh butonunu hic gostermez ve BridgeLLMProvider
    bayragi acikca 'high' olarak gonderir (sessiz dusurme yerine gorunur
    dusurme). Kanit icin bkz. `_XHIGH_EFFORT_PATTERNS`.
    """
    m = (model_id or "").lower()
    if not m or "haiku" in m:
        return False
    return any(k in m for k in _XHIGH_EFFORT_PATTERNS)


def _is_haiku_4_5(model_id: str) -> bool:
    return "haiku-4-5" in (model_id or "").lower()


def _is_adaptive_only(model_id: str) -> bool:
    """Yalnızca adaptive thinking destekleyen bilinen model ailesi mi?

    Anthropic docs (Haziran 2026): Opus 4.7, Opus 4.8, Sonnet 5, Fable 5/5.1,
    Mythos 5/5.1 manual thinking'i KABUL ETMEZ — `budget_tokens` payload'u 400
    döndürür; yalnızca adaptive. Opus 5 de aynı "Claude 5 ailesi" desenine
    uyuyor (EXEC-EFFORT-OPUS5-1: CLI 2.1.220 binary'sindeki model kataloğunda
    `claude-opus-5` capabilities'i `claude-fable-5`/`claude-opus-4-8` ile
    birebir aynı şekilde adaptive_thinking taşıyor, ayrı bir manual-budget
    işareti yok).
    """
    m = (model_id or "").lower()
    return any(k in m for k in ("opus-4-7", "opus-4-8", "opus-5", "sonnet-5", "fable-5", "mythos-5"))


def _is_known_model(model_id: str) -> bool:
    """Bu model_id aşağıdaki statik desenlerden birine uyuyor mu (test edilmiş, bilinen)?"""
    m = (model_id or "").lower()
    if not m:
        return False
    if m in _STATIC_MODEL_NAMES:
        return True
    return any(k in m for k in (
        "haiku", "sonnet-4-6", "sonnet-5", "opus-4-6", "opus-4-7", "opus-4-8",
        "opus-5", "fable-5", "mythos-5",
    ))


def _static_supports_manual_thinking(model_id: str) -> bool:
    """Model `thinking: {type:"enabled", budget_tokens:N}` payload'unu destekliyor mu?

    Anthropic docs (Haziran 2026) + EXEC-EFFORT-OPUS5-1 (Temmuz 2026):
    - Desteklemez (400 error): Opus 4.7, Opus 4.8, Opus 5, Sonnet 5, Fable 5, Mythos 5, Haiku ailesi
    - Destekler: Sonnet 4.6, Opus 4.6, Sonnet 4.5 ve önceki sürümler
    """
    m = (model_id or "").lower()
    if not m:
        return False
    if "haiku" in m:
        return False
    if _is_adaptive_only(m):
        return False
    return True


def _static_supports_adaptive_thinking(model_id: str) -> bool:
    """Model `thinking: {type:"adaptive"}` payload'unu destekliyor mu?

    Anthropic docs (Haziran 2026) + EXEC-EFFORT-OPUS5-1: Opus 4.7/4.8/5, Fable 5,
    Mythos 5, Sonnet 4.6, Opus 4.6, Haiku 4.5 adaptive thinking destekler.
    """
    m = (model_id or "").lower()
    if _is_adaptive_only(m):
        return True
    if "sonnet-4-6" in m or "opus-4-6" in m:
        return True
    if _is_haiku_4_5(m):
        return True
    return False


def derive_alias(display_name: str | None) -> str:
    """'Claude Sonnet 6' → 'sonnet6'. Saf fonksiyon — insan alias'larına asla dokunmaz.

    Yeni bir model ailesi canlı API'de göründüğünde ve statik `_STATIC_ALIASES`
    içinde karşılığı yoksa, `/model`/web chat picker'da otomatik kullanılabilir
    olması için bu türetilmiş alias kullanılır.
    """
    name = (display_name or "").strip()
    name = re.sub(r"^claude\s+", "", name, flags=re.IGNORECASE)
    name = name.lower()
    name = re.sub(r"[^a-z0-9]+", "", name)
    return name


class ModelCatalog:
    """Anthropic model listesi + capability sorgu servisi (canlı + statik fallback, SRP).

    Tek instance `get_model_catalog()` ile alınır (DIP — `get_llm()`/
    `get_messenger()` fabrika deseniyle tutarlı).
    """

    def __init__(self) -> None:
        self._models: list[dict] | None = None
        self._fetched_at: float = 0.0

    async def refresh(self, force: bool = False) -> list[dict]:
        """Canlı `GET /v1/models` yanıtını döndürür (cache'li). Hata → önceki/boş liste.

        `ModelCatalogRefresher` günlük olarak `force=True` çağırır; diğer tüm
        çağrı yerleri TTL'e göre tembel yenilenmiş cache'i kullanır.
        """
        ttl = settings.model_catalog_refresh_hours * 3600
        if not force and self._models is not None and (time.monotonic() - self._fetched_at) < ttl:
            return self._models

        api_key = settings.anthropic_api_key.get_secret_value()
        if not api_key:
            logger.debug("ModelCatalog: ANTHROPIC_API_KEY tanımlı değil, statik fallback kullanılacak")
            return self._models or []

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    _API_MODELS_URL,
                    headers={"x-api-key": api_key, "anthropic-version": _API_VERSION},
                )
                resp.raise_for_status()
                data = resp.json()
            models = data.get("data", [])
            self._models = models
            self._fetched_at = time.monotonic()
            logger.info("ModelCatalog: %d model canlı API'den yenilendi", len(models))
        except Exception as exc:
            logger.warning(
                "ModelCatalog: canlı API'ye erişilemedi, önceki/statik veri korunuyor: %s", exc,
            )
        return self._models or []

    def _find_live(self, model_id: str) -> dict | None:
        if not self._models:
            return None
        for m in self._models:
            if m.get("id") == model_id:
                return m
        return None

    async def known_model_ids(self) -> set[str]:
        """`/remote-unban` tarzı listeleme değil — yeni-model diff'i için (refresher kullanır)."""
        models = await self.refresh()
        if models:
            return {m["id"] for m in models if m.get("id")}
        return set(_STATIC_MODEL_NAMES.keys())

    async def get_display_name(self, model_id: str) -> str:
        await self.refresh()
        live = self._find_live(model_id)
        if live and live.get("display_name"):
            return live["display_name"]
        return _STATIC_MODEL_NAMES.get(model_id, model_id)

    @staticmethod
    def _build_aliases(models: list[dict]) -> dict[str, str]:
        """alias → tam model ID, statik + canlı-yeni birleşik (statik her zaman öncelikli)."""
        aliases = dict(_STATIC_ALIASES)
        known_full_ids = set(aliases.values())
        for m in models:
            mid = m.get("id", "")
            # EXEC-MODEL-TIER-1: canlı API bir gün erişilemeyen bir model
            # döndürürse de listeye girmesin.
            if not mid or mid in known_full_ids or not is_model_accessible(mid):
                continue
            alias = derive_alias(m.get("display_name", "") or mid)
            if alias and alias not in aliases:
                aliases[alias] = mid
        return aliases

    async def list_all_aliases(self) -> dict[str, str]:
        """alias → tam model ID (async, gerekirse tazeler).

        `/model` buton listesi ve `/remote/api/models` (web chat dropdown) bu
        TEK fonksiyonu kullanır — yeni bir model canlı API'de göründüğünde
        kod değişikliği/restart olmadan otomatik listeye girer.
        """
        models = await self.refresh()
        return self._build_aliases(models)

    def list_all_aliases_sync(self) -> dict[str, str]:
        """alias → tam model ID (sync — YALNIZCA bellek-içi cache'i okur, fetch tetiklemez).

        Scan pipeline / backlog executor (`adapters/llm/llm_factory.py`)
        sync çağrı zincirinde olduğu için bu kullanılır. Cache,
        `ModelCatalogRefresher`'ın günlük arka plan görevi tarafından
        tazelenir; ilk restart'tan hemen sonraki çok kısa pencerede cache boş
        olabilir — bu durumda yalnızca statik alias'lar döner (eski davranış).
        """
        return self._build_aliases(self._models or [])

    @staticmethod
    def _split_tiers(aliases: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
        """alias sözlüğünü (güncel, diğer) olarak ayırır; erişilemeyenleri düşürür.

        TEK KAYNAK: `/model`, `/remote/api/models` ve menü seçicilerinin
        hepsi bunu kullanır — hiçbiri kendi model listesini tutmaz.
        """
        listable = {a: m for a, m in aliases.items() if is_model_accessible(m)}
        universe = set(listable.values()) | set(_STATIC_MODEL_NAMES)
        current: dict[str, str] = {}
        other: dict[str, str] = {}
        for alias, mid in sorted(listable.items(), key=lambda kv: _model_sort_key(kv[1])):
            target = current if is_current_model(mid, universe) else other
            target[alias] = mid
        return current, other

    async def list_tiered_aliases(self) -> tuple[dict[str, str], dict[str, str]]:
        """(güncel, diğer) alias→ID sözlükleri — picker'ların tek kaynağı."""
        return self._split_tiers(await self.list_all_aliases())

    def list_tiered_aliases_sync(self) -> tuple[dict[str, str], dict[str, str]]:
        """`list_tiered_aliases()`'ın sync karşılığı (yalnızca bellek-içi cache)."""
        return self._split_tiers(self.list_all_aliases_sync())

    async def resolve_alias(self, arg: str) -> str:
        """Alias'ı ("sonnet", "sonnet6", ...) tam model ID'sine çevirir (async, tazeler).

        Alias değilse (tam model adı verilmişse) olduğu gibi döner —
        `model_cmd.py`'nin eski davranışıyla birebir aynı.
        """
        arg = (arg or "").strip().lower()
        if not arg:
            return arg
        aliases = await self.list_all_aliases()
        return aliases.get(arg, arg)

    def resolve_alias_sync(self, arg: str) -> str:
        """`resolve_alias()`'ın sync karşılığı — `llm_factory.py::resolve_model_alias()` kullanır."""
        arg = (arg or "").strip().lower()
        if not arg:
            return arg
        return self.list_all_aliases_sync().get(arg, arg)

    async def supports_manual_thinking(self, model_id: str) -> bool:
        """Bilinen modeller için statik (test edilmiş) mantık; bilinmeyen için canlı capability."""
        if _is_known_model(model_id):
            return _static_supports_manual_thinking(model_id)
        await self.refresh()
        live = self._find_live(model_id)
        if live:
            supported = (
                live.get("capabilities", {})
                .get("thinking", {})
                .get("types", {})
                .get("enabled", {})
                .get("supported")
            )
            if supported is not None:
                return bool(supported)
        return _static_supports_manual_thinking(model_id)

    async def supports_adaptive_thinking(self, model_id: str) -> bool:
        """Bilinen modeller için statik (test edilmiş) mantık; bilinmeyen için canlı capability."""
        if _is_known_model(model_id):
            return _static_supports_adaptive_thinking(model_id)
        await self.refresh()
        live = self._find_live(model_id)
        if live:
            supported = (
                live.get("capabilities", {})
                .get("thinking", {})
                .get("types", {})
                .get("adaptive", {})
                .get("supported")
            )
            if supported is not None:
                return bool(supported)
        return _static_supports_adaptive_thinking(model_id)

    def effort_budget(self, level: str) -> int:
        return _EFFORT_BUDGETS[level]

    @staticmethod
    def supports_xhigh_effort(model_id: str) -> bool:
        """`xhigh` bu modelde uygulanir mi? (statik — CLI katalogu tek kaynak)"""
        return supports_xhigh_effort(model_id)


_instance: ModelCatalog | None = None


def get_model_catalog() -> ModelCatalog:
    """Uygulama boyunca tek `ModelCatalog` örneği döner (singleton, DIP)."""
    global _instance
    if _instance is None:
        _instance = ModelCatalog()
    return _instance


def reset_model_catalog() -> None:
    """Test izolasyonu için singleton'ı sıfırla. Production kodunda çağrılmamalı."""
    global _instance
    _instance = None
