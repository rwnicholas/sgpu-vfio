"""Safe transactional installer, bundle generator, mode switcher, and uninstaller."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .generators.bootloader import BootloaderPatch, patch_bootloader_content, recommended_kernel_params
from .generators.hooks import (
    render_hook_dispatcher,
    render_kvm_conf,
    render_recovery_script,
    render_revert_hook,
    render_start_hook,
)
from .generators.vbios import render_vbios_dump_script
from .generators.vm_xml import generate_vm_xml, switch_xml_mode
from .models import BootloaderType, HookConfig, SystemReport, VMConfig


@dataclass
class PlannedFile:
    target: Path  # logical path on system, e.g. /etc/libvirt/hooks/qemu
    content: str
    executable: bool = False
    description: str = ""


@dataclass
class InstallPlan:
    vm_name: str
    mode: str
    files: list[PlannedFile] = field(default_factory=list)
    bootloader_patch: Optional[BootloaderPatch] = None
    commands: list[tuple[str, list[str]]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _hook_paths(vm_name: str) -> dict[str, Path]:
    base = Path("/etc/libvirt/hooks")
    vm_dir = base / "qemu.d" / vm_name
    return {
        "dispatcher": base / "qemu",
        "kvm_conf": vm_dir / "kvm.conf",
        "start_hook": vm_dir / "prepare" / "begin" / "start.sh",
        "revert_hook": vm_dir / "release" / "end" / "revert.sh",
        "recover_bin": Path("/usr/local/sbin/sgpu-vfio-recover"),
        "vbios_script": Path(f"/var/lib/sgpu-vfio/{vm_name}/dump-vbios.sh"),
        "vm_xml": Path(f"/var/lib/sgpu-vfio/{vm_name}/domain-{vm_name}.xml"),
        "vm_xml_passthrough": Path(f"/var/lib/sgpu-vfio/{vm_name}/domain-{vm_name}-passthrough.xml"),
        "vm_xml_setup": Path(f"/var/lib/sgpu-vfio/{vm_name}/domain-{vm_name}-setup.xml"),
        "manifest": Path(f"/var/lib/sgpu-vfio/{vm_name}/manifest.json"),
    }


def build_install_plan(
    report: SystemReport,
    hook_cfg: HookConfig,
    vm_cfg: VMConfig,
    *,
    update_bootloader: bool = False,
    disable_efifb: bool = False,
    install_swtpm: bool = False,
    enable_sshd: bool = False,
    create_disk: bool = True,
    define_vm: bool = True,
    enable_libvirt_net: bool = True,
    add_user_to_libvirt: bool = True,
) -> InstallPlan:
    """Build a complete, auditable installation plan without modifying the system."""
    paths = _hook_paths(vm_cfg.name)
    plan = InstallPlan(vm_name=vm_cfg.name, mode=vm_cfg.mode)

    conf_path_str = str(paths["kvm_conf"])
    hooks_active = vm_cfg.mode == "passthrough"

    plan.files.append(
        PlannedFile(
            target=paths["dispatcher"],
            content=render_hook_dispatcher(),
            executable=True,
            description="Libvirt QEMU hook dispatcher",
        )
    )
    plan.files.append(
        PlannedFile(
            target=paths["kvm_conf"],
            content=render_kvm_conf(hook_cfg),
            executable=False,
            description="Per-VM single-GPU passthrough configuration",
        )
    )
    plan.files.append(
        PlannedFile(
            target=paths["start_hook"],
            content=render_start_hook(hook_cfg, conf_path_str),
            executable=hooks_active,
            description=f"GPU detach hook ({'ACTIVE' if hooks_active else 'INACTIVE until passthrough mode'})",
        )
    )
    plan.files.append(
        PlannedFile(
            target=paths["revert_hook"],
            content=render_revert_hook(hook_cfg, conf_path_str),
            executable=hooks_active,
            description=f"GPU reattach hook ({'ACTIVE' if hooks_active else 'INACTIVE until passthrough mode'})",
        )
    )
    plan.files.append(
        PlannedFile(
            target=paths["recover_bin"],
            content=render_recovery_script(hook_cfg, conf_path_str),
            executable=True,
            description="Emergency SSH/TTY display recovery helper",
        )
    )
    plan.files.append(
        PlannedFile(
            target=paths["vbios_script"],
            content=render_vbios_dump_script(
                vm_cfg.gpu, f"/var/lib/sgpu-vfio/{vm_cfg.name}/gpu-vbios.rom"
            ),
            executable=True,
            description="Optional VBIOS ROM dump script",
        )
    )

    # Render both setup and passthrough XML variants for effortless mode switching
    setup_cfg = VMConfig(**{**vm_cfg.__dict__, "mode": "setup"})
    pass_cfg = VMConfig(**{**vm_cfg.__dict__, "mode": "passthrough"})
    setup_xml = generate_vm_xml(setup_cfg)
    pass_xml = generate_vm_xml(pass_cfg)
    active_xml = pass_xml if vm_cfg.mode == "passthrough" else setup_xml

    plan.files.append(
        PlannedFile(
            target=paths["vm_xml_setup"],
            content=setup_xml,
            executable=False,
            description="Libvirt VM definition (setup mode with SPICE display)",
        )
    )
    plan.files.append(
        PlannedFile(
            target=paths["vm_xml_passthrough"],
            content=pass_xml,
            executable=False,
            description="Libvirt VM definition (single-GPU passthrough mode)",
        )
    )
    plan.files.append(
        PlannedFile(
            target=paths["vm_xml"],
            content=active_xml,
            executable=False,
            description=f"Active libvirt VM definition ({vm_cfg.mode} mode)",
        )
    )

    manifest_data = {
        "vm_name": vm_cfg.name,
        "mode": vm_cfg.mode,
        "gpu_video": vm_cfg.gpu.video.address,
        "gpu_audio": vm_cfg.gpu.audio.address if vm_cfg.gpu.audio else None,
        "gpu_vendor": vm_cfg.gpu.vendor.value,
        "display_manager": hook_cfg.display_manager,
        "usb_controllers": [c.address for c in vm_cfg.usb_controllers],
        "usb_devices": [u.id_pair for u in vm_cfg.usb_devices],
        "disk_path": vm_cfg.disk_path,
        "disk_size_gib": vm_cfg.disk_size_gib,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    plan.files.append(
        PlannedFile(
            target=paths["manifest"],
            content=json.dumps(manifest_data, indent=2) + "\n",
            executable=False,
            description="sgpu-vfio metadata manifest",
        )
    )

    # Ordered batched privileged commands (all executed under one single root elevation)
    if install_swtpm and not report.swtpm_installed:
        plan.commands.append(
            (
                "Install swtpm (TPM 2.0 emulator for Windows 11)",
                ["pacman", "-S", "--noconfirm", "--needed", "swtpm"],
            )
        )

    if enable_sshd and not report.sshd_active:
        plan.commands.append(
            (
                "Enable and start sshd for remote emergency recovery",
                ["systemctl", "enable", "--now", "sshd"],
            )
        )

    # Optional bootloader patch
    if update_bootloader and report.bootloader != BootloaderType.UNKNOWN and report.bootloader_config_path:
        cfg_path = Path(report.bootloader_config_path)
        if cfg_path.is_file():
            content = cfg_path.read_text(encoding="utf-8", errors="replace")
            params = recommended_kernel_params(report.cpu_vendor, disable_efifb=disable_efifb)
            patch = patch_bootloader_content(report.bootloader, str(cfg_path), content, params)
            plan.bootloader_patch = patch
            if patch.changed and patch.apply_command:
                plan.commands.append(
                    ("Regenerate bootloader entries", patch.apply_command)
                )

    # System setup commands
    if add_user_to_libvirt and report.user_name and "libvirt" not in report.user_groups:
        plan.commands.append(
            (
                f"Add user `{report.user_name}` to libvirt and kvm groups",
                ["usermod", "-aG", "libvirt,kvm", report.user_name],
            )
        )

    if enable_libvirt_net and not report.libvirt_default_net_active:
        plan.commands.append(
            ("Start libvirt default NAT network", ["virsh", "--connect", "qemu:///system", "net-start", "default"])
        )
    if enable_libvirt_net and not report.libvirt_default_net_autostart:
        plan.commands.append(
            ("Enable autostart on libvirt default network", ["virsh", "--connect", "qemu:///system", "net-autostart", "default"])
        )

    if create_disk and not Path(vm_cfg.disk_path).exists():
        plan.commands.append(
            (
                f"Create {vm_cfg.disk_size_gib} GiB qcow2 VM disk image",
                ["qemu-img", "create", "-f", "qcow2", vm_cfg.disk_path, f"{vm_cfg.disk_size_gib}G"],
            )
        )

    if define_vm:
        plan.commands.append(
            (
                f"Define libvirt VM `{vm_cfg.name}` ({vm_cfg.mode} mode)",
                ["virsh", "--connect", "qemu:///system", "define", str(paths["vm_xml"])],
            )
        )

    if vm_cfg.mode == "setup":
        plan.notes.append(
            "Hooks are installed non-executable while in `setup` mode so you can install the guest OS "
            "via virt-manager/SPICE without stopping your Linux desktop."
        )
        plan.notes.append(
            f"Once the guest OS & GPU drivers are installed, switch to passthrough mode with:\n"
            f"  sudo sgpu-vfio switch-mode --vm {vm_cfg.name} --mode passthrough"
        )
    else:
        plan.notes.append(
            "Hooks are ACTIVE. Starting this VM will stop your display manager and hand your GPU to the VM."
        )

    return plan


def write_bundle(plan: InstallPlan, out_dir: Path) -> list[Path]:
    """Write all planned files into a local staging/review directory (no root required)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for pf in plan.files:
        rel = pf.target.relative_to("/")
        dest = out_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(pf.content, encoding="utf-8")
        mode = 0o755 if pf.executable else 0o644
        os.chmod(dest, mode)
        written.append(dest)

    if plan.bootloader_patch and plan.bootloader_patch.changed:
        diff_file = out_dir / "bootloader.patch.diff"
        diff_file.write_text(plan.bootloader_patch.unified_diff, encoding="utf-8")
        written.append(diff_file)

    commands_file = out_dir / "commands.sh"
    cmd_lines = ["#!/usr/bin/env bash", "# Reference commands that `sudo sgpu-vfio apply` executes:", ""]
    for desc, cmd in plan.commands:
        cmd_lines.append(f"# {desc}")
        cmd_lines.append(" ".join(cmd))
        cmd_lines.append("")
    commands_file.write_text("\n".join(cmd_lines), encoding="utf-8")
    os.chmod(commands_file, 0o755)
    written.append(commands_file)
    return written


