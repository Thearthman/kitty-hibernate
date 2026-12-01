#!/usr/bin/env bash
# Headless dump-only comparison. Each case gets a fresh VM and private logs.
set -eu
umask 077
unset DISPLAY WAYLAND_DISPLAY NIX_DISK_IMAGE QEMU_KERNEL_PARAMS
export QEMU_OPTS='-display none'

project=$(cd -- "$(dirname -- "$0")" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/kitty-gate1-comparison.XXXXXXXX")
work=$(cd -- "$work" && pwd)
printf 'WORK_DIR: %s\n' "$work"
if ! driver=$(nix-build --no-out-link "$project/gate1-kitty-criu.nix" -A driverInteractive 2>"$work/build.log"); then
    cat "$work/build.log" >&2
    printf 'HARNESS_FAILED: driver build; no dump attempted\n' >&2
    exit 2
fi
printf 'DRIVER: %s\n' "$driver"
printf '%s\n' "$driver" > "$work/driver-path"

result=0
for mode in shell-only foreground-vim suspended-vim; do
    case_dir="$work/$mode"
    if ! mkdir -p "$case_dir/out"; then
        printf '%s: harness-failed (cannot create case directory); no dump attempted\n' "$mode" >&2
        result=2
        continue
    fi
    log="$case_dir/driver.log"
    printf 'RUNNING: %s\n' "$mode"
    rc=0
    (cd "$case_dir" && GATE1_MODE="$mode" timeout 240 \
        "$driver/bin/nixos-test-driver" --no-interactive \
        --test-script "$project/gate1-kitty-criu.py" -o "$case_dir/out") >"$log" 2>&1 || rc=$?
    if [[ $rc == 0 ]] && grep -Fxq "GATE1_CASE_RESULT $mode dump-ok" "$log"; then
        outcome=dump-ok
    elif [[ $rc == 1 ]] && grep -Fxq "GATE1_CASE_RESULT $mode dump-failed" "$log"; then
        outcome=dump-failed
        if [[ $result == 0 ]]; then result=1; fi
    else
        outcome=harness-failed
        result=2
    fi
    printf '%s: %s (driver rc=%s); %s\n' "$mode" "$outcome" "$rc" "$log"
done
exit "$result"
