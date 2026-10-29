"""EXEC-POSTRUN-NOTES-1 — koşu sonu executor notu analizi.

Koşu başında "bitince notları analiz edeyim mi?" sorusuna evet denirse, zincir TEMİZ bittiğinde (iptal,
zorla iptal ve altyapı hatası hariç — `is_clean_finish`) kapanıştan ÖNCE ana klonda tek bir Claude oturumu
açılır. Oturum projenin `executor-notes` skill'ini "oturumsuz kip"te uygular: notları kodla doğrular, açık
maddelerle çakışanı günceller, yeni işi backlog'a yazar, kararları soru sormadan karar dosyasına yazar ve
notları arşive taşır. Yol ve kurallar projeye özeldir; bu modülde DEĞİL skill'dedir.

Ardından kapanış ana klonu commit'leyip gönderir. Kardeş depolar (arşiv, karar dosyası) için kapanış kuralı
"önde ise dokunma"dır (EXEC-CLOSING-1); bu yüzden analiz, YALNIZ kendi eklediği commit'leri gönderir: kardeş
analizden önce uzağıyla eşitse ve analiz commit eklediyse ileri sarma ile itilir (`github` reddedilir).

Oturum `executor_notes_<run8>` kimliğiyle açılır (Bridge aynı kimliği sürdürür; her koşu yeni oturum).
"""
from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable

from ._closing import FORBIDDEN_REMOTES, _NETWORK_TIMEOUT
from ._git import GitClient

logger = logging.getLogger(__name__)

COMMENTS_FILE = "EXECUTORS_COMMENTS.md"
_NOTE_LINE = re.compile(r"^- \[([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\] ")
_SUMMARY_LINE = re.compile(r"^(NOTLAR|KARAR|YENİ MADDE|GÜNCELLENEN)\s*:", re.IGNORECASE)


def count_pending_notes(root: Path) -> int:
    """Notlar dosyasındaki işlenmemiş `- [MADDE-ID] …` satırları (rakamsız kimlik sayılmaz)."""
    path = root / COMMENTS_FILE
    if not path.is_file():
        return 0
    total = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _NOTE_LINE.match(line)
        if match and any(ch.isdigit() for ch in match.group(1)):
            total += 1
    return total


def build_notes_prompt(run8: str, notes: int) -> str:
    return (
        f"EXEC-POSTRUN-NOTES-1 — executor koşusu ({run8}) temiz bitti. Bu projenin {COMMENTS_FILE} dosyasında "
        f"{notes} işlenmemiş not var.\n\n"
        "Görev: `executor-notes` skill'ini yükle ve "
        "**Oturumsuz kip** bölümünü harfiyen uygula. Kimseye soru sorma, onay bekleme; karar gerekenleri skill'in "
        "söylediği karar dosyasına yaz. Ana depoyu commit'leyebilirsin ama gönderme (koşu kapanışı gönderir); "
        "arşiv ve karar dosyasının deposunu commit'le, gönderme.\n\n"
        "Bitince yanıtının sonuna şu dört satırı yaz, ardından son satır olarak `STATUS: ok` (iş yapılamadıysa "
        "`STATUS: failed` ve nedeni):\n"
        "NOTLAR: <işlenen not sayısı>\nKARAR: <karar dosyasına yazılan karar sayısı>\n"
        "YENİ MADDE: <backlog'a eklenen madde sayısı>\nGÜNCELLENEN: <güncellenen açık madde sayısı>"
    )


def summary_lines(answer: str) -> list[str]:
    """Oturum yanıtının sonundaki dört sayım satırı (Telegram mesajına girer)."""
    return [line.strip() for line in answer.splitlines() if _SUMMARY_LINE.match(line.strip())][-4:]


class NotesState(str, Enum):
    DONE = "done"
    NO_NOTES = "no_notes"
    FAILED = "failed"


@dataclass(frozen=True)
class SiblingPush:
    name: str
    pushed: int = 0
    detail: str = ""


@dataclass(frozen=True)
class NotesReport:
    state: NotesState
    notes: int
    summary: list[str] = field(default_factory=list)
    detail: str = ""
    siblings: list[SiblingPush] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["state"] = self.state.value
        return data


@dataclass(frozen=True)
class _Head:
    head: str
    upstream: str  # "remote/branch"
    in_sync: bool


