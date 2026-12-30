"""Data models for hardware detection, preflight checks, and passthrough configuration."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class Severity(str, Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    INFO = "info"


class GpuVendor(str, Enum):
    AMD = "amd"
    NVIDIA = "nvidia"
    INTEL = "intel"
    UNKNOWN = "unknown"


class BootloaderType(str, Enum):
    LIMINE = "limine"
    GRUB = "grub"
    SYSTEMD_BOOT = "systemd-boot"
    UNKNOWN = "unknown"


@dataclass
class PciDevice:
    address: str  # Full BDF, e.g. "0000:0a:00.0"
    slot: str  # Short BDF, e.g. "0a:00.0"
    device_class: str  # e.g. "VGA compatible controller"
    class_id: str  # e.g. "0300"
    description: str
    vendor_id: str  # e.g. "1002"
    device_id: str  # e.g. "747e"
    iommu_group: Optional[int] = None
    driver: Optional[str] = None
    reset_method: Optional[str] = None
    has_rom: bool = False

    @property
    def virsh_name(self) -> str:
        """Convert 0000:0a:00.0 -> pci_0000_0a_00_0."""
        normalized = self.address.replace(":", "_").replace(".", "_")
        return f"pci_{normalized}"

    @property
    def pci_parts(self) -> tuple[str, str, str, str]:
        """Return (domain, bus, slot, function) hex strings with 0x prefix."""
        domain, bus, rest = self.address.split(":")
        slot, func = rest.split(".")
        return (f"0x{domain}", f"0x{bus}", f"0x{slot}", f"0x{func}")

    @property
    def id_pair(self) -> str:
        return f"{self.vendor_id}:{self.device_id}"


@dataclass
class GpuCandidate:
    video: PciDevice
    audio: Optional[PciDevice] = None
    other_functions: list[PciDevice] = field(default_factory=list)
    vendor: GpuVendor = GpuVendor.UNKNOWN
    group_devices: list[PciDevice] = field(default_factory=list)

    @property
    def all_gpu_devices(self) -> list[PciDevice]:
        devices = [self.video]
        if self.audio:
            devices.append(self.audio)
        devices.extend(self.other_functions)
        return devices

    @property
    def is_iommu_clean(self) -> bool:
        """True if every device in the GPU's IOMMU group(s) belongs to this GPU or is a PCI bridge."""
        gpu_addrs = {d.address for d in self.all_gpu_devices}
        for dev in self.group_devices:
            if dev.address in gpu_addrs:
                continue
            # PCI bridges (class 0604) in the same group do not block passthrough
            if dev.class_id == "0604":
                continue
            return False
        return self.video.iommu_group is not None


@dataclass
class UsbDevice:
    bus: str
    device: str
    vendor_id: str
    product_id: str
    description: str
    host_pci: Optional[str] = None

    @property
    def id_pair(self) -> str:
        return f"{self.vendor_id}:{self.product_id}"


@dataclass
class UsbControllerCandidate:
    device: PciDevice
    group_devices: list[PciDevice] = field(default_factory=list)
    attached_usb_devices: list[UsbDevice] = field(default_factory=list)

    @property
    def is_iommu_clean(self) -> bool:
        for dev in self.group_devices:
            if dev.address != self.device.address and dev.class_id != "0604":
                return False
        return self.device.iommu_group is not None


@dataclass
class SystemReport:
    os_name: str
    os_id: str
    kernel_release: str
    kernel_cmdline: str
    cpu_vendor: str  # "AuthenticAMD", "GenuineIntel", etc.
    cpu_model: str
    cpu_sockets: int
    cpu_cores: int
    cpu_threads_per_core: int
    cpu_total_threads: int
    virtualization: Optional[str]  # "AMD-V", "VT-x", None
    ram_total_mib: int
    iommu_enabled: bool
    iommu_group_count: int
    gpus: list[GpuCandidate] = field(default_factory=list)
    usb_controllers: list[UsbControllerCandidate] = field(default_factory=list)
    usb_devices: list[UsbDevice] = field(default_factory=list)
    display_manager: Optional[str] = None  # e.g. "plasmalogin.service"
    session_type: Optional[str] = None  # "wayland", "x11"
    bootloader: BootloaderType = BootloaderType.UNKNOWN
    bootloader_config_path: Optional[str] = None
    ovmf_code: Optional[str] = None
    ovmf_code_secboot: Optional[str] = None
    ovmf_vars: Optional[str] = None
    qemu_installed: bool = False
    virsh_installed: bool = False
    virt_manager_installed: bool = False
    swtpm_installed: bool = False
    libvirtd_active: bool = False
    libvirt_default_net_active: bool = False
    libvirt_default_net_autostart: bool = False
    sshd_active: bool = False
    user_name: str = ""
    user_groups: list[str] = field(default_factory=list)
    kvm_device_exists: bool = False
    vfio_modules_available: bool = False
    vtconsoles: list[tuple[str, str, str]] = field(default_factory=list)  # (name, desc, bind)
    framebuffers: list[str] = field(default_factory=list)
    existing_vms: list[str] = field(default_factory=list)
    free_disk_gib: float = 0.0


@dataclass
class CheckResult:
    id: str
    title: str
    severity: Severity
    detail: str
    remediation: Optional[str] = None


@dataclass
class HookConfig:
    vm_name: str
    gpu: GpuCandidate
    display_manager: str
    extra_pci_devices: list[PciDevice] = field(default_factory=list)
    unload_gpu_driver: bool = False
    stop_audio_daemons: bool = False
    sleep_after_dm_stop: int = 3
    sleep_before_dm_start: int = 2
    revert_action: str = "rebind"  # "rebind" or "reboot" (safe workaround for AMD Navi DMCUB reset bug)
    log_file: str = "/var/log/libvirt/single-gpu-vfio.log"


@dataclass
class VMConfig:
    name: str
    gpu: GpuCandidate
    mode: str = "passthrough"  # "setup" or "passthrough"
    vcpus: int = 8
    cpu_cores: int = 4
    cpu_threads: int = 2
    memory_mib: int = 16384
    disk_path: str = "/var/lib/libvirt/images/win11-gpu.qcow2"
    disk_size_gib: int = 100
    os_iso_path: Optional[str] = None
    virtio_iso_path: Optional[str] = None
    ovmf_code: str = "/usr/share/edk2/x64/OVMF_CODE.4m.fd"
    ovmf_vars_template: str = "/usr/share/edk2/x64/OVMF_VARS.4m.fd"
    secure_boot: bool = False
    enable_tpm: bool = False
    vbios_rom_path: Optional[str] = None
    usb_devices: list[UsbDevice] = field(default_factory=list)
    usb_controllers: list[PciDevice] = field(default_factory=list)
    cpu_vendor: str = "AuthenticAMD"
    network_name: str = "default"
    hyperv_vendor_id: str = "ab12cd34ef56"
