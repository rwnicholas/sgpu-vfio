"""Libvirt Q35 + OVMF domain XML generator and setup<->passthrough mode switcher."""

from __future__ import annotations

import uuid
import xml.etree.ElementTree as ET
from xml.dom import minidom

from ..models import PciDevice, UsbDevice, VMConfig


QEMU_NS = "http://libvirt.org/schemas/domain/qemu/1.0"
SGPU_NS = "https://github.com/sgpu-vfio/ns/1.0"
ET.register_namespace("qemu", QEMU_NS)
ET.register_namespace("sgpu", SGPU_NS)


def _pretty_xml(elem: ET.Element) -> str:
    raw = ET.tostring(elem, encoding="unicode")
    parsed = minidom.parseString(raw)
    lines = [ln for ln in parsed.toprettyxml(indent="  ").splitlines() if ln.strip()]
    # Drop the <?xml ...?> header so virsh define / virt-xml-validate output is clean
    if lines and lines[0].startswith("<?xml"):
        lines = lines[1:]
    return "\n".join(lines) + "\n"


def _add_pci_hostdev(
    devices: ET.Element,
    pci_dev: PciDevice,
    rom_path: str | None = None,
    managed: bool = False,
    guest_address: tuple[str, str, str, bool] | None = None,
) -> None:
    domain, bus, slot, func = pci_dev.pci_parts
    hd = ET.SubElement(
        devices,
        "hostdev",
        {
            "mode": "subsystem",
            "type": "pci",
            "managed": "yes" if managed else "no",
        },
    )
    src = ET.SubElement(hd, "source")
    ET.SubElement(
        src,
        "address",
        {
            "domain": domain,
            "bus": bus,
            "slot": slot,
            "function": func,
        },
    )
    if rom_path:
        ET.SubElement(hd, "rom", {"file": rom_path})
    if guest_address is not None:
        g_bus, g_slot, g_func, multi = guest_address
        addr_attrs = {
            "type": "pci",
            "domain": "0x0000",
            "bus": g_bus,
            "slot": g_slot,
            "function": g_func,
        }
        if multi:
            addr_attrs["multifunction"] = "on"
        ET.SubElement(hd, "address", addr_attrs)


def _ensure_ovmf_mmio64(root: ET.Element, mmio_mb: int = 65536) -> None:
    """Pass opt/ovmf/X-PciMmio64Mb via <qemu:commandline> (libvirt reserves opt/ovmf/* in <sysinfo type='fwcfg'>)."""
    # Remove any old sysinfo fwcfg entry for opt/ovmf/X-PciMmio64Mb if present
    for sysinfo in list(root.findall("sysinfo")):
        if sysinfo.attrib.get("type") == "fwcfg":
            for entry in list(sysinfo.findall("entry")):
                if entry.attrib.get("name") == "opt/ovmf/X-PciMmio64Mb":
                    sysinfo.remove(entry)
            if len(sysinfo) == 0:
                root.remove(sysinfo)

    cmdline_tag = f"{{{QEMU_NS}}}commandline"
    arg_tag = f"{{{QEMU_NS}}}arg"
    cmdline = root.find(cmdline_tag)
    if cmdline is None:
        cmdline = ET.SubElement(root, cmdline_tag)

    # Check if already present; update value if so
    args = list(cmdline.findall(arg_tag))
    for i, arg in enumerate(args):
        if arg.attrib.get("value", "").startswith("opt/ovmf/X-PciMmio64Mb,"):
            arg.attrib["value"] = f"opt/ovmf/X-PciMmio64Mb,string={mmio_mb}"
            return

    ET.SubElement(cmdline, arg_tag, {"value": "-fw_cfg"})
    ET.SubElement(cmdline, arg_tag, {"value": f"opt/ovmf/X-PciMmio64Mb,string={mmio_mb}"})


def _find_free_pcie_root_port_bus(devices: ET.Element) -> str | None:
    """Find an unused pcie-root-port controller bus index so GPU video+audio share one multifunction slot."""
    used_buses: set[int] = set()
    for elem in devices:
        addr = elem.find("address")
        if addr is not None and addr.attrib.get("type") == "pci":
            bus_s = addr.attrib.get("bus", "")
            try:
                used_buses.add(int(bus_s, 0))
            except ValueError:
                pass
    root_ports: list[int] = []
    for ctrl in devices.findall("controller"):
        if ctrl.attrib.get("type") == "pci" and ctrl.attrib.get("model") == "pcie-root-port":
            idx_s = ctrl.attrib.get("index", "")
            if idx_s.isdigit():
                root_ports.append(int(idx_s))
    for idx in sorted(root_ports):
        if idx not in used_buses:
            return f"0x{idx:02x}"
    return None


