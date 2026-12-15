"""Kurulum sahibinin hesabından, yönetim kapısını açmadan hizmeti denetle."""
import http.client
import json
from pathlib import Path
import stat
import subprocess
import sys


def closed(status, data):
    return (status == 503 and isinstance(data, dict)
            and data.get("error") == "service_disabled" and data.get("hard") is False)


def idle(pid, members, workers):
    return pid.isdigit() and int(pid) > 0 and members == [pid] and not workers


def ready(pid, old_pid, command, socket_ok):
    return (pid != old_pid and socket_ok
            and "/opt/cc-admin-managed/src/server.mjs --managed-only" in command)


def systemctl(*args):
    return subprocess.check_output(["/usr/bin/systemctl", "--no-pager", *args],
                                   timeout=4, text=True).strip()


def socket_ready():
    path = Path("/run/cc-admin-codex.sock")
    info = path.lstat()
    return (stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o660
            and info.st_uid == 0 and path.group() == "ccadmin"
            and systemctl("is-active", "cc-admin-codex.socket") == "active")


def check(old_pid=None):
    conn = http.client.HTTPConnection("127.0.0.1", 8014, timeout=3)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        if not closed(response.status, json.loads(response.read(8192))):
            raise SystemExit("Normal kapalı kapı doğrulanamadı. İşlem durdu.")
    finally:
        conn.close()
    # Kapalı kapıda /health süren iş sayısını göstermez.
    raw = systemctl("show", "cc-admin.service", "-p", "MainPID,ActiveState,ControlGroup,ExecStart")
    props = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
    group = "/system.slice/cc-admin.service"
    if props["ActiveState"] != "active" or props["ControlGroup"] != group:
        raise SystemExit("Yönetim servisi doğrulanamadı.")
    pid = props["MainPID"]
    members = Path("/sys/fs/cgroup" + group + "/cgroup.procs").read_text().split()
    workers = systemctl("list-units", "--state=active,activating,deactivating",
                        "--plain", "--no-legend", "cc-admin-codex@*.service")
    if not idle(pid, members, workers):
        raise SystemExit("Yönetim işi sürüyor veya süreçler doğrulanamadı.")
    if old_pid is not None and not ready(pid, old_pid, props["ExecStart"], socket_ready()):
        raise SystemExit("Yeni yönetim servisi veya soketi doğrulanamadı.")


if __name__ == "__main__":
    try:
        check(*sys.argv[1:])
    except (KeyError, OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError):
        raise SystemExit("Yönetim durumu okunamadı. İşlem durdu.") from None
