"""Libvirt QEMU hook dispatcher, deadlock-free sysfs start/revert scripts, and recovery script."""

from __future__ import annotations

import shlex
from textwrap import dedent

from ..models import GpuVendor, HookConfig


def render_hook_dispatcher() -> str:
    """Render `/etc/libvirt/hooks/qemu` dispatcher (ArchWiki / PassthroughPOST pattern)."""
    return dedent(
        """\
        #!/usr/bin/env bash
        # Managed by sgpu-vfio
        # Libvirt QEMU hook dispatcher: runs executable scripts under
        # /etc/libvirt/hooks/qemu.d/<guest_name>/<operation>/<sub_operation>/

        GUEST_NAME="${1:-}"
        HOOK_NAME="${2:-}"
        STATE_NAME="${3:-}"
        MISC="${*:4}"

        BASEDIR="$(dirname "$0")"
        HOOKPATH="$BASEDIR/qemu.d/$GUEST_NAME/$HOOK_NAME/$STATE_NAME"

        set -e

        if [ -f "$HOOKPATH" ] && [ -x "$HOOKPATH" ]; then
            "$HOOKPATH" "$GUEST_NAME" "$HOOK_NAME" "$STATE_NAME" "$MISC"
        elif [ -d "$HOOKPATH" ]; then
            while IFS= read -r -d '' file; do
                if [ -x "$file" ]; then
                    "$file" "$GUEST_NAME" "$HOOK_NAME" "$STATE_NAME" "$MISC"
                fi
            done < <(find -L "$HOOKPATH" -maxdepth 1 -type f -print0 | sort -z)
        fi
        """
    )


def render_kvm_conf(cfg: HookConfig) -> str:
    """Render per-VM configuration sourced by start.sh, revert.sh, and recovery."""
    pci_devices = list(cfg.gpu.all_gpu_devices) + list(cfg.extra_pci_devices)
    pci_addr_list = " ".join(d.address for d in pci_devices)
    audio_pci = cfg.gpu.audio.address if cfg.gpu.audio else ""

    lines = [
        "# Managed by sgpu-vfio",
        f"VM_NAME={shlex.quote(cfg.vm_name)}",
        f"GPU_VENDOR={shlex.quote(cfg.gpu.vendor.value)}",
        f"DISPLAY_MANAGER={shlex.quote(cfg.display_manager)}",
        f"PCI_GPU_VIDEO={shlex.quote(cfg.gpu.video.address)}",
        f"PCI_GPU_AUDIO={shlex.quote(audio_pci)}",
        f"PCI_PASSTHROUGH_DEVICES=({pci_addr_list})",
        f"UNLOAD_GPU_DRIVER={'1' if cfg.unload_gpu_driver else '0'}",
        f"STOP_AUDIO_DAEMONS={'1' if cfg.stop_audio_daemons else '0'}",
        f"SLEEP_AFTER_DM_STOP={cfg.sleep_after_dm_stop}",
        f"SLEEP_BEFORE_DM_START={cfg.sleep_before_dm_start}",
        f"REVERT_ACTION={shlex.quote(cfg.revert_action)}",
        f"LOG_FILE={shlex.quote(cfg.log_file)}",
    ]
    return "\n".join(lines) + "\n"


