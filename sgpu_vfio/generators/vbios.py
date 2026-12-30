"""VBIOS ROM extraction helpers (PCI sysfs rom + AMD ACPI VFCT fallback)."""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from textwrap import dedent

from ..models import GpuCandidate


def extract_vbios_from_vfct(vfct_bytes: bytes) -> bytes | None:
    """Locate and extract the embedded PCI Option ROM (0x55 0xAA ... PCIR) inside an AMD ACPI VFCT table."""
    idx = 0
    while True:
        pos = vfct_bytes.find(b"\x55\xaa", idx)
        if pos == -1:
            return None
        # Standard PCI Option ROM header has 'PCIR' pointer at offset 0x18 (2 bytes LE)
        if pos + 0x1A <= len(vfct_bytes):
            pcir_off = int.from_bytes(vfct_bytes[pos + 0x18 : pos + 0x1A], "little")
            if pos + pcir_off + 4 <= len(vfct_bytes) and vfct_bytes[pos + pcir_off : pos + pcir_off + 4] == b"PCIR":
                return vfct_bytes[pos:]
        idx = pos + 2


def extract_vbios_live(pci_addr: str, output_path: Path) -> tuple[bool, str]:
    """Extract VBIOS ROM for `pci_addr` (requires root): tries sysfs `rom`, then ACPI `VFCT`."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    rom_sysfs = Path(f"/sys/bus/pci/devices/{pci_addr}/rom")

    # 1. Try PCI ROM BAR directly
    if rom_sysfs.exists():
        try:
            rom_sysfs.write_text("1", encoding="utf-8")
            try:
                data = rom_sysfs.read_bytes()
            finally:
                try:
                    rom_sysfs.write_text("0", encoding="utf-8")
                except OSError:
                    pass
            if len(data) >= 32768 and data[:2] == b"\x55\xaa":
                output_path.write_bytes(data)
                os.chmod(output_path, 0o644)
                return True, f"Extracted {len(data)} bytes from {rom_sysfs} -> {output_path}"
        except OSError:
            pass

    # 2. Fallback: AMD ACPI VFCT table (clean, unshadowed UEFI GOP VBIOS)
    vfct_path = Path("/sys/firmware/acpi/tables/VFCT")
    if vfct_path.is_file():
        try:
            vfct = vfct_path.read_bytes()
            rom = extract_vbios_from_vfct(vfct)
            if rom and len(rom) >= 32768:
                output_path.write_bytes(rom)
                os.chmod(output_path, 0o644)
                return True, f"Extracted {len(rom)} bytes from ACPI VFCT -> {output_path}"
        except OSError as exc:
            return False, f"Failed reading {vfct_path}: {exc}"

    return False, f"Could not extract a valid 0x55AA VBIOS ROM from {rom_sysfs} or {vfct_path}."


def render_vbios_dump_script(gpu: GpuCandidate, output_path: str) -> str:
    """Generate a safe root script to dump the GPU VBIOS ROM from sysfs (with VFCT fallback)."""
    pci = gpu.video.address
    return dedent(
        f"""\
        #!/usr/bin/env bash
        # Managed by sgpu-vfio: Dump VBIOS ROM for {gpu.video.description} ({pci})
        set -euo pipefail

        if [ "$(id -u)" -ne 0 ]; then
            echo "Run as root: sudo $0" >&2
            exit 1
        fi

        PCI_ADDR={shlex.quote(pci)}
        OUT_FILE={shlex.quote(output_path)}
        ROM_SYSFS="/sys/bus/pci/devices/$PCI_ADDR/rom"

        mkdir -p "$(dirname "$OUT_FILE")"
        if [ -e "$ROM_SYSFS" ]; then
            echo 1 > "$ROM_SYSFS" || true
            trap 'echo 0 > "$ROM_SYSFS" 2>/dev/null || true' EXIT
            if cat "$ROM_SYSFS" > "$OUT_FILE" 2>/dev/null && [ -s "$OUT_FILE" ]; then
                chmod 644 "$OUT_FILE"
                echo "Saved VBIOS ROM ($(stat -c%s "$OUT_FILE") bytes) to $OUT_FILE"
                exit 0
            fi
        fi

        echo "PCI rom sysfs dump failed; trying ACPI VFCT fallback..."
        python3 -c '
from pathlib import Path
vfct = Path("/sys/firmware/acpi/tables/VFCT").read_bytes()
pos = vfct.find(b"\\x55\\xaa")
assert pos != -1, "No 0x55AA ROM signature in VFCT"
Path({output_path!r}).write_bytes(vfct[pos:])
print("Saved VFCT VBIOS ROM:", len(vfct) - pos, "bytes")
'
        chmod 644 "$OUT_FILE"
        """
    )
