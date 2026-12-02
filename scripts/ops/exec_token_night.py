#!/usr/bin/env python3
"""EXEC-TOKEN-NIGHT-1 — bir executor gecesinin token / maliyet ölçümü (CLI oturum dökümlerinden).

SALT OKUR (`--prune-days … --yes` hariç). Kaynak, Bridge kullanıcısının `~/.claude/projects/`
altındaki CLI dökümleridir: worktree oturumları `…-<proje>-<run8>-w<N>` ve `…-<proje>-<run8>-merge`
klasörlerinde, alt ajanlar `<oturum>/subagents/*.jsonl`'de, koşu sonu not analizi ana klonun
klasöründe (ilk istemi `EXEC-POSTRUN-NOTES-1` ile başlar). Proje adı ve yollar parametredir.

Fiyatlar yayımlanmış liste fiyatıdır ($/Mtok) — güncellemek için yalnız `PRICES` tablosu.
Önbellek yazımı dökümde 5 dk / 1 saat diye ayrılmışsa ikisi ayrı fiyatlanır, ayrılmamışsa 1 saat
oranı (2× girdi) kullanılır. CLI'nin kendi maliyet kaydı (`cost-state`) da karşılaştırma için basılır.

EXEC-TOKEN-NIGHT-PORTS-1 ile iki ölçü daha:
- **Port dosyası oranı** (`ports`): taban dala ilk ebeveyn olarak birleşen her madde için birleştirmenin
  EKLEDİĞİ port dosyası sayısı (`--port-glob`) ve dokunduğu repository dosyası sayısı (`--repo-glob`);
  gece toplamında "port dosyası açan madde / birleşen madde" ve repository'ye dokunanlar paydasıyla aynı oran.
- **Kapı olayları** (`gate`): commit kancası (pre-commit / mimari kapı) kırmızıları. Çıkış koduna bakılmaz
  (`git commit … | tail` kodu maskeler); araç çıktısındaki ESLint ihlal satırları (yol + kural) ayrıştırılır.
  Komut `--gate-cmd`'e uyan ya da çıktısı `--gate-marker` taşıyan sonuç kapı olayıdır, gerisi ajanın kendi
  lint koşusu. Hedef dosyası modül bileşim dosyası (`--module-glob`) olan olaylar ayrıca sayılır.

Örnek (sunucuda):
    python3 scripts/ops/exec_token_night.py --project <ad> --runs b3670834,9f2778f7 \\
        --repo ~/projects/<ad> --base develop --doc 'docs/rules/*' --doc '*/KURALLAR.md'
    python3 scripts/ops/exec_token_night.py --project <ad> --hours 24 --json /tmp/gece.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path


# ── Fiyat tablosu (tek yer) ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Price:
    """$/Mtok: girdi, önbellekten okuma, önbelleğe yazım (5 dk / 1 sa), çıktı."""

    inp: float
    read: float
    out: float
    write_5m: float
    write_1h: float

    @classmethod
    def of(cls, inp: float, read: float, out: float) -> "Price":
        return cls(inp=inp, read=read, out=out, write_5m=1.25 * inp, write_1h=2.0 * inp)


PRICES: dict[str, Price] = {
    "claude-opus-5-5": Price.of(4.0, 0.20, 20.0),
    "claude-sonnet-5-5": Price.of(2.0, 0.10, 10.0),
    "claude-opus-4-8": Price.of(5.0, 0.50, 25.0),
    "claude-haiku-4-5": Price.of(1.0, 0.10, 5.0),
}


def price_for(model: str) -> Price | None:
    if model in PRICES:
        return PRICES[model]
    base = re.sub(r"-\d{8}$", "", model or "")  # tarih ekli kimlik
    return PRICES.get(base)


# ── Döküm ayrıştırma ───────────────────────────────────────────────────────────

ID_RE = re.compile(r"\[([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\]")
NOTES_PREFIX = "EXEC-POSTRUN-NOTES-1"
BIG_RESULT_CHARS = 20_000
_EXPLORE_TOOLS = {"Read", "Grep", "Glob", "LS"}
_WRITE_BASH = re.compile(r"sed -i|\bcat\s*>|\btee\b|\.write\(|write_text|\bmv |\bcp |\brm |mkdir")
_NON_EXPLORE_BASH = re.compile(
    r"\bgit (-c \S+ )*(commit|merge|push|add|rebase)\b|\b(jest|vitest|playwright|pytest|tsc|eslint)\b|"
    r"\bpnpm( -\w+)*( --filter \S+)* (run )?(test|lint|typecheck)|\bsleep\b"
)


@dataclass
class Call:
    model: str
    inp: int = 0
    read: int = 0
    write_5m: int = 0
    write_1h: int = 0
    out: int = 0
    tools: list[dict] = field(default_factory=list)

    @property
    def write(self) -> int:
        return self.write_5m + self.write_1h

    @property
    def context(self) -> int:
        return self.inp + self.read + self.write

    def usd(self) -> dict[str, float]:
        price = price_for(self.model)
        if price is None:
            return {}
        return {
            "in": self.inp * price.inp / 1e6,
            "read": self.read * price.read / 1e6,
            "write": (self.write_5m * price.write_5m + self.write_1h * price.write_1h) / 1e6,
            "out": self.out * price.out / 1e6,
        }


@dataclass
class Session:
    path: Path
    kind: str                     # item | merge | notes | subagent
    run: str = ""
    slot: str = ""
    item: str | None = None
    prompt: str = ""
    effort: str = ""
    calls: list[Call] = field(default_factory=list)
    cost_state: float = 0.0
    attachments: Counter = field(default_factory=Counter)
    subagents: list["Session"] = field(default_factory=list)

    @property
    def model(self) -> str:
        return self.calls[0].model if self.calls else ""

    def usd(self) -> float:
        return sum(sum(c.usd().values()) for c in self.calls)

    def usd_with_subagents(self) -> float:
        return self.usd() + sum(s.usd() for s in self.subagents)


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, dict):
            parts.append(block.get("text", "") if block.get("type") == "text" else json.dumps(block)[:4000])
    return "\n".join(parts)


def _bash_is_explore(cmd: str) -> bool:
    return not _WRITE_BASH.search(cmd) and not _NON_EXPLORE_BASH.search(cmd)


# ── Yol deseni ─────────────────────────────────────────────────────────────────


class PathGlob:
    """Git tarzı yol deseni: `*` tek bölüm, `**/` sıfır ya da daha çok dizin, `**` her şey.

    Desende `/` yoksa yalnız dosya adına (`*.module.ts`), varsa bütün yola bakılır.
    """

    def __init__(self, pattern: str) -> None:
        self.pattern = pattern
        self._basename = "/" not in pattern
        self._rx = re.compile(self._translate(pattern))

    @staticmethod
    def _translate(pattern: str) -> str:
        out, i = [], 0
        while i < len(pattern):
            if pattern.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
            elif pattern.startswith("**", i):
                out.append(".*")
                i += 2
            elif pattern[i] == "*":
                out.append("[^/]*")
                i += 1
            elif pattern[i] == "?":
                out.append("[^/]")
                i += 1
            else:
                out.append(re.escape(pattern[i]))
                i += 1
        return "".join(out)

    def matches(self, path: str) -> bool:
        target = path.rsplit("/", 1)[-1] if self._basename else path.lstrip("/")
        return self._rx.fullmatch(target) is not None


# ── Lint çıktısı (kapı kırmızıları) ────────────────────────────────────────────

_RULE = r"([a-z@][\w@/-]*)"


class CompactLintFormat:
    """Kapının sıkı biçimi: `  <yol>:<satır>:<sütun>  <kural>`."""

    _rx = re.compile(rf"^[ \t]+(\S+\.\w+):\d+:\d+[ \t]{{2,}}{_RULE}[ \t]*$", re.M)

    def parse(self, text: str) -> list[tuple[str, str]]:
        return [(m.group(1), m.group(2)) for m in self._rx.finditer(text)]


class StylishLintFormat:
    """ESLint `stylish`: girintisiz yol satırı, altında `  <satır>:<sütun>  error  <ileti>  <kural>`."""

    _file = re.compile(r"^(?:/|\.{0,2}[\w@-][\w.@-]*/)\S*\.\w+$")
    _error = re.compile(rf"^\s+\d+:\d+\s+error\s+.*?\s{{2,}}{_RULE}\s*$")

    def parse(self, text: str) -> list[tuple[str, str]]:
        found, current = [], None
        for line in text.splitlines():
            if self._file.match(line):
                current = line
                continue
            match = self._error.match(line) if current else None
            if match:
                found.append((current, match.group(1)))
        return found


class UnixLintFormat:
    """ESLint `unix`: `<yol>:<satır>:<sütun>: <ileti> [Error/<kural>]`."""

    _rx = re.compile(rf"^(\S+\.\w+):\d+:\d+: .*\[Error/{_RULE}\][ \t]*$", re.M)

    def parse(self, text: str) -> list[tuple[str, str]]:
        return [(m.group(1), m.group(2)) for m in self._rx.finditer(text)]


LINT_FORMATS = (CompactLintFormat(), StylishLintFormat(), UnixLintFormat())
DEFAULT_GATE_MARKER = r"pre-commit\b[^\n]*\bfail"
# Kancayı tetikleyen git komutu ya da kancanın betiğini (lint-staged / pre-commit) doğrudan koşmak.
DEFAULT_GATE_CMD = r"\bgit(?:\s+-[Cc]\s+\S+)*\s+(?:commit|merge|cherry-pick|rebase)\b|\blint-staged\b|\bpre-commit\s+run\b"


class LintProbe:
    """Bir araç çıktısından lint ihlallerini (yol, kural) ve kapı işaretini çıkarır; ihlal yoksa None."""

    def __init__(self, marker: str = DEFAULT_GATE_MARKER, formats: tuple = LINT_FORMATS) -> None:
        self._marker = re.compile(marker)
        self._formats = formats

    def probe(self, text: str) -> dict | None:
        if ":" not in text:
            return None
        violations = [hit for fmt in self._formats for hit in fmt.parse(text)]
        if not violations:
            return None
        return {"violations": violations, "marker": bool(self._marker.search(text))}


class TranscriptParser:
    """Tek bir `.jsonl` dökümünü `Session`'a çevirir (araç çıktısının yalnız boyu ve lint özeti tutulur)."""

    def __init__(self, probe: "LintProbe | None" = None) -> None:
        self._probe = probe if probe is not None else LintProbe()

    def parse(self, path: Path, kind: str) -> Session:
        session = Session(path=path, kind=kind)
        calls: dict[str, Call] = {}
        order: list[str] = []
        by_tool_id: dict[str, dict] = {}
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                self._event(ev, session, calls, order, by_tool_id)
        session.calls = [calls[k] for k in order]
        return session

    def _event(self, ev: dict, session: Session, calls: dict, order: list, by_tool_id: dict) -> None:
        kind = ev.get("type")
        if kind == "cost-state":
            session.cost_state = float(ev.get("totalCostUSD") or 0.0)
        elif kind == "attachment":
            att = ev.get("attachment") or {}
            session.attachments[att.get("type") or "?"] += len(json.dumps(att, ensure_ascii=False))
        elif kind == "assistant":
            self._assistant(ev, session, calls, order, by_tool_id)
        elif kind == "user":
            self._user(ev, session, by_tool_id)

    def _assistant(self, ev: dict, session: Session, calls: dict, order: list, by_tool_id: dict) -> None:
        msg = ev.get("message") or {}
        model = msg.get("model") or ""
        if model == "<synthetic>":
            return
        mid = msg.get("id") or ev.get("requestId") or f"anon-{len(order)}"
        if mid not in calls:
            calls[mid] = Call(model=model)
            order.append(mid)
            if not session.effort and ev.get("effort"):
                session.effort = str(ev.get("effort"))
        call = calls[mid]
        usage = msg.get("usage") or {}
        if usage:
            call.inp = int(usage.get("input_tokens") or 0)
            call.read = int(usage.get("cache_read_input_tokens") or 0)
            call.out = int(usage.get("output_tokens") or 0)
            split = usage.get("cache_creation") or {}
            total_write = int(usage.get("cache_creation_input_tokens") or 0)
            five = int(split.get("ephemeral_5m_input_tokens") or 0) if split else 0
            call.write_5m = five
            call.write_1h = max(0, total_write - five)
        for block in msg.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") not in by_tool_id:
                inp = block.get("input") or {}
                rec = {"name": block.get("name"), "path": inp.get("file_path") or "", "cmd": inp.get("command") or "", "res": 0}
                call.tools.append(rec)
                by_tool_id[block.get("id")] = rec

    def _user(self, ev: dict, session: Session, by_tool_id: dict) -> None:
        content = (ev.get("message") or {}).get("content")
        if not session.prompt and not ev.get("isMeta") and not ev.get("toolUseResult"):
            text = _text(content)
            if text.strip() and "tool_result" not in text[:200]:
                session.prompt = text[:4000]
                match = ID_RE.search(text)
                session.item = match.group(1) if match else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    rec = by_tool_id.get(block.get("tool_use_id"))
                    if rec is not None:
                        text = _text(block.get("content"))
                        rec["res"] += len(text)
                        lint = self._probe.probe(text)
                        if lint is not None:
                            rec["lint"] = lint