def render_start_hook(cfg: HookConfig, conf_path: str) -> str:
    """Render `prepare/begin/start.sh` using deadlock-free sysfs driver_override (NO virsh calls)."""
    return dedent(
        f"""\
        #!/usr/bin/env bash
        # Managed by sgpu-vfio (prepare/begin hook for {cfg.vm_name})
        # Uses direct sysfs unbind + driver_override + drivers_probe (never calls virsh inside a hook).
        set -euo pipefail

        CONF_FILE={shlex.quote(conf_path)}
        # shellcheck source=/dev/null
        source "$CONF_FILE"

        STATE_DIR="/run/single-gpu-vfio"
        STATE_FILE="$STATE_DIR/${{VM_NAME}}.state"
        mkdir -p "$(dirname "$LOG_FILE")" "$STATE_DIR"

        log() {{
            local msg="[$(date -Is)] [start:${{VM_NAME}}] $*"
            echo "$msg" >> "$LOG_FILE"
            logger -t single-gpu-vfio "$msg" 2>/dev/null || true
        }}

        bind_device_to_vfio() {{
            local dev="$1"
            local dev_path="/sys/bus/pci/devices/$dev"
            if [ ! -e "$dev_path" ]; then
                log "ERROR: PCI device $dev not found in sysfs"
                return 1
            fi
            local cur_drv=""
            if [ -L "$dev_path/driver" ]; then
                cur_drv="$(basename "$(readlink -f "$dev_path/driver")")"
            fi
            if [ "$cur_drv" = "vfio-pci" ]; then
                log "PCI device $dev is already bound to vfio-pci"
                return 0
            fi
            if [ -n "$cur_drv" ]; then
                log "Unbinding $dev from $cur_drv"
                echo "$dev" > "$dev_path/driver/unbind"
            fi
            if [ "$dev" = "$PCI_GPU_VIDEO" ] && [ "$GPU_VENDOR" = "amd" ]; then
                log "Unloading amdgpu module after unbind for clean GPU handoff"
                modprobe -r amdgpu >> "$LOG_FILE" 2>&1 || log "WARN: modprobe -r amdgpu skipped (still in use); continuing."
            fi
            log "Setting driver_override=vfio-pci and probing $dev"
            echo "vfio-pci" > "$dev_path/driver_override"
            echo "$dev" > /sys/bus/pci/drivers_probe
        }}

        rebind_device_to_host() {{
            local dev="$1"
            local dev_path="/sys/bus/pci/devices/$dev"
            [ -e "$dev_path" ] || return 0
            echo "" > "$dev_path/driver_override" 2>/dev/null || true
            if [ -L "$dev_path/driver" ]; then
                local cur_drv
                cur_drv="$(basename "$(readlink -f "$dev_path/driver")")"
                if [ "$cur_drv" = "vfio-pci" ]; then
                    echo "$dev" > /sys/bus/pci/drivers/vfio-pci/unbind 2>/dev/null || true
                fi
            fi
            echo "$dev" > /sys/bus/pci/drivers_probe 2>/dev/null || true
        }}

        # Safety trap: if preparation fails before QEMU starts, restore host display
        recover_on_error() {{
            local exit_code=$?
            log "ERROR: start.sh failed with exit code $exit_code; attempting host recovery..."
            set +e
            if [ "$UNLOAD_GPU_DRIVER" = "1" ]; then
                if [ "$GPU_VENDOR" = "amd" ]; then
                    modprobe amdgpu >> "$LOG_FILE" 2>&1 || true
                elif [ "$GPU_VENDOR" = "nvidia" ]; then
                    modprobe nvidia nvidia_modeset nvidia_uvm nvidia_drm >> "$LOG_FILE" 2>&1 || true
                fi
            fi
            for (( idx=${{#PCI_PASSTHROUGH_DEVICES[@]}}-1; idx>=0; idx-- )); do
                rebind_device_to_host "${{PCI_PASSTHROUGH_DEVICES[$idx]}}"
            done
            for vt in /sys/class/vtconsole/vtcon*; do
                [ -w "$vt/bind" ] && echo 1 > "$vt/bind" 2>/dev/null || true
            done
            if [ -n "$DISPLAY_MANAGER" ]; then
                systemctl start "$DISPLAY_MANAGER" >> "$LOG_FILE" 2>&1 || true
            fi
            for svc in "${{STOPPED_GPU_SERVICES[@]:-}}"; do
                [ -n "$svc" ] && systemctl start "$svc" >> "$LOG_FILE" 2>&1 || true
            done
            log "Emergency recovery finished; aborting VM launch."
            exit "$exit_code"
        }}
        trap recover_on_error ERR

        log "=== Beginning single-GPU passthrough preparation ==="
        : > "$STATE_FILE"

        # Helper: return PIDs holding /dev/dri/*, /dev/kfd, or this GPU's /dev/i2c-* buses
        # (excluding PID 1, systemd-logind, and this hook)
        list_dri_holders() {{
            command -v fuser >/dev/null 2>&1 || return 0
            local dev_nodes=(/dev/dri/card* /dev/dri/renderD*)
            [ -e /dev/kfd ] && dev_nodes+=(/dev/kfd)
            local i2c_dir i2c_name
            for i2c_dir in "/sys/bus/pci/devices/$PCI_GPU_VIDEO"/i2c-*; do
                [ -d "$i2c_dir" ] || continue
                i2c_name="$(basename "$i2c_dir")"
                [ -e "/dev/$i2c_name" ] && dev_nodes+=("/dev/$i2c_name")
            done
            local raw pid comm
            raw="$(fuser "${{dev_nodes[@]}}" 2>/dev/null || true)"
            local out=()
            for pid in $raw; do
                pid="${{pid//[^0-9]/}}"
                [ -n "$pid" ] || continue
                [ "$pid" -eq 1 ] && continue
                [ "$pid" -eq $$ ] && continue
                [ "$pid" -eq "$PPID" ] && continue
                comm="$(cat "/proc/$pid/comm" 2>/dev/null || true)"
                [ "$comm" = "systemd-logind" ] && continue
                out+=("$pid")
            done
            if [ "${{#out[@]}}" -gt 0 ]; then
                printf '%s\n' "${{out[@]}}" | sort -u
            fi
        }}

        # 0. Stop known system daemons that hold GPU DRM/hwmon/I2C/KFD handles
        GPU_DAEMONS=(
            lactd.service
            coolercontrold.service
            openrgb.service
            dmemcg-booster-system.service
            corectrl.service
            ollama.service
        )
        STOPPED_GPU_SERVICES=()
        for svc in "${{GPU_DAEMONS[@]}}"; do
            if systemctl is-active --quiet "$svc"; then
                log "Stopping GPU-holding service: $svc"
                systemctl stop "$svc" >> "$LOG_FILE" 2>&1 || true
                STOPPED_GPU_SERVICES+=("$svc")
            fi
        done
        echo "STOPPED_GPU_SERVICES=(${{STOPPED_GPU_SERVICES[*]}})" >> "$STATE_FILE"

        # 1. Stop display manager cleanly and wait until inactive
        if [ -n "$DISPLAY_MANAGER" ] && systemctl is-active --quiet "$DISPLAY_MANAGER"; then
            log "Stopping display manager: $DISPLAY_MANAGER"
            echo "DM_WAS_ACTIVE=1" >> "$STATE_FILE"
            systemctl stop "$DISPLAY_MANAGER" >> "$LOG_FILE" 2>&1
            for _ in $(seq 1 30); do
                if ! systemctl is-active --quiet "$DISPLAY_MANAGER"; then
                    break
                fi
                sleep 0.5
            done
        else
            echo "DM_WAS_ACTIVE=0" >> "$STATE_FILE"
            log "Display manager '$DISPLAY_MANAGER' not active; continuing."
        fi

        # 1b. Terminate active Wayland/X11 logind sessions (required for plasmalogin / KDE / GNOME)
        if command -v loginctl >/dev/null 2>&1; then
            while read -r sid _uid _user _rest; do
                [ -n "$sid" ] || continue
                stype="$(loginctl show-session "$sid" -p Type --value 2>/dev/null || true)"
                if [ "$stype" = "wayland" ] || [ "$stype" = "x11" ]; then
                    log "Terminating graphical session $sid (type=$stype, user=$_user)"
                    loginctl terminate-session "$sid" >> "$LOG_FILE" 2>&1 || true
                fi
            done < <(loginctl list-sessions --no-legend 2>/dev/null || true)
        fi

        # Optional: stop user audio daemons holding HDMI/DP audio
        if [ "$STOP_AUDIO_DAEMONS" = "1" ]; then
            log "Stopping user pipewire/pulseaudio instances holding GPU audio..."
            pkill -TERM -x pipewire 2>/dev/null || true
            pkill -TERM -x wireplumber 2>/dev/null || true
            pkill -TERM -x pulseaudio 2>/dev/null || true
            sleep 1
        fi

        # 1c. Wait for /dev/dri holders to exit; TERM then KILL any lingering GUI processes
        for _ in $(seq 1 12); do
            DRI_PIDS="$(list_dri_holders)"
            [ -z "$DRI_PIDS" ] && break
            sleep 0.5
        done

        DRI_PIDS="$(list_dri_holders)"
        if [ -n "$DRI_PIDS" ]; then
            DRI_DESC="$(ps -o pid=,comm= -p "$(echo "$DRI_PIDS" | tr '\n' ',' | sed 's/,$//')" 2>/dev/null | tr '\n' '; ' || true)"
            log "Sending SIGTERM to processes still holding /dev/dri: $DRI_DESC"
            # shellcheck disable=SC2086
            kill -TERM $DRI_PIDS 2>/dev/null || true
            for _ in $(seq 1 10); do
                DRI_PIDS="$(list_dri_holders)"
                [ -z "$DRI_PIDS" ] && break
                sleep 0.5
            done
        fi

        DRI_PIDS="$(list_dri_holders)"
        if [ -n "$DRI_PIDS" ]; then
            DRI_DESC="$(ps -o pid=,comm= -p "$(echo "$DRI_PIDS" | tr '\n' ',' | sed 's/,$//')" 2>/dev/null | tr '\n' '; ' || true)"
            log "Sending SIGKILL to stubborn processes still holding /dev/dri: $DRI_DESC"
            # shellcheck disable=SC2086
            kill -KILL $DRI_PIDS 2>/dev/null || true
            for _ in $(seq 1 6); do
                DRI_PIDS="$(list_dri_holders)"
                [ -z "$DRI_PIDS" ] && break
                sleep 0.5
            done
        fi

        DRI_PIDS="$(list_dri_holders)"
        if [ -n "$DRI_PIDS" ]; then
            log "ERROR: Processes still holding /dev/dri after SIGKILL ($DRI_PIDS); aborting to prevent kernel unbind hang."
            false
        fi

        # 2. Dynamically unbind only currently bound VTconsoles and save state
        BOUND_VTCONS=()
        for vt in /sys/class/vtconsole/vtcon*; do
            [ -f "$vt/bind" ] || continue
            if [ "$(cat "$vt/bind" 2>/dev/null || echo 0)" = "1" ]; then
                vt_name="$(basename "$vt")"
                log "Unbinding VTconsole: $vt_name"
                echo 0 > "$vt/bind"
                BOUND_VTCONS+=("$vt_name")
            fi
        done
        echo "BOUND_VTCONS=(${{BOUND_VTCONS[*]}})" >> "$STATE_FILE"

        # 3. Dynamically unbind active EFI/simple framebuffers if bound
        UNBOUND_FBS=()
        if [ -e /sys/bus/platform/drivers/efi-framebuffer/efi-framebuffer.0 ]; then
            log "Unbinding efi-framebuffer.0"
            echo efi-framebuffer.0 > /sys/bus/platform/drivers/efi-framebuffer/unbind
            UNBOUND_FBS+=("efi-framebuffer:efi-framebuffer.0")
        fi
        if [ -e /sys/bus/platform/drivers/simple-framebuffer/simple-framebuffer.0 ]; then
            log "Unbinding simple-framebuffer.0"
            echo simple-framebuffer.0 > /sys/bus/platform/drivers/simple-framebuffer/unbind
            UNBOUND_FBS+=("simple-framebuffer:simple-framebuffer.0")
        fi
        echo "UNBOUND_FBS=(${{UNBOUND_FBS[*]}})" >> "$STATE_FILE"

        sleep "$SLEEP_AFTER_DM_STOP"

        # 4. Optional kernel driver unload (required for NVIDIA; optional for AMD)
        if [ "$UNLOAD_GPU_DRIVER" = "1" ]; then
            if [ "$GPU_VENDOR" = "nvidia" ]; then
                log "Unloading NVIDIA kernel modules..."
                modprobe -r nvidia_drm nvidia_modeset nvidia_uvm nvidia >> "$LOG_FILE" 2>&1 || true
            elif [ "$GPU_VENDOR" = "amd" ]; then
                log "Unloading amdgpu kernel module..."
                modprobe -r amdgpu >> "$LOG_FILE" 2>&1 || log "WARN: modprobe -r amdgpu returned non-zero; proceeding with sysfs unbind."
            fi
        fi

        # 5. Load VFIO kernel modules
        log "Loading VFIO kernel modules"
        modprobe vfio
        modprobe vfio_pci
        modprobe vfio_iommu_type1

        # 6. Unbind GPU, GPU audio, and any extra PCI devices via sysfs and bind to vfio-pci
        for dev in "${{PCI_PASSTHROUGH_DEVICES[@]}}"; do
            bind_device_to_vfio "$dev"
        done

        log "=== Preparation complete; handing GPU to QEMU/KVM ==="
        """
    )


