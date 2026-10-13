"""Model seçicisi kademeleri — "Güncel" / "Diğer" (EXEC-MODEL-TIER-1, 2026-09-02).

Beklenen değerler tahmin değil, iki kaynaktan doğrulanmış veridir:
  (a) CLI 2.1.258 `bin/claude.exe` gömülü model kataloğu (`family` + ID sürümü),
  (b) her ID için canlı `claude --print --model <id> --max-turns 1 'hi'`
      erişim testi — reddedilenler `_NO_ACCESS_MODEL_IDS`'e yazıldı.

Anthropic `/v1/models` bu makinede kullanılamıyor (ANTHROPIC_API_KEY yok), bu
yüzden statik katalog pratikte TEK kaynak; bu testler onun sözleşmesini kilitler.
"""
import pytest

from backend.adapters.llm.model_catalog import (
    ModelCatalog,
    _STATIC_ALIASES,
    _STATIC_MODEL_NAMES,
    _model_version,
    is_current_model,
    is_model_accessible,
    static_display_name,
)


def _tiers() -> tuple[dict, dict]:
    return ModelCatalog._split_tiers(dict(_STATIC_ALIASES))


# ── Erişilebilirlik ───────────────────────────────────────────────

@pytest.mark.parametrize(
    "model_id",
    [
        "claude-mythos-5",             # katalogda tam capability var, hesapta yok
        "claude-mythos-5-1",
        "claude-3-5-haiku-20241022",   # eski yanlış eşlemenin ID'si
        "claude-3-5-sonnet-20241022",
        "claude-3-7-sonnet",
        "claude-sonnet-4-0",
    ],
)
def test_inaccessible_models_are_never_listed(model_id):
    """Erişilemeyen model hiçbir kademede görünmemeli — çalışmayan seçenek sunma."""
    assert not is_model_accessible(model_id)
    assert not is_current_model(model_id)
    current, other = _tiers()
    assert model_id not in current.values()
    assert model_id not in other.values()
    assert model_id not in _STATIC_MODEL_NAMES


# ── Kademe içerikleri ─────────────────────────────────────────────

def test_current_tier_contents():
    """Güncel = Claude 5 nesli + ailesinin en yeni erişilebilir üyesi (Haiku 4.5)."""
    current, _ = _tiers()
    assert set(current.values()) == {
        "claude-haiku-4-5-20251001",   # 5 nesli yok; ailesinin en yenisi
        "claude-sonnet-5",
        "claude-opus-5",
        "claude-opus-5-5",   # 2026-09-23
        "claude-sonnet-5-5",   # 2026-10-13
        "claude-fable-5",
        "claude-fable-5-1",
    }


def test_other_tier_contents():
    """Diğer = erişilebilir ama güncel olmayan 4.x nesli."""
    _, other = _tiers()
    assert set(other.values()) == {
        "claude-sonnet-4-5",
        "claude-sonnet-4-6",
        "claude-opus-4-0",
        "claude-opus-4-1",
        "claude-opus-4-5",
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
    }


def test_tiers_are_disjoint_and_cover_all_listable_aliases():
    current, other = _tiers()
    assert not set(current) & set(other)
    listable = {a for a, m in _STATIC_ALIASES.items() if is_model_accessible(m)}
    assert set(current) | set(other) == listable


def test_superseded_flagship_is_not_current():
    """Opus 4.8 güçlü ama Opus 5 çıktı → birinci kademede değil."""
    current, other = _tiers()
    assert "claude-opus-4-8" in other.values()
    assert "claude-opus-4-8" not in current.values()


def test_newest_of_family_without_gen5_stays_current():
    """Haiku'nun 5 nesli yok; en yenisi yine de birinci kademede kalmalı."""
    current, _ = _tiers()
    assert "claude-haiku-4-5-20251001" in current.values()


# ── Sıralama ──────────────────────────────────────────────────────

def test_current_tier_orders_newer_version_first_within_family():
    """Fable 5.1, Fable 5'ten önce gelmeli (sürüm pedlemesi doğru mu?)."""
    current, _ = _tiers()
    ids = list(current.values())
    assert ids.index("claude-fable-5-1") < ids.index("claude-fable-5")


def test_other_tier_orders_newer_version_first_within_family():
    _, other = _tiers()
    ids = list(other.values())
    for newer, older in (
        ("claude-sonnet-4-6", "claude-sonnet-4-5"),
        ("claude-opus-4-8", "claude-opus-4-7"),
        ("claude-opus-4-1", "claude-opus-4-0"),
    ):
        assert ids.index(newer) < ids.index(older)


# ── Sürüm ayrıştırma ──────────────────────────────────────────────

@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        ("claude-opus-5", (5,)),
        ("claude-fable-5-1", (5, 1)),
        ("claude-opus-4-8", (4, 8)),
        # tarih son eki sürüm sanılmamalı
        ("claude-haiku-4-5-20251001", (4, 5)),
        # eski desende sürüm aile adından ÖNCE geliyor
        ("claude-3-5-sonnet-20241022", (3, 5)),
    ],
)
def test_model_version_parsing(model_id, expected):
    assert _model_version(model_id) == expected


# ── Görünen ad ────────────────────────────────────────────────────

def test_static_display_name_falls_back_to_id():
    assert static_display_name("claude-opus-5") == "Opus 5"
    assert static_display_name("claude-opus-5-5") == "Opus 5.5"
    assert static_display_name("claude-sonnet-5-5") == "Sonnet 5.5"
    assert static_display_name("claude-future-99") == "claude-future-99"


def test_every_listed_alias_has_a_display_name():
    """Picker başlıkları ham ID göstermesin."""
    current, other = _tiers()
    for alias, mid in {**current, **other}.items():
        assert static_display_name(mid) != mid, f"{alias} ({mid}) için görünen ad yok"


# ── /model aktif-model işareti ────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("active_model", "expect_marked"),
    [
        ("claude-opus-5", "model_select_opus5"),   # güncel: kendi satırı işaretli
        ("claude-sonnet-4-6", "model_select_other"),  # eski nesil: Diğer satırı işaretli
    ],
)
async def test_model_list_marks_active_model_even_when_in_other_tier(active_model, expect_marked):
    """Aktif model "Diğer" arkasındaysa birinci kademede hiç ✓ görünmemeliydi.

    Kullanıcı seçiminin nerede olduğunu kaybetmesin diye işaret "Diğer"
    satırına taşınıyor.
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    messenger = AsyncMock()
    settings = MagicMock()
    settings.llm_backend = "anthropic"
    settings.default_model = active_model

    with patch("backend.adapters.messenger.get_messenger", return_value=messenger), \
         patch("backend.config.settings", settings), \
         patch("backend.guards.runtime_state.get_active_model", return_value=None):
        from backend.guards.commands.model_cmd import ModelCommand
        await ModelCommand().execute("905001234567", "", {"lang": "tr"})

    rows = messenger.send_list.call_args[0][2][0]["rows"]
    marked = [r["id"] for r in rows if r["title"].endswith("✓")]
    assert marked == [expect_marked]