class SiblingPublisher:
    """Analizden önce uzağıyla eşit olan kardeşe, analizin eklediği commit'leri ileri sarma ile gönderir."""

    def __init__(self, git: GitClient) -> None:
        self._git = git

    async def snapshot(self, path: Path) -> _Head | None:
        head = await self._git.run(path, "rev-parse", "HEAD")
        upstream = await self._git.run(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if not head.ok or not upstream.ok or "/" not in upstream.stdout:
            return None
        counts = await self._git.run(path, "rev-list", "--left-right", "--count", "HEAD...@{u}")
        in_sync = counts.ok and counts.stdout.split() == ["0", "0"]
        return _Head(head.stdout.strip(), upstream.stdout.strip(), in_sync)

    async def publish(self, path: Path, before: _Head | None) -> SiblingPush:
        name = path.name
        if before is None:
            return SiblingPush(name, 0, "uzak dal yok ya da okunamadı")
        if not before.in_sync:
            return SiblingPush(name, 0, "analizden önce eşit değildi — dokunulmadı")
        remote, branch = before.upstream.split("/", 1)
        if remote in FORBIDDEN_REMOTES:
            return SiblingPush(name, 0, f"remote={remote} reddedildi")
        ahead = await self._git.run(path, "rev-list", "--count", f"{before.head}..HEAD")
        count = int(ahead.stdout.strip() or 0) if ahead.ok else 0
        if count == 0:
            return SiblingPush(name, 0, "yeni commit yok")
        if not (await self._git.run(path, "merge-base", "--is-ancestor", before.head, "HEAD")).ok:
            return SiblingPush(name, 0, "geçmiş yeniden yazılmış — gönderilmedi")
        pushed = await self._git.run(path, "push", "-q", remote, f"HEAD:refs/heads/{branch}", timeout=_NETWORK_TIMEOUT)
        return SiblingPush(name, count if pushed.ok else 0, "" if pushed.ok else f"push: {pushed.tail()}")


BridgeCall = Callable[[str, str, str, str], Awaitable[tuple[bool, str]]]
"""(konu, istem, session_id, project_path) → (başarılı mı, yanıt metni)."""


class NotesAnalyst:
    """Koşu sonu analizinin akışı: not say → oturum → kardeşleri gönder → rapor."""

    def __init__(self, call: BridgeCall, publisher: SiblingPublisher) -> None:
        self._call = call
        self._publisher = publisher

    async def run(self, root: Path, siblings: list[Path], run8: str) -> NotesReport:
        notes = count_pending_notes(root)
        if notes == 0:
            return NotesReport(NotesState.NO_NOTES, 0)
        before = {path: await self._publisher.snapshot(path) for path in siblings}
        ok, answer = await self._call(f"NOTES-{run8}", build_notes_prompt(run8, notes), f"executor_notes_{run8}", str(root))
        if not ok:
            return NotesReport(NotesState.FAILED, notes, detail=answer[-300:])
        pushes = [await self._publisher.publish(path, before[path]) for path in siblings]
        return NotesReport(NotesState.DONE, notes, summary_lines(answer), siblings=pushes)


class NotesMessenger:
    """Analiz sonucunu tek Telegram mesajıyla bildirir; bildirim hatası koşuyu etkilemez."""

    async def report(self, report: NotesReport, project_name: str) -> None:
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings
            from ...i18n import t

            lang = "tr"
            if report.state is NotesState.NO_NOTES:
                text = t("backlog.notes_none", lang, project=project_name)
            elif report.state is NotesState.FAILED:
                text = t("backlog.notes_failed", lang, project=project_name, notes=report.notes, detail=report.detail or "—")
            else:
                pushes = [
                    t("backlog.notes_sibling", lang, name=p.name, pushed=p.pushed) if p.pushed
                    else t("backlog.notes_sibling_skipped", lang, name=p.name, detail=p.detail)
                    for p in report.siblings if p.pushed or p.detail != "yeni commit yok"
                ]
                summary = "\n".join(report.summary) or f"NOTLAR: {report.notes}"
                text = t(
                    "backlog.notes_done", lang, project=project_name, summary=summary,
                    siblings=("\n" + "\n".join(pushes)) if pushes else "",
                )
            await get_messenger().send_text(settings.owner_id, text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("EXEC-POSTRUN-NOTES: bildirim gönderilemedi: %s", exc)
