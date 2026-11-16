"""Dış CDN'den yüklenen betik/stil dosyaları alt kaynak bütünlüğü (SRI) taşır (Sonar S5725).

`integrity` olmadan CDN'deki dosya değişirse (ele geçirilmiş CDN, yanlış yayın) uzaktan yönetim
arayüzü o kodu oturum çereziyle çalıştırır. Her harici `<script src>` ve `<link rel=stylesheet>`
`integrity="sha384-…"` + `crossorigin="anonymous"` taşımalı.
"""
from __future__ import annotations

import re
from pathlib import Path

_STATIC = Path(__file__).resolve().parent.parent / "backend" / "static"
_TAG = re.compile(r"<(?:script|link)\b[^>]*>", re.IGNORECASE)
_EXTERNAL = re.compile(r"""\b(?:src|href)\s*=\s*["']https?://""", re.IGNORECASE)


def test_external_assets_have_integrity_and_crossorigin():
    missing = []
    for html in _STATIC.rglob("*.html"):
        for tag in _TAG.findall(html.read_text(encoding="utf-8")):
            if not _EXTERNAL.search(tag):
                continue
            if not re.search(r'integrity\s*=\s*"sha(256|384|512)-[A-Za-z0-9+/=]+"', tag) or \
               'crossorigin="anonymous"' not in tag:
                missing.append(f"{html.relative_to(_STATIC)}: {tag}")
    assert missing == []
