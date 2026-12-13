"""EXEC-MIGRATION-TIMESTAMP-UNIQUE-001 — paralel executor dalları aynı göç damgasını seçmesin.

İki paralel dal aynı "yuvarlak" damgayı (`…300000`) seçince çakışma ancak birleştirmeden
sonra, hedef projenin damga tekilliği testinde görülüyordu. Madde istemi zaman damgalı göç
dizini olan projede maddeye özgü bir damga verir: son 4 hane madde kimliğinden türetilir,
ilk 10 hane mevcut en yeni damgadan büyüktür ve damga hiçbir göç dizininde yoktur.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

_RUNNER_MODULE = "backend.features.backlog_executor.runner"
_TODAY = date(2026, 11, 17)


def _migration(root: Path, rel_dir: str, name: str) -> None:
    path = root / rel_dir / name
    path.mkdir(parents=True)
    (path / "migration.sql").write_text("-- sql\n", encoding="utf-8")


def _planner():
    from backend.features.backlog_executor._migration_stamp import MigrationDirLocator, MigrationStampPlanner

    return MigrationStampPlanner(MigrationDirLocator(), today=lambda: _TODAY)


class TestItemStampSuffix:

    def test_suffix_is_four_digits_and_stable(self):
        from backend.features.backlog_executor._migration_stamp import item_stamp_suffix

        suffix = item_stamp_suffix("FEAT-PAY-001")
        assert len(suffix) == 4 and suffix.isdigit()
        assert item_stamp_suffix("FEAT-PAY-001") == suffix

    def test_different_items_get_different_suffixes(self):
        from backend.features.backlog_executor._migration_stamp import item_stamp_suffix

        suffixes = {item_stamp_suffix(f"ITEM-{n:03d}") for n in range(40)}
        # 40 kimlikte 10 000'lik uzayda çakışma beklenmez (deterministik karma).
        assert len(suffixes) == 40


class TestMigrationStampPlanner:

    def test_no_migration_dir_means_no_plan(self, tmp_path):
        (tmp_path / "src").mkdir()
        assert _planner().plan(tmp_path, "A-1") is None

    def test_plan_is_later_than_latest_and_carries_item_suffix(self, tmp_path):
        from backend.features.backlog_executor._migration_stamp import item_stamp_suffix

        _migration(tmp_path, "apps/api/prisma/migrations", "20261129300000_round_one")
        _migration(tmp_path, "apps/api/prisma/migrations", "20261120000000_older")
        plan = _planner().plan(tmp_path, "A-1")

        assert plan is not None
        assert plan.directories == ("apps/api/prisma/migrations",)
        assert plan.latest == "20261129300000"
        assert plan.suggested.endswith(item_stamp_suffix("A-1"))
        assert len(plan.suggested) == 14 and plan.suggested > plan.latest

    def test_parallel_items_from_same_base_get_distinct_stamps(self, tmp_path):
        _migration(tmp_path, "prisma/migrations", "20261129300000_round")
        planner = _planner()
        first = planner.plan(tmp_path, "PAY-001").suggested
        second = planner.plan(tmp_path, "PAY-002").suggested
        assert first != second
        assert first[:10] == second[:10]   # aynı taban → fark yalnız maddeden

    def test_today_floor_when_existing_stamps_are_older(self, tmp_path):
        _migration(tmp_path, "prisma/migrations", "20250101000000_old")
        plan = _planner().plan(tmp_path, "A-1")
        assert plan.suggested.startswith("2026111700")

    def test_suggested_stamp_never_reuses_an_existing_one(self, tmp_path):
        from backend.features.backlog_executor._migration_stamp import item_stamp_suffix

        suffix = item_stamp_suffix("A-1")
        _migration(tmp_path, "prisma/migrations", "20261117000000_base")
        _migration(tmp_path, "prisma/migrations", f"2026111701{suffix}_taken")
        plan = _planner().plan(tmp_path, "A-1")
        assert plan.suggested != f"2026111701{suffix}"
        assert plan.suggested > f"2026111701{suffix}"

    def test_dependency_dirs_are_ignored(self, tmp_path):
        _migration(tmp_path, "node_modules/pkg/prisma/migrations", "20990101000000_dep")
        assert _planner().plan(tmp_path, "A-1") is None


class TestPromptRule:

    def _prompt(self, root: Path, item_id: str) -> str:
        from backend.features.backlog_executor.parser import BacklogItem
        from backend.features.backlog_executor.runner import BacklogExecutorAgent

        item = BacklogItem(item_id=item_id, text=f"- [ ] [{item_id}] örnek", line_no=0, prefix="X")
        with patch(f"{_RUNNER_MODULE}.get_settings", return_value=MagicMock(backlog_test_max_workers=0)):
            return BacklogExecutorAgent()._build_prompt(item, str(root))

    def test_prompt_gives_item_specific_stamp(self, tmp_path):
        from backend.features.backlog_executor._migration_stamp import item_stamp_suffix

        _migration(tmp_path, "apps/api/prisma/migrations", "20261129300000_round")
        prompt = self._prompt(tmp_path, "PAY-001")
        assert "apps/api/prisma/migrations" in prompt
        assert item_stamp_suffix("PAY-001") in prompt
        assert "20261129300000" in prompt   # en yeni mevcut damga
        assert "göç" in prompt

    def test_two_items_prompts_differ_in_stamp(self, tmp_path):
        from backend.features.backlog_executor._migration_stamp import item_stamp_suffix

        # İstem varsayılan kuralla (gerçek `date.today`) kurulur: önerilen damganın ilk 10 hanesi
        # max(bugün00, en yeni+1)'dir. Beklenti takvime bağlı kalmasın diye en yeni damga her
        # zaman bugünden ileri bir tarihe konur (eskiden sabit 2026-11-29'du; 11-30'dan beri
        # "bugün00" kazandığı için kırmızıydı — ürün mantığı doğru, iddia eskimişti).
        _migration(tmp_path, "prisma/migrations", "29991231300000_round")
        first, second = self._prompt(tmp_path, "PAY-001"), self._prompt(tmp_path, "PAY-002")
        assert f"2999123131{item_stamp_suffix('PAY-001')}" in first
        assert f"2999123131{item_stamp_suffix('PAY-002')}" in second
        assert f"2999123131{item_stamp_suffix('PAY-002')}" not in first

    def test_no_rule_without_migration_dir(self, tmp_path):
        prompt = self._prompt(tmp_path, "PAY-001")
        assert "göç damgası" not in prompt
        assert "git push" in prompt
