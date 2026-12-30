"""VM status, safe launch, log inspection, and emergency recovery helpers."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


def get_vm_state(vm_name: str) -> str:
    proc = subprocess.run(
        ["virsh", "--readonly", "--connect", "qemu:///system", "domstate", vm_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return "not defined"
    return proc.stdout.strip()


def hooks_are_active(vm_name: str, root: Path = Path("/")) -> tuple[bool, bool, bool]:
    """Return (dispatcher_ok, start_exec, revert_exec)."""
    disp = root / "etc/libvirt/hooks/qemu"
    start = root / "etc/libvirt/hooks/qemu.d" / vm_name / "prepare/begin/start.sh"
    revert = root / "etc/libvirt/hooks/qemu.d" / vm_name / "release/end/revert.sh"
    return (
        disp.is_file() and os.access(disp, os.X_OK),
        start.is_file() and os.access(start, os.X_OK),
        revert.is_file() and os.access(revert, os.X_OK),
    )


def launch_vm(vm_name: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["virsh", "--connect", "qemu:///system", "start", vm_name],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def read_tail(path: Path, lines: int = 80) -> str:
    if not path.is_file():
        return f"(log file not found: {path})"
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except PermissionError:
        return f"(permission denied reading {path}; run with sudo)"
    return "\n".join(content[-lines:]) if content else "(empty)"


def run_recovery_script(
    script_path: Path = Path("/usr/local/sbin/sgpu-vfio-recover"),
    *,
    force_reboot: bool = False,
) -> int:
    if not script_path.is_file():
        raise FileNotFoundError(
            f"Recovery script {script_path} is not installed yet. Run `sudo sgpu-vfio apply` first."
        )
    cmd = [str(script_path)]
    if force_reboot:
        cmd.append("--force-reboot")
    proc = subprocess.run(cmd, check=False)
    return proc.returncode
