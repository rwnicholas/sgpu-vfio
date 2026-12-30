"""System hardware, IOMMU, virtualization, display manager, and bootloader detection."""

from __future__ import annotations

import grp
import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from .models import (
    BootloaderType,
    GpuCandidate,
    GpuVendor,
    PciDevice,
    SystemReport,
    UsbControllerCandidate,
    UsbDevice,
)

LSPCI_LINE_RE = re.compile(
    r"^(?P<addr>[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])\s+"
    r"(?P<cls>[^[]+?)\s+\[(?P<clsid>[0-9a-fA-F]{4})\]:\s+"
    r"(?P<desc>.+?)\s+\[(?P<vid>[0-9a-fA-F]{4}):(?P<did>[0-9a-fA-F]{4})\]"
)

LSUSB_LINE_RE = re.compile(
    r"^Bus\s+(?P<bus>\d+)\s+Device\s+(?P<dev>\d+):\s+ID\s+"
    r"(?P<vid>[0-9a-fA-F]{4}):(?P<pid>[0-9a-fA-F]{4})\s*(?P<desc>.*)$"
)

GPU_CLASS_IDS = {"0300", "0302", "0380"}
AUDIO_CLASS_IDS = {"0403"}
USB_CLASS_IDS = {"0c03"}


def _run(cmd: list[str], timeout: int = 8) -> tuple[int, str, str]:
    env = os.environ.copy()
    env["LANG"] = "C"
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return 127, "", str(exc)


def parse_os_release(content: str) -> tuple[str, str]:
    pretty = "Linux"
    os_id = "linux"
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("PRETTY_NAME="):
            pretty = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("ID="):
            os_id = line.split("=", 1)[1].strip().strip('"')
    return pretty, os_id


def parse_lscpu(output: str) -> dict[str, str]:
    data: dict[str, str] = {}
    for line in output.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            data[k.strip()] = v.strip()
    return data


def parse_meminfo_mib(content: str) -> int:
    for line in content.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) // 1024
    return 0


def parse_lspci_line(line: str) -> Optional[PciDevice]:
    m = LSPCI_LINE_RE.match(line.strip())
    if not m:
        return None
    addr = m.group("addr").lower()
    slot = addr.split(":", 1)[1]
    return PciDevice(
        address=addr,
        slot=slot,
        device_class=m.group("cls").strip(),
        class_id=m.group("clsid").lower(),
        description=m.group("desc").strip(),
        vendor_id=m.group("vid").lower(),
        device_id=m.group("did").lower(),
    )


def parse_lsusb_output(
    output: str, bus_to_pci: Optional[dict[str, str]] = None
) -> list[UsbDevice]:
    devices: list[UsbDevice] = []
    bus_map = bus_to_pci or {}
    for line in output.splitlines():
        m = LSUSB_LINE_RE.match(line.strip())
        if not m:
            continue
        desc = m.group("desc").strip()
        # Skip root hubs from user-facing passthrough list
        if "root hub" in desc.lower():
            continue
        bus_num = str(int(m.group("bus")))
        devices.append(
            UsbDevice(
                bus=m.group("bus"),
                device=m.group("dev"),
                vendor_id=m.group("vid").lower(),
                product_id=m.group("pid").lower(),
                description=desc or f"USB Device {m.group('vid')}:{m.group('pid')}",
                host_pci=bus_map.get(f"usb{bus_num}"),
            )
        )
    return devices


def detect_gpu_vendor(vendor_id: str) -> GpuVendor:
    vid = vendor_id.lower()
    if vid == "1002":
        return GpuVendor.AMD
    if vid == "10de":
        return GpuVendor.NVIDIA
    if vid == "8086":
        return GpuVendor.INTEL
    return GpuVendor.UNKNOWN


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def detect_iommu_groups(sys_root: Path = Path("/sys")) -> dict[str, int]:
    """Return mapping of full PCI address -> IOMMU group number."""
    groups_dir = sys_root / "kernel" / "iommu_groups"
    mapping: dict[str, int] = {}
    if not groups_dir.is_dir():
        return mapping
    for group_dir in groups_dir.iterdir():
        if not group_dir.name.isdigit():
            continue
        gid = int(group_dir.name)
        dev_dir = group_dir / "devices"
        if not dev_dir.is_dir():
            continue
        for dev in dev_dir.iterdir():
            mapping[dev.name.lower()] = gid
    return mapping


