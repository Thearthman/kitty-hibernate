#!/usr/bin/env bash
# One fresh, headless NixOS VM. Only private probe evidence persists on the host.
set -eu
umask 077
unset DISPLAY WAYLAND_DISPLAY NIX_DISK_IMAGE QEMU_KERNEL_PARAMS QEMU_NET_OPTS LOGFILE PYTHONOPTIMIZE
export QEMU_OPTS='-display none'

project=$(cd -- "$(dirname -- "$0")" && pwd) || exit 2
work=$(mktemp -d /tmp/kitty-terminal-fidelity.XXXXXXXX) || exit 2
printf 'WORK_DIR: %s\n' "$work"
log="$work/driver.log"
if ! command -v nix-build >/dev/null || [[ ! -r /dev/kvm || ! -w /dev/kvm ]]; then
    printf 'prerequisite-or-harness-failed: nix-build and writable /dev/kvm are required\n' | tee "$log" >&2
    exit 2
fi
if ! driver=$(nix-build --no-out-link "$project/gate1-kitty-criu.nix" -A driverInteractive 2>"$work/build.log"); then
    printf 'prerequisite-or-harness-failed: driver build; see %s/build.log\n' "$work" >&2
    exit 2
fi
printf 'DRIVER: %s\n' "$driver" | tee "$work/driver-path"
mkdir "$work/out" || exit 2
rc=0
(cd "$work" && PYTHONPATH="$project" PYTHONDONTWRITEBYTECODE=1 timeout -k 15 300 \
    "$driver/bin/nixos-test-driver" --no-interactive \
    --test-script "$project/terminal-fidelity.py" -o "$work/out") >"$log" 2>&1 || rc=$?

outcome=prerequisite-or-harness-failed
status=2
if [[ $rc == 0 ]] && grep -Fxq 'TERMINAL_FIDELITY_RESULT reconstructed' "$log"; then
    outcome=reconstructed
    status=0
elif [[ $rc == 1 ]] && grep -Fxq 'TERMINAL_FIDELITY_RESULT handoff-failed' "$log"; then
    outcome=handoff-failed
    status=1
elif [[ $rc == 1 ]] && grep -Fxq 'TERMINAL_FIDELITY_RESULT mismatch' "$log"; then
    outcome=mismatch
    status=3
fi
printf 'terminal-fidelity: %s (driver rc=%s, runner rc=%s); %s\n' "$outcome" "$rc" "$status" "$log"
exit "$status"
