"""Bridge yardımcı modülü — REFAC-9 (SRP).

Sorumluluk:
  - Dosya adı sanitizasyonu (güvenlik / PI-FIX-3)
  - Beta modunda bağlı projenin mesaj giriş URL'si (tek kaynak — BUG-RTE-5)

CLAUDE.md önbelleği (K8) CTX-LOSS-1 ile kaldırıldı: Claude Code CLI cwd'deki
CLAUDE.md'yi otomatik yüklüyor; init_prompt'a tekrar koymak çift bağlam yaratıyordu.

_bridge_client.py → iletim mantığı (retry, forwarding, hata eşleme)
"""
from __future__ import annotations

import re

# ── Dosya adı sanitizasyonu (PI-FIX-3) ───────────────────────────────────

_SAFE_FILENAME_RE = re.compile(r"[^\w.\-\s]", re.UNICODE)


def sanitize_filename(name: str) -> str:
    """Dosya adından potansiyel injection karakterlerini kaldır, uzunluğu sınırla."""
    safe = _SAFE_FILENAME_RE.sub("_", name or "")
    return safe[:200] or "(isimsiz)"


# ── Beta proje mesaj girişi (BUG-RTE-5) ──────────────────────────────────

# Bağlı proje mesajları kendi whatsapp_router'ındaki bu endpoint'ten alır; yol
# projenin router prefix'ine aittir ve 99-root'un MESSENGER_TYPE ayarından
# bağımsızdır. messenger_type'tan türetmek telegram kurulumunda buton
# iletimini 404'e düşürüyordu (metin/belge iletimi sabit yolu kullanıyordu).
_PROJECT_INBOX_PATH = "/whatsapp/internal/message"


def project_inbox_url(api_port: int) -> str:
    """Beta modunda mesajın iletileceği proje URL'sini üretir — tek kaynak."""
    return f"http://localhost:{api_port}{_PROJECT_INBOX_PATH}"
