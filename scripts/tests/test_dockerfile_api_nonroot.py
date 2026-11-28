"""API imajı root olmayan kullanıcıyla çalışır (Sonar docker:S6471, SONAR-DOCKER-NONROOT-1).

Sözleşme: Dockerfile.api'nin son `USER`'ı root değil ve UID/GID'si Bridge'in `claude`
kullanıcısıyla aynı (iki kap aynı ./data hacmini paylaşır); kaynak kod root'a ait kalır;
host bind-mount'larını ortak gruba yazılabilir yapan Bridge'in root başlangıcıdır ve API
entrypoint'i yazılamayan hacimde fail-fast eder. Uçtan uca deneme (imaj kurulur, API
ayağa kalkar, veri dizinine yazar) elle yapılır — CI'da Docker yok.
"""
from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent
_API = (_REPO / "Dockerfile.api").read_text(encoding="utf-8")
_BRIDGE = (_REPO / "Dockerfile.bridge").read_text(encoding="utf-8")
_API_ENTRY = (_REPO / "docker" / "entrypoint-api.sh").read_text(encoding="utf-8")
_BRIDGE_ENTRY = (_REPO / "docker" / "entrypoint-bridge.sh").read_text(encoding="utf-8")

_USERADD = re.compile(r"useradd -u (\d+) -g (\d+)[^\n]*?(\w+)\s*$", re.MULTILINE)


def _instructions(dockerfile: str) -> list[str]:
    return [line.strip() for line in dockerfile.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _ids(dockerfile: str) -> tuple[str, str]:
    match = _USERADD.search(dockerfile)
    assert match, "useradd -u <uid> -g <gid> satırı yok"
    return match.group(1), match.group(2)


def test_api_image_final_user_is_not_root():
    users = [line.split(None, 1)[1] for line in _instructions(_API) if line.startswith("USER ")]
    assert users, "Dockerfile.api USER tanımlamıyor — kap root çalışır (S6471)"
    assert users[-1].split(":")[0] not in {"root", "0"}


def test_api_user_shares_bridge_uid_and_gid():
    api_uid, api_gid = _ids(_API)
    assert api_uid != "0"
    assert (api_uid, api_gid) == _ids(_BRIDGE)


def test_api_source_is_not_owned_by_runtime_user():
    copies = [line for line in _instructions(_API) if line.startswith("COPY . .")]
    assert copies and all("--chown" not in line for line in copies)
    assert "chown -R agent:agent data outputs reports" in _API


def test_bridge_prelude_makes_shared_mounts_group_writable():
    for shared in ("/app/data", "/app/outputs/logs", "/app/reports"):
        assert shared in _BRIDGE_ENTRY
    assert 'chgrp -R claude "$shared"' in _BRIDGE_ENTRY
    assert 'chmod -R g+rwX "$shared"' in _BRIDGE_ENTRY
    prelude_end = _BRIDGE_ENTRY.index("exec gosu")
    assert _BRIDGE_ENTRY.index('chgrp -R claude "$shared"') < prelude_end


def test_api_entrypoint_fails_fast_on_unwritable_mounts():
    check = _API_ENTRY.index("Yazma izinleri kontrol")
    assert check < _API_ENTRY.index('CTX_FILE="/app/data/active_context.json"')
    assert 'touch "$dir/.writetest"' in _API_ENTRY
    assert "exit 1" in _API_ENTRY[check:_API_ENTRY.index("active_context.json başlat")]
