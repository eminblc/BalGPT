"""SEC-SKILL-P16A-019 — backlog executor'ın talimat olarak OKUDUĞU dosya adları.

`bypassPermissions` ile koşan executor oturumları aşağıdaki dosyalardan talimat
alır; bunlardan birine yazabilen biri executor'a görev sokmuş olur. Uzaktan yazma
yüzeyleri (`remote_cc/file_transfer.py`) yasak listesini bu modülden TÜRETİR —
elle tutulan ayrı bir liste zamanla executor'ın gerçek girdilerinden ayrışıyordu.

Yeni bir talimat girdisi eklendiğinde yalnızca burası güncellenir. Saf veri
modülüdür: hiçbir şey import etmez, böylece her katman bağımlılık döngüsü
olmadan kullanabilir. Tüm adlar küçük harftir; karşılaştırma büyük/küçük harf
duyarsız yapılır (çağıran `lower()` eder).
"""
from __future__ import annotations

#: Dosya adı kalıpları (fnmatch, küçük harf). Bir yol bileşeni eşleşirse yazma yasak.
INSTRUCTION_FILE_PATTERNS: tuple[str, ...] = (
    # Proje kuralları — Claude `CLAUDE.md`, diğer motorlar `AGENTS.md` / `GEMINI.md` okur
    # (`engines/rules.py`, `claude-code-bridge/engines/*.js`); Cursor `.cursorrules`.
    "agents.md", "gemini.md", ".cursorrules",
    # Görev kuyruğu — `BACKLOG.md` ve `<ÖN>-BACKLOG.md` varyantları (`menu.py` `*BACKLOG.md`
    # taraması), worktree kuyruk dosyası `.executor/queue/<ID>/backlog.md` (`_queue.py`).
    "*backlog.md",
    # Executor'ın kendi not dosyası; koşu sonu analizi (`_notes_analysis.py`) bunu işler,
    # içindekiler BACKLOG'a madde olarak yazılır.
    "executors_comments.md",
    # Madde başına model/effort kural tablosu (`routing/rules.py`).
    ".backlog-model-rules.json",
)

#: Dizin bileşenleri (küçük harf) — altındaki HER yola yazma yasak.
INSTRUCTION_DIR_COMPONENTS: frozenset[str] = frozenset({
    ".executor",   # `worktree-hook` (çalıştırılan betik) + `queue/` (`_hooks.py`, `_worktrees.py`)
    ".cursor",     # Cursor `rules/*.mdc`
})
