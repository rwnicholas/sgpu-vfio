"""Tests for hook scripts (bash -n), bootloader patching, and libvirt XML validation."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from sgpu_vfio.generators.bootloader import patch_bootloader_content, recommended_kernel_params
from sgpu_vfio.generators.hooks import (
    render_hook_dispatcher,
    render_kvm_conf,
    render_recovery_script,
    render_revert_hook,
    render_start_hook,
)
from sgpu_vfio.generators.vbios import render_vbios_dump_script
from sgpu_vfio.generators.vm_xml import generate_vm_xml, switch_xml_mode
from sgpu_vfio.models import (
    BootloaderType,
    GpuCandidate,
    GpuVendor,
    HookConfig,
    PciDevice,
    UsbDevice,
    VMConfig,
)


def _sample_gpu(vendor: GpuVendor = GpuVendor.AMD) -> GpuCandidate:
    vid = "1002" if vendor == GpuVendor.AMD else "10de"
    return GpuCandidate(
        video=PciDevice(
            address="0000:0a:00.0",
            slot="0a:00.0",
            device_class="VGA compatible controller",
            class_id="0300",
            description="Test GPU",
            vendor_id=vid,
            device_id="747e",
            iommu_group=18,
            driver="amdgpu" if vendor == GpuVendor.AMD else "nvidia",
            reset_method="bus",
        ),
        audio=PciDevice(
            address="0000:0a:00.1",
            slot="0a:00.1",
            device_class="Audio device",
            class_id="0403",
            description="Test HDMI Audio",
            vendor_id=vid,
            device_id="ab30",
            iommu_group=19,
            driver="snd_hda_intel",
        ),
        vendor=vendor,
    )


class TestGenerators(unittest.TestCase):
    def _assert_bash_syntax(self, script: str, label: str) -> None:
        proc = subprocess.run(
            ["bash", "-n"],
            input=script,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"bash -n failed for {label}:\n{proc.stderr}")

    def test_generated_scripts_pass_bash_syntax_check(self) -> None:
        usb_ctrl = PciDevice(
            address="0000:0c:00.3",
            slot="0c:00.3",
            device_class="USB controller",
            class_id="0c03",
            description="Matisse USB 3.0",
            vendor_id="1022",
            device_id="149c",
            iommu_group=23,
        )
        for vendor, unload in ((GpuVendor.AMD, False), (GpuVendor.NVIDIA, True)):
            gpu = _sample_gpu(vendor)
            cfg = HookConfig(
                vm_name="win11-gpu",
                gpu=gpu,
                display_manager="plasmalogin.service",
                extra_pci_devices=[usb_ctrl],
                unload_gpu_driver=unload,
            )
            conf_path = "/etc/libvirt/hooks/qemu.d/win11-gpu/kvm.conf"
            start_sh = render_start_hook(cfg, conf_path)
            revert_sh = render_revert_hook(cfg, conf_path)
            self._assert_bash_syntax(render_hook_dispatcher(), "dispatcher")
            self._assert_bash_syntax(render_kvm_conf(cfg), f"kvm.conf-{vendor.value}")
            self._assert_bash_syntax(start_sh, f"start.sh-{vendor.value}")
            self._assert_bash_syntax(revert_sh, f"revert.sh-{vendor.value}")
            # Libvirt hooks must NEVER call virsh on executable lines (causes libvirtd deadlock!)
            for name, script in (("start.sh", start_sh), ("revert.sh", revert_sh)):
                code_lines = [ln for ln in script.splitlines() if not ln.lstrip().startswith("#")]
                self.assertFalse(
                    any("virsh " in ln for ln in code_lines),
                    f"{name} must not invoke virsh inside a libvirt hook",
                )
            self.assertIn("driver_override", start_sh)
            self.assertIn("loginctl terminate-session", start_sh)
            self.assertIn("list_dri_holders", start_sh)
            self.assertIn("coolercontrold.service", start_sh)
            self.assertIn("openrgb.service", start_sh)
            self.assertIn("lactd.service", start_sh)
            self.assertIn("STOPPED_GPU_SERVICES", revert_sh)
            self.assertIn("drivers_probe", revert_sh)
            recover_sh = render_recovery_script(cfg, conf_path)
            self._assert_bash_syntax(recover_sh, f"recover-{vendor.value}")
            self.assertIn("LC_ALL=C virsh", recover_sh)
            self.assertIn("shut off", recover_sh)
            self._assert_bash_syntax(
                render_vbios_dump_script(gpu, "/var/lib/sgpu-vfio/win11-gpu/gpu.rom"),
                f"vbios-{vendor.value}",
            )

    def test_bootloader_limine_grub_systemd_idempotent(self) -> None:
        limine_src = (
            'ESP_PATH="/boot"\n'
            'KERNEL_CMDLINE[default]+="quiet nowatchdog splash rw"\n'
        )
        params = recommended_kernel_params("AuthenticAMD", disable_efifb=False)
        p1 = patch_bootloader_content(BootloaderType.LIMINE, "/etc/default/limine", limine_src, params)
        self.assertTrue(p1.changed)
        self.assertIn("amd_iommu=on iommu=pt", p1.updated_content)
        self.assertEqual(p1.apply_command, ["limine-update"])
        p2 = patch_bootloader_content(BootloaderType.LIMINE, "/etc/default/limine", p1.updated_content, params)
        self.assertFalse(p2.changed)

        grub_src = 'GRUB_CMDLINE_LINUX_DEFAULT="loglevel=3 quiet"\n'
        g1 = patch_bootloader_content(
            BootloaderType.GRUB,
            "/etc/default/grub",
            grub_src,
            recommended_kernel_params("GenuineIntel", disable_efifb=True),
        )
        self.assertTrue(g1.changed)
        self.assertIn("intel_iommu=on iommu=pt video=efifb:off", g1.updated_content)

        sdb_src = "title Arch Linux\nlinux /vmlinuz-linux\noptions root=UUID=1234 rw\n"
        s1 = patch_bootloader_content(BootloaderType.SYSTEMD_BOOT, "/boot/loader/entries/arch.conf", sdb_src, params)
        self.assertTrue(s1.changed)
        self.assertIn("options root=UUID=1234 rw amd_iommu=on iommu=pt", s1.updated_content)

    def test_vm_xml_valid_and_mode_switch(self) -> None:
        gpu = _sample_gpu(GpuVendor.AMD)
        usb_ctrl = PciDevice(
            address="0000:0c:00.3",
            slot="0c:00.3",
            device_class="USB controller",
            class_id="0c03",
            description="Matisse USB 3.0",
            vendor_id="1022",
            device_id="149c",
            iommu_group=23,
        )
        usb_kb = UsbDevice(bus="003", device="004", vendor_id="320f", product_id="5016", description="Keyboard")

        cfg = VMConfig(
            name="win11-gpu",
            gpu=gpu,
            mode="setup",
            vcpus=12,
            cpu_cores=6,
            cpu_threads=2,
            memory_mib=16384,
            secure_boot=True,
            enable_tpm=True,
            usb_controllers=[usb_ctrl],
            usb_devices=[usb_kb],
        )

        setup_xml = generate_vm_xml(cfg, domain_uuid="11111111-2222-3333-4444-555555555555")
        # Simulate libvirt auto-injecting <audio id="1" type="spice"/> when defining setup XML
        setup_xml_with_libvirt_audio = setup_xml.replace(
            "</devices>", '  <audio id="1" type="spice"/>\n  </devices>'
        )
        root_setup = ET.fromstring(setup_xml_with_libvirt_audio)
        self.assertIsNotNone(root_setup.find("./devices/graphics"))
        self.assertIsNotNone(root_setup.find("./devices/audio"))
        self.assertIsNone(root_setup.find("./devices/hostdev"))

        pass_xml = switch_xml_mode(setup_xml_with_libvirt_audio, "passthrough", cfg)
        root_pass = ET.fromstring(pass_xml)
        self.assertEqual(root_pass.findtext("uuid"), "11111111-2222-3333-4444-555555555555")
        self.assertIsNone(root_pass.find("./devices/graphics"))
        self.assertIsNone(root_pass.find("./devices/video"))
        self.assertIsNone(root_pass.find("./devices/audio"))
        hostdevs = root_pass.findall("./devices/hostdev")
        # video + audio + usb_ctrl + usb_kb = 4 hostdevs
        self.assertEqual(len(hostdevs), 4)

        # Validate both XMLs against libvirt's official RelaxNG schema if virt-xml-validate is installed
        if shutil.which("virt-xml-validate"):
            with tempfile.TemporaryDirectory() as td:
                for name, xml_str in (("setup.xml", setup_xml), ("passthrough.xml", pass_xml)):
                    p = Path(td) / name
                    p.write_text(xml_str, encoding="utf-8")
                    proc = subprocess.run(
                        ["virt-xml-validate", str(p), "domain"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"virt-xml-validate failed for {name}:\n{proc.stdout}\n{proc.stderr}",
                    )


if __name__ == "__main__":
    unittest.main()
