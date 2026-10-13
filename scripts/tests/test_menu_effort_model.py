"""Menü model/effort seçim kapıları — CLI 2.1.258 yetenek kataloğuyla hizalama.

EXEC-EFFORT-XHIGH-1 / EXEC-MODEL-FABLE51-1 (2026-09-02): bu dosyadaki beklenen
değerler tahmin değil, iki kaynaktan doğrulanmış veridir:
  (a) `bin/claude.exe` içindeki gömülü model kataloğu (`capabilities:[...]`),
  (b) canlı `--model X --effort Y` çağrısında CLI'nin Bash'e verdiği
      `$CLAUDE_EFFORT` değişkeni — yani SESSİZ düşürmeden SONRAKİ seviye.

Menü daha önce hiç test edilmiyordu; effort/model kapıları sessizce yanlış
seviye sunmaya başlarsa yakalansın diye eklendi.
"""
import pytest

from backend.features.menu import (
    _backlog_model_alias_supports_effort,
    _effort_rows,
    _model_alias_supports_effort,
    _model_alias_supports_xhigh,
)


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("sonnet", True),    # claude-sonnet-4-6
        ("sonnet5", True),   # claude-sonnet-5 — ESKİDEN scan/review'da False'tu
        ("sonnet55", True),  # claude-sonnet-5-5
        ("opus", True),      # claude-opus-4-8
        ("opus5", True),     # claude-opus-5
        ("opus55", True),    # claude-opus-5-5
        ("fable", True),     # claude-fable-5
        ("fable51", True),   # claude-fable-5-1
        ("haiku", False),    # CLI --effort'u hiç uygulamaz ($CLAUDE_EFFORT boş)
        ("bogus", False),
        ("", False),
    ],
)
def test_model_alias_supports_effort(alias, expected):
    assert _model_alias_supports_effort(alias) is expected


def test_scan_and_backlog_effort_sets_are_identical():
    """Sonnet 5 düzeltmesinden sonra iki akışın seti aynılaştı.

    Ayrışırlarsa kullanıcı aynı modelde bir akışta effort seçebilip
    diğerinde seçemez — bu ayrım artık kasıtlı değil, hata olur.
    """
    for alias in ("haiku", "sonnet", "sonnet5", "opus", "opus5", "fable", "fable51", "bogus"):
        assert _model_alias_supports_effort(alias) is _backlog_model_alias_supports_effort(alias)


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("sonnet5", True),
        ("sonnet55", True),
        ("opus", True),
        ("opus5", True),
        ("opus55", True),
        ("fable", True),
        ("fable51", True),
        # CLI bu modellerde xhigh'i sessizce 'high'a düşürüyor → buton sunulmaz
        ("sonnet", False),
        ("haiku", False),
        ("bogus", False),
    ],
)
def test_model_alias_supports_xhigh(alias, expected):
    assert _model_alias_supports_xhigh(alias) is expected


def test_xhigh_capable_aliases_are_subset_of_effort_capable():
    """xhigh sunulan her model, önce effort'un kendisini desteklemeli."""
    for alias in ("sonnet", "sonnet5", "opus", "opus5", "fable", "fable51", "haiku"):
        if _model_alias_supports_xhigh(alias):
            assert _model_alias_supports_effort(alias)


def test_effort_rows_omits_xhigh_by_default():
    ids = [r["id"] for r in _effort_rows("scaneffort_", "tr")]
    assert ids == [
        "scaneffort_low", "scaneffort_medium", "scaneffort_high", "scaneffort_max",
    ]


def test_effort_rows_inserts_xhigh_between_high_and_max():
    ids = [r["id"] for r in _effort_rows("backlogeffort_", "tr", include_xhigh=True)]
    assert ids == [
        "backlogeffort_low", "backlogeffort_medium", "backlogeffort_high",
        "backlogeffort_xhigh", "backlogeffort_max",
    ]


@pytest.mark.parametrize("lang", ["tr", "en"])
def test_effort_rows_titles_are_translated(lang):
    """xhigh butonunun çevirisi eksikse başlık ham anahtar olarak sızmamalı."""
    rows = _effort_rows("scaneffort_", lang, include_xhigh=True)
    titles = [r["title"] for r in rows]
    assert all(t and "effort.btn_" not in t for t in titles)
    assert len(set(titles)) == len(titles)