def _add_usb_hostdev(devices: ET.Element, usb_dev: UsbDevice) -> None:
    hd = ET.SubElement(
        devices,
        "hostdev",
        {"mode": "subsystem", "type": "usb", "managed": "yes"},
    )
    src = ET.SubElement(hd, "source")
    ET.SubElement(src, "vendor", {"id": f"0x{usb_dev.vendor_id}"})
    ET.SubElement(src, "product", {"id": f"0x{usb_dev.product_id}"})


def generate_vm_xml(cfg: VMConfig, domain_uuid: str | None = None) -> str:
    """Generate a valid libvirt Q35/OVMF domain XML for `setup` or `passthrough` mode."""
    dom = ET.Element("domain", {"type": "kvm"})
    ET.SubElement(dom, "name").text = cfg.name
    ET.SubElement(dom, "uuid").text = domain_uuid or str(uuid.uuid4())

    metadata = ET.SubElement(dom, "metadata")
    ET.SubElement(
        metadata,
        "sgpu:config",
        {
            "xmlns:sgpu": "https://github.com/sgpu-vfio/ns/1.0",
            "mode": cfg.mode,
            "gpu": cfg.gpu.video.address,
        },
    )

    ET.SubElement(dom, "memory", {"unit": "MiB"}).text = str(cfg.memory_mib)
    ET.SubElement(dom, "currentMemory", {"unit": "MiB"}).text = str(cfg.memory_mib)
    ET.SubElement(dom, "vcpu", {"placement": "static"}).text = str(cfg.vcpus)

    # Expand OVMF 64-bit PCI MMIO window to 64 GiB (required for 16GB+ Resizable BAR GPUs like RX 7800 XT)
    _ensure_ovmf_mmio64(dom, 65536)

    os_el = ET.SubElement(dom, "os")
    ET.SubElement(os_el, "type", {"arch": "x86_64", "machine": "q35"}).text = "hvm"
    loader_attrs = {"readonly": "yes", "type": "pflash"}
    if cfg.secure_boot:
        loader_attrs["secure"] = "yes"
    ET.SubElement(os_el, "loader", loader_attrs).text = cfg.ovmf_code
    ET.SubElement(
        os_el, "nvram", {"template": cfg.ovmf_vars_template}
    ).text = f"/var/lib/libvirt/qemu/nvram/{cfg.name}_VARS.fd"
    ET.SubElement(os_el, "boot", {"dev": "hd"})
    if cfg.os_iso_path:
        ET.SubElement(os_el, "boot", {"dev": "cdrom"})

    features = ET.SubElement(dom, "features")
    ET.SubElement(features, "acpi")
    ET.SubElement(features, "apic")
    hv = ET.SubElement(features, "hyperv", {"mode": "custom"})
    ET.SubElement(hv, "relaxed", {"state": "on"})
    ET.SubElement(hv, "vapic", {"state": "on"})
    ET.SubElement(hv, "spinlocks", {"state": "on", "retries": "8191"})
    ET.SubElement(hv, "vpindex", {"state": "on"})
    ET.SubElement(hv, "synic", {"state": "on"})
    ET.SubElement(hv, "stimer", {"state": "on"})
    ET.SubElement(hv, "reset", {"state": "on"})
    ET.SubElement(hv, "vendor_id", {"state": "on", "value": cfg.hyperv_vendor_id})
    ET.SubElement(hv, "frequencies", {"state": "on"})
    ET.SubElement(hv, "tlbflush", {"state": "on"})
    ET.SubElement(hv, "ipi", {"state": "on"})
    kvm_feat = ET.SubElement(features, "kvm")
    ET.SubElement(kvm_feat, "hidden", {"state": "on"})
    ET.SubElement(features, "vmport", {"state": "off"})
    if cfg.secure_boot:
        ET.SubElement(features, "smm", {"state": "on"})
    ET.SubElement(features, "ioapic", {"driver": "kvm"})

    cpu = ET.SubElement(
        dom,
        "cpu",
        {"mode": "host-passthrough", "check": "none", "migratable": "off"},
    )
    ET.SubElement(
        cpu,
        "topology",
        {
            "sockets": "1",
            "dies": "1",
            "cores": str(cfg.cpu_cores),
            "threads": str(cfg.cpu_threads),
        },
    )
    if cfg.cpu_vendor == "AuthenticAMD":
        ET.SubElement(cpu, "feature", {"policy": "require", "name": "topoext"})

    clock = ET.SubElement(dom, "clock", {"offset": "localtime"})
    ET.SubElement(clock, "timer", {"name": "rtc", "tickpolicy": "catchup"})
    ET.SubElement(clock, "timer", {"name": "pit", "tickpolicy": "delay"})
    ET.SubElement(clock, "timer", {"name": "hpet", "present": "no"})
    ET.SubElement(clock, "timer", {"name": "hypervclock", "present": "yes"})

    ET.SubElement(dom, "on_poweroff").text = "destroy"
    ET.SubElement(dom, "on_reboot").text = "restart"
    ET.SubElement(dom, "on_crash").text = "destroy"

    pm = ET.SubElement(dom, "pm")
    ET.SubElement(pm, "suspend-to-mem", {"enabled": "no"})
    ET.SubElement(pm, "suspend-to-disk", {"enabled": "no"})

    devices = ET.SubElement(dom, "devices")
    ET.SubElement(devices, "emulator").text = "/usr/bin/qemu-system-x86_64"

    # Primary VirtIO disk
    disk = ET.SubElement(devices, "disk", {"type": "file", "device": "disk"})
    ET.SubElement(
        disk,
        "driver",
        {"name": "qemu", "type": "qcow2", "cache": "none", "io": "native", "discard": "unmap"},
    )
    ET.SubElement(disk, "source", {"file": cfg.disk_path})
    ET.SubElement(disk, "target", {"dev": "vda", "bus": "virtio"})

    # Optional OS installation ISO
    if cfg.os_iso_path:
        cd1 = ET.SubElement(devices, "disk", {"type": "file", "device": "cdrom"})
        ET.SubElement(cd1, "driver", {"name": "qemu", "type": "raw"})
        ET.SubElement(cd1, "source", {"file": cfg.os_iso_path})
        ET.SubElement(cd1, "target", {"dev": "sda", "bus": "sata"})
        ET.SubElement(cd1, "readonly")

    # Optional VirtIO Windows drivers ISO
    if cfg.virtio_iso_path:
        cd2 = ET.SubElement(devices, "disk", {"type": "file", "device": "cdrom"})
        ET.SubElement(cd2, "driver", {"name": "qemu", "type": "raw"})
        ET.SubElement(cd2, "source", {"file": cfg.virtio_iso_path})
        ET.SubElement(cd2, "target", {"dev": "sdb", "bus": "sata"})
        ET.SubElement(cd2, "readonly")

    # USB 3.0 controller for guest USB devices
    ET.SubElement(devices, "controller", {"type": "usb", "index": "0", "model": "qemu-xhci", "ports": "15"})

    # VirtIO Network
    iface = ET.SubElement(devices, "interface", {"type": "network"})
    ET.SubElement(iface, "source", {"network": cfg.network_name})
    ET.SubElement(iface, "model", {"type": "virtio"})

    # TPM 2.0 emulator (for Windows 11)
    if cfg.enable_tpm:
        tpm = ET.SubElement(devices, "tpm", {"model": "tpm-crb"})
        ET.SubElement(tpm, "backend", {"type": "emulator", "version": "2.0"})

    # Mode-specific display & hardware passthrough
    if cfg.mode == "setup":
        ET.SubElement(devices, "input", {"type": "tablet", "bus": "usb"})
        ET.SubElement(devices, "graphics", {"type": "spice", "autoport": "yes"})
        video = ET.SubElement(devices, "video")
        ET.SubElement(video, "model", {"type": "qxl", "ram": "65536", "vram": "65536", "vgamem": "16384", "heads": "1"})
        ET.SubElement(devices, "sound", {"model": "ich9"})
    else:
        # Full single-GPU passthrough: NO virtual video/graphics; direct GPU + audio + USB
        _add_pci_hostdev(devices, cfg.gpu.video, rom_path=cfg.vbios_rom_path, managed=False)
        if cfg.gpu.audio:
            _add_pci_hostdev(devices, cfg.gpu.audio, managed=False)
        for fn in cfg.gpu.other_functions:
            _add_pci_hostdev(devices, fn, managed=False)
        for usb_ctrl in cfg.usb_controllers:
            _add_pci_hostdev(devices, usb_ctrl, managed=False)
        for usb_dev in cfg.usb_devices:
            _add_usb_hostdev(devices, usb_dev)

    ET.SubElement(devices, "memballoon", {"model": "none"})
    return _pretty_xml(dom)


