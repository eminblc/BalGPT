"""/model komutu — çalışma zamanında LLM modelini değiştir (FEAT-5).

Desteklenen statik alias'lar (Anthropic backend) — `adapters/llm/model_catalog.py`
tek kaynağından gelir:
    sonnet  → claude-sonnet-4-6
    sonnet5 → claude-sonnet-5   (adaptive-only thinking; effort API'de var, bu projede manual budget yok)
    sonnet55 → claude-sonnet-5-5 (2026-10-13; Sonnet 5 ile aynı thinking/effort deseni, CLI ≥ 2.1.296)
    haiku   → claude-haiku-4-5-20251001
    opus    → claude-opus-4-8
    opus5   → claude-opus-5    (adaptive-only thinking, EXEC-EFFORT-OPUS5-1)
    opus55  → claude-opus-5-5  (2026-09-23; Opus 5 ile aynı thinking/effort deseni)
    fable   → claude-fable-5

Canlı Anthropic Models API'de görünen ve statik listede olmayan YENİ modeller
otomatik türetilmiş alias'larla (`model_catalog.derive_alias`) bu listeye
eklenir — kod değişikliği/restart gerekmez (bkz. `ModelCatalogRefresher`).

Tam model adı da kabul edilir (ör. /model claude-sonnet-4-6).
Ollama / Gemini backend'lerinde herhangi bir model adı kabul edilir.

Model seçimi global ve servis yeniden başlatılana kadar kalıcıdır.
"""
from .registry import registry
from ..permission import Perm

def _localized_or(key: str, lang: str, fallback: str) -> str:
    """Çevirisi varsa onu, yoksa `fallback`'i döndürür.

    `t()` eksik key'de key'in kendisini döndürür; katalogda yeni beliren bir
    model için elle locale key'i eklenmeden de düzgün başlık çıksın diye
    display_name'e düşülür (tek kaynak: ModelCatalog).
    """
    from ...i18n import t_or
    return t_or(key, fallback, lang)


async def _send_model_list(messenger, sender: str, lang: str, current_model: str, tier: str) -> None:
    """`/model` seçim listesi — güncel kademe + "Diğer", ya da ikinci kademe.

    EXEC-MODEL-TIER-1: eskiden `send_buttons` ile 7 buton gönderiliyordu; WhatsApp
    send_buttons en fazla 3 buton kabul ediyor (menü akışlarının send_list
    kullanmasının sebebi de bu), yani bu yol WhatsApp'ta zaten bozuktu.
    Artık menü seçicileriyle aynı desende `send_list` kullanılıyor.
    """
    from ...adapters.llm.model_catalog import get_model_catalog, static_display_name
    from ...i18n import t

    current, other = await get_model_catalog().list_tiered_aliases()
    aliases = current if tier == "current" else other
    rows = []
    for alias, full in aliases.items():
        marker = " ✓" if full == current_model else ""
        title = _localized_or(f"model.btn_{alias}", lang, static_display_name(full))
        rows.append({"id": f"model_select_{alias}", "title": title + marker})
    if tier == "current" and other:
        # Aktif model "Diğer" kademesindeyse birinci kademede hiç ✓ görünmezdi;
        # kullanıcı seçiminin nerede olduğunu bilsin diye işaret Diğer satırına taşınır.
        other_marker = " ✓" if current_model in other.values() else ""
        rows.append({"id": "model_select_other", "title": t("model.btn_other", lang) + other_marker})
    section_key = "model.section_title" if tier == "current" else "model.section_other"
    await messenger.send_list(
        sender,
        t("model.select_prompt", lang, model=current_model, backend="anthropic"),
        [{"title": t(section_key, lang), "rows": rows}],
    )


class ModelCommand:
    cmd_id      = "/model"
    button_id   = "cmd_model"
    perm        = Perm.OWNER
    label       = "Model Değiştir"
    description = "Çalışma zamanında LLM modelini değiştirir. Global etki, restart'a kadar kalıcı."
    usage       = "/model [model_adı|alias]"

    async def execute(self, sender: str, arg: str, session: dict) -> None:
        from ...adapters.messenger import get_messenger
        from ...config import settings
        from ...guards.runtime_state import get_active_model, set_active_model
        from ...i18n import t

        lang = session.get("lang", "tr")
        messenger = get_messenger()
        backend = settings.llm_backend.lower()
        arg = arg.strip().lower()

        current = get_active_model() or settings.default_model

        # EXEC-MODEL-TIER-1: "Diğer" bir model değil, ikinci kademeyi açar.
        if arg == "other" and backend == "anthropic":
            await _send_model_list(messenger, sender, lang, current, tier="other")
            return

        # Argümansız → Anthropic backend'de kademeli liste, diğerlerinde metin
        if not arg:
            if backend == "anthropic":
                await _send_model_list(messenger, sender, lang, current, tier="current")
            else:
                if backend == "ollama":
                    options = t("model.options_ollama", lang)
                elif backend == "gemini":
                    options = t("model.options_gemini", lang)
                else:
                    options = t("model.options_other", lang)
                await messenger.send_text(
                    sender,
                    t("model.current", lang, model=current, backend=backend, options=options),
                )
            return

        resolved, changed = await apply_model_change(sender, arg)
        if not changed:
            await messenger.send_text(sender, t("model.already_active", lang, model=resolved))
            return

        await messenger.send_text(sender, t("model.changed", lang, model=resolved))


async def apply_model_change(sender: str, arg: str) -> tuple[str, bool]:
    """Alias'ı çözer, global aktif modeli değiştirir ve kalıcı kaydeder (Extract Method).

    `ModelCommand.execute()` VE `/remote/api/model` (Part C web chat) bu
    fonksiyonu çağırır — aynı mantık iki kere yazılmasın diye (DRY, davranış
    değişmedi).

    Returns: (resolved_model, changed) — changed=False ise zaten aktifti.
    """
    from ...config import settings
    from ...guards.runtime_state import get_active_model, set_active_model
    from ...store.repositories.settings_repo import user_setting_set
    from ...adapters.llm.model_catalog import get_model_catalog

    backend = settings.llm_backend.lower()
    arg = arg.strip().lower()
    current = get_active_model() or settings.default_model

    resolved = await get_model_catalog().resolve_alias(arg) if backend == "anthropic" else arg
    if resolved == current:
        return resolved, False

    set_active_model(resolved)
    await user_setting_set(sender, "model", resolved)
    return resolved, True


async def handle_model_select(sender: str, alias: str, session: dict) -> None:
    """Buton callback'i: model_select_{alias} → model değiştir."""
    cmd = ModelCommand()
    await cmd.execute(sender, alias, session)


registry.register(ModelCommand())
