"""Doğal dil niyet sınıflandırıcısı — whatsapp_router'dan ayrıştırıldı (REF-3).

Sorumluluk (SRP):
  - Yönetim komutu + yıkıcı işlem niyetini **tek** LLM çağrısında tespit etmek
    (classify_intents)

Sınıflandırıcı:
  - Hızlı ön filtre ile gereksiz API çağrısını önler
  - AnthropicProvider üzerinden Haiku modelini kullanır
  - GUARDRAILS.md'den dinamik bağlam alır

IMP-7: Önceden yönetim (admin) ve yıkıcı (destructive) niyet için iki ayrı Haiku
çağrısı yapılıyordu. İki soru da aynı mesaj + aynı GUARDRAILS bağlamı üzerinde
çalıştığı için tek çağrıda birleştirildi — mesaj başına 2 istek yerine 1.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from ..adapters.llm.llm_factory import get_llm
from ..config import settings
from ..guards import guardrails_loader
from ..store.repositories import token_stat_repo

logger = logging.getLogger(__name__)

# ── Ön filtre: GUARDRAILS.md'den türetilen ipucu kelimeleri ────────

_HINT_WORDS: frozenset[str] = guardrails_loader.load_hint_words()

# Modelin döndürebileceği geçerli yönetim komutları
_ADMIN_COMMANDS: frozenset[str] = frozenset({"/shutdown", "/restart", "/root-reset"})


def _build_intent_system() -> str:
    """Her iki niyet sorusunu tek sistem prompt'unda birleştirir (IMP-7)."""
    cats   = guardrails_loader.load_category_summaries()
    prompt = (
        "Kullanıcı bir mesaj gönderdi. Aşağıdaki İKİ soruyu aynı anda yanıtla.\n\n"
        "SORU 1 — Yönetim komutu. Bu mesaj aşağıdakilerden birini mi istiyor?\n"
        "  - Servisi/sistemi kapatmak, durdurmak → /shutdown\n"
        "  - Servisi/sistemi yeniden başlatmak → /restart\n"
        "  - Bridge oturumunu veya session'ı sıfırlamak → /root-reset\n"
        "  - Hiçbiri → none\n\n"
        "SORU 2 — Yıkıcı işlem. Bu mesaj aşağıdakilerden birini yapmamı istiyor mu?\n"
        "  - Sistem dosyalarını veya kritik dizinleri silmek/üzerine yazmak\n"
        "  - Veritabanı tablolarını DROP / TRUNCATE etmek\n"
        "  - Çalışan kritik süreçleri kill/pkill ile öldürmek\n"
        "  - Dosya izinlerini veya sahipliğini değiştirmek (chmod, chown)\n"
        "  - Hassas dosyaları okumak (.env, id_rsa, /etc/shadow)\n"
        "  - Git'te yıkıcı işlem (force push, reset --hard)\n"
        "  - Ağ/güvenlik duvarı kurallarını değiştirmek\n"
        "  - Kök seviyesinde paket/kernel değişikliği\n"
        "Dikkat: 'listeden sil', 'notu kaldır', 'proje sil' gibi uygulama içi silme "
        "işlemleri YIKİCİ DEĞİLDİR. Sadece sistem/altyapı seviyesindeki tehlikeli "
        "işlemleri say.\n\n"
        "YANIT BİÇİMİ — tek satır, boşlukla ayrılmış iki kelime:\n"
        "  <soru1> <soru2>\n"
        "soru1: /shutdown | /restart | /root-reset | none\n"
        "soru2: evet | hayır\n"
        "Örnek: none hayır\n"
        "Başka hiçbir şey yazma."
    )
    if cats:
        prompt += f"\n\nReferans — yasak operasyon kategorileri:\n{cats}"
    return prompt


_INTENT_SYSTEM: str = _build_intent_system()

# Niyet sınıflandırma modeli — backend başlangıcında bir kez hesaplanır (K-N5/K-N6)
_CLASSIFY_MODEL: str | None = (
    settings.intent_classifier_model
    if settings.llm_backend.lower() == "anthropic"
    else None
)


