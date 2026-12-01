# Synthetic main-screen/scrollback experiment layered on the real CRIU handoff.
import base64
import json
import os
import re
import shlex
import time
from importlib import import_module
from pathlib import Path
from typing import NamedTuple

fresh = import_module("fresh-frontend")
SOURCE_SIZE = (30, 100)  # rows, columns
RESIZED_SIZE = (24, 84)
FIXTURE = "/etc/terminal-fidelity.txt"
OFFSCREEN = "OFFSCREEN-4EC102-ACTUAL-OUTPUT"
VISIBLE = ("VISIBLE-199FB2-ACTUAL-OUTPUT", "VISIBLE-7F8CD9-ACTUAL-OUTPUT")
MARKERS = {24: OFFSCREEN, 42: VISIBLE[0], 59: VISIBLE[1]}
TRANSCRIPT = tuple(MARKERS.get(i, f"terminal-fidelity record {i:02d}") for i in range(64))
CONTENTS = TRANSCRIPT + ("FRESH>",)  # kitten get-text trims the final prompt's space


class FidelityMismatch(AssertionError):
    """A measured destination observation did not match the experiment's oracle."""


class SourceCapture(NamedTuple):
    size: tuple[int, int]
    bottom: str
    scrolled: str
    replay: bytes


def checked_start(machine, start_all):
    assert not any(name in os.environ for name in ("DISPLAY", "WAYLAND_DISPLAY"))
    start_all()
    pending = [machine.pid]
    while pending:
        pid = pending.pop()
        proc = Path(f"/proc/{pid}")
        argv = (proc / "cmdline").read_bytes().split(b"\0")[:-1]
        if argv and Path(os.fsdecode(argv[0])).name.startswith("qemu-system-"):
            displays = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == b"-display"]
            assert displays == [b"none"] and b"-no-reboot" in argv, argv
            names = {entry.split(b"=", 1)[0] for entry in (proc / "environ").read_bytes().split(b"\0")}
            assert names.isdisjoint({b"DISPLAY", b"WAYLAND_DISPLAY"}), names
            print(f"HEADLESS: qemu pid={pid} argv has -display none and -no-reboot; display env unset", flush=True)
            return
        pending.extend(int(child) for child in (proc / "task" / str(pid) / "children").read_text().split())
    raise AssertionError("could not verify the test driver's live QEMU arguments")


def kitty_size(machine, sock):
    os_windows = json.loads(fresh.kc(machine, sock, "ls"))
    windows = [window for os_window in os_windows for tab in os_window["tabs"] for window in tab["windows"]]
    assert len(os_windows) == len(windows) == 1, "expected one OS window and one terminal per socket"
    window = windows[0]
    assert window["in_alternate_screen"] is False, "not in the main screen"
    return window["lines"], window["columns"]


def tty_size(machine, tty):
    tty = fresh.check(tty, fresh.PTS_PATH, "size PTY")
    rows, cols = machine.succeed(f"stty -F {tty} size").split()
    return int(rows), int(cols)


def check_pair(machine, sock, tty, expected, label, error=FidelityMismatch):
    kitty, kernel = kitty_size(machine, sock), tty_size(machine, tty)
    print(f"SIZE {label}: kitty={kitty} stty={kernel} expected={expected}", flush=True)
    if kitty != expected or kernel != expected:
        raise error(f"{label}: Kitty {kitty} / stty {kernel}, expected {expected}")


def resize(machine, sock, expected, error=FidelityMismatch):
    rows, cols = expected
    fresh.kc(machine, sock, "resize-os-window", "--match", "all", f"--width={cols}", f"--height={rows}")
    deadline = time.monotonic() + 5
    while (actual := kitty_size(machine, sock)) != expected:
        if time.monotonic() >= deadline:
            raise error(f"Kitty resize did not reach {expected}, got {actual}")
        time.sleep(0.1)


def capture(machine, sock, extent, label):
    path = f"/root/{label}.txt"
    machine.succeed(f"{fresh.ALICE_ENV} kitten @ --to {sock} get-text --match all --extent {extent} > {path}")
    machine.copy_from_machine(path)
    return machine.succeed(f"cat {path}")


def validate_viewport(text, expected_lines, label, error=FidelityMismatch):
    actual = tuple(text.removesuffix("\n").split("\n"))
    positions = {i + 1: line for i, line in enumerate(actual) if line in MARKERS.values()}
    print(f"VIEWPORT {label}: rows={len(actual)} markers_at_1_based_rows={positions}", flush=True)
    if actual != expected_lines:
        expected_positions = {i + 1: line for i, line in enumerate(expected_lines) if line in MARKERS.values()}
        raise error(f"{label}: viewport differs (expected marker rows {expected_positions}); see text captures")


