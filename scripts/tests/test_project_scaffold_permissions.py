"""Proje iskeleti dizin izinleri (Sonar S2612).

Önceki hâl: her yeni proje dizini (ve src/tests/outputs) `chmod 777` ile herkese yazılabilir
açılıyordu — gerekçe Docker'da API'nin root, Bridge'in UID 1001 olmasıydı. Sunucuda iki servis aynı
kullanıcıyla koştuğundan bu gereksizdi ve makinedeki her kullanıcı, ajanın sonradan çalıştıracağı
proje dizinine dosya bırakabiliyordu.
"""
from __future__ import annotations

import os
import stat
from unittest.mock import patch

from backend.features import project_scaffold
from backend.features.project_scaffold import _scaffold_project


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_scaffold_dirs_are_not_world_writable(tmp_path):
    project = tmp_path / "proje"
    _scaffold_project(project, "Proje", "açıklama", level="full", mds=[])
    for d in (project, project / "src", project / "tests", project / "outputs"):
        assert _mode(d) & 0o002 == 0, f"{d} herkese yazılabilir"


def test_root_api_hands_dirs_over_to_bridge_user(tmp_path):
    """API root koşuyorsa (Docker) dizin Bridge kullanıcısına devredilir; izin genişletilmez."""
    project = tmp_path / "proje"
    with (
        patch.object(project_scaffold.os, "geteuid", return_value=0),
        patch.object(project_scaffold.os, "chown") as chown,
        patch.object(project_scaffold.settings, "bridge_container_uid", 1001),
        patch.object(project_scaffold.settings, "bridge_container_gid", 1001),
    ):
        _scaffold_project(project, "Proje", "açıklama", level="minimal", mds=[])
    chown.assert_any_call(project, 1001, 1001)
    chown.assert_any_call(project / "outputs", 1001, 1001)
    assert _mode(project) & 0o002 == 0


def test_non_root_api_does_not_chown(tmp_path):
    with patch.object(project_scaffold.os, "chown") as chown:
        _scaffold_project(tmp_path / "proje", "Proje", "açıklama", level="minimal", mds=[])
    if os.geteuid() != 0:
        chown.assert_not_called()