def render_revert_hook(cfg: HookConfig, conf_path: str) -> str:
    """Render `release/end/revert.sh` using deadlock-free sysfs rebind (NO virsh calls)."""
    return dedent(
        f"""\
        #!/usr/bin/env bash
        # Managed by sgpu-vfio (release/end hook for {cfg.vm_name})
        # Note: intentionally omits `set -e` so partial teardown failures never block display recovery.
        set -u

        CONF_FILE={shlex.quote(conf_path)}
        # shellcheck source=/dev/null
        source "$CONF_FILE"

        STATE_DIR="/run/single-gpu-vfio"
        STATE_FILE="$STATE_DIR/${{VM_NAME}}.state"
        mkdir -p "$(dirname "$LOG_FILE")"

        log() {{
            local msg="[$(date -Is)] [revert:${{VM_NAME}}] $*"
            echo "$msg" >> "$LOG_FILE"
            logger -t single-gpu-vfio "$msg" 2>/dev/null || true
        }}

        log "=== Beginning host GPU reclamation ==="

        if [ "${{REVERT_ACTION:-rebind}}" = "reboot" ]; then
            log "REVERT_ACTION=reboot: skipping amdgpu hot-rebind (avoids Navi DMCUB hang) and rebooting host cleanly..."
            rm -f "$STATE_FILE"
            sync
            # Run reboot detached so libvirt release hook exits cleanly
            systemd-run --no-block --unit=sgpu-vfio-reboot /usr/bin/systemctl reboot >> "$LOG_FILE" 2>&1 || /usr/bin/systemctl reboot --no-block || true
            exit 0
        fi

        DM_WAS_ACTIVE=1
        BOUND_VTCONS=()
        UNBOUND_FBS=()
        STOPPED_GPU_SERVICES=()
        if [ -f "$STATE_FILE" ]; then
            # shellcheck source=/dev/null
            source "$STATE_FILE"
        fi

        # 1. Clear driver_override and unbind vfio-pci from all passthrough devices first
        for (( idx=${{#PCI_PASSTHROUGH_DEVICES[@]}}-1; idx>=0; idx-- )); do
            dev="${{PCI_PASSTHROUGH_DEVICES[$idx]}}"
            dev_path="/sys/bus/pci/devices/$dev"
            if [ -e "$dev_path" ]; then
                log "Unbinding vfio-pci and clearing driver_override: $dev"
                echo "" > "$dev_path/driver_override" 2>/dev/null || true
                if [ -L "$dev_path/driver" ]; then
                    cur_drv="$(basename "$(readlink -f "$dev_path/driver")")"
                    if [ "$cur_drv" = "vfio-pci" ]; then
                        echo "$dev" > /sys/bus/pci/drivers/vfio-pci/unbind 2>/dev/null || log "WARN: failed to unbind $dev from vfio-pci"
                    fi
                fi
            fi
        done

        # Optionally unload vfio-pci if unused
        modprobe -r vfio_pci >> "$LOG_FILE" 2>&1 || true

        # 2. Trigger clean PCI bus reset on GPU while unbound, then reload host GPU driver
        if [ -w "/sys/bus/pci/devices/$PCI_GPU_VIDEO/reset" ]; then
            log "Issuing clean PCI bus reset on $PCI_GPU_VIDEO before rebinding host driver"
            echo 1 > "/sys/bus/pci/devices/$PCI_GPU_VIDEO/reset" 2>> "$LOG_FILE" || true
            sleep 1
        fi

        if [ "$GPU_VENDOR" = "nvidia" ]; then
            log "Reloading NVIDIA kernel modules"
            modprobe nvidia >> "$LOG_FILE" 2>&1 || true
            modprobe nvidia_modeset >> "$LOG_FILE" 2>&1 || true
            modprobe nvidia_uvm >> "$LOG_FILE" 2>&1 || true
            modprobe nvidia_drm >> "$LOG_FILE" 2>&1 || true
        elif [ "$GPU_VENDOR" = "amd" ]; then
            log "Ensuring amdgpu kernel module is loaded"
            modprobe amdgpu >> "$LOG_FILE" 2>&1 || true
        fi

        # 3. Re-probe native drivers in reverse order
        for (( idx=${{#PCI_PASSTHROUGH_DEVICES[@]}}-1; idx>=0; idx-- )); do
            dev="${{PCI_PASSTHROUGH_DEVICES[$idx]}}"
            if [ -e "/sys/bus/pci/devices/$dev" ]; then
                log "Probing native host driver for $dev"
                echo "$dev" > /sys/bus/pci/drivers_probe 2>/dev/null || log "WARN: drivers_probe failed for $dev"
            fi
        done

        sleep "$SLEEP_BEFORE_DM_START"

        # 3. Rebind framebuffers if previously unbound (skip for NVIDIA proprietary driver)
        if [ "$GPU_VENDOR" != "nvidia" ] && [ "${{#UNBOUND_FBS[@]}}" -gt 0 ]; then
            for entry in "${{UNBOUND_FBS[@]}}"; do
                drv="${{entry%%:*}}"
                dev="${{entry##*:}}"
                if [ -w "/sys/bus/platform/drivers/$drv/bind" ] && [ ! -e "/sys/bus/platform/drivers/$drv/$dev" ]; then
                    log "Rebinding $dev to $drv"
                    echo "$dev" > "/sys/bus/platform/drivers/$drv/bind" 2>/dev/null || true
                fi
            done
        fi

        # 4. Rebind VTconsoles
        if [ "${{#BOUND_VTCONS[@]}}" -gt 0 ]; then
            for vt_name in "${{BOUND_VTCONS[@]}}"; do
                if [ -w "/sys/class/vtconsole/$vt_name/bind" ]; then
                    log "Rebinding VTconsole: $vt_name"
                    echo 1 > "/sys/class/vtconsole/$vt_name/bind" 2>/dev/null || true
                fi
            done
        else
            for vt in /sys/class/vtconsole/vtcon*; do
                if [ -w "$vt/bind" ]; then
                    echo 1 > "$vt/bind" 2>/dev/null || true
                fi
            done
        fi

        # 5. Restart display manager
        if [ -n "$DISPLAY_MANAGER" ] && [ "$DM_WAS_ACTIVE" = "1" ]; then
            log "Starting display manager: $DISPLAY_MANAGER"
            systemctl start "$DISPLAY_MANAGER" >> "$LOG_FILE" 2>&1 || log "ERROR: failed to start $DISPLAY_MANAGER"
        fi

        # 6. Restart any GPU monitoring/control services that were stopped in start.sh
        if [ "${{#STOPPED_GPU_SERVICES[@]}}" -gt 0 ]; then
            for svc in "${{STOPPED_GPU_SERVICES[@]}}"; do
                log "Restarting GPU service: $svc"
                systemctl start "$svc" >> "$LOG_FILE" 2>&1 || log "WARN: failed to restart $svc"
            done
        fi

        rm -f "$STATE_FILE"
        log "=== Host GPU reclamation complete ==="
        """
    )


