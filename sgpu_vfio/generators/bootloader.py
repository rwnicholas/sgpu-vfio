"""Idempotent kernel boot parameter patching for Limine, GRUB, and systemd-boot."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from ..models import BootloaderType


@dataclass
class BootloaderPatch:
    bootloader: BootloaderType
    config_path: str
    original_content: str
    updated_content: str
    added_params: list[str]
    apply_command: list[str]

    @property
    def changed(self) -> bool:
        return self.original_content != self.updated_content

    @property
    def unified_diff(self) -> str:
        return "".join(
            difflib.unified_diff(
                self.original_content.splitlines(keepends=True),
                self.updated_content.splitlines(keepends=True),
                fromfile=f"{self.config_path} (current)",
                tofile=f"{self.config_path} (proposed)",
            )
        )


def recommended_kernel_params(
    cpu_vendor: str, disable_efifb: bool = False
) -> list[str]:
    params: list[str] = []
    if cpu_vendor == "GenuineIntel":
        params.append("intel_iommu=on")
    elif cpu_vendor == "AuthenticAMD":
        params.append("amd_iommu=on")
    params.append("iommu=pt")
    if disable_efifb:
        params.append("video=efifb:off")
    return params


def _merge_cmdline(existing: str, params: list[str]) -> tuple[str, list[str]]:
    tokens = existing.split()
    added: list[str] = []
    for p in params:
        if p not in tokens:
            tokens.append(p)
            added.append(p)
    return " ".join(tokens), added


def patch_bootloader_content(
    bootloader: BootloaderType,
    config_path: str,
    content: str,
    params: list[str],
) -> BootloaderPatch:
    """Return a BootloaderPatch without touching disk."""
    added_total: list[str] = []

    if bootloader == BootloaderType.LIMINE:
        # Match KERNEL_CMDLINE[default]+="..." or KERNEL_CMDLINE[default]="..."
        pattern = re.compile(
            r'^(KERNEL_CMDLINE\[default\]\+?=")([^"]*)(")\s*$', re.MULTILINE
        )
        m = pattern.search(content)
        if m:
            merged, added = _merge_cmdline(m.group(2), params)
            added_total = added
            updated = (
                content[: m.start()]
                + f"{m.group(1)}{merged}{m.group(3)}"
                + content[m.end() :]
            )
        else:
            # Append a KERNEL_CMDLINE[default]+= line if none existed
            added_total = list(params)
            suffix = "" if content.endswith("\n") or not content else "\n"
            updated = content + suffix + f'KERNEL_CMDLINE[default]+="{" ".join(params)}"\n'
        return BootloaderPatch(
            bootloader=bootloader,
            config_path=config_path,
            original_content=content,
            updated_content=updated,
            added_params=added_total,
            apply_command=["limine-update"],
        )

    if bootloader == BootloaderType.GRUB:
        pattern = re.compile(
            r'^(GRUB_CMDLINE_LINUX_DEFAULT=")([^"]*)(")\s*$', re.MULTILINE
        )
        m = pattern.search(content)
        if m:
            merged, added = _merge_cmdline(m.group(2), params)
            added_total = added
            updated = (
                content[: m.start()]
                + f"{m.group(1)}{merged}{m.group(3)}"
                + content[m.end() :]
            )
        else:
            added_total = list(params)
            suffix = "" if content.endswith("\n") or not content else "\n"
            updated = content + suffix + f'GRUB_CMDLINE_LINUX_DEFAULT="{" ".join(params)}"\n'
        return BootloaderPatch(
            bootloader=bootloader,
            config_path=config_path,
            original_content=content,
            updated_content=updated,
            added_params=added_total,
            apply_command=["grub-mkconfig", "-o", "/boot/grub/grub.cfg"],
        )

    if bootloader == BootloaderType.SYSTEMD_BOOT:
        pattern = re.compile(r"^(options\s+)(.+)$", re.MULTILINE)
        m = pattern.search(content)
        if m:
            merged, added = _merge_cmdline(m.group(2).strip(), params)
            added_total = added
            updated = content[: m.start()] + f"{m.group(1)}{merged}" + content[m.end() :]
        else:
            added_total = list(params)
            suffix = "" if content.endswith("\n") or not content else "\n"
            updated = content + suffix + f"options {' '.join(params)}\n"
        return BootloaderPatch(
            bootloader=bootloader,
            config_path=config_path,
            original_content=content,
            updated_content=updated,
            added_params=added_total,
            apply_command=[],
        )

    return BootloaderPatch(
        bootloader=bootloader,
        config_path=config_path,
        original_content=content,
        updated_content=content,
        added_params=[],
        apply_command=[],
    )
