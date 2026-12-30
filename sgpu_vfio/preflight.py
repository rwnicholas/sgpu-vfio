"""Preflight checks for single-GPU PCI passthrough readiness."""

from __future__ import annotations

from .models import CheckResult, GpuCandidate, GpuVendor, Severity, SystemReport


def run_preflight(
    report: SystemReport, selected_gpu: GpuCandidate | None = None
) -> list[CheckResult]:
    results: list[CheckResult] = []
    gpu = selected_gpu or (report.gpus[0] if report.gpus else None)

    # 1. CPU Virtualization
    if report.virtualization and report.kvm_device_exists:
        results.append(
            CheckResult(
                id="cpu_virt",
                title="CPU Virtualization & KVM",
                severity=Severity.PASS,
                detail=f"{report.virtualization} enabled ({report.cpu_model}); /dev/kvm is present.",
            )
        )
    else:
        results.append(
            CheckResult(
                id="cpu_virt",
                title="CPU Virtualization & KVM",
                severity=Severity.FAIL,
                detail=f"Virtualization={report.virtualization}, /dev/kvm exists={report.kvm_device_exists}.",
                remediation="Enable SVM (AMD) or VT-x (Intel) in UEFI/BIOS settings.",
            )
        )

    # 2. IOMMU Active
    if report.iommu_enabled:
        results.append(
            CheckResult(
                id="iommu_active",
                title="IOMMU Active",
                severity=Severity.PASS,
                detail=f"IOMMU enabled with {report.iommu_group_count} active groups.",
            )
        )
    else:
        param = "amd_iommu=on iommu=pt" if report.cpu_vendor == "AuthenticAMD" else "intel_iommu=on iommu=pt"
        results.append(
            CheckResult(
                id="iommu_active",
                title="IOMMU Active",
                severity=Severity.FAIL,
                detail="No IOMMU groups found in /sys/kernel/iommu_groups.",
                remediation=f"Enable IOMMU / VT-d in BIOS and add `{param}` via `sgpu-vfio bootloader`.",
            )
        )

    # 3. Kernel Boot Parameters
    cmdline_tokens = set(report.kernel_cmdline.split())
    recommended_missing: list[str] = []
    if "iommu=pt" not in cmdline_tokens:
        recommended_missing.append("iommu=pt")
    if report.cpu_vendor == "GenuineIntel" and "intel_iommu=on" not in cmdline_tokens:
        recommended_missing.append("intel_iommu=on")
    if not recommended_missing:
        results.append(
            CheckResult(
                id="kernel_cmdline",
                title="Kernel Boot Parameters",
                severity=Severity.PASS,
                detail=f"Recommended IOMMU flags present ({report.bootloader.value}).",
            )
        )
    else:
        results.append(
            CheckResult(
                id="kernel_cmdline",
                title="Kernel Boot Parameters",
                severity=Severity.WARN,
                detail=f"Missing recommended parameter(s): {', '.join(recommended_missing)} "
                f"(bootloader: {report.bootloader.value}).",
                remediation="Run `sudo sgpu-vfio apply --update-bootloader` (or inspect with `sgpu-vfio bootloader`).",
            )
        )

    # 4. GPU & IOMMU Group Isolation
    if gpu is None:
        results.append(
            CheckResult(
                id="gpu_isolation",
                title="GPU & IOMMU Isolation",
                severity=Severity.FAIL,
                detail="No discrete or integrated VGA/3D controller detected.",
            )
        )
    elif gpu.is_iommu_clean:
        fn_list = ", ".join(f"{d.slot} (group {d.iommu_group})" for d in gpu.all_gpu_devices)
        results.append(
            CheckResult(
                id="gpu_isolation",
                title="GPU & IOMMU Isolation",
                severity=Severity.PASS,
                detail=f"Clean isolation for {gpu.video.description}: {fn_list}.",
            )
        )
    else:
        extra = [
            f"{d.slot} ({d.device_class})"
            for d in gpu.group_devices
            if d.address not in {x.address for x in gpu.all_gpu_devices} and d.class_id != "0604"
        ]
        results.append(
            CheckResult(
                id="gpu_isolation",
                title="GPU & IOMMU Isolation",
                severity=Severity.FAIL,
                detail=f"GPU shares IOMMU group with non-GPU devices: {', '.join(extra)}.",
                remediation="Move GPU to primary CPU PCIe slot, enable ACS in BIOS, or use a kernel with ACS override.",
            )
        )

    # 5. GPU Reset Capability & Vendor Notes
    if gpu is not None:
        rm = gpu.video.reset_method or "unknown"
        if gpu.vendor == GpuVendor.AMD:
            results.append(
                CheckResult(
                    id="gpu_reset",
                    title="GPU Reset & Driver Notes",
                    severity=Severity.PASS if gpu.video.reset_method else Severity.WARN,
                    detail=f"AMD GPU ({gpu.video.id_pair}), reset_method=`{rm}`. "
                    "Will use deadlock-free sysfs unbind + `driver_override=vfio-pci` instead of `virsh` in hooks.",
                )
            )
        elif gpu.vendor == GpuVendor.NVIDIA:
            results.append(
                CheckResult(
                    id="gpu_reset",
                    title="GPU Reset & Driver Notes",
                    severity=Severity.WARN,
                    detail=f"NVIDIA GPU ({gpu.video.id_pair}), reset_method=`{rm}`. "
                    "Requires unloading nvidia kernel modules before detach; patched VBIOS ROM is often needed.",
                    remediation="Dump and patch VBIOS if you hit black screen or Error 43 (`sgpu-vfio vbios`).",
                )
            )
        else:
            results.append(
                CheckResult(
                    id="gpu_reset",
                    title="GPU Reset & Driver Notes",
                    severity=Severity.INFO,
                    detail=f"GPU vendor `{gpu.vendor.value}` ({gpu.video.id_pair}), reset_method=`{rm}`.",
                )
            )

    # 6. VFIO Kernel Modules
    results.append(
        CheckResult(
            id="vfio_modules",
            title="VFIO Kernel Modules",
            severity=Severity.PASS if report.vfio_modules_available else Severity.FAIL,
            detail="vfio_pci kernel module is available."
            if report.vfio_modules_available
            else "vfio_pci kernel module not found via modinfo.",
            remediation=None if report.vfio_modules_available else "Ensure your kernel includes VFIO PCI support.",
        )
    )

    # 7. QEMU / Libvirt / OVMF Stack
    missing_tools = []
    if not report.qemu_installed:
        missing_tools.append("qemu-system-x86_64")
    if not report.virsh_installed:
        missing_tools.append("virsh")
    if not report.ovmf_code:
        missing_tools.append("edk2-ovmf")
    if not missing_tools and report.libvirtd_active:
        results.append(
            CheckResult(
                id="virt_stack",
                title="QEMU, Libvirt & OVMF",
                severity=Severity.PASS,
                detail=f"QEMU/libvirt active; OVMF at {report.ovmf_code}.",
            )
        )
    else:
        detail_parts = []
        if missing_tools:
            detail_parts.append(f"Missing: {', '.join(missing_tools)}")
        if not report.libvirtd_active:
            detail_parts.append("libvirtd/virtqemud service is not active")
        results.append(
            CheckResult(
                id="virt_stack",
                title="QEMU, Libvirt & OVMF",
                severity=Severity.FAIL,
                detail="; ".join(detail_parts),
                remediation="Install qemu-full libvirt edk2-ovmf virt-manager and run `sudo systemctl enable --now libvirtd`.",
            )
        )

    # 8. Libvirt Default Network
    if report.libvirt_default_net_active and report.libvirt_default_net_autostart:
        results.append(
            CheckResult(
                id="libvirt_net",
                title="Libvirt Default Network",
                severity=Severity.PASS,
                detail="Libvirt `default` NAT network is active and set to autostart.",
            )
        )
    else:
        results.append(
            CheckResult(
                id="libvirt_net",
                title="Libvirt Default Network",
                severity=Severity.WARN,
                detail=f"default network active={report.libvirt_default_net_active}, "
                f"autostart={report.libvirt_default_net_autostart}.",
                remediation="Run `sudo virsh net-start default && sudo virsh net-autostart default` "
                "(automated by `sgpu-vfio apply`).",
            )
        )

    # 9. User Group Membership (libvirt)
    if "libvirt" in report.user_groups:
        results.append(
            CheckResult(
                id="libvirt_group",
                title="User Libvirt Permissions",
                severity=Severity.PASS,
                detail=f"User `{report.user_name}` is in the `libvirt` group.",
            )
        )
    else:
        results.append(
            CheckResult(
                id="libvirt_group",
                title="User Libvirt Permissions",
                severity=Severity.WARN,
                detail=f"User `{report.user_name}` is not in the `libvirt` group.",
                remediation=f"Run `sudo usermod -aG libvirt,kvm {report.user_name}` and re-login "
                "(automated by `sgpu-vfio apply`).",
            )
        )

    # 10. swtpm (Windows 11 TPM 2.0)
    if report.swtpm_installed:
        results.append(
            CheckResult(
                id="swtpm",
                title="TPM 2.0 Emulator (swtpm)",
                severity=Severity.PASS,
                detail="`swtpm` is installed (required for Windows 11 TPM 2.0 & DRM apps).",
            )
        )
    else:
        results.append(
            CheckResult(
                id="swtpm",
                title="TPM 2.0 Emulator (swtpm)",
                severity=Severity.WARN,
                detail="`swtpm` is not installed. Windows 11 requires TPM 2.0 (and Secure Boot).",
                remediation="Install with `sudo pacman -S swtpm`.",
            )
        )

    # 11. Display Manager Detection
    if report.display_manager:
        results.append(
            CheckResult(
                id="display_manager",
                title="Display Manager",
                severity=Severity.PASS,
                detail=f"Detected `{report.display_manager}` (session: {report.session_type or 'unknown'}).",
            )
        )
    else:
        results.append(
            CheckResult(
                id="display_manager",
                title="Display Manager",
                severity=Severity.WARN,
                detail="No systemd display-manager.service detected (TTY/manual startx/compositor session?).",
                remediation="Specify `--display-manager` explicitly if you use a display manager.",
            )
        )

    # 12. SSH Recovery Access
    if report.sshd_active:
        results.append(
            CheckResult(
                id="sshd_recovery",
                title="SSH Remote Recovery",
                severity=Severity.PASS,
                detail="`sshd` is active — you can debug or recover remotely if the screen goes dark.",
            )
        )
    else:
        results.append(
            CheckResult(
                id="sshd_recovery",
                title="SSH Remote Recovery",
                severity=Severity.WARN,
                detail="`sshd` is inactive. Strongly recommended before first single-GPU test!",
                remediation="Run `sudo systemctl enable --now sshd` so you can SSH from a phone/laptop if needed.",
            )
        )

    # 13. USB Passthrough Readiness
    clean_usb = [c for c in report.usb_controllers if c.is_iommu_clean]
    if clean_usb:
        desc = ", ".join(
            f"{c.device.slot} (group {c.device.iommu_group}, {len(c.attached_usb_devices)} devices)"
            for c in clean_usb
        )
        results.append(
            CheckResult(
                id="usb_passthrough",
                title="USB Input Passthrough",
                severity=Severity.PASS,
                detail=f"Isolated USB controller(s) available: {desc}; "
                f"{len(report.usb_devices)} individual USB devices also selectable.",
            )
        )
    else:
        results.append(
            CheckResult(
                id="usb_passthrough",
                title="USB Input Passthrough",
                severity=Severity.INFO,
                detail=f"No isolated USB PCI controller; use individual USB hostdev passthrough "
                f"({len(report.usb_devices)} USB devices detected).",
            )
        )

    # 14. Disk Space & RAM
    if report.ram_total_mib >= 12000 and report.free_disk_gib >= 80:
        results.append(
            CheckResult(
                id="resources",
                title="Host RAM & Disk Space",
                severity=Severity.PASS,
                detail=f"{report.ram_total_mib // 1024} GiB RAM, {report.free_disk_gib:.1f} GiB free disk space.",
            )
        )
    else:
        results.append(
            CheckResult(
                id="resources",
                title="Host RAM & Disk Space",
                severity=Severity.WARN,
                detail=f"{report.ram_total_mib // 1024} GiB RAM, {report.free_disk_gib:.1f} GiB free disk space.",
                remediation="Ensure at least 80 GiB free disk space for a Windows VM image.",
            )
        )

    return results