# ── Keşif (hangi dökümler bu geceye ait) ───────────────────────────────────────


def encode_name(text: str) -> str:
    """CLI'nin klasör kodlaması: harf/rakam dışı her karakter `-`."""
    return re.sub(r"[^A-Za-z0-9]", "-", text)


@dataclass(frozen=True)
class Selection:
    project: str
    runs: tuple[str, ...] = ()
    since: float = 0.0
    clone: str = ""   # ana klonun yolu (not analizi dökümü onun klasöründe); boşsa "…-<proje>"


class SessionFinder:
    def __init__(self, base: Path, parser: TranscriptParser) -> None:
        self._base = base
        self._parser = parser

    def worktree_dirs(self, sel: Selection) -> list[tuple[Path, str, str]]:
        rx = re.compile(rf"-{re.escape(encode_name(sel.project))}-([0-9a-f]{{8}})-(w\d+|merge)$")
        found = []
        for entry in sorted(self._base.iterdir()) if self._base.is_dir() else []:
            match = rx.search(entry.name)
            if match and entry.is_dir() and (not sel.runs or match.group(1) in sel.runs):
                found.append((entry, match.group(1), match.group(2)))
        return found

    def sessions(self, sel: Selection) -> list[Session]:
        out: list[Session] = []
        runs_seen: set[str] = set()
        for folder, run, slot in self.worktree_dirs(sel):
            for path in sorted(folder.glob("*.jsonl")):
                if not sel.runs and path.stat().st_mtime < sel.since:
                    continue
                session = self._parser.parse(path, "merge" if slot == "merge" else "item")
                session.run, session.slot = run, slot
                session.subagents = self._subagents(path)
                out.append(session)
                runs_seen.add(run)
        out.extend(self._notes(sel, runs_seen))
        return out

    def _subagents(self, path: Path) -> list[Session]:
        folder = path.with_suffix("")
        return [self._parser.parse(p, "subagent") for p in sorted(folder.glob("subagents/*.jsonl"))]

    def _notes(self, sel: Selection, runs: set[str]) -> list[Session]:
        wanted = encode_name(sel.clone) if sel.clone else ""
        suffix = f"-{encode_name(sel.project)}"
        result = []
        for folder in self._base.iterdir() if self._base.is_dir() else []:
            name_ok = folder.name == wanted if wanted else folder.name.endswith(suffix)
            if not name_ok or not folder.is_dir():
                continue
            for path in folder.glob("*.jsonl"):
                with path.open(encoding="utf-8", errors="replace") as handle:
                    head = handle.read(200_000)
                if NOTES_PREFIX not in head or not any(f"({run})" in head for run in runs):
                    continue
                session = self._parser.parse(path, "notes")
                session.subagents = self._subagents(path)
                result.append(session)
        return result


