#!/usr/bin/env python3
"""EXEC-ENGINE-PLUGGABLE-001 — kökteki AGENTS.md'yi CLAUDE.md'den üretir.

Claude dışı kodlama motorları (Codex, Gemini, Cursor Agent, Antigravity …) CLAUDE.md'yi
değil AGENTS.md'yi okur. AGENTS.md bu yüzden CLAUDE.md'nin TAM kopyasıdır; elle
düzenlenmez — CLAUDE.md düzenlenir, ardından:

    python3 scripts/agents_md_sync.py          # AGENTS.md'yi yeniden yazar
    python3 scripts/agents_md_sync.py --check  # fark varsa çıkış kodu 1 (yazmaz)

Tek bilinçli fark: CLAUDE.md'nin "özel proje adları" kuralındaki adlar maskelenir
(`<özel-ad-N>`). Adlar koda yazılmaz; CLAUDE.md'deki commit öncesi denetim komutunun
(`git diff --cached | grep -iE "…"`) deseninden okunur — böylece ne bu betik ne de
üretilen dosya özel adı taşır. Eşitlik `scripts/tests/test_agents_md_sync.py`'de.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "CLAUDE.md"
TARGET = ROOT / "AGENTS.md"

# CLAUDE.md'deki denetim komutu: git diff --cached | grep -iE "<desen>"
_GUARD_RE = re.compile(r'git diff --cached \| grep -iE "([^"]+)"')

HEADER = (
    "<!-- Kaynak CLAUDE.md. Değişiklikten sonra python3 scripts/agents_md_sync.py çalıştırın. -->\n\n"
    "> Örnek özel adlar maskelenmiştir. Git denetimi için CLAUDE.md içindeki komutu kullanın.\n\n"
)


class AgentsMdError(RuntimeError):
    """CLAUDE.md beklenen denetim komutunu taşımıyor — maskeleme yapılamaz."""


def private_tokens(source_text: str) -> list[str]:
    """Denetim komutunun deseninden özel adlar (sıra korunur, tekrarsız)."""
    match = _GUARD_RE.search(source_text)
    if match is None:
        raise AgentsMdError("CLAUDE.md'de `git diff --cached | grep -iE \"…\"` denetim komutu bulunamadı")
    tokens: list[str] = []
    for part in match.group(1).split("|"):
        private_name = _strip_word_bounds(part)
        if private_name and private_name.lower() not in (t.lower() for t in tokens):
            tokens.append(private_name)
    if not tokens:
        raise AgentsMdError("denetim deseninde ad yok")
    return tokens



def _strip_word_bounds(part: str) -> str:
    """`\\b…\\b` sarmalını sök: ters bölü dizisini teke indir, sonra `\\b`'leri sil.

    Tek desenli `\\+b` her başlangıçta dizinin sonuna dek tarayıp geri izler
    (Sonar S8786); iki doğrusal adım aynı sonucu verir.
    """
    return re.sub(r"\\b", "", re.sub(r"\\+", r"\\", part)).strip()


def _placeholder(tokens: list[str], token: str) -> str:
    lowered = [t.lower() for t in tokens]
    return f"<özel-ad-{lowered.index(token.lower()) + 1}>"


def _mask_guard(match: re.Match, tokens: list[str]) -> str:
    """Denetim komutunun desenini parça parça maskele (`\\b…\\b` sarmalı korunur)."""
    parts = []
    for part in match.group(1).split("|"):
        core = _strip_word_bounds(part)
        parts.append(part.replace(core, _placeholder(tokens, core)) if core else part)
    return match.group(0).replace(match.group(1), "|".join(parts))


def mask(text: str, tokens: list[str]) -> str:
    text = _GUARD_RE.sub(lambda m: _mask_guard(m, tokens), text)
    for token in tokens:
        pattern = re.compile(rf"(?<![\w-]){re.escape(token)}(?![\w-])", re.IGNORECASE)
        text = pattern.sub(_placeholder(tokens, token), text)
    return text


def render(source_text: str) -> str:
    return HEADER + mask(source_text, private_tokens(source_text))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="yazma; fark varsa çıkış kodu 1")
    args = parser.parse_args(argv)
    expected = render(SOURCE.read_text(encoding="utf-8"))
    current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
    if args.check:
        if current != expected:
            sys.stderr.write("AGENTS.md CLAUDE.md ile eşit değil — `python3 scripts/agents_md_sync.py` çalıştır.\n")
            return 1
        return 0
    if current != expected:
        TARGET.write_text(expected, encoding="utf-8")
        sys.stdout.write("AGENTS.md güncellendi.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
