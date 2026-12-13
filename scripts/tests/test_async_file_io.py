"""Async işlevler dosyayı olay döngüsünü bloklayarak açmaz (Sonar S7493).

`async def` içinde doğrudan `open(...)` / `tempfile.NamedTemporaryFile(...)` disk G/Ç'si
sürerken bütün eşzamanlı istekleri (webhook, web paneli, remote-cc) bekletir. Dosya işi
`asyncio.to_thread` ile iş parçacığına verilir ya da `PrivateTempDir.new_file_async` kullanılır.
"""
from __future__ import annotations

import ast
from pathlib import Path

from tests._backend_sources import tracked_backend_sources

_BACKEND = Path(__file__).resolve().parent.parent / "backend"
_TEMPFILE_SYNC = {"NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile", "mkstemp", "mkdtemp"}


class _Finder(ast.NodeVisitor):
    def __init__(self) -> None:
        self.stack: list[bool] = []
        self.hits: list[int] = []

    def visit_AsyncFunctionDef(self, node):
        self.stack.append(True)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self.stack.append(False)
        self.generic_visit(node)
        self.stack.pop()

    def visit_Lambda(self, node):
        self.stack.append(False)
        self.generic_visit(node)
        self.stack.pop()

    def visit_Call(self, node):
        if self.stack and self.stack[-1]:
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id == "open":
                self.hits.append(node.lineno)
            elif (isinstance(fn, ast.Attribute) and fn.attr in _TEMPFILE_SYNC
                  and isinstance(fn.value, ast.Name) and fn.value.id in {"tempfile", "_tmp"}):
                self.hits.append(node.lineno)
        self.generic_visit(node)


def test_no_blocking_file_open_in_async_functions():
    hits = []
    for path in tracked_backend_sources():
        rel = path.relative_to(_BACKEND).as_posix()
        finder = _Finder()
        finder.visit(ast.parse(path.read_text(encoding="utf-8")))
        hits += [f"{rel}:{line}" for line in finder.hits]
    assert sorted(hits) == []
