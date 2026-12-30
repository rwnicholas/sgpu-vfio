# `sgpu-vfio` — Automated Single-GPU PCI Passthrough Console Tool

A safe, ArchWiki-aligned console application for setting up and managing **single-GPU PCI passthrough** with QEMU/KVM, OVMF, and libvirt on Arch / CachyOS Linux.

Implements the workflow from [ArchWiki: PCI passthrough via OVMF § GPU passthrough with only one GPU](https://wiki.archlinux.org/title/PCI_passthrough_via_OVMF#GPU_passthrough_with_only_one_GPU), with automatic hardware discovery, preflight diagnostics, deadlock-free `sysfs` hooks, single-elevation batching, emergency SSH recovery, and two-stage (`setup` ↔ `passthrough`) VM management.

## Key Features

* **Automatic Hardware & System Discovery (`inspect`, `doctor`):**
  * Detects CPU virtualization (AMD-V / VT-x), IOMMU groups & GPU isolation, GPU video + HDMI/DP audio functions, PCI reset methods, isolated USB PCI controllers, and attached USB devices.
  * Detects display managers (`plasmalogin.service`, `sddm`, `gdm`, `lightdm`, etc.), bootloaders (**Limine**, **GRUB**, **systemd-boot**), OVMF firmware, `libvirtd`, `swtpm`, and SSH recovery readiness.
  * All read-only queries use `virsh --readonly` (zero polkit/sudo prompts).
* **Deadlock-Free, Crash-Resilient Libvirt Hooks:**
  * Generates `/etc/libvirt/hooks/qemu` dispatcher and per-VM `prepare/begin/start.sh` + `release/end/revert.sh`.
  * Uses direct `sysfs` `unbind` + `driver_override=vfio-pci` + `drivers_probe` (never calls `virsh` inside libvirt hooks, avoiding `libvirtd` deadlocks).
  * Automatically terminates active Wayland/X11 `logind` sessions (`loginctl terminate-session`), stops GPU-holding system daemons (`lactd`, `coolercontrold`, `openrgb`, `dmemcg-booster-system`, `corectrl`, `ollama`) before unbinding, and checks `/dev/dri/*`, `/dev/kfd`, and the GPU's `/dev/i2c-*` buses—then restarts stopped services on revert.
  * Supports `--revert-action reboot` as a clean workaround for AMD Navi 32 DMCUB reset hangs on hot-rebind, plus a standalone `/usr/local/sbin/sgpu-vfio-recover` (with `--force-reboot`) for SSH/TTY recovery.
* **Two-Stage VM Workflow (`setup` ↔ `passthrough`) & Debugging Tools:**
  * Start in `setup` mode (virtual SPICE/QXL display, hooks parked) to install Windows + VirtIO drivers inside `virt-manager` without closing your Linux desktop.
  * Switch to `passthrough` mode with one command (`./sgpu-vfio switch-mode --vm <name> --mode passthrough ...`), including automatic **64 GiB OVMF PCI MMIO** (`opt/ovmf/X-PciMmio64Mb=65536`), multifunction GPU video+audio PCI layout, **`--extract-vbios`** (PCI `rom` with AMD ACPI `VFCT` fallback), and **`--debug-vnc` / `--vnc-lan`** to inspect guest Device Manager and install GPU drivers remotely.
* **Single-Elevation Batching:**
  * `apply`, `switch-mode`, `update-hooks`, `uninstall`, and `recover` batch all privileged operations under a single `sudo` prompt and back up overwritten files to `/var/lib/sgpu-vfio/backups/`.

## Quick Start

```bash
# 1. Inspect detected hardware, IOMMU groups, USB controllers, and bootloader
./sgpu-vfio inspect

# 2. Run preflight readiness audit
./sgpu-vfio doctor

# 3. Preview bootloader kernel parameter diff (Limine / GRUB / systemd-boot)
./sgpu-vfio bootloader

# 4. Run the interactive guided setup wizard
./sgpu-vfio wizard

# 5. Or generate a review bundle locally without root
./sgpu-vfio generate --vm win11-gpu --mode setup --out ./bundle

# 6. Apply everything in ONE single sudo elevation (preview first with --dry-run)
./sgpu-vfio apply \
  --vm win11-gpu \
  --mode setup \
  --usb-controller 0000:0c:00.3 \
  --secure-boot \
  --install-swtpm \
  --enable-sshd \
  --update-bootloader \
  --os-iso ~/Downloads/Win11.iso \
  --virtio-iso ~/Downloads/virtio-win.iso

# 7. After installing Windows + VirtIO drivers, switch to single-GPU passthrough:
./sgpu-vfio switch-mode \
  --vm win11-gpu \
  --mode passthrough \
  --usb-controller 0000:0c:00.3 \
  --extract-vbios \
  --revert-action reboot

# (Optional: add --debug-vnc or --vnc-lan --vnc-password mypass while installing guest GPU drivers)

# 8. Launch the VM
./sgpu-vfio launch --vm win11-gpu

# 9. View logs or recover over SSH
./sgpu-vfio logs --vm win11-gpu
sudo sgpu-vfio-recover            # or: sudo sgpu-vfio-recover --force-reboot
```

## Notes for AMD RDNA 3 (RX 7700 XT / 7800 XT)
* **Resizable BAR:** If Windows reports `Code 43` on the GPU in Device Manager, disable `Re-Size BAR Support` in motherboard UEFI while keeping `Above 4G Decoding` enabled.
* **Host Return (`DMCUB error`):** Some Navi 32 boards fail to hot-reinitialize `amdgpu` Display Core (DCN 3.2) on the same boot after Windows exits. Use `--revert-action reboot` so shutting down the VM cleanly reboots straight back into Linux.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
