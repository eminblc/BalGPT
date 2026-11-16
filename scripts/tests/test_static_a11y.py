"""Uzak arayüz sayfalarında form denetimleri erişilebilir adla etiketlenir (Sonar Web:InputWithoutLabelCheck,
Web:S6853, Web:S6825).

Ekran okuyucu kullanan biri giriş formunda alanların ne olduğunu duyamıyordu (yalnız placeholder);
sesli asistanın güç anahtarı ve konuş düğmesi adsızdı; düğmenin içindeki tuval `aria-hidden` taşıyordu.
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

_STATIC = Path(__file__).resolve().parent.parent / "backend" / "static" / "remote"
_PAGES = [_STATIC / "index.html", _STATIC / "voice" / "index.html"]


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.inputs: list[dict] = []
        self.label_for: set[str] = set()
        self.label_stack: list[dict] = []
        self.buttons: list[dict] = []
        self.aria_hidden_tags: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("aria-hidden") == "true" and tag in {"canvas", "button", "input", "a", "select", "textarea"}:
            self.aria_hidden_tags.append(tag)
        if tag == "label":
            if a.get("for"):
                self.label_for.add(a["for"])
            self.label_stack.append({"text": "", "inputs": []})
        elif tag == "input" and a.get("type") not in {"hidden", "submit", "button"}:
            entry = {"attrs": a, "wrapped": None}
            if self.label_stack:
                entry["wrapped"] = self.label_stack[-1]
            self.inputs.append(entry)
        elif tag == "button":
            self.buttons.append({"attrs": a, "text": ""})

    def handle_data(self, data):
        if self.label_stack:
            self.label_stack[-1]["text"] += data
        if self.buttons:
            self.buttons[-1]["text"] += data

    def handle_endtag(self, tag):
        if tag == "label" and self.label_stack:
            self.label_stack.pop()


def _parse(page: Path) -> _Collector:
    c = _Collector()
    c.feed(page.read_text(encoding="utf-8"))
    return c


@pytest.mark.parametrize("page", _PAGES, ids=lambda p: p.parent.name)
def test_every_input_has_an_associated_label_with_text(page):
    c = _parse(page)
    for entry in c.inputs:
        attrs = entry["attrs"]
        assert attrs.get("id"), f"{page.name}: kimliksiz alan {attrs}"
        wrapped_text = (entry["wrapped"] or {}).get("text", "").strip()
        assert attrs["id"] in c.label_for or wrapped_text, f"{page.name}: etiketsiz alan {attrs}"
        if entry["wrapped"] is not None:
            assert wrapped_text, f"{page.name}: metinsiz etiket {attrs}"


@pytest.mark.parametrize("page", _PAGES, ids=lambda p: p.parent.name)
def test_no_aria_hidden_on_focusable_or_media_elements(page):
    assert _parse(page).aria_hidden_tags == []


def test_voice_orb_button_has_accessible_name():
    c = _parse(_STATIC / "voice" / "index.html")
    orb = next(b for b in c.buttons if b["attrs"].get("id") == "orb")
    assert orb["attrs"].get("aria-label") or re.sub(r"\s+", "", orb["text"])
