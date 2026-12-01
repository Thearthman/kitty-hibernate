# Headless Kitty hibernation tests

See the [project plan](PLAN.md) for milestones, safety requirements and acceptance tests.

## Gate 1 dump comparison

From the project directory on a NixOS host with KVM access, run:

```sh
./compare-gate1.sh
```

The runner builds `driverInteractive` from `gate1-kitty-criu.nix` once and uses it to boot three disposable guests: `shell-only`, `foreground-vim`, and `suspended-vim`. Host `DISPLAY` and `WAYLAND_DISPLAY` are unset and QEMU gets `-display none`. LightDM, IceWM and stock Kitty run on the guest's virtual display; the runner does not interact with the host desktop. Each case has a fresh working directory under the printed `WORK_DIR`.

The cases use the same Bash and counter fixture, Kitty dimensions, pre-dump delay and `criu dump --leave-running` command. The probe checks TTY foreground ownership and Vim's actual process state before and after the attempt. It sends new input through stock Kitty to check the original shell, or checks the original Vim's unsaved line and undo/redo. It runs `fg` only for suspended Vim. The probe never kills or restores source jobs. The driver tears down each disposable guest; checkpoint images are not exported.

Each case's `driver.log` contains the state snapshots, dump command status (if obtained), CRIU log tail and original-usability checks. The full CRIU log, when available, is `out/gate1-dump.log` alongside the guest screenshots. The runner reports `dump-ok`, `dump-failed` (an observed nonzero CRIU exit with the original verified), or `harness-failed` (e.g. setup, timeout, missing evidence or failed verification). It runs later cases even when one fails. Exit codes: `0` all dumps verified, `1` at least one dump failed and no harness failure, `2` harness failure. Even `0` is not Gate 1 acceptance: this is a dump-only comparison. See the [gate report](GATE1-REPORT.md) for observed results.

Focused runner and job-control checks without Nix or a guest:

```sh
bash -n compare-gate1.sh
python3 -B -m unittest -v test_gate1_comparison
```

## Main-screen text and scrollback reconstruction

```sh
./probe-terminal-fidelity.sh
```

This runs the real `fresh-frontend.py` CRIU shell handoff in one new guest from `gate1-kitty-criu.nix`, with two stock Kitty processes and different PTYs. The runner leaves the host display variables unset and verifies live QEMU arguments include `-display none` and `-no-reboot`. Only the guest runs a graphical login or retires the test source session, after the ownership and checkpoint checks.

The probe captures and checks the source screen and scrollback, then checks the raw destination before sending it input or replaying anything. It replays only the exact bounded printable ASCII suffix of the source capture, as **output on the destination PTY slave**, not as commands or `send-text`. It compares the new bottom viewport, scrolls up and verifies the off-screen line in the viewport, then scrolls back down and rechecks. It tests the original shell's token/PID through new input and compares Kitty's grid and `stty` immediately after restore and after a Kitty resize. Screenshots and text exports alone do not pass.

The runner prints a private `WORK_DIR` holding `driver.log` and text captures in `out/`. Exit codes: `0` raw shell handoff and bounded reconstruction verified, `1` CRIU dump/restore failed, `2` missing prerequisite or harness failure (including an invalid source oracle), `3` destination mismatch. Raw terminal behavior and replay are reported separately in the log. See the [gate report](GATE1-REPORT.md#plain-text-terminal-fidelity) for results and limits.

Host-side oracle checks: `python3 -B -m unittest -v test_terminal_fidelity`.

## Separate fresh-frontend shell restore

The earlier shell and counter restore probe is not part of the comparison. It kills guest source jobs after a verified dump to test handoff to a fresh Kitty; it does not exercise Vim. To run it in a new disposable guest:

```sh
driver=$(env -u DISPLAY -u WAYLAND_DISPLAY nix-build --no-out-link ./gate1-kitty-criu.nix -A driverInteractive)
work=$(mktemp -d)
mkdir "$work/out"
probe="$PWD/fresh-frontend.py"
(cd "$work" && env -u DISPLAY -u WAYLAND_DISPLAY -u NIX_DISK_IMAGE -u QEMU_KERNEL_PARAMS \
  QEMU_OPTS='-display none' timeout 240 "$driver/bin/nixos-test-driver" \
  --no-interactive --test-script "$probe" -o "$work/out")
```