def replay_bytes(capture_all, cols):
    # Only replay the exact known synthetic suffix, not startup text, command
    # echo, arbitrary exports, control sequences, or wrap markers.
    lines = tuple(capture_all.removesuffix("\n").split("\n"))
    selected = lines[-len(CONTENTS):]
    assert selected == CONTENTS, "captured scrollback+screen does not end with the exact synthetic fixture"
    payload = "\n".join(selected).encode("ascii")
    assert re.fullmatch(rb"[ -~\n]{1,4096}", payload), "replay must be bounded printable ASCII plus LF"
    assert all(len(line) < cols for line in selected), "replay would wrap"
    return payload


def scroll(machine, sock, amount):
    fresh.kc(machine, sock, "scroll-window", "--match", "all", amount)


def capture_source(machine, info):
    print("GUEST_VERSIONS:", machine.succeed("uname -sr; criu --version; kitty --version"), flush=True)
    check_pair(machine, fresh.SOCK1, info["TTY"], SOURCE_SIZE, "source", AssertionError)
    assert machine.succeed("cat /home/alice/fresh-size-before.txt").split() == list(map(str, SOURCE_SIZE))
    fresh.install_root_script(machine, FIXTURE, "\n".join(TRANSCRIPT), mode="0644")
    # The shell sees only this short command; exact marker lines come from cat's output.
    fresh.send_text(machine, fresh.SOCK1, f"cat {FIXTURE}\n")
    machine.wait_until_succeeds(
        f"{fresh.ALICE_ENV} kitten @ --to {fresh.SOCK1} get-text --match all --extent screen "
        f"| grep -Fx {shlex.quote(VISIBLE[-1])} >/dev/null",
        timeout=15,
    )
    rows, cols = SOURCE_SIZE
    bottom = capture(machine, fresh.SOCK1, "screen", "source-bottom")
    full = capture(machine, fresh.SOCK1, "all", "source-all")
    validate_viewport(bottom, CONTENTS[-rows:], "source-bottom", AssertionError)
    payload = replay_bytes(full, cols)
    for marker in MARKERS.values():
        assert full.split("\n").count(marker) == 1, f"source marker is not unique: {marker}"
    scroll(machine, fresh.SOCK1, f"{rows}l-")
    scrolled = capture(machine, fresh.SOCK1, "screen", "source-scrolled")
    validate_viewport(scrolled, CONTENTS[-2 * rows:-rows], "source-scrolled", AssertionError)
    scroll(machine, fresh.SOCK1, "end")
    assert capture(machine, fresh.SOCK1, "screen", "source-back-at-bottom") == bottom
    print(f"SOURCE_ORACLE: verified, {len(payload)} captured ASCII bytes eligible for replay", flush=True)
    return SourceCapture(SOURCE_SIZE, bottom, scrolled, payload)


def baseline(machine, handoff, saved):
    check_pair(machine, fresh.SOCK2, handoff.fresh_tty, saved.size, "immediate-post-restore")
    screen = capture(machine, fresh.SOCK2, "screen", "baseline-bottom")
    full = capture(machine, fresh.SOCK2, "all", "baseline-all")
    present = {label: [marker for marker in MARKERS.values() if marker in text.split("\n")]
               for label, text in (("screen", screen), ("all", full))}
    blank = not screen.strip() and not full.strip()
    print(f"RAW_TERMINAL_RESULT: blank={blank} exact_markers={present}; no destination input or replay yet", flush=True)
    if not blank or present["screen"] or present["all"]:
        raise FidelityMismatch("expected a blank stock-Kitty destination after raw handoff; see baseline captures")


def reconstruct(machine, handoff, saved):
    tty = fresh.check(handoff.fresh_tty, fresh.PTS_PATH, "replay PTY")
    payload_b64 = base64.b64encode(saved.replay).decode("ascii")
    writer = shlex.quote(f"set -o pipefail; base64 -d | dd of={tty} oflag=noctty conv=nocreat,notrunc status=none")
    # Guest management channel -> PTY slave output -> Kitty master; not shell input.
    machine.succeed(f"timeout 10 runuser -u alice -- bash -c {writer} <<'REPLAY'\n{payload_b64}\nREPLAY")
    rows = saved.size[0]
    deadline = time.monotonic() + 5
    while True:
        screen = fresh.kc(machine, fresh.SOCK2, "get-text", "--match", "all", "--extent", "screen")
        if screen == saved.bottom or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    bottom = capture(machine, fresh.SOCK2, "screen", "reconstructed-bottom")
    full = capture(machine, fresh.SOCK2, "all", "reconstructed-all")
    validate_viewport(bottom, CONTENTS[-rows:], "reconstructed-bottom")
    if bottom != saved.bottom or full.removesuffix("\n") != saved.replay.decode("ascii"):
        raise FidelityMismatch("reconstructed bottom or scrollback+screen differs from captured text")
    scroll(machine, fresh.SOCK2, f"{rows}l-")
    scrolled = capture(machine, fresh.SOCK2, "screen", "reconstructed-scrolled")
    validate_viewport(scrolled, CONTENTS[-2 * rows:-rows], "reconstructed-scrolled")
    if scrolled != saved.scrolled:
        raise FidelityMismatch("scrolled destination differs from scrolled source")
    scroll(machine, fresh.SOCK2, "end")
    if capture(machine, fresh.SOCK2, "screen", "reconstructed-back-at-bottom") != bottom:
        raise FidelityMismatch("scrolling back to end did not recover the bottom viewport")
    print("RECONSTRUCTION_RESULT: verified synthetic main-screen text and scrollback", flush=True)