def render_recovery_script(cfg: HookConfig, conf_path: str) -> str:
    """Render standalone `/usr/local/sbin/sgpu-vfio-recover` for SSH/TTY emergency recovery."""
    return dedent(
        f"""\
        #!/usr/bin/env bash
        # Managed by sgpu-vfio: Emergency host display recovery script
        # Run as root over SSH or TTY if a VM crash leaves the display blank.
        set -u

        if [ "$(id -u)" -ne 0 ]; then
            echo "Please run as root (sudo sgpu-vfio-recover)" >&2
            exit 1
        fi

        if [ "${{1:-}}" = "--force-reboot" ]; then
            echo "[recover] Syncing filesystems and forcing immediate reboot..."
            sync
            systemctl reboot --force
            exit 0
        fi

        CONF_FILE={shlex.quote(conf_path)}
        if [ -f "$CONF_FILE" ]; then
            # shellcheck source=/dev/null
            source "$CONF_FILE"
        else
            echo "Config $CONF_FILE not found; attempting generic recovery..."
            DISPLAY_MANAGER={shlex.quote(cfg.display_manager)}
            GPU_VENDOR={shlex.quote(cfg.gpu.vendor.value)}
            PCI_PASSTHROUGH_DEVICES=({' '.join(d.address for d in cfg.gpu.all_gpu_devices)})
        fi

        echo "[recover] Checking VM '${{VM_NAME:-unknown}}' state..."
        if [ -n "${{VM_NAME:-}}" ]; then
            DOM_STATE="$(LC_ALL=C virsh --connect qemu:///system domstate "$VM_NAME" 2>/dev/null || echo 'shut off')"
            echo "[recover] Current libvirt state: $DOM_STATE"
            if [ "$DOM_STATE" != "shut off" ]; then
                echo "[recover] Stopping VM cleanly via virsh destroy $VM_NAME..."
                LC_ALL=C virsh --connect qemu:///system destroy "$VM_NAME" || true
            fi
            # Wait up to 12s for QEMU process to fully exit (so VFIO releases the GPU cleanly!)
            for _ in $(seq 1 24); do
                if ! pgrep -f "qemu-system-.*guest=${{VM_NAME}}([, ]|$)" >/dev/null 2>&1; then
                    break
                fi
                sleep 0.5
            done
            # Last resort: kill lingering QEMU process directly before touching sysfs
            if pgrep -f "qemu-system-.*guest=${{VM_NAME}}([, ]|$)" >/dev/null 2>&1; then
                echo "[recover] QEMU still alive; sending SIGKILL..."
                pkill -9 -f "qemu-system-.*guest=${{VM_NAME}}([, ]|$)" || true
                sleep 2
            fi
            # Allow libvirt's release/end/revert.sh hook a moment to finish reclaiming the GPU
            sleep 4
        fi

        if [ "$GPU_VENDOR" = "amd" ]; then
            modprobe amdgpu || true
        elif [ "$GPU_VENDOR" = "nvidia" ]; then
            modprobe nvidia nvidia_modeset nvidia_uvm nvidia_drm || true
        fi

        for (( idx=${{#PCI_PASSTHROUGH_DEVICES[@]}}-1; idx>=0; idx-- )); do
            dev="${{PCI_PASSTHROUGH_DEVICES[$idx]}}"
            dev_path="/sys/bus/pci/devices/$dev"
            if [ -e "$dev_path" ]; then
                cur_drv=""
                [ -L "$dev_path/driver" ] && cur_drv="$(basename "$(readlink -f "$dev_path/driver")")"
                if [ "$cur_drv" = "vfio-pci" ] || [ -z "$cur_drv" ]; then
                    echo "[recover] Reclaiming $dev via sysfs (current driver: ${{cur_drv:-none}})..."
                    echo "" > "$dev_path/driver_override" 2>/dev/null || true
                    [ "$cur_drv" = "vfio-pci" ] && echo "$dev" > /sys/bus/pci/drivers/vfio-pci/unbind 2>/dev/null || true
                    if [ "$dev" = "${{PCI_GPU_VIDEO:-}}" ] && [ -w "$dev_path/reset" ]; then
                        echo 1 > "$dev_path/reset" 2>/dev/null || true
                        sleep 1
                    fi
                    echo "$dev" > /sys/bus/pci/drivers_probe 2>/dev/null || true
                else
                    echo "[recover] $dev already bound to $cur_drv"
                fi
            fi
        done

        sleep 2
        for vt in /sys/class/vtconsole/vtcon*; do
            [ -w "$vt/bind" ] && echo 1 > "$vt/bind" 2>/dev/null || true
        done

        if [ -n "$DISPLAY_MANAGER" ]; then
            if systemctl is-active --quiet "$DISPLAY_MANAGER"; then
                echo "[recover] $DISPLAY_MANAGER is already active."
            else
                echo "[recover] Starting $DISPLAY_MANAGER..."
                systemctl start "$DISPLAY_MANAGER"
            fi
        fi
        for svc in lactd.service coolercontrold.service openrgb.service dmemcg-booster-system.service; do
            if systemctl is-enabled --quiet "$svc" 2>/dev/null && ! systemctl is-active --quiet "$svc"; then
                echo "[recover] Restarting $svc..."
                systemctl start "$svc" || true
            fi
        done
        echo "[recover] Done — host display should be restored!"
        """
    )


def default_unload_driver(vendor: GpuVendor) -> bool:
    """NVIDIA requires module unload; AMD Navi 32 works cleaner via direct sysfs unbind."""
    return vendor == GpuVendor.NVIDIA
