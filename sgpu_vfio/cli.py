"""Command-line interface and interactive wizard for sgpu-vfio."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from . import __version__
from .detect import collect_system_report
from .generators.bootloader import patch_bootloader_content, recommended_kernel_params
from .generators.hooks import default_unload_driver
from .generators.vbios import extract_vbios_live
from .installer import (
    apply_plan,
    build_install_plan,
    switch_vm_mode_live,
    uninstall_vm_hooks,
    update_vm_hooks_live,
    write_bundle,
)
from .models import BootloaderType, GpuCandidate, HookConfig, PciDevice, Severity, SystemReport, UsbDevice, VMConfig
from .preflight import run_preflight
from .runner import get_vm_state, hooks_are_active, launch_vm, read_tail, run_recovery_script
from .ui import UI


def _elevate_once(subcommand_args: list[str], ui: UI) -> int:
    """Re-invoke sgpu-vfio once under sudo so all privileged steps run in a single elevation."""
    sudo_bin = shutil.which("sudo")
    if not sudo_bin:
        ui.error("`sudo` not found; please re-run this command as root.")
        return 1
    script_path = Path(__file__).resolve().parent.parent / "sgpu-vfio"
    cmd = [sudo_bin, sys.executable, str(script_path), *subcommand_args]
    ui.info("Requesting single sudo elevation to execute all planned privileged steps in one batch...")
    proc = subprocess.run(cmd, check=False)
    return proc.returncode


def _select_gpu(report: SystemReport, gpu_addr: Optional[str]) -> GpuCandidate:
    if not report.gpus:
        raise RuntimeError("No GPU detected on this system.")
    if not gpu_addr:
        return report.gpus[0]
    norm = gpu_addr.lower()
    for g in report.gpus:
        if g.video.address == norm or g.video.slot == norm:
            return g
    avail = ", ".join(g.video.address for g in report.gpus)
    raise RuntimeError(f"GPU `{gpu_addr}` not found. Available GPUs: {avail}")


def _resolve_usb_selections(
    report: SystemReport,
    usb_ids: list[str],
    usb_ctrl_addrs: list[str],
) -> tuple[list[UsbDevice], list[PciDevice]]:
    selected_usb: list[UsbDevice] = []
    for pair in usb_ids:
        norm = pair.lower()
        match = next((u for u in report.usb_devices if u.id_pair == norm), None)
        if match:
            selected_usb.append(match)
        elif ":" in norm:
            vid, pid = norm.split(":", 1)
            selected_usb.append(
                UsbDevice(bus="000", device="000", vendor_id=vid, product_id=pid, description="Manual USB ID")
            )

    selected_ctrls: list[PciDevice] = []
    for addr in usb_ctrl_addrs:
        norm = addr.lower()
        match = next(
            (c.device for c in report.usb_controllers if c.device.address == norm or c.device.slot == norm),
            None,
        )
        if not match:
            avail = ", ".join(c.device.address for c in report.usb_controllers)
            raise RuntimeError(f"USB controller `{addr}` not found. Available: {avail}")
        selected_ctrls.append(match)

    return selected_usb, selected_ctrls


def _build_configs(
    report: SystemReport,
    *,
    vm_name: str,
    mode: str,
    gpu_addr: Optional[str],
    display_manager: Optional[str],
    vcpus: Optional[int],
    memory_gib: Optional[int],
    disk_path: Optional[str],
    disk_size_gib: int,
    os_iso: Optional[str],
    virtio_iso: Optional[str],
    secure_boot: bool,
    enable_tpm: Optional[bool],
    usb_ids: list[str],
    usb_ctrls: list[str],
    unload_driver: Optional[bool],
    stop_audio: bool,
    vbios_rom: Optional[str],
    revert_action: str = "rebind",
) -> tuple[HookConfig, VMConfig]:
    gpu = _select_gpu(report, gpu_addr)
    usb_devs, usb_ctrl_devs = _resolve_usb_selections(report, usb_ids, usb_ctrls)

    dm = display_manager if display_manager is not None else (report.display_manager or "")

    # Default vCPU allocation: leave 2 physical cores for host when host has >= 6 cores
    if vcpus is None:
        alloc_cores = max(2, report.cpu_cores - 2) if report.cpu_cores >= 6 else max(2, report.cpu_cores // 2)
        threads = max(1, report.cpu_threads_per_core)
        total_vcpus = alloc_cores * threads
    else:
        threads = max(1, report.cpu_threads_per_core)
        if vcpus % threads == 0 and vcpus >= threads:
            alloc_cores = vcpus // threads
            total_vcpus = vcpus
        else:
            alloc_cores = vcpus
            threads = 1
            total_vcpus = vcpus

    # Default memory: half of host RAM rounded up to nearest GiB (so 31 GiB usable -> 16 GiB), capped at 16 GiB
    if memory_gib is None:
        host_gib = max(4, report.ram_total_mib // 1024)
        mem_gib = min(16, max(4, (host_gib + 1) // 2))
    else:
        mem_gib = memory_gib

    ovmf_code = (
        (report.ovmf_code_secboot or report.ovmf_code or "/usr/share/edk2/x64/OVMF_CODE.secboot.4m.fd")
        if secure_boot
        else (report.ovmf_code or "/usr/share/edk2/x64/OVMF_CODE.4m.fd")
    )
    ovmf_vars = report.ovmf_vars or "/usr/share/edk2/x64/OVMF_VARS.4m.fd"
    tpm_enabled = report.swtpm_installed if enable_tpm is None else enable_tpm

    hook_cfg = HookConfig(
        vm_name=vm_name,
        gpu=gpu,
        display_manager=dm,
        extra_pci_devices=usb_ctrl_devs,
        unload_gpu_driver=default_unload_driver(gpu.vendor) if unload_driver is None else unload_driver,
        stop_audio_daemons=stop_audio,
        revert_action=revert_action,
    )
    vm_cfg = VMConfig(
        name=vm_name,
        gpu=gpu,
        mode=mode,
        vcpus=total_vcpus,
        cpu_cores=alloc_cores,
        cpu_threads=threads,
        memory_mib=mem_gib * 1024,
        disk_path=disk_path or f"/var/lib/libvirt/images/{vm_name}.qcow2",
        disk_size_gib=disk_size_gib,
        os_iso_path=os_iso,
        virtio_iso_path=virtio_iso,
        ovmf_code=ovmf_code,
        ovmf_vars_template=ovmf_vars,
        secure_boot=secure_boot,
        enable_tpm=tpm_enabled,
        vbios_rom_path=vbios_rom,
        usb_devices=usb_devs,
        usb_controllers=usb_ctrl_devs,
        cpu_vendor=report.cpu_vendor,
    )
    return hook_cfg, vm_cfg


def cmd_inspect(ui: UI, report: SystemReport) -> int:
    ui.banner("sgpu-vfio System Hardware & Passthrough Audit", f"v{__version__}")

    ui.kv_table(
        "Host Summary",
        [
            ("OS", f"{report.os_name} (kernel {report.kernel_release})"),
            ("CPU", f"{report.cpu_model} ({report.cpu_cores}C/{report.cpu_total_threads}T, {report.virtualization or 'NO VIRT'})"),
            ("RAM / Disk", f"{report.ram_total_mib // 1024} GiB RAM, {report.free_disk_gib:.1f} GiB free"),
            ("Bootloader", f"{report.bootloader.value} ({report.bootloader_config_path or 'not found'})"),
            ("Kernel Cmdline", report.kernel_cmdline),
            ("Display Manager", f"{report.display_manager or 'none'} (session: {report.session_type or 'unknown'})"),
            ("OVMF Firmware", report.ovmf_code or "NOT FOUND"),
            ("VTconsoles", ", ".join(f"{n} (bind={b})" for n, _, b in report.vtconsoles) or "none"),
            ("Framebuffers", ", ".join(report.framebuffers) or "none"),
            ("Libvirt VMs", ", ".join(report.existing_vms) or "(none)"),
        ],
    )

    gpu_rows = []
    for g in report.gpus:
        audio_s = f"{g.audio.slot} [{g.audio.id_pair}] grp {g.audio.iommu_group}" if g.audio else "none"
        gpu_rows.append(
            [
                g.video.address,
                g.vendor.value.upper(),
                g.video.description,
                f"grp {g.video.iommu_group}",
                g.video.driver or "-",
                g.video.reset_method or "?",
                audio_s,
                "YES" if g.is_iommu_clean else "NO",
            ]
        )
    ui.table(
        "Detected GPUs",
        ["PCI Addr", "Vendor", "Model", "IOMMU", "Driver", "Reset", "HDMI/DP Audio", "Clean Group"],
        gpu_rows or [["(none)", "-", "-", "-", "-", "-", "-", "-"]],
    )

    if report.usb_controllers:
        ctrl_rows = []
        for c in report.usb_controllers:
            devs = ", ".join(f"{u.id_pair} {u.description[:28]}" for u in c.attached_usb_devices) or "(empty)"
            ctrl_rows.append(
                [
                    c.device.address,
                    f"grp {c.device.iommu_group}",
                    "YES" if c.is_iommu_clean else "NO",
                    c.device.description[:42],
                    devs,
                ]
            )
        ui.table(
            "USB Host Controllers (PCI)",
            ["PCI Addr", "IOMMU", "Isolated", "Controller", "Attached USB Devices"],
            ctrl_rows,
        )

    if report.usb_devices:
        usb_rows = [
            [u.id_pair, f"Bus {u.bus} Dev {u.device}", u.host_pci or "-", u.description]
            for u in report.usb_devices
        ]
        ui.table("USB Devices (Individual Passthrough Candidates)", ["Vendor:Prod", "Bus/Dev", "Host PCI", "Description"], usb_rows)

    return 0


def cmd_doctor(ui: UI, report: SystemReport, gpu_addr: Optional[str]) -> int:
    ui.banner("sgpu-vfio Preflight Diagnostics", f"v{__version__}")
    gpu = _select_gpu(report, gpu_addr) if report.gpus else None
    results = run_preflight(report, gpu)
    ui.checks_table(results)

    fails = [r for r in results if r.severity == Severity.FAIL]
    warns = [r for r in results if r.severity == Severity.WARN]
    if fails:
        ui.error(f"{len(fails)} blocking issue(s), {len(warns)} warning(s). Resolve FAIL items before passthrough.")
        return 1
    if warns:
        ui.warn(f"0 blocking issues, {len(warns)} warning(s). Review warnings above before first launch.")
    else:
        ui.success("All preflight checks passed!")
    return 0


def cmd_bootloader(ui: UI, report: SystemReport, disable_efifb: bool) -> int:
    ui.banner("Bootloader Kernel Parameter Preview")
    if report.bootloader == BootloaderType.UNKNOWN or not report.bootloader_config_path:
        ui.error("Could not detect a supported bootloader (Limine, GRUB, or systemd-boot).")
        return 1
    cfg_path = Path(report.bootloader_config_path)
    if not cfg_path.is_file():
        ui.error(f"Bootloader config is not a single file: {cfg_path}")
        return 1

    params = recommended_kernel_params(report.cpu_vendor, disable_efifb=disable_efifb)
    content = cfg_path.read_text(encoding="utf-8", errors="replace")
    patch = patch_bootloader_content(report.bootloader, str(cfg_path), content, params)

    ui.info(f"Detected bootloader: {report.bootloader.value} ({cfg_path})")
    ui.info(f"Recommended parameters: {' '.join(params)}")
    if not patch.changed:
        ui.success("All recommended kernel parameters are already present!")
        return 0

    ui.code_block(patch.unified_diff, lexer="diff", title="Proposed Bootloader Diff")
    if patch.apply_command:
        ui.info(f"After writing, apply with: sudo {' '.join(patch.apply_command)}")
    ui.info("Or apply automatically via: sudo sgpu-vfio apply --update-bootloader ...")
    return 0


def _print_plan(ui: UI, plan) -> None:
    file_rows = [
        [str(pf.target), "0755 (exec)" if pf.executable else "0644", pf.description]
        for pf in plan.files
    ]
    ui.table(f"Planned Files for VM `{plan.vm_name}` ({plan.mode} mode)", ["Path", "Mode", "Purpose"], file_rows)

    if plan.bootloader_patch and plan.bootloader_patch.changed:
        ui.code_block(plan.bootloader_patch.unified_diff, lexer="diff", title="Bootloader Update")

    if plan.commands:
        cmd_rows = [[desc, " ".join(cmd)] for desc, cmd in plan.commands]
        ui.table("System Commands", ["Step", "Command"], cmd_rows)

    for note in plan.notes:
        ui.info(note)


def cmd_generate_or_apply(ui: UI, report: SystemReport, args: argparse.Namespace, is_apply: bool) -> int:
    effective_tpm = True if args.install_swtpm and args.tpm is None else args.tpm
    hook_cfg, vm_cfg = _build_configs(
        report,
        vm_name=args.vm,
        mode=args.mode,
        gpu_addr=args.gpu,
        display_manager=args.display_manager,
        vcpus=args.vcpus,
        memory_gib=args.memory_gib,
        disk_path=args.disk_path,
        disk_size_gib=args.disk_size_gib,
        os_iso=args.os_iso,
        virtio_iso=args.virtio_iso,
        secure_boot=args.secure_boot,
        enable_tpm=effective_tpm,
        usb_ids=args.usb or [],
        usb_ctrls=args.usb_controller or [],
        unload_driver=args.unload_driver,
        stop_audio=args.stop_audio,
        vbios_rom=args.vbios_rom,
    )

    plan = build_install_plan(
        report,
        hook_cfg,
        vm_cfg,
        update_bootloader=args.update_bootloader,
        disable_efifb=args.disable_efifb,
        install_swtpm=args.install_swtpm,
        enable_sshd=args.enable_sshd,
        create_disk=not args.no_create_disk,
        define_vm=not args.no_define_vm,
    )

    _print_plan(ui, plan)

    if not is_apply:
        out_dir = Path(args.out).resolve()
        written = write_bundle(plan, out_dir)
        ui.success(f"Generated {len(written)} file(s) in {out_dir}")
        ui.info("Review the generated hooks and XML, then install in one elevated batch with `./sgpu-vfio apply ...`.")
        return 0

    root = Path(args.root)
    if not args.dry_run and not args.yes:
        if not ui.confirm("Proceed with applying all planned changes in a single batch?", default=False):
            ui.warn("Aborted by user.")
            return 0

    if not args.dry_run and root == Path("/") and os.geteuid() != 0:
        if args.no_auto_elevate:
            ui.error("`apply` modifies /etc/libvirt/hooks and libvirt state; re-run as root or remove `--no-auto-elevate`.")
            return 1
        reexec_args = [a for a in sys.argv[1:] if a != "--no-auto-elevate"]
        if "--yes" not in reexec_args and "-y" not in reexec_args:
            reexec_args.append("--yes")
        return _elevate_once(reexec_args, ui)

    actions = apply_plan(
        plan,
        dry_run=args.dry_run,
        root=root,
        run_commands=(root == Path("/") and not args.dry_run),
    )
    for act in actions:
        ui.success(act)

    if not args.dry_run and plan.bootloader_patch and plan.bootloader_patch.changed:
        ui.warn("Bootloader parameters were updated — REBOOT before testing GPU passthrough!")
    return 0


def cmd_update_hooks(ui: UI, report: SystemReport, args: argparse.Namespace) -> int:
    root = Path(args.root)
    if not args.dry_run and root == Path("/") and os.geteuid() != 0:
        if args.no_auto_elevate:
            ui.error("`update-hooks` requires root privileges (`sudo`) or `--dry-run`.")
            return 1
        return _elevate_once(sys.argv[1:], ui)

    hook_cfg, _ = _build_configs(
        report,
        vm_name=args.vm,
        mode="passthrough",
        gpu_addr=args.gpu,
        display_manager=args.display_manager,
        vcpus=None,
        memory_gib=None,
        disk_path=None,
        disk_size_gib=100,
        os_iso=None,
        virtio_iso=None,
        secure_boot=False,
        enable_tpm=None,
        usb_ids=[],
        usb_ctrls=[],
        unload_driver=None,
        stop_audio=False,
        vbios_rom=None,
    )
    for act in update_vm_hooks_live(args.vm, hook_cfg, dry_run=args.dry_run, root=root):
        ui.success(act)
    return 0


def cmd_switch_mode(ui: UI, report: SystemReport, args: argparse.Namespace) -> int:
    if not args.dry_run and os.geteuid() != 0:
        if args.no_auto_elevate:
            ui.error("`switch-mode` requires root privileges (`sudo sgpu-vfio switch-mode ...`) or `--dry-run`.")
            return 1
        return _elevate_once(sys.argv[1:], ui)

    vbios_rom = args.vbios_rom
    if args.extract_vbios and not args.dry_run:
        gpu = _select_gpu(report, args.gpu)
        rom_out = Path(f"/var/lib/sgpu-vfio/{args.vm}/gpu-vbios.rom")
        ok, msg = extract_vbios_live(gpu.video.address, rom_out)
        if not ok:
            ui.error(msg)
            return 1
        ui.success(msg)
        vbios_rom = str(rom_out)

    hook_cfg, vm_cfg = _build_configs(
        report,
        vm_name=args.vm,
        mode=args.mode,
        gpu_addr=args.gpu,
        display_manager=None,
        vcpus=None,
        memory_gib=None,
        disk_path=None,
        disk_size_gib=100,
        os_iso=None,
        virtio_iso=None,
        secure_boot=False,
        enable_tpm=None,
        usb_ids=args.usb or [],
        usb_ctrls=args.usb_controller or [],
        unload_driver=None,
        stop_audio=False,
        vbios_rom=vbios_rom,
        revert_action=args.revert_action,
    )

    vnc_listen = "0.0.0.0" if args.vnc_lan else "127.0.0.1"
    actions = update_vm_hooks_live(
        args.vm,
        hook_cfg,
        update_kvm_conf=(args.revert_action != "rebind" or bool(args.usb_controller)),
        dry_run=args.dry_run,
    )
    actions.extend(
        switch_vm_mode_live(
            args.vm,
            args.mode,
            vm_cfg,
            debug_vnc=(args.debug_vnc or args.vnc_lan),
            vnc_listen=vnc_listen,
            vnc_password=args.vnc_password,
            dry_run=args.dry_run,
        )
    )
    for act in actions:
        ui.success(act)
    if args.debug_vnc or args.vnc_lan:
        if args.vnc_lan:
            ui.info("LAN VNC enabled on 0.0.0.0:5900. Connect directly from your phone/laptop to <this-pc-ip>:5900.")
        else:
            ui.info("Debug VNC enabled on 127.0.0.1:5900. Connect from another device via SSH tunnel:")
            ui.code_block(
                f"ssh -L 5900:127.0.0.1:5900 {report.user_name}@<this-pc-ip>   # then open vnc://127.0.0.1:5900",
                lexer="bash",
            )
    return 0


def cmd_status(ui: UI, report: SystemReport, vm_name: str) -> int:
    ui.banner(f"Single-GPU Passthrough Status: {vm_name}")
    state = get_vm_state(vm_name)
    disp_ok, start_exec, revert_exec = hooks_are_active(vm_name)
    ui.kv_table(
        "Live Status",
        [
            ("VM Name", vm_name),
            ("Libvirt State", state),
            ("Hook Dispatcher", "installed & executable" if disp_ok else "missing/not executable"),
            ("start.sh Hook", "ACTIVE (passthrough)" if start_exec else "inactive/missing (setup mode)"),
            ("revert.sh Hook", "ACTIVE (passthrough)" if revert_exec else "inactive/missing (setup mode)"),
            ("Display Manager", report.display_manager or "none"),
            ("SSH Recovery (sshd)", "active" if report.sshd_active else "INACTIVE"),
        ],
    )
    return 0


def cmd_launch(ui: UI, report: SystemReport, args: argparse.Namespace) -> int:
    ui.banner(f"Launch Single-GPU VM: {args.vm}")
    state = get_vm_state(args.vm)
    if state == "not defined":
        ui.error(f"VM `{args.vm}` is not defined in libvirt.")
        return 1
    if "running" in state.lower():
        ui.warn(f"VM `{args.vm}` is already running.")
        return 0

    disp_ok, start_exec, revert_exec = hooks_are_active(args.vm)
    if disp_ok and start_exec and revert_exec:
        ui.warn(
            f"Single-GPU hooks are ACTIVE. Starting `{args.vm}` will STOP `{report.display_manager or 'your display manager'}` "
            "and hand your monitor directly to the VM!"
        )
        if not report.sshd_active:
            ui.warn("sshd is INACTIVE. Consider enabling sshd first (`sudo systemctl enable --now sshd`) for safe remote recovery.")
    else:
        ui.info("Single-GPU hooks are currently INACTIVE (setup mode). Starting VM without stopping your desktop.")

    if not args.yes and not ui.confirm(f"Start VM `{args.vm}` now?", default=False):
        ui.warn("Launch cancelled.")
        return 0

    rc, out, err = launch_vm(args.vm)
    if rc != 0:
        ui.error(f"Failed to start `{args.vm}`: {err or out}")
        return rc
    ui.success(out or f"Started VM `{args.vm}`.")
    return 0


def cmd_logs(ui: UI, vm_name: Optional[str], lines: int) -> int:
    ui.section("Single-GPU Hook Log (/var/log/libvirt/single-gpu-vfio.log)")
    print(read_tail(Path("/var/log/libvirt/single-gpu-vfio.log"), lines=lines))
    if vm_name:
        ui.section(f"QEMU Domain Log (/var/log/libvirt/qemu/{vm_name}.log)")
        print(read_tail(Path(f"/var/log/libvirt/qemu/{vm_name}.log"), lines=lines))
    return 0


def cmd_wizard(ui: UI, report: SystemReport) -> int:
    ui.banner("sgpu-vfio Interactive Setup Wizard", "ArchWiki Single-GPU PCI Passthrough Automation")
    cmd_doctor(ui, report, None)

    if not report.gpus:
        ui.error("Cannot proceed without a detected GPU.")
        return 1

    gpu = report.gpus[0]
    if len(report.gpus) > 1:
        ui.section("Select GPU")
        for idx, g in enumerate(report.gpus):
            print(f"  [{idx}] {g.video.address} — {g.video.description} (group {g.video.iommu_group})")
        choice = int(ui.prompt("GPU index", "0"))
        gpu = report.gpus[choice]
    else:
        ui.info(f"Auto-selected GPU: {gpu.video.address} ({gpu.video.description})")

    vm_name = ui.prompt("VM name", "win11-gpu")
    mode = ui.prompt("Initial mode (`setup` to install OS in window first, or `passthrough`)", "setup")
    if mode not in {"setup", "passthrough"}:
        mode = "setup"

    default_cores = max(2, report.cpu_cores - 2) if report.cpu_cores >= 6 else max(2, report.cpu_cores // 2)
    default_vcpus = default_cores * max(1, report.cpu_threads_per_core)
    vcpus = int(ui.prompt("vCPUs to allocate", str(default_vcpus)))
    default_mem = min(16, max(4, (report.ram_total_mib // 1024) // 2))
    mem_gib = int(ui.prompt("RAM (GiB)", str(default_mem)))
    disk_gib = int(ui.prompt("Virtual disk size (GiB)", "100"))
    os_iso = ui.prompt("Path to Windows/Linux installer ISO (leave blank to attach later)", "") or None
    virtio_iso = ui.prompt("Path to virtio-win ISO (leave blank to attach later)", "") or None

    clean_usb_ctrls = [c for c in report.usb_controllers if c.is_iommu_clean]
    usb_ctrls: list[str] = []
    usb_ids: list[str] = []
    if clean_usb_ctrls:
        c = clean_usb_ctrls[0]
        attached = ", ".join(u.description for u in c.attached_usb_devices) or "none"
        ui.info(f"Found isolated USB 3.0 PCI controller: {c.device.address} (attached: {attached})")
        if ui.confirm(f"Pass through entire isolated USB controller {c.device.address}?", default=True):
            usb_ctrls.append(c.device.address)

    if not usb_ctrls and report.usb_devices:
        ui.section("Available USB Devices")
        for idx, u in enumerate(report.usb_devices):
            print(f"  [{idx}] {u.id_pair} — {u.description}")
        picks = ui.prompt("Comma-separated indices of USB devices (keyboard/mouse) to pass through", "")
        for tok in picks.split(","):
            tok = tok.strip()
            if tok.isdigit() and int(tok) < len(report.usb_devices):
                usb_ids.append(report.usb_devices[int(tok)].id_pair)

    secure_boot = ui.confirm("Enable UEFI Secure Boot (recommended for Windows 11)?", default=bool(report.ovmf_code_secboot))
    install_swtpm = False
    if not report.swtpm_installed:
        install_swtpm = ui.confirm("Install `swtpm` (TPM 2.0 emulator for Windows 11) in the batch?", default=True)
    enable_tpm = ui.confirm("Enable TPM 2.0 emulator in VM XML?", default=(report.swtpm_installed or install_swtpm))
    enable_sshd = False
    if not report.sshd_active:
        enable_sshd = ui.confirm("Enable `sshd` in the batch for safe remote recovery?", default=True)
    update_bl = ui.confirm(f"Include recommended IOMMU kernel params for {report.bootloader.value}?", default=True)

    hook_cfg, vm_cfg = _build_configs(
        report,
        vm_name=vm_name,
        mode=mode,
        gpu_addr=gpu.video.address,
        display_manager=report.display_manager,
        vcpus=vcpus,
        memory_gib=mem_gib,
        disk_path=None,
        disk_size_gib=disk_gib,
        os_iso=os_iso,
        virtio_iso=virtio_iso,
        secure_boot=secure_boot,
        enable_tpm=enable_tpm,
        usb_ids=usb_ids,
        usb_ctrls=usb_ctrls,
        unload_driver=None,
        stop_audio=False,
        vbios_rom=None,
    )

    plan = build_install_plan(
        report,
        hook_cfg,
        vm_cfg,
        update_bootloader=update_bl,
        install_swtpm=install_swtpm,
        enable_sshd=enable_sshd,
    )
    _print_plan(ui, plan)

    out_dir = Path(ui.prompt("Directory to export review bundle", f"./generated-{vm_name}")).resolve()
    written = write_bundle(plan, out_dir)
    ui.success(f"Exported {len(written)} files to {out_dir}")

    apply_args: list[str] = [
        "apply",
        "--vm",
        vm_name,
        "--mode",
        mode,
        "--gpu",
        gpu.video.address,
        "--vcpus",
        str(vcpus),
        "--memory-gib",
        str(mem_gib),
        "--disk-size-gib",
        str(disk_gib),
        "--yes",
    ]
    for c in usb_ctrls:
        apply_args.extend(["--usb-controller", c])
    for u in usb_ids:
        apply_args.extend(["--usb", u])
    if secure_boot:
        apply_args.append("--secure-boot")
    apply_args.append("--tpm" if enable_tpm else "--no-tpm")
    if install_swtpm:
        apply_args.append("--install-swtpm")
    if enable_sshd:
        apply_args.append("--enable-sshd")
    if update_bl:
        apply_args.append("--update-bootloader")
    if os_iso:
        apply_args.extend(["--os-iso", os_iso])
    if virtio_iso:
        apply_args.extend(["--virtio-iso", virtio_iso])

    if ui.confirm("Apply the entire configuration now (single sudo elevation)?", default=False):
        if os.geteuid() == 0:
            for act in apply_plan(plan, dry_run=False):
                ui.success(act)
            return 0
        return _elevate_once(apply_args, ui)

    ui.section("Re-run Later in One Single Elevated Batch")
    ui.code_block("sudo ./sgpu-vfio " + " ".join(apply_args), lexer="bash")
    return 0


def _add_vm_build_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--vm", default="win11-gpu", help="Libvirt VM name (default: win11-gpu)")
    p.add_argument("--mode", choices=["setup", "passthrough"], default="setup", help="Initial VM mode (default: setup)")
    p.add_argument("--gpu", default=None, help="GPU PCI address (e.g. 0000:0a:00.0; auto-detected if omitted)")
    p.add_argument("--display-manager", default=None, help="Override detected systemd display manager unit")
    p.add_argument("--vcpus", type=int, default=None, help="Total vCPUs for VM (auto-calculated if omitted)")
    p.add_argument("--memory-gib", type=int, default=None, help="VM memory in GiB (default: half of host RAM, max 16)")
    p.add_argument("--disk-path", default=None, help="Path for qcow2 VM disk image")
    p.add_argument("--disk-size-gib", type=int, default=100, help="Disk size in GiB (default: 100)")
    p.add_argument("--os-iso", default=None, help="Path to Windows/Linux installer ISO")
    p.add_argument("--virtio-iso", default=None, help="Path to virtio-win drivers ISO")
    p.add_argument("--secure-boot", action="store_true", help="Enable OVMF Secure Boot")
    tpm_grp = p.add_mutually_exclusive_group()
    tpm_grp.add_argument("--tpm", dest="tpm", action="store_true", default=None, help="Enable TPM 2.0 emulator")
    tpm_grp.add_argument("--no-tpm", dest="tpm", action="store_false", help="Disable TPM 2.0 emulator")
    p.add_argument("--usb", action="append", help="USB vendor:product ID to pass through (repeatable)")
    p.add_argument("--usb-controller", action="append", help="Isolated USB PCI controller address to pass through")
    unload_grp = p.add_mutually_exclusive_group()
    unload_grp.add_argument("--unload-driver", dest="unload_driver", action="store_true", default=None, help="Explicitly modprobe -r GPU driver in start.sh")
    unload_grp.add_argument("--no-unload-driver", dest="unload_driver", action="store_false", help="Use virsh nodedev-detach without modprobe -r")
    p.add_argument("--stop-audio", action="store_true", help="Stop user pipewire/pulseaudio before detaching GPU audio")
    p.add_argument("--vbios-rom", default=None, help="Optional path to GPU VBIOS ROM file")
    p.add_argument("--update-bootloader", action="store_true", help="Include kernel IOMMU parameter patch for bootloader")
    p.add_argument("--disable-efifb", action="store_true", help="Also add video=efifb:off to kernel cmdline")
    p.add_argument("--install-swtpm", action="store_true", help="Batch-install `swtpm` (TPM 2.0 emulator) via pacman in the same elevation")
    p.add_argument("--enable-sshd", action="store_true", help="Batch-enable `sshd` for SSH recovery in the same elevation")
    p.add_argument("--no-create-disk", action="store_true", help="Skip qemu-img disk creation")
    p.add_argument("--no-define-vm", action="store_true", help="Skip `virsh define`")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sgpu-vfio",
        description="Automated single-GPU PCI passthrough (QEMU/KVM + OVMF + libvirt) console tool.",
    )
    parser.add_argument("--version", action="version", version=f"sgpu-vfio {__version__}")
    parser.add_argument("--no-color", action="store_true", help="Disable colored output")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("inspect", help="Inspect host hardware, IOMMU groups, GPU, USB, bootloader, and DM")

    p_doc = sub.add_parser("doctor", help="Run full single-GPU passthrough preflight checks")
    p_doc.add_argument("--gpu", default=None, help="Target GPU PCI address")

    p_bl = sub.add_parser("bootloader", help="Preview recommended kernel boot parameter diff")
    p_bl.add_argument("--disable-efifb", action="store_true", help="Include video=efifb:off")

    p_gen = sub.add_parser("generate", help="Generate hooks, recovery script, and VM XML into a local folder (no root)")
    _add_vm_build_args(p_gen)
    p_gen.add_argument("--out", default="./generated-vfio", help="Output directory (default: ./generated-vfio)")

    p_app = sub.add_parser("apply", help="Install hooks, recovery script, and libvirt VM in one single elevated batch")
    _add_vm_build_args(p_app)
    p_app.add_argument("--dry-run", action="store_true", help="Show planned changes without modifying the system")
    p_app.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")
    p_app.add_argument("--no-auto-elevate", action="store_true", help="Fail instead of automatically invoking sudo once")
    p_app.add_argument("--root", default="/", help="Target root prefix (for testing/staging; default: /)")

    p_uh = sub.add_parser("update-hooks", help="Refresh installed hook scripts in-place (preserves kvm.conf and active mode)")
    p_uh.add_argument("--vm", required=True, help="Libvirt VM name")
    p_uh.add_argument("--gpu", default=None, help="Target GPU PCI address")
    p_uh.add_argument("--display-manager", default=None, help="Override detected systemd display manager unit")
    p_uh.add_argument("--dry-run", action="store_true", help="Preview without writing")
    p_uh.add_argument("--no-auto-elevate", action="store_true", help="Fail instead of automatically invoking sudo once")
    p_uh.add_argument("--root", default="/", help="Target root prefix (default: /)")

    p_sw = sub.add_parser("switch-mode", help="Switch an existing VM between `setup` (SPICE) and `passthrough` (single-GPU)")
    p_sw.add_argument("--vm", required=True, help="Libvirt VM name")
    p_sw.add_argument("--mode", choices=["setup", "passthrough"], required=True, help="Target mode")
    p_sw.add_argument("--gpu", default=None, help="Target GPU PCI address")
    p_sw.add_argument("--usb", action="append", help="USB vendor:product ID to attach in passthrough mode")
    p_sw.add_argument("--usb-controller", action="append", help="Isolated USB PCI controller to attach in passthrough mode")
    p_sw.add_argument("--vbios-rom", default=None, help="Optional VBIOS ROM file")
    p_sw.add_argument("--extract-vbios", action="store_true", help="Automatically extract clean GPU VBIOS ROM (sysfs/VFCT) and attach it")
    p_sw.add_argument("--debug-vnc", action="store_true", help="Attach a local VNC display (127.0.0.1:5900) alongside the GPU for driver installation/debugging")
    p_sw.add_argument("--vnc-lan", action="store_true", help="Listen VNC on 0.0.0.0:5900 so a phone/laptop on LAN can connect directly without SSH")
    p_sw.add_argument("--vnc-password", default=None, help="Optional password (max 8 chars) for VNC access")
    p_sw.add_argument("--revert-action", choices=["rebind", "reboot"], default="rebind", help="On VM shutdown: rebind GPU to host (`rebind`) or cleanly reboot host (`reboot`, avoids AMD Navi DMCUB lockup)")
    p_sw.add_argument("--dry-run", action="store_true", help="Preview without modifying")
    p_sw.add_argument("--no-auto-elevate", action="store_true", help="Fail instead of automatically invoking sudo once")

    p_st = sub.add_parser("status", help="Show VM and single-GPU hook status")
    p_st.add_argument("--vm", default="win11-gpu", help="Libvirt VM name")

    p_ln = sub.add_parser("launch", help="Safely start the VM with pre-launch safety checks")
    p_ln.add_argument("--vm", default="win11-gpu", help="Libvirt VM name")
    p_ln.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")

    p_log = sub.add_parser("logs", help="View single-GPU hook and QEMU logs")
    p_log.add_argument("--vm", default=None, help="Libvirt VM name (also prints QEMU domain log)")
    p_log.add_argument("--lines", type=int, default=80, help="Number of trailing lines (default: 80)")

    p_rec = sub.add_parser("recover", help="Run emergency host display recovery script (for SSH/TTY)")
    p_rec.add_argument("--force-reboot", action="store_true", help="Sync disks and force immediate reboot if GPU DCN hangs")

    p_un = sub.add_parser("uninstall", help="Remove sgpu-vfio hooks and metadata for a VM (keeps disk image)")
    p_un.add_argument("--vm", required=True, help="Libvirt VM name")
    p_un.add_argument("--dry-run", action="store_true", help="Preview without deleting")
    p_un.add_argument("--no-auto-elevate", action="store_true", help="Fail instead of automatically invoking sudo once")
    p_un.add_argument("--root", default="/", help="Target root prefix (default: /)")

    sub.add_parser("wizard", help="Interactive step-by-step single-GPU passthrough setup wizard")

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    ui = UI(no_color=args.no_color)

    try:
        if args.command == "logs":
            return cmd_logs(ui, args.vm, args.lines)
        if args.command == "recover":
            if os.geteuid() != 0:
                return _elevate_once(sys.argv[1:], ui)
            return run_recovery_script(force_reboot=args.force_reboot)
        if args.command == "uninstall":
            root = Path(args.root)
            if not args.dry_run and root == Path("/") and os.geteuid() != 0:
                if args.no_auto_elevate:
                    ui.error("`uninstall` requires root privileges (`sudo`) or `--dry-run`.")
                    return 1
                return _elevate_once(sys.argv[1:], ui)
            for act in uninstall_vm_hooks(args.vm, dry_run=args.dry_run, root=root):
                ui.success(act)
            return 0

        report = collect_system_report()

        if args.command == "inspect":
            return cmd_inspect(ui, report)
        if args.command == "doctor":
            return cmd_doctor(ui, report, args.gpu)
        if args.command == "bootloader":
            return cmd_bootloader(ui, report, args.disable_efifb)
        if args.command == "generate":
            return cmd_generate_or_apply(ui, report, args, is_apply=False)
        if args.command == "apply":
            return cmd_generate_or_apply(ui, report, args, is_apply=True)
        if args.command == "update-hooks":
            return cmd_update_hooks(ui, report, args)
        if args.command == "switch-mode":
            return cmd_switch_mode(ui, report, args)
        if args.command == "status":
            return cmd_status(ui, report, args.vm)
        if args.command == "launch":
            return cmd_launch(ui, report, args)
        if args.command == "wizard":
            return cmd_wizard(ui, report)
    except KeyboardInterrupt:
        ui.warn("Interrupted.")
        return 130
    except Exception as exc:
        ui.error(str(exc))
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