def check_shell(machine, handoff, size, label):
    path = f"/home/alice/terminal-fidelity-{label}.txt"
    fresh.send_text(
        machine, fresh.SOCK2,
        f"printf '%s\\n' \"$TOKEN\" \"$$\" \"$(tty)\" \"$(stty size)\" > {path}.tmp; mv {path}.tmp {path}\n",
    )
    try:
        machine.wait_for_file(path, timeout=15)
    except Exception as exc:
        raise FidelityMismatch(f"{label}: restored shell did not answer new input") from exc
    fields = machine.succeed(f"cat {path}").splitlines()
    if len(fields) != 4:
        raise FidelityMismatch(f"{label}: malformed restored shell response")
    token, pid, tty, stty = fields
    token_match = token == handoff.info["TOKEN"]
    expected_stty = f"{size[0]} {size[1]}"
    print(f"LIVE_INPUT {label}: token_match={token_match} pid={pid} tty={tty} stty={stty}", flush=True)
    if not token_match or (pid, tty, stty) != (str(handoff.info["SHELL_PID"]), handoff.fresh_tty, expected_stty):
        raise FidelityMismatch(f"{label}: live input failed identity or dimensions check")


def run(machine, start_all):
    saved = None

    def before_dump(machine, info):
        nonlocal saved
        saved = capture_source(machine, info)

    def prepare_destination(machine, tty):
        assert saved is not None
        resize(machine, fresh.SOCK2, saved.size, AssertionError)
        check_pair(machine, fresh.SOCK2, tty, saved.size, "destination-before-restore", AssertionError)

    try:
        handoff = fresh.restore_fresh_frontend(
            machine, lambda: checked_start(machine, start_all),
            before_dump=before_dump, prepare_destination=prepare_destination,
        )
        assert saved is not None
        baseline(machine, handoff, saved)
        pid = handoff.info["SHELL_PID"]
        state = fresh.stat_fields(machine, pid)
        if (not state["pid"] == state["sid"] == state["pgrp"] == state["tpgid"] == pid
                or fresh.decode_tty_nr(state["tty_nr"]) != (136, fresh.pts_minor(handoff.fresh_tty))
                or machine.succeed(f"readlink /proc/{pid}/fd/0").strip() != handoff.fresh_tty):
            raise FidelityMismatch(f"restored process is not foreground on the new slave: {state}")
        print(f"HANDOFF_RESULT: restored source_kitty={handoff.kitty1_pid} destination_kitty={handoff.kitty2_pid} "
              f"source_pty={handoff.info['TTY']} destination_pty={handoff.fresh_tty} shell_pid={pid}", flush=True)
        reconstruct(machine, handoff, saved)
        check_shell(machine, handoff, saved.size, "reconstructed")
        assert all(new != old for new, old in zip(RESIZED_SIZE, saved.size))
        resize(machine, fresh.SOCK2, RESIZED_SIZE)
        check_pair(machine, fresh.SOCK2, handoff.fresh_tty, RESIZED_SIZE, "after-kitty-resize")
        check_shell(machine, handoff, RESIZED_SIZE, "resized")
        fresh.cleanup(machine, handoff)
    except fresh.HandoffFailed:
        print("TERMINAL_FIDELITY_RESULT handoff-failed", flush=True)
        raise
    except FidelityMismatch:
        print("TERMINAL_FIDELITY_RESULT mismatch", flush=True)
        raise
    except Exception:
        print("TERMINAL_FIDELITY_RESULT prerequisite-or-harness-failed", flush=True)
        raise
    print("TERMINAL_FIDELITY_RESULT reconstructed", flush=True)


if "start_all" in globals():  # NixOS test-driver script, rather than an import
    run(machine, start_all)
