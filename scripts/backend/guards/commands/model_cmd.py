"""/model komutu — çalışma zamanında LLM modelini değiştir (FEAT-5).

Desteklenen statik alias'lar (Anthropic backend) — `adapters/llm/model_catalog.py`
tek kaynağından gelir:
    sonnet  → claude-sonnet-4-6
    sonnet5 → claude-sonnet-5   (adaptive-only thinking; effort API'de var, bu projede manual budget yok)
    haiku   → claude-haiku-4-5-20251001
    opus    → claude-opus-4-8
    opus5   → claude-opus-5    (adaptive-only thinking, EXEC-EFFORT-OPUS5-1)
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

# Butonlu seçimde i18n çevirisi olan bilinen alias'lar (`model.btn_<alias>`
# key'leri locales/*.json'da tanımlı). Canlı katalogtan gelen YENİ alias'lar
# için çeviri anahtarı yok — bunlarda buton başlığı olarak display_name
# doğrudan kullanılır (bkz. ModelCommand.execute).
_TRANSLATED_ALIASES: frozenset[str] = frozenset(
    {"sonnet", "sonnet5", "haiku", "opus", "opus5", "fable", "fable51"}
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
        from ...adapters.llm.model_catalog import get_model_catalog

        lang = session.get("lang", "tr")
        messenger = get_messenger()
        backend = settings.llm_backend.lower()
        arg = arg.strip().lower()

        current = get_active_model() or settings.default_model

        # Argümansız → Anthropic backend'de butonlu seçim, diğerlerinde metin
        if not arg:
            if backend == "anthropic":
                aliases = await get_model_catalog().list_all_aliases()
                buttons = []
                for alias, full in aliases.items():
                    marker = " ✓" if full == current else ""
                    title = t(f"model.btn_{alias}", lang) if alias in _TRANSLATED_ALIASES else full
                    buttons.append({
                        "id": f"model_select_{alias}",
                        "title": title + marker,
                    })
                await messenger.send_buttons(
                    sender,
                    t("model.select_prompt", lang, model=current, backend=backend),
                    buttons,
                )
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
