"""REDACT-WRITE-1 — üç maskeleyici kopyasının AYRIŞMADIĞINI doğrular.

Aynı sır deseni üç yerde yaşamak zorunda; üçü de ayrı SÜREÇ (ve ikisi ayrı
DİL) olduğu için ortak bir kütüphane paylaşamazlar:

  1. `backend/security/secret_redactor.py`      — FastAPI (yazma + okuma yolu)
  2. `claude-code-bridge/_redact.js`            — Bridge (conv_history, root_actions)
  3. `cc-admin/src/audit/redact.mjs`            — cc_admin (denetim izi, bildirim)

Kopyaların zamanla ayrışması gerçek ve sessiz bir risktir: birine yeni bir
sır türü eklenir, diğerlerinde eksik kalır ve o kanaldan sır sızmaya devam
eder — kimse fark etmez, çünkü "redaksiyon var" denir.

Bu test o riski görünür kılar. Desen GÖVDELERİ karşılaştırılmaz (Python ile
JS regex sözdizimi farklı: `(?i)` vs `/…/gi`); karşılaştırılan şey desen
ADLARIDIR, yani "hangi sır TÜRLERİ kapsanıyor" sorusu. Yeni bir tür eklerken
üçünü de güncelle; bu test aksini söyler.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]

_PY_REDACTOR = _ROOT / "scripts" / "backend" / "security" / "secret_redactor.py"
_BRIDGE_REDACTOR = _ROOT / "scripts" / "claude-code-bridge" / "_redact.js"
_CC_ADMIN_REDACTOR = _ROOT / "cc-admin" / "src" / "audit" / "redact.mjs"

# `("anthropic_key", re.compile(...))` ve `["anthropic_key", /.../g]`
_NAME_RE = re.compile(r"""["(\[]\s*["']([a-z_]+)["']\s*,""")


def _pattern_names(path: Path) -> set[str]:
    """Dosyadaki `_PREFIXED_PATTERNS` bloğunun desen adlarını çıkarır."""
    text = path.read_text(encoding="utf-8")
    marker = "PREFIXED_PATTERNS"
    assert marker in text, f"{path.name}: PREFIXED_PATTERNS bloğu bulunamadı"
    block = text[text.index(marker):]
    # Blok, kapanış parantezinde biter — ilk `)\n` / `];` yeterli sınır.
    end = min(
        (i for i in (block.find("\n)"), block.find("\n];")) if i > 0),
        default=len(block),
    )
    return set(_NAME_RE.findall(block[:end]))


@pytest.mark.parametrize("path", [_PY_REDACTOR, _BRIDGE_REDACTOR, _CC_ADMIN_REDACTOR])
def test_redactor_dosyasi_mevcut(path: Path) -> None:
    assert path.is_file(), f"maskeleyici kopyası kayıp: {path}"


def test_desen_adlari_uc_kopyada_ayni() -> None:
    """Üç kopya AYNI sır türlerini kapsamalı."""
    py = _pattern_names(_PY_REDACTOR)
    bridge = _pattern_names(_BRIDGE_REDACTOR)
    cc_admin = _pattern_names(_CC_ADMIN_REDACTOR)

    assert py, "Python maskeleyicisinde desen bulunamadı"
    assert py == bridge, (
        "Bridge maskeleyicisi Python'dan ayrışmış — "
        f"yalnız Python'da: {sorted(py - bridge)}, yalnız Bridge'de: {sorted(bridge - py)}"
    )
    assert py == cc_admin, (
        "cc_admin maskeleyicisi Python'dan ayrışmış — "
        f"yalnız Python'da: {sorted(py - cc_admin)}, yalnız cc_admin'de: {sorted(cc_admin - py)}"
    )


def test_sir_anahtar_sozcukleri_ayni() -> None:
    """`SECRET|TOKEN|PASSWORD|…` listesi de aynı olmalı — asıl kapsam orada."""

    def words(path: Path) -> set[str]:
        """`SECRET_KEY_WORDS` atamasındaki dize parçalarını birleştirip böler.

        Atama her iki dilde de çok parçalı bir dize (Python'da bitişik
        `r"…"` parçaları, JS'te `+` ile eklenen parçalar), bu yüzden önce
        atamanın gövdesi kesilir, sonra içindeki TÜM dize sabitleri
        birleştirilip `|` ile bölünür.
        """
        text = path.read_text(encoding="utf-8")
        body = text[text.index("SECRET_KEY_WORDS") :]
        body = body[body.index("=") + 1 :]
        # Python: kapanış parantezi satır başında. JS: satır sonu `;`.
        end = min(i for i in (body.find("\n)"), body.find(";\n")) if i > 0)
        chunks = re.findall(r'"([^"]*)"', body[:end])
        return {w for w in "".join(chunks).split("|") if w}

    py, bridge, cc_admin = words(_PY_REDACTOR), words(_BRIDGE_REDACTOR), words(_CC_ADMIN_REDACTOR)
    assert py == bridge, f"Bridge sır sözcükleri ayrışmış: {py ^ bridge}"
    assert py == cc_admin, f"cc_admin sır sözcükleri ayrışmış: {py ^ cc_admin}"


def test_python_redactor_is_linear_on_long_digit_runs() -> None:
    """S8786 (üç kopyada aynı): `\\d{6,}:` bir rakam dizisinin her konumundan yeniden başlıyordu —
    50 bin rakam ≈ 1,5 sn. `(?<!\\d)` ile dizinin yalnız başından denenir."""
    import time

    from backend.security.secret_redactor import redact

    started = time.perf_counter()
    redact("1" * 50000)
    assert time.perf_counter() - started < 0.25
    assert "AAHrandomsecretvalue0123456789abcdefghi" not in redact(
        "bot8123456789:AAHrandomsecretvalue0123456789abcdefghi/sendMessage"
    )