def apply_plan(
    plan: InstallPlan,
    *,
    dry_run: bool = False,
    root: Path = Path("/"),
    run_commands: bool = True,
) -> list[str]:
    """Apply an InstallPlan to `root` (default `/`), backing up overwritten files."""
    actions: list[str] = []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_root = root / "var/lib/sgpu-vfio/backups" / f"{plan.vm_name}-{stamp}"

    for pf in plan.files:
        dest = root / pf.target.relative_to("/")
        perm_str = "0755" if pf.executable else "0644"
        if dry_run:
            actions.append(f"[DRY-RUN] Write {dest} ({perm_str}) — {pf.description}")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            bdest = backup_root / pf.target.relative_to("/")
            bdest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, bdest)
            actions.append(f"Backed up {dest} -> {bdest}")
        dest.write_text(pf.content, encoding="utf-8")
        os.chmod(dest, 0o755 if pf.executable else 0o644)
        actions.append(f"Wrote {dest} ({perm_str})")

    if plan.bootloader_patch and plan.bootloader_patch.changed:
        bl_dest = root / Path(plan.bootloader_patch.config_path).relative_to("/")
        if dry_run:
            actions.append(
                f"[DRY-RUN] Patch bootloader config {bl_dest} (+{', '.join(plan.bootloader_patch.added_params)})"
            )
        else:
            if bl_dest.exists():
                bdest = backup_root / Path(plan.bootloader_patch.config_path).relative_to("/")
                bdest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bl_dest, bdest)
                actions.append(f"Backed up {bl_dest} -> {bdest}")
            bl_dest.parent.mkdir(parents=True, exist_ok=True)
            bl_dest.write_text(plan.bootloader_patch.updated_content, encoding="utf-8")
            actions.append(f"Patched bootloader config {bl_dest}")

    for desc, cmd in plan.commands:
        if dry_run or not run_commands:
            actions.append(f"[DRY-RUN] Run: {' '.join(cmd)}  # {desc}")
            continue
        # Ensure disk directory exists before qemu-img create
        if cmd and cmd[0] == "qemu-img":
            Path(cmd[-2]).parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Command failed ({desc}): {' '.join(cmd)}\n"
                f"stdout: {proc.stdout.strip()}\nstderr: {proc.stderr.strip()}"
            )
        actions.append(f"Executed: {' '.join(cmd)}")

    return actions


