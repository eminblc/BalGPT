"""EXEC-ENGINE-PLUGGABLE-001 — koşunun tek motor çağrı noktası (DIP).

Runner, worktree koşusu ve birleştirme ajanı motoru doğrudan tanımaz; yalnız
`EngineDispatcher.call`'ı görür (eski `_call_bridge` imzası). Dispatcher:
  * çağrıyı koşunun o anki seçimine (motor + model + effort) yönlendirir,
  * Claude dışı motorda istemin başına kural önsözünü ekler (`rules.py`),
  * hangi maddenin hangi motorla koşturulduğunu hatırlar (EXEC-ENGINE-FALLBACK-001
    yedek motora geçişte "bu hata hangi motordan geldi?" sorusunu buradan sorar).
"""
from __future__ import annotations

from typing import Callable

from .._failures import BridgeOutcome
from .rules import RulesPreamble
from .selection import EngineSelection
from .transport import CodingEngine


class EngineDispatcher:
    def __init__(
        self,
        selection: EngineSelection,
        create_engine: Callable[[str, str], CodingEngine],
        preamble: RulesPreamble | None = None,
    ) -> None:
        self._selection = selection
        self._create_engine = create_engine
        self._preamble = preamble or RulesPreamble()
        self._engines: dict[str, CodingEngine] = {}
        self._served_by: dict[str, str] = {}

    @property
    def current(self) -> EngineSelection:
        return self._selection

    def switch_to(self, selection: EngineSelection) -> None:
        """Sonraki çağrılar bu seçimle yapılır (süren çağrılar etkilenmez)."""
        self._selection = selection

    def served_by(self, subject: str) -> str | None:
        """`subject` (madde / birleştirme kimliği) en son hangi motorla çağrıldı?"""
        return self._served_by.get(subject)

    def _engine_for(self, selection: EngineSelection) -> CodingEngine:
        engine = self._engines.get(selection.engine_id)
        if engine is None:
            engine = self._create_engine(selection.engine_id, selection.descriptor.transport)
            self._engines[selection.engine_id] = engine
        return engine

    async def call(
        self,
        item_id: str,
        prompt: str,
        *,
        session_id: str,
        project_path: str,
        timeout_s: float | None = None,
    ) -> BridgeOutcome:
        selection = self._selection
        self._served_by[item_id] = selection.engine_id
        if not selection.descriptor.reads_claude_md:
            prompt = self._preamble.apply(prompt, project_path)
        return await self._engine_for(selection).call(
            item_id, prompt,
            session_id=session_id,
            project_path=project_path,
            model=selection.model,
            effort=selection.effort,
            thinking=selection.thinking,
            timeout_s=timeout_s,
        )