def _enrich_pci_from_sysfs(dev: PciDevice, sys_root: Path = Path("/sys")) -> None:
    p = sys_root / "bus" / "pci" / "devices" / dev.address
    if not p.exists():
        return
    driver_link = p / "driver"
    if driver_link.is_symlink():
        try:
            dev.driver = driver_link.resolve().name
        except OSError:
            pass
    reset_method = _read_text(p / "reset_method")
    if reset_method:
        dev.reset_method = reset_method
    dev.has_rom = (p / "rom").exists()


def build_gpu_and_usb_candidates(
    pci_devices: list[PciDevice], usb_devices: list[UsbDevice]
) -> tuple[list[GpuCandidate], list[UsbControllerCandidate]]:
    by_group: dict[int, list[PciDevice]] = {}
    by_bus_slot: dict[str, list[PciDevice]] = {}
    for d in pci_devices:
        if d.iommu_group is not None:
            by_group.setdefault(d.iommu_group, []).append(d)
        base_slot = d.address.rsplit(".", 1)[0]
        by_bus_slot.setdefault(base_slot, []).append(d)

    gpus: list[GpuCandidate] = []
    for dev in pci_devices:
        if dev.class_id not in GPU_CLASS_IDS:
            continue
        base_slot = dev.address.rsplit(".", 1)[0]
        siblings = sorted(by_bus_slot.get(base_slot, []), key=lambda x: x.address)
        audio: Optional[PciDevice] = None
        others: list[PciDevice] = []
        for sib in siblings:
            if sib.address == dev.address:
                continue
            if sib.class_id in AUDIO_CLASS_IDS and audio is None:
                audio = sib
            else:
                others.append(sib)

        # Collect all devices across the IOMMU groups touched by this GPU's functions
        touched_groups = {
            d.iommu_group for d in [dev, *([audio] if audio else []), *others] if d.iommu_group is not None
        }
        group_devs: list[PciDevice] = []
        seen: set[str] = set()
        for gid in sorted(touched_groups):
            for gd in by_group.get(gid, []):
                if gd.address not in seen:
                    seen.add(gd.address)
                    group_devs.append(gd)

        gpus.append(
            GpuCandidate(
                video=dev,
                audio=audio,
                other_functions=others,
                vendor=detect_gpu_vendor(dev.vendor_id),
                group_devices=group_devs,
            )
        )

    usb_controllers: list[UsbControllerCandidate] = []
    for dev in pci_devices:
        if dev.class_id not in USB_CLASS_IDS:
            continue
        group_devs = by_group.get(dev.iommu_group, []) if dev.iommu_group is not None else []
        attached = [u for u in usb_devices if u.host_pci == dev.address]
        usb_controllers.append(
            UsbControllerCandidate(
                device=dev,
                group_devices=group_devs,
                attached_usb_devices=attached,
            )
        )

    return gpus, usb_controllers


def detect_usb_bus_to_pci(sys_root: Path = Path("/sys")) -> dict[str, str]:
    result: dict[str, str] = {}
    usb_dir = sys_root / "bus" / "usb" / "devices"
    if not usb_dir.is_dir():
        return result
    for entry in usb_dir.iterdir():
        if re.fullmatch(r"usb\d+", entry.name):
            try:
                parent = entry.resolve().parent.name.lower()
                if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]", parent):
                    result[entry.name] = parent
            except OSError:
                pass
    return result


def detect_display_manager(etc_root: Path = Path("/etc")) -> Optional[str]:
    dm_link = etc_root / "systemd" / "system" / "display-manager.service"
    if dm_link.is_symlink():
        try:
            return dm_link.resolve().name
        except OSError:
            pass
    for candidate in ("plasmalogin.service", "sddm.service", "gdm.service", "lightdm.service", "ly.service", "greetd.service"):
        rc, out, _ = _run(["systemctl", "is-active", candidate])
        if rc == 0 and out.strip() == "active":
            return candidate
    return None


def detect_bootloader(root: Path = Path("/")) -> tuple[BootloaderType, Optional[str]]:
    limine_default = root / "etc" / "default" / "limine"
    limine_tool = root / "etc" / "limine-entry-tool.conf"
    if limine_default.is_file():
        return BootloaderType.LIMINE, str(limine_default)
    if limine_tool.is_file():
        return BootloaderType.LIMINE, str(limine_tool)

    grub_default = root / "etc" / "default" / "grub"
    if grub_default.is_file():
        return BootloaderType.GRUB, str(grub_default)

    for entries_dir in (root / "boot" / "loader" / "entries", root / "efi" / "loader" / "entries"):
        if entries_dir.is_dir():
            return BootloaderType.SYSTEMD_BOOT, str(entries_dir)

    return BootloaderType.UNKNOWN, None