# ── Depo: birleşen maddeler ve satırlar ────────────────────────────────────────


@dataclass
class ItemLines:
    """Birleşen maddenin eklediği satırlar ve dosya sayaçları (yeni port dosyası, dokunulan repository dosyası)."""

    code: int = 0
    test: int = 0
    doc: int = 0
    new_ports: int = 0
    repo_files: int = 0

    @property
    def total(self) -> int:
        return self.code + self.test + self.doc


_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|e2e)/|\.(spec|test)\.\w+$|(^|/)test_[^/]+\.py$")
_DOC_PATH = re.compile(r"\.(md|mdx|txt)$|(^|/)docs?/")
DEFAULT_PORT_GLOB = "**/domain/ports/**/*.ts"
DEFAULT_REPO_GLOB = "**/infrastructure/repositories/**"


def _numstat_path(raw: str) -> str:
    """`a/{x => y}/f` ve `a => b` yeniden adlandırma gösterimlerinden yeni yolu çıkarır."""
    if " => " not in raw:
        return raw
    if "{" in raw:
        return re.sub(r"/{2,}", "/", re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", raw))
    return raw.split(" => ", 1)[1]


class MergedItems:
    """Taban dala ilk ebeveyn olarak giren `Merge branch 'exec/<run8>/[_merge/]<ID>'` commit'leri (git, salt okur).

    Satırlar ve repository dokunuşu `--numstat`'tan, yeni dosyalar `--summary`'nin `create mode` satırlarından;
    fark birleştirmenin ilk ebeveynine göredir (madde dalının taban dala getirdiği).
    """

    _HEADER = re.compile(r"^@@ Merge branch 'exec/([0-9a-f]{8})/(?:_merge/)?([A-Z][A-Z0-9-]*\d[A-Z0-9-]*)'")
    _CREATE = re.compile(r"^ create mode \d+ (.+)$")

    def __init__(self, repo: Path, base: str, port_glob: PathGlob | None = None,
                 repo_glob: PathGlob | None = None) -> None:
        self._repo = repo
        self._base = base
        self._port = port_glob or PathGlob(DEFAULT_PORT_GLOB)
        self._repository = repo_glob or PathGlob(DEFAULT_REPO_GLOB)

    def collect(self, runs: set[str]) -> dict[str, ItemLines]:
        if not runs:
            return {}
        out = subprocess.run(
            ["git", "-C", str(self._repo), "log", self._base, "--first-parent", "--merges",
             "--diff-merges=first-parent", "--numstat", "--summary", "--format=@@ %s"],
            capture_output=True, text=True, check=False,
        ).stdout
        items: dict[str, ItemLines] = {}
        current: ItemLines | None = None
        for line in out.splitlines():
            if line.startswith("@@ "):
                match = self._HEADER.match(line)
                current = items.setdefault(match.group(2), ItemLines()) if match and match.group(1) in runs else None
            elif current is not None:
                self._line(current, line)
        return items

    def _line(self, item: ItemLines, line: str) -> None:
        created = self._CREATE.match(line)
        if created:
            path = created.group(1)
            if self._port.matches(path) and not _TEST_PATH.search(path):
                item.new_ports += 1
            return
        parts = line.split("\t")
        if len(parts) != 3:
            return
        path = _numstat_path(parts[2])
        if path.startswith(".executor/"):
            return
        if self._repository.matches(path):
            item.repo_files += 1
        if not parts[0].isdigit():
            return
        added = int(parts[0])
        if _TEST_PATH.search(path):
            item.test += added
        elif _DOC_PATH.search(path):
            item.doc += added
        else:
            item.code += added


# ── Rapor ──────────────────────────────────────────────────────────────────────


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _classify_tool(rec: dict) -> str:
    if rec["name"] in _EXPLORE_TOOLS:
        return "explore"
    if rec["name"] == "Bash":
        return "explore" if _bash_is_explore(rec["cmd"]) else "other"
    return "other"


def _glob_rx(pattern: str) -> re.Pattern[str]:
    """`docs/rules/*` → yol ya da komut içinde arar; `*` boşluk/tırnak dışı her şey."""
    return re.compile(re.escape(pattern).replace(r"\*", r"[^\s'\"]*"))


def _arm_of(session: Session, arms: dict) -> str | None:
    items = arms.get("items") or {}
    slots = arms.get("slots") or {}
    if session.item and session.item in items:
        return str(items[session.item])
    if session.slot in slots:
        return str(slots[session.slot])
    return None


DEFAULT_MODULE_GLOBS = ("*.module.ts", "*.providers.ts", "*-declarations.ts")


class GateScan:
    """Kapı kırmızıları: lint ihlali taşıyan Bash sonuçlarından komutu kapıyı tetikleyen ya da çıktısı kapı
    işaretli olanlar (`events`); geri kalanı ajanın kendi lint koşusu (`lint_runs`). Madde ve birleştirme
    oturumları ile alt ajanları taranır; olay = bir araç sonucu."""

    def __init__(self, cmd: str = DEFAULT_GATE_CMD, module_globs: tuple[str, ...] = DEFAULT_MODULE_GLOBS) -> None:
        self._cmd = re.compile(cmd)
        self._modules = [PathGlob(p) for p in module_globs]

    def build(self, sessions: list[Session]) -> dict:
        gate: list[tuple[Session, dict]] = []
        runs: list[tuple[Session, dict]] = []
        for s in sessions:
            for owner in [s, *s.subagents]:
                for c in owner.calls:
                    for t in c.tools:
                        lint = t.get("lint")
                        if lint is None or t["name"] != "Bash":
                            continue
                        (gate if lint["marker"] or self._cmd.search(t["cmd"]) else runs).append((s, lint))
        section = self._summary(gate)
        section["by_kind"] = dict(Counter(s.kind for s, _ in gate))
        section["sessions"] = len({id(s) for s, _ in gate})
        own = self._summary(runs)
        section["lint_runs"] = own["events"]
        section["lint_run_module_events"] = own["module_events"]
        return section

    def _module_patterns(self, path: str) -> list[str]:
        return [g.pattern for g in self._modules if g.matches(path)]

    def _summary(self, events: list[tuple[Session, dict]]) -> dict:
        rules: Counter = Counter()
        rule_events: Counter = Counter()
        by_pattern: Counter = Counter()
        files: Counter = Counter()
        module_events = 0
        for _s, lint in events:
            rules.update(rule for _path, rule in lint["violations"])
            rule_events.update({rule for _path, rule in lint["violations"]})
            hit = {path.rsplit("/", 1)[-1]: self._module_patterns(path) for path, _rule in lint["violations"]}
            hit = {name: pats for name, pats in hit.items() if pats}
            if hit:
                module_events += 1
                files.update(hit.keys())
                by_pattern.update({p for pats in hit.values() for p in pats})
        return {
            "events": len(events),
            "violations_by_rule": dict(rules.most_common()),
            "events_by_rule": dict(rule_events.most_common()),
            "module_events": module_events,
            "module_events_by_pattern": {g.pattern: by_pattern.get(g.pattern, 0) for g in self._modules},
            "module_files": dict(files.most_common()),
        }


class NightReport:
    def __init__(self, sessions: list[Session], merged: dict[str, ItemLines], docs: list[str], arms: dict,
                 gate: GateScan | None = None) -> None:
        self._sessions = sessions
        self._merged = merged
        self._docs = docs
        self._arms = arms
        self._gate = gate or GateScan()

    def build(self) -> dict:
        all_sessions = self._sessions + [sub for s in self._sessions for sub in s.subagents]
        by_kind: dict[str, float] = defaultdict(float)
        parts: Counter = Counter()
        tokens: Counter = Counter()
        unpriced: Counter = Counter()
        for s in all_sessions:
            by_kind[s.kind] += s.usd()
            for c in s.calls:
                parts.update(c.usd())
                tokens.update({"in": c.inp, "read": c.read, "write": c.write, "out": c.out})
                if price_for(c.model) is None:
                    unpriced[c.model] += 1
        total = sum(parts.values())
        return {
            "sessions": {k: sum(1 for s in all_sessions if s.kind == k) for k in ("item", "merge", "notes", "subagent")},
            "usd_list_price": round(total, 2),
            "usd_cost_state": round(sum(s.cost_state for s in self._sessions), 2),
            "usd_cost_state_by_kind": {
                k: round(sum(s.cost_state for s in self._sessions if s.kind == k), 2) for k in ("item", "merge", "notes")
            },
            "usd_list_price_executor": round(sum(s.usd_with_subagents() for s in self._main_sessions()), 2),
            "usd_by_kind": {k: round(v, 2) for k, v in sorted(by_kind.items())},
            "usd_parts_pct": {k: round(100 * v / total, 1) for k, v in parts.items()} if total else {},
            "tokens": dict(tokens),
            "unpriced_models": dict(unpriced),
            "by_model_effort": self._by_model_effort(),
            "merged": self._merged_section(),
            "context": self._context_section(),
            "tools": self._tool_section(all_sessions),
            "docs": self._doc_section(all_sessions),
            "arms": self._arm_section(),
            "ports": self._port_section(),
            "gate": self._gate.build(self._main_sessions()),
            "per_item": self._per_item(),
        }

    def _main_sessions(self) -> list[Session]:
        return [s for s in self._sessions if s.kind in ("item", "merge")]

    def _by_model_effort(self) -> dict:
        groups: dict[str, list[Session]] = defaultdict(list)
        for s in self._sessions:
            groups[f"{s.model or '?'}/{s.effort or '?'}"].append(s)
        return {
            key: {"sessions": len(v), "usd": round(sum(s.usd_with_subagents() for s in v), 2),
                  "calls": sum(len(s.calls) for s in v)}
            for key, v in sorted(groups.items(), key=lambda kv: -sum(s.usd() for s in kv[1]))
        }

    def _item_usd(self) -> dict[str, float]:
        per_item: dict[str, float] = defaultdict(float)
        for s in self._main_sessions():
            if s.item:
                per_item[s.item] += s.usd_with_subagents()
        return per_item

    def _merged_section(self) -> dict:
        per_item = self._item_usd()
        work_usd = sum(s.usd_with_subagents() for s in self._main_sessions())
        merged_ids = [i for i in self._merged if i in per_item]
        lines = sum(self._merged[i].code + self._merged[i].test for i in merged_ids)
        calls = sum(len(s.calls) for s in self._main_sessions())
        return {
            "items_attempted": len(per_item),
            "items_merged": len(merged_ids),
            "usd_per_merged_item": round(work_usd / len(merged_ids), 3) if merged_ids else None,
            "median_usd_merged_item": round(_median([per_item[i] for i in merged_ids]) or 0, 3) if merged_ids else None,
            "code_test_lines_added": lines,
            "usd_per_100_lines": round(100 * work_usd / lines, 3) if lines else None,
            "turns_per_100_lines": round(100 * calls / lines, 2) if lines else None,
        }

    def _port_section(self) -> dict:
        """Yeni port dosyası açan madde / birleşen madde; aynı oran repository'ye dokunan maddeler paydasıyla."""
        if not self._merged:
            return {}
        items = self._merged.values()
        port_items = sum(1 for i in items if i.new_ports)
        repo_items = [i for i in items if i.repo_files]
        port_in_repo = sum(1 for i in repo_items if i.new_ports)
        return {
            "merged_items": len(self._merged),
            "items_with_new_port": port_items,
            "new_port_files": sum(i.new_ports for i in items),
            "port_item_ratio": f"{port_items}/{len(self._merged)}",
            "port_item_pct": round(100 * port_items / len(self._merged), 1),
            "items_touching_repository": len(repo_items),
            "port_items_among_repository": f"{port_in_repo}/{len(repo_items)}",
            "port_among_repository_pct": round(100 * port_in_repo / len(repo_items), 1) if repo_items else None,
        }

    def _per_item(self) -> dict:
        per_item = self._item_usd()
        return {
            item: {"usd": round(per_item.get(item, 0.0), 3), "code_test_lines": v.code + v.test,
                   "new_ports": v.new_ports, "repository_files": v.repo_files}
            for item, v in sorted(self._merged.items())
        }

    def _context_section(self) -> dict:
        firsts = [s.calls[0] for s in self._main_sessions() if s.calls]
        att: dict[str, list[int]] = defaultdict(list)
        for s in self._main_sessions():
            for key in ("skill_listing", "mcp_instructions_delta", "deferred_tools_delta", "agent_listing_delta"):
                att[key].append(s.attachments.get(key, 0))
        return {
            "first_call_context_median": _median([c.context for c in firsts]),
            "first_call_cache_read_median": _median([c.read for c in firsts]),
            "first_call_cache_write_median": _median([c.write for c in firsts]),
            "attachment_chars_median": {k: _median(v) for k, v in att.items()},
            "sessions_with_skill_listing": sum(1 for v in att["skill_listing"] if v),
            "sessions_with_mcp_instructions": sum(1 for v in att["mcp_instructions_delta"] if v),
        }

    def _tool_section(self, sessions: list[Session]) -> dict:
        with_tools = [c for s in sessions for c in s.calls if c.tools]
        big = Counter(_classify_tool(t) for c in with_tools for t in c.tools if t["res"] > BIG_RESULT_CHARS)
        return {
            "calls": sum(len(s.calls) for s in sessions),
            "calls_with_tools": len(with_tools),
            "multi_tool_call_pct": round(100 * sum(1 for c in with_tools if len(c.tools) > 1) / len(with_tools), 1) if with_tools else None,
            "big_results_20k": dict(big),
            "big_explore_results_20k": big.get("explore", 0),
        }

    def _doc_section(self, sessions: list[Session]) -> dict:
        """Belge okuma sayacı: Read yolu desenle biterse ya da Bash komutunda desen geçerse."""
        reads: Counter = Counter()
        chars: Counter = Counter()
        matchers = {p: _glob_rx(p) for p in self._docs}
        for s in sessions:
            for c in s.calls:
                for t in c.tools:
                    target = t["path"] or t["cmd"]
                    for pattern, rx in matchers.items():
                        if target and rx.search(target):
                            reads[pattern] += 1
                            chars[pattern] += t["res"]
        return {p: {"reads": reads[p], "chars": chars[p]} for p in self._docs}

    def _arm_section(self) -> dict:
        if not self._arms:
            return {}
        groups: dict[str, list[Session]] = defaultdict(list)
        for s in self._main_sessions():
            arm = _arm_of(s, self._arms)
            if arm:
                groups[arm].append(s)
        out = {}
        for arm, sessions in sorted(groups.items()):
            items = {s.item for s in sessions if s.item}
            merged = [i for i in items if i in self._merged]
            usd = sum(s.usd_with_subagents() for s in sessions)
            out[arm] = {
                "sessions": len(sessions),
                "usd": round(usd, 2),
                "items": len(items),
                "merged": len(merged),
                "usd_per_merged_item": round(usd / len(merged), 3) if merged else None,
                "first_call_cache_read_median": _median([s.calls[0].read for s in sessions if s.calls]),
            }
        return out


# ── Budama ─────────────────────────────────────────────────────────────────────


def prune(finder: SessionFinder, project: str, days: int, apply: bool) -> list[str]:
    """`days` günden eski worktree döküm klasörlerini listeler; `apply` ise siler. Ana klon klasörüne dokunmaz."""
    cutoff = time.time() - days * 86400
    victims = []
    for folder, _run, _slot in finder.worktree_dirs(Selection(project=project)):
        newest = max((p.stat().st_mtime for p in folder.rglob("*") if p.is_file()), default=0.0)
        if newest < cutoff:
            victims.append(str(folder))
            if apply:
                shutil.rmtree(folder)
    return victims


# ── Komut satırı ──────────────────────────────────────────────────────────────


def _print(report: dict) -> None:
    def line(label: str, value: object) -> None:
        print(f"{label:<34} {value}")

    line("oturum (madde/birleştirme/not/alt ajan)", report["sessions"])
    line("liste fiyatı $", report["usd_list_price"])
    line("CLI cost-state $", report["usd_cost_state"])
    line("CLI cost-state tür başına $", report["usd_cost_state_by_kind"])
    line("liste $ (madde+birleştirme+alt ajan)", report["usd_list_price_executor"])
    line("tür başına $", report["usd_by_kind"])
    line("bileşen % (in/read/write/out)", report["usd_parts_pct"])
    if report["unpriced_models"]:
        line("FİYATSIZ model (tabloya ekle)", report["unpriced_models"])
    print("model/effort:")
    for key, row in report["by_model_effort"].items():
        print(f"  {key:<32} {row}")
    for section in ("merged", "context", "tools", "docs", "arms", "ports", "gate"):
        if report[section]:
            print(f"{section}:")
            for key, value in report[section].items():
                print(f"  {key:<32} {value}")


def _print_per_item(per_item: dict) -> None:
    print(f"{'madde':<48} {'$':>8} {'satır':>7} {'yeni port':>9} {'repository':>10}")
    for item, row in per_item.items():
        print(f"{item:<48} {row['usd']:>8} {row['code_test_lines']:>7} {row['new_ports']:>9} {row['repository_files']:>10}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--project", required=True, help="proje klasör adı (worktree klasörleri <ad>-<run8>-wN)")
    ap.add_argument("--runs", default="", help="virgüllü run8 listesi (verilmezse --hours penceresi)")
    ap.add_argument("--hours", type=float, default=24.0, help="--runs yoksa son kaç saatin dökümleri")
    ap.add_argument("--transcripts", default="~/.claude/projects", help="CLI döküm kökü")
    ap.add_argument("--repo", default="", help="hedef deponun ana klonu: birleşen madde/satır + not analizi dökümü")
    ap.add_argument("--base", default="HEAD", help="hedef depoda taban dal")
    ap.add_argument("--doc", action="append", default=[], help="belge okuma sayacı yol deseni (tekrarlanabilir)")
    ap.add_argument("--arms", default="", help='kol dosyası: {"items": {"ID": "kol"}, "slots": {"w1": "kol"}}')
    ap.add_argument("--port-glob", default=DEFAULT_PORT_GLOB, help="birleştirmenin eklediği port dosyası deseni")
    ap.add_argument("--repo-glob", default=DEFAULT_REPO_GLOB, help="repository dosyası deseni (dokunan madde paydası)")
    ap.add_argument("--module-glob", action="append", default=None,
                    help=f"modül bileşim dosyası deseni (tekrarlanabilir; varsayılan {', '.join(DEFAULT_MODULE_GLOBS)})")
    ap.add_argument("--gate-cmd", default=DEFAULT_GATE_CMD, help="kapıyı tetikleyen komut (regex)")
    ap.add_argument("--gate-marker", default=DEFAULT_GATE_MARKER, help="çıktıda kapı işareti (regex)")
    ap.add_argument("--per-item", action="store_true", help="madde başına satır/port/repository tablosunu da bas")
    ap.add_argument("--json", default="", help="raporu ayrıca bu JSON dosyasına yaz")
    ap.add_argument("--prune-days", type=int, default=0, help="N günden eski worktree dökümlerini listele (varsayılan kapalı)")
    ap.add_argument("--yes", action="store_true", help="--prune-days ile birlikte: gerçekten sil")
    args = ap.parse_args(argv)

    finder = SessionFinder(Path(os.path.expanduser(args.transcripts)), TranscriptParser(LintProbe(args.gate_marker)))
    if args.prune_days > 0:
        victims = prune(finder, args.project, args.prune_days, args.yes)
        print(("silindi" if args.yes else "silinecek (--yes ile)") + f": {len(victims)} klasör")
        for v in victims:
            print("  " + v)
        return 0

    runs = tuple(r.strip() for r in args.runs.split(",") if r.strip())
    clone = os.path.realpath(os.path.expanduser(args.repo)) if args.repo else ""
    sel = Selection(project=args.project, runs=runs, since=time.time() - args.hours * 3600, clone=clone)
    sessions = finder.sessions(sel)
    seen_runs = {s.run for s in sessions if s.run}
    merged = MergedItems(Path(os.path.expanduser(args.repo)), args.base, PathGlob(args.port_glob),
                         PathGlob(args.repo_glob)).collect(seen_runs) if args.repo else {}
    arms = json.loads(Path(args.arms).read_text(encoding="utf-8")) if args.arms else {}
    gate = GateScan(args.gate_cmd, tuple(args.module_glob or DEFAULT_MODULE_GLOBS))
    report = NightReport(sessions, merged, args.doc, arms, gate).build()
    report["runs"] = sorted(seen_runs)
    _print(report)
    if args.per_item:
        _print_per_item(report["per_item"])
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