def switch_xml_mode(
    xml_text: str,
    target_mode: str,
    cfg: VMConfig,
    *,
    debug_vnc: bool = False,
    vnc_listen: str = "127.0.0.1",
    vnc_password: str | None = None,
) -> str:
    """Convert an existing domain XML cleanly between `setup` and `passthrough` modes."""
    if target_mode not in {"setup", "passthrough"}:
        raise ValueError(f"Unsupported mode: {target_mode}")

    root = ET.fromstring(xml_text)
    devices = root.find("devices")
    if devices is None:
        raise ValueError("Invalid domain XML: missing <devices> element")

    # Remove virtual graphics/video/spice/audio/tablet/sound and GPU/USB hostdevs before re-adding
    to_remove = []
    for child in list(devices):
        if child.tag in {"graphics", "video", "sound", "audio"}:
            to_remove.append(child)
        elif child.tag in {"channel", "redirdev"} and child.attrib.get("type") == "spicevmc":
            to_remove.append(child)
        elif child.tag == "input" and child.attrib.get("type") == "tablet":
            to_remove.append(child)
        elif child.tag == "hostdev" and child.attrib.get("type") in {"pci", "usb"}:
            to_remove.append(child)
    for child in to_remove:
        devices.remove(child)

    vnc_attrs = {
        "type": "vnc",
        "port": "5900",
        "autoport": "no",
        "listen": vnc_listen,
        "sharePolicy": "ignore",
    }
    if vnc_password:
        vnc_attrs["passwd"] = vnc_password

    if target_mode == "setup":
        ET.SubElement(devices, "input", {"type": "tablet", "bus": "usb"})
        if debug_vnc:
            ET.SubElement(devices, "graphics", vnc_attrs)
            video = ET.SubElement(devices, "video")
            ET.SubElement(video, "model", {"type": "vga", "vram": "16384", "heads": "1"})
        else:
            ET.SubElement(devices, "graphics", {"type": "spice", "autoport": "yes"})
            video = ET.SubElement(devices, "video")
            ET.SubElement(video, "model", {"type": "qxl", "ram": "65536", "vram": "65536", "vgamem": "16384", "heads": "1"})
            ET.SubElement(devices, "sound", {"model": "ich9"})
    else:
        _ensure_ovmf_mmio64(root, 65536)
        if debug_vnc:
            ET.SubElement(devices, "input", {"type": "tablet", "bus": "usb"})
            ET.SubElement(devices, "graphics", vnc_attrs)
            video = ET.SubElement(devices, "video")
            ET.SubElement(video, "model", {"type": "vga", "vram": "16384", "heads": "1"})
        gpu_bus = _find_free_pcie_root_port_bus(devices)
        has_siblings = bool(cfg.gpu.audio or cfg.gpu.other_functions)
        if gpu_bus and has_siblings:
            _add_pci_hostdev(
                devices,
                cfg.gpu.video,
                rom_path=cfg.vbios_rom_path,
                managed=False,
                guest_address=(gpu_bus, "0x00", "0x0", True),
            )
            func_num = 1
            if cfg.gpu.audio:
                _add_pci_hostdev(
                    devices,
                    cfg.gpu.audio,
                    managed=False,
                    guest_address=(gpu_bus, "0x00", f"0x{func_num}", False),
                )
                func_num += 1
            for fn in cfg.gpu.other_functions:
                _add_pci_hostdev(
                    devices,
                    fn,
                    managed=False,
                    guest_address=(gpu_bus, "0x00", f"0x{func_num}", False),
                )
                func_num += 1
        else:
            _add_pci_hostdev(devices, cfg.gpu.video, rom_path=cfg.vbios_rom_path, managed=False)
            if cfg.gpu.audio:
                _add_pci_hostdev(devices, cfg.gpu.audio, managed=False)
            for fn in cfg.gpu.other_functions:
                _add_pci_hostdev(devices, fn, managed=False)
        for usb_ctrl in cfg.usb_controllers:
            _add_pci_hostdev(devices, usb_ctrl, managed=False)
        for usb_dev in cfg.usb_devices:
            _add_usb_hostdev(devices, usb_dev)

    return _pretty_xml(root)