def detect_ovmf(root: Path = Path("/")) -> tuple[Optional[str], Optional[str], Optional[str]]:
    candidates = [
        (
            root / "usr/share/edk2/x64/OVMF_CODE.4m.fd",
            root / "usr/share/edk2/x64/OVMF_CODE.secboot.4m.fd",
            root / "usr/share/edk2/x64/OVMF_VARS.4m.fd",
        ),
        (
            root / "usr/share/edk2-ovmf/x64/OVMF_CODE.4m.fd",
            root / "usr/share/edk2-ovmf/x64/OVMF_CODE.secboot.4m.fd",
            root / "usr/share/edk2-ovmf/x64/OVMF_VARS.4m.fd",
        ),
        (
            root / "usr/share/OVMF/OVMF_CODE_4M.fd",
            root / "usr/share/OVMF/OVMF_CODE_4M.secboot.fd",
            root / "usr/share/OVMF/OVMF_VARS_4M.fd",
        ),
        (
            root / "usr/share/OVMF/OVMF_CODE.fd",
            root / "usr/share/OVMF/OVMF_CODE.secboot.fd",
            root / "usr/share/OVMF/OVMF_VARS.fd",
        ),
    ]
    for code, secboot, vars_f in candidates:
        if code.is_file():
            return (
                str(code),
                str(secboot) if secboot.is_file() else None,
                str(vars_f) if vars_f.is_file() else None,
            )
    return None, None, None


def detect_vtconsoles_and_framebuffers(
    sys_root: Path = Path("/sys"),
) -> tuple[list[tuple[str, str, str]], list[str]]:
    vtcons: list[tuple[str, str, str]] = []
    vt_dir = sys_root / "class" / "vtconsole"
    if vt_dir.is_dir():
        for entry in sorted(vt_dir.iterdir()):
            if entry.name.startswith("vtcon"):
                name = _read_text(entry / "name") or "unknown"
                bind = _read_text(entry / "bind") or "0"
                vtcons.append((entry.name, name, bind))

    fbs: list[str] = []
    for drv, devname in (
        ("efi-framebuffer", "efi-framebuffer.0"),
        ("simple-framebuffer", "simple-framebuffer.0"),
    ):
        drv_dir = sys_root / "bus" / "platform" / "drivers" / drv
        if (drv_dir / devname).exists():
            fbs.append(f"{drv}/{devname} (bound)")
        elif drv_dir.is_dir():
            fbs.append(f"{drv} (driver present, unbound)")
    return vtcons, fbs


def detect_libvirt_state() -> tuple[bool, bool, bool, list[str]]:
    rc_l, out_l, _ = _run(["systemctl", "is-active", "libvirtd"])
    rc_q, out_q, _ = _run(["systemctl", "is-active", "virtqemud"])
    active = (rc_l == 0 and out_l.strip() == "active") or (rc_q == 0 and out_q.strip() == "active")

    net_active = False
    net_autostart = False
    vms: list[str] = []

    if shutil.which("virsh"):
        rc, out, _ = _run(["virsh", "--readonly", "--connect", "qemu:///system", "net-list", "--all"])
        if rc == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[0] == "default":
                    net_active = parts[1].lower() == "active"
                    net_autostart = parts[2].lower() == "yes"
        rc_vm, out_vm, _ = _run(["virsh", "--readonly", "--connect", "qemu:///system", "list", "--all", "--name"])
        if rc_vm == 0:
            vms = [ln.strip() for ln in out_vm.splitlines() if ln.strip()]

    return active, net_active, net_autostart, vms