def set_vm_hooks_enabled(vm_name: str, enabled: bool, root: Path = Path("/")) -> list[str]:
    """Toggle executable bit on start.sh and revert.sh for a VM."""
    paths = _hook_paths(vm_name)
    changed: list[str] = []
    for key in ("start_hook", "revert_hook"):
        target = root / paths[key].relative_to("/")
        if not target.exists():
            raise FileNotFoundError(f"Hook script not found: {target}")
        current_mode = target.stat().st_mode
        if enabled:
            new_mode = current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        else:
            new_mode = current_mode & ~(stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.chmod(target, new_mode)
        changed.append(f"{'Enabled' if enabled else 'Disabled'} {target}")
    return changed


def switch_vm_mode_live(
    vm_name: str,
    target_mode: str,
    vm_cfg: VMConfig,
    *,
    debug_vnc: bool = False,
    vnc_listen: str = "127.0.0.1",
    vnc_password: str | None = None,
    dry_run: bool = False,
    root: Path = Path("/"),
) -> list[str]:
    """Switch an existing VM between `setup` (SPICE window) and `passthrough` (single-GPU)."""
    if target_mode not in {"setup", "passthrough"}:
        raise ValueError("target_mode must be 'setup' or 'passthrough'")

    actions: list[str] = []
    paths = _hook_paths(vm_name)
    hooks_enabled = target_mode == "passthrough"

    if dry_run:
        actions.append(f"[DRY-RUN] Dump current libvirt XML for `{vm_name}`")
        actions.append(f"[DRY-RUN] Transform XML to `{target_mode}` mode (debug_vnc={debug_vnc}) and redefine via virsh")
        actions.append(
            f"[DRY-RUN] {'Enable' if hooks_enabled else 'Disable'} hooks under /etc/libvirt/hooks/qemu.d/{vm_name}/"
        )
        return actions

    proc = subprocess.run(
        ["virsh", "--connect", "qemu:///system", "dumpxml", vm_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Could not dump XML for VM `{vm_name}`: {proc.stderr.strip()}")

    new_xml = switch_xml_mode(
        proc.stdout,
        target_mode,
        vm_cfg,
        debug_vnc=debug_vnc,
        vnc_listen=vnc_listen,
        vnc_password=vnc_password,
    )
    xml_out = root / paths["vm_xml"].relative_to("/")
    xml_out.parent.mkdir(parents=True, exist_ok=True)
    xml_out.write_text(new_xml, encoding="utf-8")
    actions.append(f"Wrote updated XML to {xml_out}")

    def_proc = subprocess.run(
        ["virsh", "--connect", "qemu:///system", "define", str(xml_out)],
        capture_output=True,
        text=True,
        check=False,
    )
    if def_proc.returncode != 0:
        raise RuntimeError(f"Failed to redefine VM `{vm_name}`: {def_proc.stderr.strip()}")
    actions.append(f"Redefined VM `{vm_name}` in `{target_mode}` mode")

    actions.extend(set_vm_hooks_enabled(vm_name, hooks_enabled, root=root))

    manifest_path = root / paths["manifest"].relative_to("/")
    if manifest_path.is_file():
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["mode"] = target_mode
        manifest_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    return actions


def update_vm_hooks_live(
    vm_name: str,
    hook_cfg: HookConfig,
    *,
    update_kvm_conf: bool = False,
    dry_run: bool = False,
    root: Path = Path("/"),
) -> list[str]:
    """Refresh hook scripts (`qemu`, `start.sh`, `revert.sh`, `sgpu-vfio-recover`) preserving active state."""
    paths = _hook_paths(vm_name)
    conf_path_str = str(paths["kvm_conf"])

    start_target = root / paths["start_hook"].relative_to("/")
    revert_target = root / paths["revert_hook"].relative_to("/")
    start_was_exec = start_target.exists() and os.access(start_target, os.X_OK)
    revert_was_exec = revert_target.exists() and os.access(revert_target, os.X_OK)

    updates = [
        (paths["dispatcher"], render_hook_dispatcher(), True),
        (paths["start_hook"], render_start_hook(hook_cfg, conf_path_str), start_was_exec),
        (paths["revert_hook"], render_revert_hook(hook_cfg, conf_path_str), revert_was_exec),
        (paths["recover_bin"], render_recovery_script(hook_cfg, conf_path_str), True),
    ]
    if update_kvm_conf:
        updates.insert(1, (paths["kvm_conf"], render_kvm_conf(hook_cfg), False))

    actions: list[str] = []
    for logical, content, is_exec in updates:
        dest = root / logical.relative_to("/")
        perm = "0755" if is_exec else "0644"
        if dry_run:
            actions.append(f"[DRY-RUN] Update {dest} ({perm})")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        os.chmod(dest, 0o755 if is_exec else 0o644)
        actions.append(f"Updated {dest} ({perm})")
    return actions


def uninstall_vm_hooks(
    vm_name: str, *, dry_run: bool = False, root: Path = Path("/")
) -> list[str]:
    """Remove per-VM hooks and metadata cleanly (never deletes VM disk images)."""
    actions: list[str] = []
    vm_hook_dir = root / "etc/libvirt/hooks/qemu.d" / vm_name
    vm_meta_dir = root / "var/lib/sgpu-vfio" / vm_name

    for d in (vm_hook_dir, vm_meta_dir):
        if d.exists():
            if dry_run:
                actions.append(f"[DRY-RUN] Remove directory {d}")
            else:
                shutil.rmtree(d)
                actions.append(f"Removed directory {d}")
        else:
            actions.append(f"Not present (skipped): {d}")

    return actions
