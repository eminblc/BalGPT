"""Docker yapı bağlamı sır ve canlı veri taşımaz (Sonar S6470).

İki Dockerfile da `COPY . .` ile bütün depoyu imaja kopyalar (Bridge'deki ajan depoyu çalışma
alanı olarak kullanır). `.dockerignore` yokken bu, sunucudaki klondan yapılan imaja
`scripts/backend/.env` (bütün anahtarlar), `data/` (DB, yedekler, oturumlar), `.git` ve yerel
venv/node_modules'u da gömüyordu. Bunlar çalışma anında `env_file` ve volume ile verilir.
"""
from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent

_REQUIRED = {
    ".git", "**/.env", "**/.env.*", "**/*.env", "**/*.pem", "**/*.key", "**/secrets",
    "data", "outputs", "reports", "**/node_modules", "**/venv", "**/.venv",
    "scripts/backend/xtts_venv", "**/*.db", "**/*.log", ".claude",
    # cc_admin yerel durumu ve .gitignore'un "asla commit etme" dediği kişisel/yedek dosyalar
    "cc-admin/state", "**/*.jsonl", "**/image_2026*",
    "scripts/backend/_archive", "**/*.orig", "**/*.bak-*", "**/*.bak[0-9]*",
}


def _patterns() -> set[str]:
    path = _REPO / ".dockerignore"
    assert path.is_file(), ".dockerignore yok — COPY . . sırları imaja gömer"
    return {
        line.strip().rstrip("/") for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def test_dockerignore_excludes_secrets_and_live_data():
    assert _REQUIRED - _patterns() == set()


def test_dockerignore_keeps_env_templates():
    assert "!**/.env.example" in _patterns()
