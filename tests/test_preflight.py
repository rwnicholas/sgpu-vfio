"""Unit tests for preflight checks."""

from __future__ import annotations

import unittest

from sgpu_vfio.models import (
    BootloaderType,
    GpuCandidate,
    GpuVendor,
    PciDevice,
    Severity,
    SystemReport,
)
from sgpu_vfio.preflight import run_preflight


def make_sample_report(*, iommu_enabled: bool = True, clean_group: bool = True) -> SystemReport:
    video = PciDevice(
        address="0000:0a:00.0",
        slot="0a:00.0",
        device_class="VGA compatible controller",
        class_id="0300",
        description="AMD Navi 32 RX 7800 XT",
        vendor_id="1002",
        device_id="747e",
        iommu_group=18 if iommu_enabled else None,
        driver="amdgpu",
        reset_method="bus",
    )
    audio = PciDevice(
        address="0000:0a:00.1",
        slot="0a:00.1",
        device_class="Audio device",
        class_id="0403",
        description="AMD Navi 31 HDMI/DP Audio",
        vendor_id="1002",
        device_id="ab30",
        iommu_group=19 if iommu_enabled else None,
        driver="snd_hda_intel",
    )
    group_devs = [video, audio]
    if not clean_group:
        group_devs.append(
            PciDevice(
                address="0000:0a:00.2",
                slot="0a:00.2",
                device_class="SATA controller",
                class_id="0106",
                description="Shared SATA Controller",
                vendor_id="1022",
                device_id="1234",
                iommu_group=18,
            )
        )
    gpu = GpuCandidate(video=video, audio=audio, vendor=GpuVendor.AMD, group_devices=group_devs)

    return SystemReport(
        os_name="CachyOS",
        os_id="cachyos",
        kernel_release="7.4.0-6-cachyos",
        kernel_cmdline="quiet splash rw",
        cpu_vendor="AuthenticAMD",
        cpu_model="AMD Ryzen 7 5700X3D",
        cpu_sockets=1,
        cpu_cores=8,
        cpu_threads_per_core=2,
        cpu_total_threads=16,
        virtualization="AMD-V",
        ram_total_mib=32000,
        iommu_enabled=iommu_enabled,
        iommu_group_count=25 if iommu_enabled else 0,
        gpus=[gpu],
        display_manager="plasmalogin.service",
        session_type="wayland",
        bootloader=BootloaderType.LIMINE,
        bootloader_config_path="/etc/default/limine",
        ovmf_code="/usr/share/edk2/x64/OVMF_CODE.4m.fd",
        ovmf_code_secboot="/usr/share/edk2/x64/OVMF_CODE.secboot.4m.fd",
        ovmf_vars="/usr/share/edk2/x64/OVMF_VARS.4m.fd",
        qemu_installed=True,
        virsh_installed=True,
        virt_manager_installed=True,
        swtpm_installed=False,
        libvirtd_active=True,
        libvirt_default_net_active=False,
        libvirt_default_net_autostart=False,
        sshd_active=False,
        user_name="testuser",
        user_groups=["testuser", "wheel"],
        kvm_device_exists=True,
        vfio_modules_available=True,
        free_disk_gib=850.0,
    )


class TestPreflight(unittest.TestCase):
    def test_ready_system_has_zero_fails_and_expected_warns(self) -> None:
        results = {r.id: r for r in run_preflight(make_sample_report())}
        fails = [r for r in results.values() if r.severity == Severity.FAIL]
        self.assertEqual(fails, [])
        self.assertEqual(results["iommu_active"].severity, Severity.PASS)
        self.assertEqual(results["gpu_isolation"].severity, Severity.PASS)
        self.assertEqual(results["display_manager"].severity, Severity.PASS)
        self.assertEqual(results["swtpm"].severity, Severity.WARN)
        self.assertEqual(results["libvirt_net"].severity, Severity.WARN)
        self.assertEqual(results["sshd_recovery"].severity, Severity.WARN)

    def test_broken_iommu_and_shared_group_fail(self) -> None:
        results = {
            r.id: r
            for r in run_preflight(make_sample_report(iommu_enabled=False, clean_group=False))
        }
        self.assertEqual(results["iommu_active"].severity, Severity.FAIL)
        self.assertEqual(results["gpu_isolation"].severity, Severity.FAIL)


if __name__ == "__main__":
    unittest.main()
