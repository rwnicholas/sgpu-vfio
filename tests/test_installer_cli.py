"""Integration tests for bundle export, staging-root apply/rollback, and CLI commands."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sgpu_vfio.installer import (
    apply_plan,
    build_install_plan,
    set_vm_hooks_enabled,
    uninstall_vm_hooks,
    write_bundle,
)
from sgpu_vfio.models import HookConfig, VMConfig
from tests.test_preflight import make_sample_report

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestInstallerAndCLI(unittest.TestCase):
    def test_bundle_apply_toggle_and_uninstall_in_staging_root(self) -> None:
        report = make_sample_report()
        gpu = report.gpus[0]
        hook_cfg = HookConfig(vm_name="win11-gpu", gpu=gpu, display_manager="plasmalogin.service")
        vm_cfg = VMConfig(name="win11-gpu", gpu=gpu, mode="setup")
        plan = build_install_plan(report, hook_cfg, vm_cfg, update_bootloader=False)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bundle_dir = td_path / "bundle"
            written = write_bundle(plan, bundle_dir)
            self.assertGreaterEqual(len(written), 8)

            # In setup mode, start.sh must NOT be executable
            b_start = bundle_dir / "etc/libvirt/hooks/qemu.d/win11-gpu/prepare/begin/start.sh"
            self.assertTrue(b_start.is_file())
            self.assertFalse(os.access(b_start, os.X_OK))

            # Apply into isolated staging root
            stage_root = td_path / "stage_root"
            acts = apply_plan(plan, dry_run=False, root=stage_root, run_commands=False)
            self.assertTrue(any("Wrote" in a for a in acts))

            s_start = stage_root / "etc/libvirt/hooks/qemu.d/win11-gpu/prepare/begin/start.sh"
            s_revert = stage_root / "etc/libvirt/hooks/qemu.d/win11-gpu/release/end/revert.sh"
            self.assertFalse(os.access(s_start, os.X_OK))

            # Enabling hooks makes them executable
            set_vm_hooks_enabled("win11-gpu", True, root=stage_root)
            self.assertTrue(os.access(s_start, os.X_OK))
            self.assertTrue(os.access(s_revert, os.X_OK))

            # Re-applying creates a backup of existing files
            acts2 = apply_plan(plan, dry_run=False, root=stage_root, run_commands=False)
            self.assertTrue(any("Backed up" in a for a in acts2))

            # Uninstall removes VM hook and metadata dirs cleanly
            u_acts = uninstall_vm_hooks("win11-gpu", dry_run=False, root=stage_root)
            self.assertTrue(any("Removed directory" in a for a in u_acts))
            self.assertFalse(s_start.exists())

    def test_cli_readonly_and_generate_commands(self) -> None:
        wrapper = PROJECT_ROOT / "sgpu-vfio"
        for args in (
            ["--version"],
            ["--no-color", "inspect"],
            ["--no-color", "doctor"],
            ["--no-color", "bootloader"],
        ):
            proc = subprocess.run(
                [sys.executable, str(wrapper), *args],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"CLI {args} failed:\n{proc.stdout}\n{proc.stderr}")

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "gen"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(wrapper),
                    "--no-color",
                    "generate",
                    "--vm",
                    "test-vm",
                    "--mode",
                    "passthrough",
                    "--out",
                    str(out_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"generate failed:\n{proc.stdout}\n{proc.stderr}")
            self.assertTrue((out_dir / "etc/libvirt/hooks/qemu").is_file())
            self.assertTrue((out_dir / "etc/libvirt/hooks/qemu.d/test-vm/prepare/begin/start.sh").is_file())
            self.assertTrue(os.access(out_dir / "etc/libvirt/hooks/qemu.d/test-vm/prepare/begin/start.sh", os.X_OK))


    def test_single_elevation_batch_ordering_and_no_auto_elevate(self) -> None:
        report = make_sample_report()
        gpu = report.gpus[0]
        hook_cfg = HookConfig(vm_name="win11-gpu", gpu=gpu, display_manager="plasmalogin.service")
        vm_cfg = VMConfig(name="win11-gpu", gpu=gpu, mode="setup", enable_tpm=True)
        plan = build_install_plan(
            report,
            hook_cfg,
            vm_cfg,
            install_swtpm=True,
            enable_sshd=True,
        )
        cmd_bins = [cmd[0] for _, cmd in plan.commands]
        self.assertIn("pacman", cmd_bins)
        self.assertIn("systemctl", cmd_bins)
        self.assertIn("virsh", cmd_bins)
        # swtpm install must come before `virsh define` in the same batch
        define_idx = next(i for i, (_, c) in enumerate(plan.commands) if c[:1] == ["virsh"] and "define" in c)
        self.assertLess(cmd_bins.index("pacman"), define_idx)

        if os.geteuid() != 0:
            wrapper = PROJECT_ROOT / "sgpu-vfio"
            proc = subprocess.run(
                [sys.executable, str(wrapper), "--no-color", "apply", "--vm", "test-vm", "--yes", "--no-auto-elevate"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("no-auto-elevate", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