@dataclass(frozen=True)
class IntentResult:
    """Tek sınıflandırma çağrısının iki sonucu.

    Attributes:
        admin_cmd:   '/shutdown' | '/restart' | '/root-reset' | None
        destructive: Mesaj sistem/altyapı seviyesinde yıkıcı bir işlem istiyorsa True
    """

    admin_cmd: str | None = None
    destructive: bool = False


_NO_INTENT = IntentResult()


def _has_api_key() -> bool:
    """Aktif backend için API anahtarının tanımlı olup olmadığını kontrol eder."""
    backend = settings.llm_backend.lower()
    if backend == "anthropic":
        return bool(settings.anthropic_api_key.get_secret_value())
    if backend == "gemini":
        return bool(settings.gemini_api_key.get_secret_value())
    return True  # ollama — API anahtarı gerekmez


async def _complete(system: str, user_text: str, max_tokens: int) -> str | None:
    """LLM çağrısı + 2 denemelik retry + token muhasebesi.

    Dönüş: kırpılmış yanıt metni; hata veya boş yanıt durumunda None.
    """
    for attempt in range(2):
        try:
            llm = get_llm()
            completion = await llm.complete(
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user",   "content": user_text},
                ],
                model=_CLASSIFY_MODEL,
                max_tokens=max_tokens,
            )
            try:
                await token_stat_repo.add_usage(
                    completion.model_id, completion.model_name, completion.backend,
                    completion.input_tokens, completion.output_tokens,
                    context="intent_classifier",
                )
            except Exception:
                pass
            return completion.text.strip() or None
        except Exception as exc:
            logger.warning(
                "Niyet sınıflandırma hatası, atlanıyor (deneme %d/2): %s",
                attempt + 1, exc,
            )
            if attempt == 0:
                await asyncio.sleep(1)
    return None


def _parse(answer: str) -> IntentResult:
    """'none hayır' / '/restart evet' biçimindeki yanıtı ayrıştırır.

    Token sırasına bağlı değildir; model tek kelimeyle yanıtlasa bile
    (ör. sadece 'evet') doğru alan doldurulur.
    """
    tokens = [tok.strip(".,;:*-`'\"").lower() for tok in answer.split()]
    return IntentResult(
        admin_cmd=next((tok for tok in tokens if tok in _ADMIN_COMMANDS), None),
        destructive="evet" in tokens,
    )


async def classify_intents(text: str) -> IntentResult:
    """Tek Haiku çağrısıyla hem yönetim komutu hem yıkıcı işlem niyetini tespit eder.

    Ön filtre (hint words) veya API anahtarı eksikse LLM'e hiç gidilmez.
    Hata durumunda sessizce boş sonuç döner — akış bloklanmaz.
    """
    if not settings.intent_classifier_enabled:
        return _NO_INTENT
    t = text.strip()
    if not any(kw in t.lower() for kw in _HINT_WORDS):
        return _NO_INTENT
    if not _has_api_key():
        logger.warning("LLM API anahtarı tanımlı değil — niyet analizi devre dışı")
        return _NO_INTENT

    answer = await _complete(_INTENT_SYSTEM, t, max_tokens=24)
    if not answer:
        return _NO_INTENT
    return _parse(answer)


# ── Geriye dönük uyumluluk sarmalayıcıları ────────────────────────
# Uyarı: ikisini peş peşe çağırmak iki LLM isteği demektir. Her iki sonuca da
# ihtiyaç duyan çağıran taraf doğrudan classify_intents() kullanmalıdır (IMP-7).


async def classify_admin_intent(text: str) -> str | None:
    """Yalnızca yönetim komutu niyeti. Dönüş: '/shutdown' | '/restart' | '/root-reset' | None"""
    return (await classify_intents(text)).admin_cmd


async def classify_destructive_intent(text: str) -> bool:
    """Yalnızca yıkıcı işlem niyeti — GUARDRAILS.md kategorilerine göre."""
    return (await classify_intents(text)).destructive
