"""
systemd birimleri ↔ şablon eşitliği (OPS-SYSTEMD-UNIT-DRIFT-1).

Repodaki işlenmiş `systemd/*.service` dosyaları `install.sh`in `render_template`ı ile şablondan
üretilir; elle ya da eski bir işlemeden kalan bir fark (örn. Bridge'de eksik `EnvironmentFile=`)
sessizce canlıya taşınır. Bu testler sapmayı ve 8010'un yerel ağa açılmasını yakalar.
"""

import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).parents[2]
_SYSTEMD_DIR = _REPO_ROOT / "systemd"
_INSTALL_SH = _REPO_ROOT / "install.sh"

# İşlenmiş birimlerin üretildiği sabit değerler (repodaki .service dosyalarındakiyle aynı).
_RENDER_VALUES = {
    "CURRENT_USER": "owner",
    "ROOT_DIR": "/home/user/projects/workspace/99-root",
    "NODE_PATH": "/usr/bin/node",
    "API_PORT": "8010",
    "BRIDGE_PORT": "8013",
}

_UNITS = ["personal-agent", "personal-agent-bridge"]


def _render(template: Path, out: Path) -> str:
    env_assign = " ".join(f'{k}="{v}"' for k, v in _RENDER_VALUES.items())
    script = f"""
set -euo pipefail
export ROOT_DIR="{_REPO_ROOT}"
export INSTALL_LANG=en
source "{_INSTALL_SH}"
{env_assign}
render_template "{template}" "{out}"
"""
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", script], capture_output=True, text=True,
    )
    assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"
    return out.read_text()


@pytest.mark.parametrize("unit", _UNITS)
def test_rendered_unit_matches_template(unit, tmp_path):
    rendered = _render(_SYSTEMD_DIR / f"{unit}.service.template", tmp_path / f"{unit}.service")
    committed = (_SYSTEMD_DIR / f"{unit}.service").read_text()
    assert committed == rendered, (
        f"systemd/{unit}.service şablondan sapmış — `render_template` ile yeniden üretin"
    )


@pytest.mark.parametrize("unit", _UNITS)
def test_no_placeholder_left_in_committed_unit(unit):
    assert "{{" not in (_SYSTEMD_DIR / f"{unit}.service").read_text()


@pytest.mark.parametrize("suffix", [".service.template", ".service"])
def test_api_unit_binds_loopback_only(suffix):
    text = (_SYSTEMD_DIR / f"personal-agent{suffix}").read_text()
    assert "0.0.0.0" not in text
    assert "--host 127.0.0.1" in text


@pytest.mark.parametrize("suffix", [".service.template", ".service"])
def test_bridge_unit_loads_env_file(suffix):
    text = (_SYSTEMD_DIR / f"personal-agent-bridge{suffix}").read_text()
    assert "EnvironmentFile=" in text


def test_private_tmp_side_effects_handled():
    api = (_SYSTEMD_DIR / "personal-agent.service.template").read_text()
    bridge = (_SYSTEMD_DIR / "personal-agent-bridge.service.template").read_text()
    # PrivateTmp host /tmp'yi gizler → X11 soketi içeri bağlanmalı
    assert "PrivateTmp=yes" in api
    assert "BindPaths=-/tmp/.X11-unix" in api
    # Bridge CLI'sinin /tmp çıktısı API'den görünsün
    assert "JoinsNamespaceOf=personal-agent-bridge.service" in api
    assert "JoinsNamespaceOf=personal-agent.service" in bridge
