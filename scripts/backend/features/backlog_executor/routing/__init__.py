"""EXEC-ITEM-MODEL-1 — backlog executor'ın madde başı model / effort seçimi.

  vocabulary.py — etiket / kural model adlarının motor kataloğuna göre çözümü (aile → güncel sürüm)
  rules.py      — etiketsiz madde için veri odaklı kural tablosu (+ proje `.backlog-model-rules.json`)
  router.py     — öncelik (zorlama > etiket > kural > koşu) + başarısızlıkta yükseltme → `ItemRoute`
  ordering.py   — bölüm içinde ağır madde önce (bağımlılıklar korunur)
  triggers.py   — tetikleyici / ön koşul izi (uyarı + istem satırı; madde atlanmaz)

Etiketin sözdizimi `_model_tag.py`'de (parser onu kullanır); "engelli" sonucu `_blocked.py`'de.
"""
from .ordering import order_by_weight
from .router import InvalidForceModelError, ItemModelRouter, ItemRoute, RunModelRequest
from .rules import PROJECT_RULES_FILE, ModelRuleTable
from .triggers import trigger_hint
from .vocabulary import ModelVocabulary, ResolvedModel, normalize_force_model

__all__ = [
    "PROJECT_RULES_FILE",
    "InvalidForceModelError",
    "ItemModelRouter",
    "ItemRoute",
    "ModelRuleTable",
    "ModelVocabulary",
    "ResolvedModel",
    "RunModelRequest",
    "normalize_force_model",
    "order_by_weight",
    "trigger_hint",
]
