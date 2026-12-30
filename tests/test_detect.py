"""Unit tests for hardware, IOMMU, USB, and bootloader detection parsers."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sgpu_vfio.detect import (
    build_gpu_and_usb_candidates,
    detect_bootloader,
    detect_iommu_groups,
    detect_vtconsoles_and_framebuffers,
    parse_lscpu,
    parse_lspci_line,
    parse_lsusb_output,
    parse_meminfo_mib,
    parse_os_release,
)
from sgpu_vfio.models import BootloaderType, GpuVendor


class TestDetectParsers(unittest.TestCase):
    def test_parse_os_release(self) -> None:
        raw = 'NAME="CachyOS Linux"\nPRETTY_NAME="CachyOS"\nID=cachyos\n'
        self.assertEqual(parse_os_release(raw), ("CachyOS", "cachyos"))

    def test_parse_lscpu_and_meminfo(self) -> None:
        lscpu = (
            "Vendor ID:               AuthenticAMD\n"
            "Model name:              AMD Ryzen 7 5700X3D 8-Core Processor\n"
            "CPU(s):                  16\n"
            "Core(s) per socket:      8\n"
            "Thread(s) per core:      2\n"
            "Virtualization:          AMD-V\n"
        )
        parsed = parse_lscpu(lscpu)
        self.assertEqual(parsed["Vendor ID"], "AuthenticAMD")
        self.assertEqual(parsed["Virtualization"], "AMD-V")
        self.assertEqual(parsed["Core(s) per socket"], "8")

        mem = "MemTotal:       32505856 kB\nMemFree: 1000 kB\n"
        self.assertEqual(parse_meminfo_mib(mem), 31744)

    def test_parse_lspci_and_gpu_usb_grouping(self) -> None:
        lines = [
            "0000:0a:00.0 VGA compatible controller [0300]: Advanced Micro Devices, Inc. [AMD/ATI] Navi 32 [Radeon RX 7700 XT / 7800 XT] [1002:747e] (rev c8)",
            "0000:0a:00.1 Audio device [0403]: Advanced Micro Devices, Inc. [AMD/ATI] Navi 31 HDMI/DP Audio [1002:ab30]",
            "0000:0c:00.3 USB controller [0c03]: Advanced Micro Devices, Inc. [AMD] Matisse USB 3.0 Host Controller [1022:149c]",
            "0000:02:00.0 USB controller [0c03]: Advanced Micro Devices, Inc. [AMD] 500 Series Chipset USB 3.1 XHCI Controller [1022:43ee]",
            "0000:02:00.1 SATA controller [0106]: Advanced Micro Devices, Inc. [AMD] 500 Series Chipset SATA Controller [1022:43eb]",
        ]
        devs = [parse_lspci_line(ln) for ln in lines]
        self.assertTrue(all(d is not None for d in devs))
        devs_typed = [d for d in devs if d is not None]
        # Assign IOMMU groups mirroring real CachyOS hardware
        devs_typed[0].iommu_group = 18
        devs_typed[1].iommu_group = 19
        devs_typed[2].iommu_group = 23
        devs_typed[3].iommu_group = 15
        devs_typed[4].iommu_group = 15

        lsusb_out = (
            "Bus 003 Device 001: ID 1d6b:0002 Linux Foundation 2.0 root hub\n"
            "Bus 003 Device 004: ID 320f:5016 SONiX USB DEVICE\n"
            "Bus 003 Device 005: ID 046d:c53f Logitech, Inc. USB Receiver\n"
        )
        usb_devs = parse_lsusb_output(lsusb_out, {"usb3": "0000:0c:00.3"})
        self.assertEqual(len(usb_devs), 2)
        self.assertEqual(usb_devs[0].host_pci, "0000:0c:00.3")

        gpus, usb_ctrls = build_gpu_and_usb_candidates(devs_typed, usb_devs)
        self.assertEqual(len(gpus), 1)
        gpu = gpus[0]
        self.assertEqual(gpu.vendor, GpuVendor.AMD)
        self.assertIsNotNone(gpu.audio)
        self.assertEqual(gpu.video.virsh_name, "pci_0000_0a_00_0")
        self.assertEqual(gpu.audio.virsh_name, "pci_0000_0a_00_1")
        self.assertTrue(gpu.is_iommu_clean)

        self.assertEqual(len(usb_ctrls), 2)
        by_addr = {c.device.address: c for c in usb_ctrls}
        self.assertTrue(by_addr["0000:0c:00.3"].is_iommu_clean)
        self.assertEqual(len(by_addr["0000:0c:00.3"].attached_usb_devices), 2)
        self.assertFalse(by_addr["0000:02:00.0"].is_iommu_clean)

    def test_detect_bootloader_variants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "etc/default").mkdir(parents=True)
            (root / "etc/default/limine").write_text('KERNEL_CMDLINE[default]+="quiet"\n')
            self.assertEqual(detect_bootloader(root)[0], BootloaderType.LIMINE)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "etc/default").mkdir(parents=True)
            (root / "etc/default/grub").write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet"\n')
            self.assertEqual(detect_bootloader(root)[0], BootloaderType.GRUB)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "boot/loader/entries").mkdir(parents=True)
            self.assertEqual(detect_bootloader(root)[0], BootloaderType.SYSTEMD_BOOT)

    def test_mock_sysfs_iommu_and_vtconsoles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sys_root = Path(td)
            (sys_root / "kernel/iommu_groups/18/devices").mkdir(parents=True)
            (sys_root / "kernel/iommu_groups/18/devices/0000:0a:00.0").touch()
            groups = detect_iommu_groups(sys_root)
            self.assertEqual(groups, {"0000:0a:00.0": 18})

            vt0 = sys_root / "class/vtconsole/vtcon0"
            vt0.mkdir(parents=True)
            (vt0 / "name").write_text("(S) dummy device\n")
            (vt0 / "bind").write_text("1\n")
            efifb = sys_root / "bus/platform/drivers/efi-framebuffer"
            efifb.mkdir(parents=True)
            (efifb / "efi-framebuffer.0").touch()

            vtcons, fbs = detect_vtconsoles_and_framebuffers(sys_root)
            self.assertEqual(vtcons, [("vtcon0", "(S) dummy device", "1")])
            self.assertIn("efi-framebuffer/efi-framebuffer.0 (bound)", fbs)


if __name__ == "__main__":
    unittest.main()