def collect_system_report() -> SystemReport:
    os_name, os_id = parse_os_release(_read_text(Path("/etc/os-release")) or "")
    kernel_release = os.uname().release
    kernel_cmdline = _read_text(Path("/proc/cmdline")) or ""

    _, lscpu_out, _ = _run(["lscpu"])
    cpu_info = parse_lscpu(lscpu_out)
    cpu_vendor = cpu_info.get("Vendor ID", "Unknown")
    cpu_model = cpu_info.get("Model name", "Unknown")
    sockets = int(cpu_info.get("Socket(s)", "1") or "1")
    cores = int(cpu_info.get("Core(s) per socket", "1") or "1")
    threads_per_core = int(cpu_info.get("Thread(s) per core", "1") or "1")
    total_threads = int(cpu_info.get("CPU(s)", str(sockets * cores * threads_per_core)) or "1")
    virt = cpu_info.get("Virtualization")

    ram_mib = parse_meminfo_mib(_read_text(Path("/proc/meminfo")) or "")

    iommu_map = detect_iommu_groups()
    iommu_group_count = len(set(iommu_map.values()))
    iommu_enabled = iommu_group_count > 0

    _, lspci_out, _ = _run(["lspci", "-Dnn"])
    pci_devices: list[PciDevice] = []
    for line in lspci_out.splitlines():
        dev = parse_lspci_line(line)
        if dev:
            dev.iommu_group = iommu_map.get(dev.address)
            _enrich_pci_from_sysfs(dev)
            pci_devices.append(dev)

    bus_to_pci = detect_usb_bus_to_pci()
    _, lsusb_out, _ = _run(["lsusb"])
    usb_devices = parse_lsusb_output(lsusb_out, bus_to_pci)
    gpus, usb_controllers = build_gpu_and_usb_candidates(pci_devices, usb_devices)

    display_manager = detect_display_manager()
    session_type = os.environ.get("XDG_SESSION_TYPE")
    bootloader, bootloader_cfg = detect_bootloader()
    ovmf_code, ovmf_secboot, ovmf_vars = detect_ovmf()

    libvirt_active, net_active, net_autostart, existing_vms = detect_libvirt_state()
    rc_ssh, out_ssh, _ = _run(["systemctl", "is-active", "sshd"])
    sshd_active = rc_ssh == 0 and out_ssh.strip() == "active"

    user_name = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
    user_groups: list[str] = []
    try:
        pw = pwd.getpwnam(user_name)
        primary = grp.getgrgid(pw.pw_gid).gr_name
        user_groups = [primary] + [g.gr_name for g in grp.getgrall() if user_name in g.gr_mem]
    except KeyError:
        pass

    rc_vfio, _, _ = _run(["modinfo", "vfio_pci"])
    vfio_avail = rc_vfio == 0

    vtcons, fbs = detect_vtconsoles_and_framebuffers()

    free_gib = 0.0
    try:
        st = shutil.disk_usage("/var/lib/libvirt/images" if Path("/var/lib/libvirt/images").exists() else "/")
        free_gib = st.free / (1024 ** 3)
    except OSError:
        pass

    return SystemReport(
        os_name=os_name,
        os_id=os_id,
        kernel_release=kernel_release,
        kernel_cmdline=kernel_cmdline,
        cpu_vendor=cpu_vendor,
        cpu_model=cpu_model,
        cpu_sockets=sockets,
        cpu_cores=cores,
        cpu_threads_per_core=threads_per_core,
        cpu_total_threads=total_threads,
        virtualization=virt,
        ram_total_mib=ram_mib,
        iommu_enabled=iommu_enabled,
        iommu_group_count=iommu_group_count,
        gpus=gpus,
        usb_controllers=usb_controllers,
        usb_devices=usb_devices,
        display_manager=display_manager,
        session_type=session_type,
        bootloader=bootloader,
        bootloader_config_path=bootloader_cfg,
        ovmf_code=ovmf_code,
        ovmf_code_secboot=ovmf_secboot,
        ovmf_vars=ovmf_vars,
        qemu_installed=bool(shutil.which("qemu-system-x86_64")),
        virsh_installed=bool(shutil.which("virsh")),
        virt_manager_installed=bool(shutil.which("virt-manager")),
        swtpm_installed=bool(shutil.which("swtpm")),
        libvirtd_active=libvirt_active,
        libvirt_default_net_active=net_active,
        libvirt_default_net_autostart=net_autostart,
        sshd_active=sshd_active,
        user_name=user_name,
        user_groups=sorted(set(user_groups)),
        kvm_device_exists=Path("/dev/kvm").exists(),
        vfio_modules_available=vfio_avail,
        vtconsoles=vtcons,
        framebuffers=fbs,
        existing_vms=existing_vms,
        free_disk_gib=round(free_gib, 1),
    )
