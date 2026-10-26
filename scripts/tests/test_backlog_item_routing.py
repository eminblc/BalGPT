"""EXEC-ITEM-MODEL-1 — madde başı model/effort seçimi: birim testleri.

Kapsam: etiket ayrıştırma (iki kimlik biçimi + tablo, geçersiz/etiketsiz, geriye uyum),
aile → güncel sürüm sözlüğü ("yeni model çıkınca" senaryosu dahil), kural tablosu + proje
geçersiz kılması, öncelik sırası (zorlama > etiket > kural > koşu), başarısızlıkta yükseltme,
dispatcher ataması, "engelli" durum satırı, bölüm içi ağırlık sıralaması ve açık bağımlılıklar.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.features.backlog_executor._failures import FailureKind
from backend.features.backlog_executor._model_tag import split_model_tag
from backend.features.backlog_executor._work_queue import order_by_predecessors, required_predecessors
from backend.features.backlog_executor.engines import EngineDispatcher, EngineSelection, get_engine_catalog
from backend.features.backlog_executor.engines.transport import AnswerValidator
from backend.features.backlog_executor.parser import BacklogItem, BacklogParser
from backend.features.backlog_executor.routing import (
    PROJECT_RULES_FILE,
    InvalidForceModelError,
    ItemModelRouter,
    ModelRuleTable,
    ModelVocabulary,
    RunModelRequest,
    normalize_force_model,
    order_by_weight,
    trigger_hint,
)

_SONNET = "claude-sonnet-5-5"
_OPUS = "claude-opus-5-5"


def _item(item_id: str, text: str = "", line_no: int = 0, **extra) -> BacklogItem:
    item = BacklogItem(
        item_id=item_id, text=text or f"- [ ] [{item_id}] görev", line_no=line_no, prefix=item_id.split("-")[0],
    )
    item.update(extra)
    return item


def _claude(model: str = "", effort: str = "", thinking: bool = False) -> EngineSelection:
    descriptor = get_engine_catalog().require("claude-code")
    return EngineSelection(descriptor, descriptor.resolve_model(model), descriptor.effective_effort(effort, thinking), thinking)


def _router(
    base: EngineSelection | None = None, rules: ModelRuleTable | None = None, **request,
) -> ItemModelRouter:
    base = base or _claude()
    req = RunModelRequest(**request)
    return ItemModelRouter(base, rules if rules is not None else ModelRuleTable.default(), req)


# ─────────────────────────────────────────────────────────────────────────────
# Etiket sözdizimi + parser
# ─────────────────────────────────────────────────────────────────────────────

class TestModelTagSyntax:

    @pytest.mark.parametrize(("line", "item_id", "clean", "model", "effort"), [
        ("- [ ] [ITEM-001] [@opus55/high] **Başlık** — açıklama", "ITEM-001",
         "- [ ] [ITEM-001] **Başlık** — açıklama", "opus55", "high"),
        ("- [ ] ITEM-001 [@sonnet55/medium] Başlık", "ITEM-001", "- [ ] ITEM-001 Başlık", "sonnet55", "medium"),
        ("- [ ] [ITEM-002] [@opus] Başlık", "ITEM-002", "- [ ] [ITEM-002] Başlık", "opus", ""),
        ("| ITEM-003 | [@opus/max] Başlık | dosya | not |", "ITEM-003",
         "| ITEM-003 | Başlık | dosya | not |", "opus", "max"),
        ("- [ ] [ITEM-004] [@Opus/High] Başlık", "ITEM-004", "- [ ] [ITEM-004] Başlık", "Opus", "High"),
    ])
    def test_split(self, line, item_id, clean, model, effort):
        text, tag = split_model_tag(line, item_id)
        assert text == clean
        assert (tag.model, tag.effort) == (model, effort)

    @pytest.mark.parametrize("line", [
        "- [ ] [ITEM-001] **Başlık** — açıklama",
        "- [ ] [ITEM-001] **Başlık** — e-posta [@opus/high] metnin ortasında",   # kimliğin ardında değil
    ])
    def test_no_tag_leaves_text(self, line):
        assert split_model_tag(line, "ITEM-001") == (line, None)


class TestParserTag:

    def test_checkbox_items_get_tag_fields_and_clean_text(self, tmp_path):
        f = tmp_path / "BACKLOG.md"
        f.write_text(
            "## 🟠 Yüksek\n"
            "- [ ] [ITEM-001] [@opus/high] **Ağır iş** — açıklama\n"
            "- [ ] ITEM-002 [@sonnet55/medium] Hafif iş\n"
            "- [ ] [ITEM-003] Etiketsiz iş\n",
            encoding="utf-8",
        )
        items = BacklogParser().get_pending_items(f)
        assert [i["item_id"] for i in items] == ["ITEM-001", "ITEM-002", "ITEM-003"]
        assert items[0]["text"] == "- [ ] [ITEM-001] **Ağır iş** — açıklama"
        assert (items[0]["model_tag"], items[0]["effort_tag"]) == ("opus", "high")
        assert (items[1]["model_tag"], items[1]["effort_tag"]) == ("sonnet55", "medium")
        # Geriye uyum: etiketsiz madde bugünkü dört alanla aynen döner.
        assert items[2] == BacklogItem(item_id="ITEM-003", text="- [ ] [ITEM-003] Etiketsiz iş", line_no=3, prefix="ITEM")

    def test_tagged_line_still_marks_and_file_keeps_tag(self, tmp_path):
        f = tmp_path / "BACKLOG.md"
        f.write_text("- [ ] [ITEM-001] [@opus/high] iş\n", encoding="utf-8")
        parser = BacklogParser()
        assert parser.mark_in_progress(f, "ITEM-001")
        assert parser.mark_failed(f, "ITEM-001")
        assert f.read_text(encoding="utf-8") == "- [ ] [ITEM-001] [@opus/high] iş (1/3 başarısız)\n"
        assert parser.mark_in_progress(f, "ITEM-001") and parser.mark_done(f, "ITEM-001")
        assert f.read_text(encoding="utf-8") == "- [x] [ITEM-001] [@opus/high] iş\n"

    def test_table_format_tag(self, tmp_path):
        f = tmp_path / "BACKLOG.md"
        f.write_text(
            "| ID | Başlık |\n|----|----|\n| ITEM-010 | [@sonnet/low] Başlık |\n| ITEM-011 | Etiketsiz |\n",
            encoding="utf-8",
        )
        items = BacklogParser().get_pending_items(f)
        assert [i["item_id"] for i in items] == ["ITEM-010", "ITEM-011"]
        assert items[0]["text"] == "| ITEM-010 | Başlık |"
        assert (items[0]["model_tag"], items[0]["effort_tag"]) == ("sonnet", "low")
        assert "model_tag" not in items[1]


# ─────────────────────────────────────────────────────────────────────────────
# Sözlük: aile → güncel sürüm
# ─────────────────────────────────────────────────────────────────────────────

class TestVocabulary:

    def _vocab(self) -> ModelVocabulary:
        return ModelVocabulary(get_engine_catalog().require("claude-code"))

    def test_family_resolves_to_current_version(self):
        resolved = self._vocab().resolve("opus")
        assert (resolved.alias, resolved.family, resolved.warning) == ("opus55", "opus", "")
        assert self._vocab().resolve("sonnet").alias == "sonnet55"

    def test_known_pinned_version_kept(self):
        resolved = self._vocab().resolve("opus46")
        assert (resolved.alias, resolved.family, resolved.warning) == ("opus46", "opus", "")

    def test_unknown_pinned_version_falls_back_to_family_with_warning(self):
        resolved = self._vocab().resolve("opus56")
        assert (resolved.alias, resolved.family) == ("opus55", "opus")
        assert "opus56" in resolved.warning and "opus55" in resolved.warning

    @pytest.mark.parametrize("value", ["gpt5", "Opus", "", "opus/high", "-x"])
    def test_invalid(self, value):
        assert self._vocab().resolve(value) is None

    def test_effort_whitelist_from_engine(self):
        vocab = self._vocab()
        assert vocab.effort("xhigh") == "xhigh"
        assert vocab.effort("High") is None and vocab.effort("ultra") is None
        cursor = ModelVocabulary(get_engine_catalog().require("cursor-agent"))
        assert cursor.effort("max") is None   # motorun beyaz listesi tek kaynak

    def test_new_model_release_needs_only_catalog_change(self, monkeypatch):
        """Yeni model (Opus 5.6) çıkınca: katalogda sürüm satırı + aile satırı; etiket aynı kalır."""
        from backend.adapters.llm import model_catalog

        monkeypatch.setitem(model_catalog._STATIC_ALIASES, "opus56", "claude-opus-5-6")
        monkeypatch.setitem(model_catalog.FAMILY_CURRENT_ALIASES, "opus", "opus56")
        route = _router().route(_item("ITEM-001", model_tag="opus", effort_tag="high"))
        assert (route.model, route.selection.model, route.requested_model) == ("opus56", "claude-opus-5-6", "opus")
        assert route.to_progress()["model_requested"] == "opus"
        pinned = _router().route(_item("ITEM-002", model_tag="opus55", effort_tag="high"))
        assert pinned.selection.model == _OPUS   # bilinçli sabitleme değişmez

    def test_force_model_format(self):
        assert normalize_force_model(" Opus ") == "opus"
        assert normalize_force_model("") is None
        with pytest.raises(ValueError):
            normalize_force_model("opus high")


# ─────────────────────────────────────────────────────────────────────────────
# Kural tablosu
# ─────────────────────────────────────────────────────────────────────────────

class TestRuleTable:

    @pytest.mark.parametrize(("item_id", "text", "rule"), [
        ("STRUCT-001", "- [ ] [STRUCT-001] dosyayı böl", "mechanical-prefix"),
        ("DOCS-2", "- [ ] [DOCS-2] belgeyi güncelle", "mechanical-prefix"),
        ("FEAT-1", "- [ ] [FEAT-1] ekranı Stitch çizimine göre kur", "stitch-design"),
        ("FEAT-2", "- [ ] [FEAT-2] yeni tablo için migration yaz", "schema-migration"),
        ("FEAT-3", "- [ ] [FEAT-3] veri göçü", "schema-migration"),
        ("FEAT-4", "- [ ] [FEAT-4] API ucu ekle ve mobil ekranda göster", "api-and-mobile"),
        ("FEAT-5", "- [ ] [FEAT-5] kart ekle. **Ad Soyad kabulü:** kartı görüyorum", "acceptance-line"),
        ("TEST-9", "- [ ] [TEST-9] şema testini düzelt", "schema-migration"),   # ağır kural önce
    ])
    def test_default_rules(self, item_id, text, rule):
        assert ModelRuleTable.default().match(_item(item_id, text)).name == rule

    @pytest.mark.parametrize("text", ["- [ ] [FEAT-6] yalnız API ucu", "- [ ] [FEAT-7] yalnız mobil ekran"])
    def test_no_match(self, text):
        assert ModelRuleTable.default().match(_item(text.split("[")[2].split("]")[0], text)) is None

    def test_project_override_extend_prepends(self, tmp_path):
        (tmp_path / PROJECT_RULES_FILE).write_text(json.dumps({
            "rules": [{"name": "db", "when": {"text_any": [r"\bprisma\b"]}, "model": "opus", "effort": "max"}],
        }), encoding="utf-8")
        table = ModelRuleTable.for_project(tmp_path)
        assert table.rules[0].name == "db"
        assert table.match(_item("STRUCT-1", "- [ ] [STRUCT-1] Prisma düzeni")).name == "db"
        assert table.match(_item("STRUCT-2", "- [ ] [STRUCT-2] böl")).name == "mechanical-prefix"

    def test_project_override_replace_and_bad_rows(self, tmp_path):
        (tmp_path / PROJECT_RULES_FILE).write_text(json.dumps({
            "mode": "replace",
            "rules": [
                {"name": "ok", "when": {"id_prefix": ["FIX"]}, "tier": "light"},
                {"name": "bad-kind", "when": {"nope": 1}, "tier": "light"},
                {"name": "bad-regex", "when": {"text_any": ["("]}, "tier": "heavy"},
                {"name": "no-target", "when": {"id_prefix": ["X"]}},
            ],
        }), encoding="utf-8")
        table = ModelRuleTable.for_project(tmp_path)
        assert [r.name for r in table.rules] == ["ok"]
        assert table.match(_item("STRUCT-1")) is None    # varsayılanlar devre dışı
        assert table.match(_item("FIX-1")).target.tier == "light"

    def test_broken_file_falls_back_to_default(self, tmp_path):
        (tmp_path / PROJECT_RULES_FILE).write_text("{bozuk", encoding="utf-8")
        assert [r.name for r in ModelRuleTable.for_project(tmp_path).rules] == [
            r.name for r in ModelRuleTable.default().rules
        ]

    def test_rule_table_has_no_project_names(self):
        source = Path(__file__).resolve().parents[1] / "backend/features/backlog_executor/routing/rules.py"
        text = source.read_text(encoding="utf-8").lower()
        assert "owner" not in text   # genel kalıp: "**<Ad> kabulü:**"


# ─────────────────────────────────────────────────────────────────────────────
# Öncelik sırası + thinking/effort iletimi
# ─────────────────────────────────────────────────────────────────────────────

class TestPrecedence:

    def test_untagged_unmatched_uses_run(self):
        route = _router(base=_claude("opus5", "max", True), model="opus5", effort="max", thinking=True).route(
            _item("FEAT-1"))
        assert (route.model_source, route.effort_source) == ("run", "run")
        assert (route.selection.model, route.selection.effort, route.selection.thinking) == ("claude-opus-5", "max", True)

    def test_rule_beats_run_and_forces_thinking(self):
        route = _router(base=_claude("opus5"), model="opus5").route(_item("STRUCT-1"))
        assert (route.model, route.model_source, route.rule) == ("sonnet55", "rule", "mechanical-prefix")
        # Koşu thinking'siz başlatıldı ama madde başı effort seçildi → effort gerçekten iletilir.
        assert (route.selection.model, route.selection.effort, route.selection.thinking) == (_SONNET, "high", True)

    def test_tag_beats_rule(self):
        route = _router().route(_item("STRUCT-1", model_tag="opus", effort_tag="max"))
        assert (route.model, route.model_source, route.effort, route.effort_source) == ("opus55", "tag", "max", "tag")
        assert route.selection.model == _OPUS

    def test_force_beats_tag_per_field(self):
        router = _router(force_model="sonnet", force_effort="")
        route = router.route(_item("STRUCT-1", model_tag="opus", effort_tag="max"))
        assert (route.model, route.model_source) == ("sonnet55", "force")
        assert (route.effort, route.effort_source) == ("max", "tag")
        both = _router(force_model="opus55", force_effort="low").route(_item("FEAT-1", model_tag="sonnet"))
        assert (both.selection.model, both.selection.effort, both.selection.thinking) == (_OPUS, "low", True)

    def test_invalid_tag_falls_to_next_source_with_warning(self):
        route = _router().route(_item("STRUCT-1", model_tag="gpt5", effort_tag="ultra"))
        assert (route.model_source, route.effort_source) == ("rule", "rule")
        assert len(route.warnings) == 2

    def test_tag_without_effort_takes_effort_from_rule(self):
        route = _router().route(_item("STRUCT-1", model_tag="opus"))
        assert (route.model_source, route.effort_source, route.selection.effort) == ("tag", "rule", "high")

    def test_run_effort_without_thinking_is_not_sent(self):
        route = _router(base=_claude("", "high", False), effort="high").route(_item("FEAT-1", model_tag="opus"))
        assert (route.effort_source, route.selection.effort, route.selection.thinking) == ("run", "", False)

    def test_invalid_force_model_refuses_run(self):
        with pytest.raises(InvalidForceModelError):
            _router(force_model="gpt5")
        with pytest.raises(InvalidForceModelError):
            _router(force_effort="ultra")

    def test_non_claude_engine_skips_rules_but_honours_tag(self):
        codex = get_engine_catalog().require("codex")
        base = EngineSelection(codex, "gpt-5", "", False)
        router = _router(base=base, model="gpt5")
        plain = router.route(_item("STRUCT-1"))
        assert (plain.model_source, plain.selection.model, plain.warnings) == ("run", "gpt-5", ())
        tagged = router.route(_item("FEAT-1", model_tag="gpt5codex", effort_tag="high"))
        assert (tagged.selection.model, tagged.selection.effort) == ("gpt-5-codex", "high")


# ─────────────────────────────────────────────────────────────────────────────
# Başarısızlıkta yükseltme
# ─────────────────────────────────────────────────────────────────────────────

class TestEscalation:

    def test_light_rule_failed_once_escalates_to_heavy(self):
        route = _router().route(_item("STRUCT-1", "- [ ] [STRUCT-1] böl (1/3 başarısız)"))
        assert (route.model, route.model_source, route.escalated_from) == ("opus55", "escalation", "sonnet55")
        assert route.selection.model == _OPUS and route.selection.effort == "high"
        assert route.to_progress()["escalated_from"] == "sonnet55"

    def test_light_tag_escalates_too(self):
        route = _router().route(_item("FEAT-1", "- [ ] [FEAT-1] iş (2/3 başarısız)", model_tag="sonnet", effort_tag="low"))
        assert (route.model, route.effort, route.effort_source) == ("opus55", "high", "escalation")

    def test_heavy_and_force_are_not_escalated(self):
        heavy = _router().route(_item("FEAT-2", "- [ ] [FEAT-2] migration (1/3 başarısız)"))
        assert (heavy.model, heavy.escalated_from) == ("opus55", "")
        forced = _router(force_model="sonnet").route(_item("STRUCT-1", "- [ ] [STRUCT-1] böl (1/3 başarısız)"))
        assert (forced.model, forced.model_source) == ("sonnet55", "force")

    def test_first_attempt_not_escalated(self):
        assert _router().route(_item("STRUCT-1")).escalated_from == ""

    def test_tier_order_is_single_source(self):
        claude = get_engine_catalog().require("claude-code")
        assert [t.name for t in claude.tiers] == ["light", "heavy"]
        assert [t.family for t in claude.tiers] == ["sonnet", "opus"]
        assert claude.next_tier(claude.tiers[0]) is claude.tiers[1] and claude.next_tier(claude.tiers[1]) is None


# ─────────────────────────────────────────────────────────────────────────────
# Dispatcher ataması
# ─────────────────────────────────────────────────────────────────────────────

class _RecordingEngine:
    def __init__(self):
        self.calls = []

    async def call(self, item_id, prompt, **kw):
        from backend.features.backlog_executor._failures import BridgeOutcome

        self.calls.append((item_id, kw))
        return BridgeOutcome(payload={}, answer="tamam, dosyalar güncellendi.\nSTATUS: ok", status_ok=True)


class TestDispatcherAssignment:

    async def test_route_used_and_ignored_after_engine_switch(self, tmp_path):
        engines: dict[str, _RecordingEngine] = {}
        base = _claude("opus5")
        dispatcher = EngineDispatcher(base, lambda engine_id, _t: engines.setdefault(engine_id, _RecordingEngine()))
        router = _router(base=base, model="opus5")
        dispatcher.assign({"STRUCT-1": router.route(_item("STRUCT-1"))})

        await dispatcher.call("STRUCT-1", "G", session_id="s", project_path=str(tmp_path))
        await dispatcher.call("FEAT-1", "G", session_id="s", project_path=str(tmp_path))
        calls = engines["claude-code"].calls
        assert (calls[0][1]["model"], calls[0][1]["effort"], calls[0][1]["thinking"]) == (_SONNET, "high", True)
        assert calls[1][1]["model"] == "claude-opus-5"

        dispatcher.switch_to(EngineSelection(get_engine_catalog().require("codex"), "gpt-5"))
        await dispatcher.call("STRUCT-1", "G", session_id="s", project_path=str(tmp_path))
        assert engines["codex"].calls[0][1]["model"] == "gpt-5"


# ─────────────────────────────────────────────────────────────────────────────
# "Engelli" durum satırı + tetikleyici izi
# ─────────────────────────────────────────────────────────────────────────────

class TestBlockedStatus:

    @pytest.mark.parametrize(("answer", "reason"), [
        ("Ön koşul yok.\nSTATUS: blocked — ITEM-9 bitmedi", "ITEM-9 bitmedi"),
        ("Ön koşul yok.\n**STATUS: blocked - anahtar gelmedi**", "anahtar gelmedi"),
        ("x\nstatus: BLOCKED: karar bekleniyor", "karar bekleniyor"),
        ("x\nSTATUS: blocked", ""),
    ])
    def test_extract(self, answer, reason):
        assert AnswerValidator.extract_status(answer) == "blocked"
        assert AnswerValidator.blocked_reason(answer) == reason

    def test_validate_returns_blocked_verdict_not_item_failure(self):
        outcome = AnswerValidator().validate("ITEM-1", {"answer": "Tetikleyici yok.\nSTATUS: blocked — ITEM-9 bitmedi"})
        assert not outcome.ok
        assert outcome.verdict.kind is FailureKind.BLOCKED and outcome.verdict.blocked
        assert not outcome.verdict.aborts_run and outcome.verdict.reason == "ITEM-9 bitmedi"
        assert AnswerValidator().validate("ITEM-1", {"answer": "x\nSTATUS: blocked"}).verdict.reason == "neden belirtilmedi"

    def test_ok_and_failed_unchanged(self):
        assert AnswerValidator.extract_status("özet\nSTATUS: ok") == "ok"
        assert AnswerValidator.extract_status("özet\nSTATUS: failed") == "failed"
        assert AnswerValidator.extract_status("özet\nSTATUS: blockedx") == ""

    @pytest.mark.parametrize(("text", "hit"), [
        ("- [ ] [A-1] iş **Tetikleyici:** sözleşme imzalanınca", True),
        ("- [ ] [A-1] anahtar bekliyor", True),
        ("- [ ] [A-1] blocked by upstream", True),
        ("- [ ] [A-1] düz iş", False),
    ])
    def test_trigger_hint(self, text, hit):
        assert bool(trigger_hint(text)) is hit


# ─────────────────────────────────────────────────────────────────────────────
# Sıralama + açık bağımlılıklar
# ─────────────────────────────────────────────────────────────────────────────

class TestOrdering:

    def _write(self, tmp_path: Path, body: str) -> Path:
        f = tmp_path / "BACKLOG.md"
        f.write_text(body, encoding="utf-8")
        return f

    def test_heavy_first_within_section_sections_kept(self, tmp_path):
        f = self._write(tmp_path,
            "## 🔴 Kritik\n"
            "- [ ] [STRUCT-1] hafif kritik\n"
            "## 🟠 Yüksek\n"
            "- [ ] [STRUCT-2] hafif\n"
            "- [ ] [FEAT-3] düz (koşu modeli)\n"
            "- [ ] [FEAT-4] migration — ağır\n"
            "- [ ] [STRUCT-5] [@opus/max] etiketle en ağır\n",
        )
        items = BacklogParser().get_pending_items(f)
        router = _router()
        ordered = [i["item_id"] for i in order_by_weight(items, router.weight, f)]
        assert ordered == ["STRUCT-1", "STRUCT-5", "FEAT-4", "STRUCT-2", "FEAT-3"]

    def test_dependency_kept_after_weight_sort(self, tmp_path):
        f = self._write(tmp_path,
            "## 🟠 Yüksek\n"
            "- [ ] [STRUCT-1] hafif öncül\n"
            "- [ ] [FEAT-2] migration ağır. Bağımlılık: STRUCT-1\n",
        )
        items = BacklogParser().get_pending_items(f)
        weighted = order_by_weight(items, _router().weight, f)
        assert [i["item_id"] for i in weighted] == ["FEAT-2", "STRUCT-1"]
        assert [i["item_id"] for i in order_by_predecessors(weighted)] == ["STRUCT-1", "FEAT-2"]

    @pytest.mark.parametrize(("text", "expected"), [
        ("- [ ] [B-1] iş. Bağımlılık: A-1", ["A-1"]),
        ("- [ ] [B-1] iş. **Bağımlılık:** `A-1` + A-2", ["A-1", "A-2"]),
        ("- [ ] [B-1] iş. Bağımlılıklar: A-1, A-3", ["A-1", "A-3"]),
        ("- [ ] [B-1] work, depends on A-1", ["A-1"]),
        ("- [ ] [B-1] Depends-On: A-1 ve A-2", ["A-1", "A-2"]),
        ("- [ ] [B-1] Bağımlılık: yok", []),
        ("- [ ] [B-1] bağımlısından önce A-1 değil", []),
        ("- [ ] [B-1] ⛔ Önce A-1 birleşmeli", ["A-1"]),       # eski biçim bozulmadı
    ])
    def test_explicit_dependency_phrases(self, text, expected):
        assert required_predecessors(text, "B-1") == expected


# ─────────────────────────────────────────────────────────────────────────────
# Yüzeyler: iç uç / rcc gövdesi + Telegram `force=` belirteci
# ─────────────────────────────────────────────────────────────────────────────

class TestSurfaces:

    def test_internal_request_accepts_force_flags(self):
        from backend.routers.internal_router import BacklogExecuteRequest

        body = BacklogExecuteRequest(project_id="p", force_model=" Opus ", force_effort="HIGH")
        assert (body.force_model, body.force_effort) == ("opus", "high")
        assert BacklogExecuteRequest(project_id="p").force_model is None
        with pytest.raises(ValueError):
            BacklogExecuteRequest(project_id="p", force_effort="ultra")
        with pytest.raises(ValueError):
            BacklogExecuteRequest(project_id="p", force_model="opus high")

    def test_rcc_params_accept_force_flags(self):
        from backend.routers.remote_cc._tools import BacklogRunParams

        params = BacklogRunParams(project_id="p", force_model="sonnet", force_effort="medium")
        assert (params.force_model, params.force_effort) == ("sonnet", "medium")

    @pytest.mark.parametrize(("parts", "rest", "force"), [
        (["run", "p", "SEC", "force=opus/high"], ["run", "p", "SEC"], {"force_model": "opus", "force_effort": "high"}),
        (["run", "zorla=sonnet55", "p"], ["run", "p"], {"force_model": "sonnet55"}),
        (["run", "p", "force=/max"], ["run", "p"], {"force_effort": "max"}),
        (["run", "p"], ["run", "p"], {}),
    ])
    def test_telegram_force_token(self, parts, rest, force):
        from backend.guards.commands.backlog_cmd import _split_force

        assert _split_force(parts) == (rest, force)

    def test_telegram_force_token_invalid(self):
        from backend.guards.commands.backlog_cmd import _split_force

        assert _split_force(["run", "p", "force=opus/ultra"])[1] is None
