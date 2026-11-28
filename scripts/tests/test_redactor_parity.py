"""REDACT-WRITE-1 — üç maskeleyici kopyasının AYRIŞMADIĞINI doğrular.

Aynı sır deseni üç yerde yaşamak zorunda; üçü de ayrı SÜREÇ (ve ikisi ayrı
DİL) olduğu için ortak bir kütüphane paylaşamazlar:

  1. `backend/security/secret_redactor.py`      — FastAPI (yazma + okuma yolu)
  2. `claude-code-bridge/_redact.js`            — Bridge (conv_history, root_actions)
  3. `cc-admin/src/audit/redact.mjs`            — cc_admin (denetim izi, bildirim)

Kopyaların zamanla ayrışması gerçek ve sessiz bir risktir: birine yeni bir
sır türü eklenir, diğerlerinde eksik kalır ve o kanaldan sır sızmaya devam
eder — kimse fark etmez, çünkü "redaksiyon var" denir.

Bu test o riski görünür kılar. Desen GÖVDELERİ karşılaştırılmaz (Python ile
JS regex sözdizimi farklı: `(?i)` vs `/…/gi`); karşılaştırılan şey desen
ADLARIDIR, yani "hangi sır TÜRLERİ kapsanıyor" sorusu. Yeni bir tür eklerken
üçünü de güncelle; bu test aksini söyler.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]

_PY_REDACTOR = _ROOT / "scripts" / "backend" / "security" / "secret_redactor.py"
_BRIDGE_REDACTOR = _ROOT / "scripts" / "claude-code-bridge" / "_redact.js"
_CC_ADMIN_REDACTOR = _ROOT / "cc-admin" / "src" / "audit" / "redact.mjs"

# `("anthropic_key", re.compile(...))` ve `["anthropic_key", /.../g]`
_NAME_RE = re.compile(r"""["(\[]\s*["']([a-z_]+)["']\s*,""")


def _pattern_names(path: Path) -> set[str]:
    """Dosyadaki `_PREFIXED_PATTERNS` bloğunun desen adlarını çıkarır."""
    text = path.read_text(encoding="utf-8")
    marker = "PREFIXED_PATTERNS"
    assert marker in text, f"{path.name}: PREFIXED_PATTERNS bloğu bulunamadı"
    block = text[text.index(marker):]
    # Blok, kapanış parantezinde biter — ilk `)\n` / `];` yeterli sınır.
    end = min(
        (i for i in (block.find("\n)"), block.find("\n];")) if i > 0),
        default=len(block),
    )
    return set(_NAME_RE.findall(block[:end]))


@pytest.mark.parametrize("path", [_PY_REDACTOR, _BRIDGE_REDACTOR, _CC_ADMIN_REDACTOR])
def test_redactor_dosyasi_mevcut(path: Path) -> None:
    assert path.is_file(), f"maskeleyici kopyası kayıp: {path}"


def test_desen_adlari_uc_kopyada_ayni() -> None:
    """Üç kopya AYNI sır türlerini kapsamalı."""
    py = _pattern_names(_PY_REDACTOR)
    bridge = _pattern_names(_BRIDGE_REDACTOR)
    cc_admin = _pattern_names(_CC_ADMIN_REDACTOR)

    assert py, "Python maskeleyicisinde desen bulunamadı"
    assert py == bridge, (
        "Bridge maskeleyicisi Python'dan ayrışmış — "
        f"yalnız Python'da: {sorted(py - bridge)}, yalnız Bridge'de: {sorted(bridge - py)}"
    )
    assert py == cc_admin, (
        "cc_admin maskeleyicisi Python'dan ayrışmış — "
        f"yalnız Python'da: {sorted(py - cc_admin)}, yalnız cc_admin'de: {sorted(cc_admin - py)}"
    )


def test_sir_anahtar_sozcukleri_ayni() -> None:
    """`SECRET|TOKEN|PASSWORD|…` listesi de aynı olmalı — asıl kapsam orada."""

    def words(path: Path) -> set[str]:
        """`SECRET_KEY_WORDS` atamasındaki dize parçalarını birleştirip böler.

        Atama her iki dilde de çok parçalı bir dize (Python'da bitişik
        `r"…"` parçaları, JS'te `+` ile eklenen parçalar), bu yüzden önce
        atamanın gövdesi kesilir, sonra içindeki TÜM dize sabitleri
        birleştirilip `|` ile bölünür.
        """
        text = path.read_text(encoding="utf-8")
        body = text[text.index("SECRET_KEY_WORDS") :]
        body = body[body.index("=") + 1 :]
        # Python: kapanış parantezi satır başında. JS: satır sonu `;`.
        end = min(i for i in (body.find("\n)"), body.find(";\n")) if i > 0)
        chunks = re.findall(r'"([^"]*)"', body[:end])
        return {w for w in "".join(chunks).split("|") if w}

    py, bridge, cc_admin = words(_PY_REDACTOR), words(_BRIDGE_REDACTOR), words(_CC_ADMIN_REDACTOR)
    assert py == bridge, f"Bridge sır sözcükleri ayrışmış: {py ^ bridge}"
    assert py == cc_admin, f"cc_admin sır sözcükleri ayrışmış: {py ^ cc_admin}"


def test_python_redactor_is_linear_on_long_digit_runs() -> None:
    """S8786 (üç kopyada aynı): `\\d{6,}:` bir rakam dizisinin her konumundan yeniden başlıyordu —
    50 bin rakam ≈ 1,5 sn. `(?<!\\d)` ile dizinin yalnız başından denenir. Aynı girdi genel
    `anahtar=değer` desenini de (`_ASSIGNED_SECRET`) yorar: eski `[…]{0,64}` önekiyle sunucuda
    ~420 ms sürüyor, sınırı aşıyordu (bkz. `test_assignment_scan_*`)."""
    import time

    from backend.security.secret_redactor import redact

    started = time.perf_counter()
    redact("1" * 50000)
    assert time.perf_counter() - started < 0.25
    assert "AAHrandomsecretvalue0123456789abcdefghi" not in redact(
        "bot8123456789:AAHrandomsecretvalue0123456789abcdefghi/sendMessage"
    )


# ── Genel `anahtar=değer` taraması: doğrusal ve eski desenle aynı sonuç (S8786) ──────────

def _old_assigned_secret() -> re.Pattern[str]:
    """Önek `{0,64}` olan, her konumdan yeniden başlayan eski desen — eşdeğerlik referansı."""
    from backend.security import secret_redactor

    return re.compile(
        r"(?i)"
        r"([A-Za-z0-9_.\[\]-]{0,64}(?:" + secret_redactor._SECRET_KEY_WORDS + r")[A-Za-z0-9_.-]{0,32}"
        r"\\?[\"']?\s*[:=]\s*\\?[\"']?)"
        r"([^\s\"',;)}\]\\]{4,512})"
    )


@pytest.mark.parametrize("text", [
    "_" * 50000,
    "]" * 50000,
    "x_token" * 7000 + "y",
    "a=xyz1]" * 7000,
], ids=["alt-cizgi", "koseli-ayrac", "anahtar-ayiricisiz", "deger-ayrac-anahtar"])
def test_assignment_scan_is_linear(text: str) -> None:
    """Eski desen ilk üç girdide Mac'te 150–500 ms, sunucuda yaklaşık üç katı sürüyordu (sınır
    250 ms); sonuncusu her eşleşme sonundaki `match` yolunun karesele dönmediğini sınar."""
    import time

    from backend.security.secret_redactor import redact

    started = time.perf_counter()
    redact(text)
    assert time.perf_counter() - started < 0.25


@pytest.mark.parametrize("text", [
    "[token=abcd1234][password=hunter22]",          # değer `]`'de biter, sonraki anahtar `]` ile başlar
    "a" * 70 + "_TOKEN=supersecret1",               # sır sözcüğünden önce 64'ten uzun önek
    "PASSWORD=" + "a" * 600 + "_TOKEN=xyz12345",    # değer 512'de kesilir, anahtar dizinin ortasından
    '"output_tokens": 1200, api_key=sk_live_abcdef',
], ids=["deger-sonu-ayrac", "uzun-onek", "kesilen-deger", "sayac-ve-sir"])
def test_assignment_scan_matches_old_pattern_on_edges(text: str) -> None:
    from backend.security import secret_redactor

    old = [(m.end(), m.group(2)) for m in _old_assigned_secret().finditer(text)]
    new = [(m.end(), m.group(2)) for m in secret_redactor._find_assignments(text)]
    assert new == old
    assert new, "kenar vakası en az bir sır eşleşmesi taşımalı"


def test_assignment_scan_matches_old_pattern_on_random_text() -> None:
    """Sır sözcükleri, ayırıcılar ve anahtar karakterlerinden kurulan rastgele satırlarda
    eşleşmeler (bitiş + değer) eski desenle birebir aynı."""
    import random

    from backend.security import secret_redactor

    old_re = _old_assigned_secret()
    atoms = [
        "token", "TOKEN", "secret", "Password", "api_key", "API-KEY", "pwd", "auth_token",
        "_count", "tokens", "_ms", "a", "Z", "9", "_", ".", "-", "[", "]", ":", "=", '"', "'",
        "\\", " ", ",", ";", "x" * 70, "q" * 300, "$X", "true", "abcd1234",
    ]
    rng = random.Random(8786)
    for _ in range(2000):
        text = "".join(rng.choice(atoms) for _ in range(rng.randint(1, 30)))
        old = [(m.end(), m.group(2)) for m in old_re.finditer(text)]
        new = [(m.end(), m.group(2)) for m in secret_redactor._find_assignments(text)]
        assert new == old, repr(text)


# ── SEC-SKILL-P16A-022: .env.example anahtar adları dört kopyaya karşı ────────────────────

_ENV_EXAMPLE = _ROOT / "scripts" / "backend" / ".env.example"
_SED_RULES = _ROOT / "emergency-logs" / "rules" / "redact.sed"
# Testin KENDİ sır işaretleri — kopyaların listesinden türetilmez (aksi halde eksik sözcük
# hem listeden hem testten düşer). `.env.example`daki adı bu parçalardan birini taşıyorsa
# değeri maskelenmek ZORUNDA.
_SECRET_MARKERS = (
    "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PSSWRD", "ENCRYPTION_KEY", "_HASH",
    "API_KEY", "ACCESS_KEY", "PRIVATE_KEY", "SIGNING_KEY", "PASSPHRASE", "CREDENTIAL",
)
# Adı sır işareti taşısa da değeri sır olmayan sayaç/ayar adları.
_NOT_SECRET_NAMES = re.compile(r"(?:TOKENS|_COUNT|_LEN|_SIZE|_BYTES|_MS|_TTL|_SECONDS|_MINUTES|_ENABLED)$")
_FAKE_VALUE = "Zq7fakeValue12345"
_NODE_RUNNER = (
    "import {readFileSync} from 'node:fs';"
    "const m = await import(process.argv[1]);"
    "const f = m.redact ?? ((t) => m.DEFAULT_REDACTOR.redact(t)[0]);"
    "const out = readFileSync(0, 'utf8').split('\\n').map((l) => f(l));"
    "process.stdout.write(out.join('\\n'));"
)


def _env_example_secret_names() -> list[str]:
    names: set[str] = set()
    for line in _ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^#?\s*([A-Z][A-Z0-9_]*)\s*=", line)
        if not m:
            continue
        name = m.group(1)
        if any(k in name for k in _SECRET_MARKERS) and not _NOT_SECRET_NAMES.search(name):
            names.add(name)
    return sorted(names)


def _leaked(copy: str, lines: list[str]) -> list[str]:
    """`NAME=<sahte>` satırlarını verilen kopyadan geçirir; değeri sızan adları döndürür."""
    import shutil
    import subprocess

    text = "\n".join(lines)
    if copy == "python":
        from backend.security.secret_redactor import redact

        out = redact(text)
    elif copy == "sed":
        out = subprocess.run(
            ["sed", "-E", "-f", str(_SED_RULES)], input=text, capture_output=True, text=True, check=True,
        ).stdout
    else:
        node = shutil.which("node")
        if node is None:
            pytest.skip("node yok")
        path = {"bridge": _BRIDGE_REDACTOR, "cc_admin": _CC_ADMIN_REDACTOR}[copy]
        out = subprocess.run(
            [node, "--input-type=module", "-e", _NODE_RUNNER, path.as_uri()],
            input=text, capture_output=True, text=True, check=True,
        ).stdout
    return [ln.split("=", 1)[0] for ln in out.splitlines() if _FAKE_VALUE in ln]


def test_env_example_secret_names_cover_new_keys() -> None:
    names = _env_example_secret_names()
    for required in ("SYSTEM_PSSWRD", "BACKUP_ENCRYPTION_KEY", "REMOTE_PASSWORD_HASH"):
        assert required in names, f".env.example'da {required} bulunamadı — test kapsamı daraldı"


@pytest.mark.parametrize("copy", ["python", "bridge", "cc_admin", "sed"])
def test_env_example_secret_names_masked_by_every_copy(copy: str) -> None:
    """Her `.env.example` sır adı, dört kopyanın HER BİRİNDE değeri maskelemeli."""
    names = _env_example_secret_names()
    lines = [f"{n}={_FAKE_VALUE}" for n in names]
    leaked = _leaked(copy, lines)
    assert not leaked, f"{copy} kopyası şu adların değerini maskelemiyor: {leaked}"


@pytest.mark.parametrize("copy", ["python", "bridge", "cc_admin", "sed"])
def test_system_psswrd_line_masked(copy: str) -> None:
    assert _leaked(copy, [f"SYSTEM_PSSWRD={_FAKE_VALUE}", f'"BACKUP_ENCRYPTION_KEY": "{_FAKE_VALUE}"']) == []
