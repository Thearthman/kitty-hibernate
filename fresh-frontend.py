# Fresh-frontend experiment: can a stock Kitty window that did not exist at dump
# time take over the dumped shell's live memory (jobs, env, history, cwd) through
# one inherited PTY?
#
# Fresh window: a second stock Kitty GUI with its own PID, its own socket and a
# different /dev/pts. Its direct child is an ordinary holder that reports the pty
# from the kernel, releases the controlling terminal (TIOCNOTTY, SIGHUP ignored)
# so the restored session leader can claim it, then keeps the slave open so the
# window survives.
#
# Safety: the source session is killed only after the dump returned 0 and the
# checkpoint was verified non-empty; every guest script and checkpoint lives in
# root-owned paths; every value interpolated into a root command is shape-checked.
#
# See README.md for the headless reproduction command using this test script.

import re
import shlex
import time
from typing import NamedTuple

ALICE_ENV = (
    "runuser -u alice -- env DISPLAY=:0 XAUTHORITY=/home/alice/.Xauthority "
    "XDG_RUNTIME_DIR=/run/user/1000 HOME=/home/alice USER=alice LOGNAME=alice"
)
SOCK1 = "unix:/home/alice/kitty1.sock"
SOCK2 = "unix:/home/alice/kitty2.sock"
DUMP_DIR = "/root/fresh-dump"
DUMP_LOG = "/root/fresh-dump.log"
RESTORE_LOG = "/root/fresh-dump.restore.log"
HOLD_SCRIPT = "/etc/fresh-hold.sh"
WAITER = "/root/fresh-waiter.sh"

HEX = re.compile(r"^[0-9a-f]+$")
DEC = re.compile(r"^[0-9]+$")
SINT = re.compile(r"^-?[0-9]+$")
PTS_PATH = re.compile(r"^/dev/pts/[0-9]+$")
EXTERNAL = re.compile(r"^tty\[[0-9a-f]+:[0-9a-f]+\]$")
PYTHON = re.compile(r"^/nix/store/[0-9a-z]+-python3-[^/]+/bin/python3$")

HOLD_TEMPLATE = """#!/run/current-system/sw/bin/bash
# Fresh Kitty's direct child: report the pty from the kernel, release the
# controlling terminal, then hold the slave open without owning the session's ctty.
set -u
PY=@@PY@@
REPORT=/home/alice/fresh-child.txt
trap '' HUP
exec 9>/dev/null
{
  echo "CHILD_PID=$$"
  echo "CHILD_PPID=$(awk '{print $4}' /proc/$$/stat)"
  echo "CHILD_TTY=$(readlink /proc/$$/fd/0)"
  echo "CHILD_SID=$(ps -o sid= -p $$)"
  echo "CHILD_TTY_NR=$(awk '{print $7}' /proc/$$/stat)"
  echo "CHILD_TPGID=$(awk '{print $8}' /proc/$$/stat)"
} > "$REPORT"
if [ -n "$PY" ]; then
  "$PY" -c 'import fcntl, termios
try:
    fcntl.ioctl(0, termios.TIOCNOTTY)
    print("TIOCNOTTY=ok")
except OSError as exc:
    print("TIOCNOTTY=err:%r" % (exc,))' >> "$REPORT"
else
  echo "TIOCNOTTY=skipped:no-python" >> "$REPORT"
fi
echo "TTY_NR_AFTER_RELEASE=$(awk '{print $7}' /proc/$$/stat)" >> "$REPORT"
echo "TPGID_AFTER_RELEASE=$(awk '{print $8}' /proc/$$/stat)" >> "$REPORT"
touch /home/alice/fresh-child-ready
while [ ! -e /home/alice/fresh-child-done ]; do sleep 0.2; done
exit 0
"""

WAITER_TEMPLATE = """#!/run/current-system/sw/bin/bash
# Guest-root restore driver: opens the fresh pty, waits for the go file, then
# restores the checkpoint onto that pty as the inherited tty.
set -u
exec 3<>@@FRESH_TTY@@
echo $$ > /home/alice/waiter-pid
readlink /proc/$$/fd/3 > /home/alice/waiter-fd3.txt
touch /home/alice/waiter-ready
while [ ! -e /home/alice/restore-go ]; do sleep 0.2; done
/run/current-system/sw/bin/criu restore -D @@DUMP@@ --external '@@EXT@@' \\
  --inherit-fd 'fd[3]:@@EXT@@' --restore-detached -v4 -o @@RLOG@@
echo "RC=$?" > /home/alice/restore-result
sleep 600
"""


def check(value, pattern, name):
    value = value.strip()
    if not pattern.match(value):
        raise AssertionError(f"unexpected {name} from guest: {value!r}")
    return value


def login(machine):
    machine.wait_for_unit("display-manager.service")
    machine.wait_for_file("/run/lightdm/root/:0")
    time.sleep(8)
    machine.screenshot("01-greeter")
    machine.send_chars("alice\n")
    machine.wait_until_succeeds(
        "loginctl list-sessions --no-legend | grep -q alice", timeout=120
    )
    machine.wait_for_file("/home/alice/.Xauthority")
    machine.wait_until_succeeds(
        f"{ALICE_ENV} xdotool search --name IceWM", timeout=120
    )
    machine.screenshot("02-desktop")


def kc(machine, sock, *args):
    return machine.succeed(
        f"{ALICE_ENV} kitten @ --to {sock} "
        + " ".join(shlex.quote(a) for a in args)
    )


def send_text(machine, sock, text):
    return kc(machine, sock, "send-text", "--match", "all", text)


def seed(machine):
    # Stock shell at a prompt with one background job; nothing in the foreground,
    # so post-restore keystrokes must reach the shell itself.
    cmd = (
        "export PS1='FRESH> '; "
        "TOKEN=$(head -c 18 /dev/urandom | base64 -w0); "
        "{ echo TOKEN=$TOKEN; echo SHELL_PID=$$; echo TTY=$(tty); "
        "stat -Lc 'RDEV=%t MINOR=%T DEV=%D' /proc/$$/fd/0; "
        "} > /home/alice/fresh-oracle.txt; "
        "( n=0; while :; do n=$((n+1)); "
        "echo $n >> /home/alice/fresh-counter.txt; sleep 1; done ) & "
        "echo COUNTER_PID=$! >> /home/alice/fresh-oracle.txt; "
        "stty size > /home/alice/fresh-size-before.txt; "
        "jobs -l > /home/alice/fresh-jobs-before.txt; "
        "echo mark_alpha > /home/alice/fresh-mark.txt; "
        "echo mark_beta >> /home/alice/fresh-mark.txt\n"
    )
    send_text(machine, SOCK1, cmd)
    machine.wait_for_file("/home/alice/fresh-mark.txt", timeout=60)
    time.sleep(2)


def read_oracle(machine):
    text = machine.succeed("cat /home/alice/fresh-oracle.txt")
    values = dict(re.findall(r"^(\w+)=(.*)$", text, re.M))
    match = re.search(r"RDEV=(\w+) MINOR=(\w+) DEV=(\w+)", text)
    assert match, text
    values["RDEV"], values["MINOR"], values["DEV"] = match.groups()
    values["TOKEN"] = values["TOKEN"].strip()
    values["SHELL_PID"] = int(check(values["SHELL_PID"], DEC, "SHELL_PID"))
    rdev = (int(check(values["RDEV"], HEX, "RDEV"), 16) << 8) | int(
        check(values["MINOR"], HEX, "MINOR"), 16
    )
    values["EXT"] = check(f"tty[{rdev:x}:{values['DEV']}]", EXTERNAL, "external tty")
    values["TTY"] = check(values["TTY"], PTS_PATH, "source tty")
    values["COUNTER_PID"] = int(
        check(values.get("COUNTER_PID", ""), DEC, "COUNTER_PID")
    )
    return values


def stat_fields(machine, pid):
    # /proc/<pid>/stat: pid, comm, state, ppid, pgrp, session, tty_nr, tpgid.
    raw = machine.succeed(f"awk '{{print $1, $4, $5, $6, $7, $8}}' /proc/{pid}/stat")
    pid_, ppid, pgrp, session, tty_nr, tpgid = raw.split()
    return {
        "pid": int(pid_),
        "ppid": int(ppid),
        "pgrp": int(pgrp),
        "sid": int(session),
        "tty_nr": int(tty_nr),
        "tpgid": int(tpgid),
    }


def decode_tty_nr(value):
    # new_encode_dev()/huge_encode_dev(): major in bits 8..19, low minor in 0..7.
    if value == 0:
        return None
    return ((value >> 8) & 0xFFF, (value & 0xFF) | ((value >> 12) & 0xFFF00))


def pts_minor(path):
    return int(path.rsplit("/", 1)[1])


def tty_fd_holders(machine, tty):
    out = machine.succeed(
        f"find /proc/[0-9]*/fd -maxdepth 1 -lname {shlex.quote(tty)} "
        "-printf '%h\\n' 2>/dev/null | sed 's|/proc/||; s|/fd||' | sort -u || true"
    )
    rows = []
    for pid in out.split():
        owner = machine.succeed(f"ps -o user=,sid= -p {int(pid)} 2>/dev/null || true")
        if owner.strip():
            user, sid = owner.split()
            rows.append((int(pid), user, int(sid)))
    return rows


def target_rows(machine, sid):
    rows = machine.succeed(
        f"ps -eo user=,sid=,pid=,tty=,stat=,cmd= | awk '$2 == {sid}'"
    ).strip().splitlines()
    return rows


def find_python(machine):
    # kitty is a python program; its interpreter is the least surprising source
    # of a TIOCNOTTY-capable runtime inside the guest.
    shebang = machine.succeed("head -1 /run/current-system/sw/bin/kitty").strip()
    candidates = []
    if shebang.startswith("#!"):
        candidates.append(shebang[2:].strip().split()[0])
    candidates.append(machine.succeed("command -v python3 || true").strip())
    candidates.append(
        machine.succeed("ls -d /nix/store/*-python3-*/bin/python3 2>/dev/null | head -1").strip()
    )
    for candidate in candidates:
        if not PYTHON.match(candidate):
            continue
        probe = machine.succeed(
            f"test -x {shlex.quote(candidate)} && echo yes || echo no"
        ).strip()
        if probe == "yes":
            return candidate
    return ""


def install_root_script(machine, path, body, mode="0755"):
    machine.succeed(
        f"cat > {path} <<'SCRIPT_EOF'\n{body}\nSCRIPT_EOF\n"
        f"chmod {mode} {path}\nchown root:root {path}\n"
    )


class Handoff(NamedTuple):
    info: dict
    kitty1_pid: int
    kitty2_pid: int
    fresh_tty: str


class HandoffFailed(AssertionError):
    """CRIU reported an ordinary nonzero dump or restore exit."""


def restore_fresh_frontend(machine, start_all, *, before_dump=None, prepare_destination=None):
    """Restore onto a new Kitty PTY and return before sending any input there."""
    start_all()
    login(machine)
    machine.wait_for_file("/home/alice/kitty1.sock", timeout=60)
    machine.wait_until_succeeds(f"{ALICE_ENV} kitten @ --to {SOCK1} ls", timeout=60)
    time.sleep(3)
    kc(machine, SOCK1, "resize-os-window", "--width=100", "--height=30")
    time.sleep(2)

    print("KITTY1_CMDLINE:", machine.succeed("pgrep -u alice -a -f '/bin/kitty' || true"))
    kitty1_pids = machine.succeed("pgrep -u alice -f '/bin/kitty' || true").split()
    assert kitty1_pids, "no stock Kitty GUI process found for alice"
    kitty1_pid = int(check(kitty1_pids[0], DEC, "kitty1 pid"))
    print(
        "KITTY1:",
        machine.succeed(
            "ps -eo user,pid,ppid,pgid,sid,tty,cmd | "
            "grep -E 'kitty|icewm' | grep -v grep"
        ),
    )

    seed(machine)
    info = read_oracle(machine)
    print("ORACLE:", info)
    print("COUNTER_BEFORE:", machine.succeed("tail -3 /home/alice/fresh-counter.txt"))
    print(
        "SIZE_JOBS_BEFORE:",
        machine.succeed(
            "cat /home/alice/fresh-size-before.txt; "
            "cat /home/alice/fresh-jobs-before.txt"
        ),
    )

    # --- source identity from the kernel, before any checkpoint is taken ---------
    src = stat_fields(machine, info["SHELL_PID"])
    print("SOURCE_STAT:", src)
    decoded = decode_tty_nr(src["tty_nr"])
    print("SOURCE_TTY_NR_DECODED:", decoded, "expected:", (136, pts_minor(info["TTY"])))
    if decoded != (136, pts_minor(info["TTY"])):
        print("WARNING: /proc stat tty_nr encoding did not match the pts path")
    if src["tpgid"] != src["pgrp"]:
        print("WARNING: source shell is not its own foreground pgrp", src)
    assert src["sid"] == src["pid"] == info["SHELL_PID"] > 1, src
    assert src["ppid"] == kitty1_pid, "source shell is not the child of source Kitty"
    assert machine.succeed(f"readlink /proc/{src['pid']}/fd/0").strip() == info["TTY"]
    source_holders = tty_fd_holders(machine, info["TTY"])
    print("SOURCE_TTY_HOLDERS:", source_holders)
    if any(user != "alice" for _, user, _ in source_holders):
        print("WARNING: non-alice holder on the source pty:", source_holders)
    rows = target_rows(machine, info["SHELL_PID"])
    print("SOURCE_TREE:", *rows, sep="\n")
    assert rows, "empty source tree"
    assert all(row.split()[0] == "alice" for row in rows), rows
    if before_dump is not None:
        before_dump(machine, info)

    # --- checkpoint (non-destructive) -------------------------------------------
    machine.succeed(
        f"test ! -e {DUMP_LOG} && test ! -e {RESTORE_LOG} && mkdir -m 700 {DUMP_DIR}"
    )
    dump_cmd = (
        f"timeout 120 criu dump -t {info['SHELL_PID']} -D {DUMP_DIR} "
        f"--external {shlex.quote(info['EXT'])} --leave-running -v4 "
        f"-o {DUMP_LOG}"
    )
    print("DUMP_CMD:", dump_cmd)
    rc, output = machine.execute(dump_cmd)
    print("DUMP_RC:", rc)
    if rc != 0:
        log = machine.succeed(f"tail -60 {DUMP_LOG} 2>&1 || true")
        error = HandoffFailed if 0 < rc < 124 else AssertionError
        raise error(
            f"dump failed rc={rc}, nothing killed; output={output!r}; log:\n{log}"
        )
    machine.succeed(f"test -s {DUMP_DIR}/inventory.img")
    state = machine.succeed(f"ps -o stat= -p {info['SHELL_PID']}").strip()
    assert state and not state.startswith("T"), f"dump left the source stopped: {state}"
    print("SHELL_STATE_AFTER_DUMP:", state)
    print(
        "DUMP_IMAGES:",
        machine.succeed(
            f"find {DUMP_DIR} -maxdepth 1 -type f -printf '%f\\n' | sort | head -8"
        ),
    )

    # --- fresh stock Kitty window with its own pty -------------------------------
    interp = find_python(machine)
    print("HOLD_INTERPRETER:", interp or "NONE")
    install_root_script(machine, HOLD_SCRIPT, HOLD_TEMPLATE.replace("@@PY@@", interp))
    machine.succeed(
        f"{ALICE_ENV} sh -c 'kitty -o allow_remote_control=socket-only "
        f"--listen-on {SOCK2} --title fresh-frontend {HOLD_SCRIPT} "
        ">/home/alice/kitty2.log 2>&1 &'"
    )
    machine.wait_for_file("/home/alice/fresh-child-ready", timeout=90)
    time.sleep(2)
    if prepare_destination is None:
        kc(machine, SOCK2, "resize-os-window", "--width=120", "--height=32")
        time.sleep(2)
    print(
        "KITTY2:",
        machine.succeed(
            "ps -eo user,pid,ppid,pgid,sid,tty,stat,cmd | "
            "grep -E 'kitty|fresh-hold' | grep -v grep"
        ),
    )
    child = dict(re.findall(r"^(\w+)=(.*)$", machine.succeed("cat /home/alice/fresh-child.txt"), re.M))
    print("FRESH_CHILD:", child)
    fresh_pid = int(check(child["CHILD_PID"], DEC, "fresh child pid"))
    fresh_tty = check(child["CHILD_TTY"], PTS_PATH, "fresh tty")
    assert decode_tty_nr(
        int(check(child["CHILD_TTY_NR"], DEC, "fresh tty_nr"))
    ) == (136, pts_minor(fresh_tty)), child
    release_ok = check(child["TTY_NR_AFTER_RELEASE"], SINT, "tty_nr after release") == "0"
    print("CTTY_RELEASE_OK:", release_ok, "tpgid_after:", child["TPGID_AFTER_RELEASE"])
    if not release_ok:
        print(
            "RELEASE_WARNING: the fresh child still owns the pty as its controlling "
            "terminal; the restore attempt below records the resulting error"
        )
    kitty2_pid = int(check(child["CHILD_PPID"], DEC, "kitty2 pid"))
    print(
        "KITTY_PIDS: old=%d fresh=%d holder=%d" % (kitty1_pid, kitty2_pid, fresh_pid)
    )
    assert kitty2_pid != kitty1_pid, "fresh window is not a different GUI process"
    assert fresh_tty != info["TTY"], "fresh window did not get a new pty"
    fresh_holders = tty_fd_holders(machine, fresh_tty)
    print("FRESH_TTY_HOLDERS:", fresh_holders)
    assert all(user == "alice" for _, user, _ in fresh_holders), fresh_holders
    if prepare_destination is not None:
        prepare_destination(machine, fresh_tty)
    machine.screenshot("03-fresh-window")

    # --- restore driver, then dispose the source --------------------------------
    install_root_script(
        machine,
        WAITER,
        WAITER_TEMPLATE.replace("@@FRESH_TTY@@", fresh_tty)
        .replace("@@DUMP@@", DUMP_DIR)
        .replace("@@RLOG@@", RESTORE_LOG)
        .replace("@@EXT@@", info["EXT"]),
    )
    machine.succeed(f"nohup {WAITER} >/root/fresh-waiter.log 2>&1 &")
    machine.wait_for_file("/home/alice/waiter-ready", timeout=30)
    fd3 = machine.succeed("cat /home/alice/waiter-fd3.txt").strip()
    print("WAITER_FD3:", fd3)
    assert check(fd3, PTS_PATH, "waiter fd3") == fresh_tty, fd3

    sid = info["SHELL_PID"]
    # Recheck the target ownership after preparing the new window and waiter.
    assert stat_fields(machine, sid) == src, "source session identity changed before retirement"
    assert machine.succeed(f"readlink /proc/{sid}/fd/0").strip() == info["TTY"]
    rows = target_rows(machine, sid)
    assert rows and all(row.split()[0] == "alice" for row in rows), rows
    print(
        "KILL_SOURCE:",
        machine.succeed(
            f"pkill -9 -u alice -s {sid}; sleep 1; pgrep -s {sid} || echo NO_SOURCE_LEFT; "
            f"test -e {info['TTY']} && echo SOURCE_TTY_STILL_PRESENT "
            "|| echo SOURCE_TTY_GONE; "
            f"ps -o user,pid,stat,cmd -p {kitty1_pid} || true"
        ),
    )
    assert not machine.succeed(f"pgrep -s {sid} || true").strip(), "source session survived"

    machine.succeed("touch /home/alice/restore-go")
    machine.wait_for_file("/home/alice/restore-result", timeout=180)
    result = machine.succeed("cat /home/alice/restore-result").strip()
    print("RESTORE_RESULT:", result)
    print(
        "RESTORE_LOG:",
        machine.succeed(
            f"grep -E 'Error|error|Warn|tty|restore|session|pid|finish|success|fail|Can' "
            f"{RESTORE_LOG} 2>/dev/null | tail -40 || true"
        ),
    )
    print(
        "PS_AFTER_RESTORE:",
        machine.succeed(
            "ps -eo user,pid,ppid,pgid,sid,tty,stat,cmd | "
            "grep -E 'bash|sleep|kitty|fresh-hold|fresh-waiter' | grep -v grep"
        ),
    )
    if result != "RC=0":
        rc = int(check(result.removeprefix("RC="), DEC, "restore status"))
        error = HandoffFailed if 0 < rc < 124 else AssertionError
        raise error(f"restore failed: {result}")
    return Handoff(info, kitty1_pid, kitty2_pid, fresh_tty)


def report_restored_shell(machine, handoff):
    info, kitty1_pid, kitty2_pid, fresh_tty = handoff
    machine.screenshot("04-after-restore")
    # --- live memory, live input, fg group, history, dimensions -----------------
    counter_restored = machine.succeed("tail -3 /home/alice/fresh-counter.txt")
    print("COUNTER_AFTER_RESTORE:", counter_restored)
    time.sleep(3)
    print("COUNTER_LATER:", machine.succeed("tail -3 /home/alice/fresh-counter.txt"))

    send_text(
        machine,
        SOCK2,
        "echo LIVE_INPUT_OK > /home/alice/fresh-live.txt; "
        "echo TOKEN_AFTER=$TOKEN >> /home/alice/fresh-live.txt; "
        "echo TTY_AFTER=$(tty) >> /home/alice/fresh-live.txt; "
        "echo FG_PGID=$(ps -o tpgid= -p $$) >> /home/alice/fresh-live.txt; "
        "echo SESSION=$(ps -o sid= -p $$) >> /home/alice/fresh-live.txt; "
        "echo SHELL_PID_AFTER=$$ >> /home/alice/fresh-live.txt; "
        "stty size > /home/alice/fresh-size-after.txt; "
        "jobs -l > /home/alice/fresh-jobs.txt; "
        "history | tail -8 > /home/alice/fresh-history.txt\n",
    )
    try:
        machine.wait_for_file("/home/alice/fresh-live.txt", timeout=60)
    except Exception as exc:  # noqa: BLE001 - report the exact blocker instead
        print("LIVE_INPUT_FAILED:", repr(exc))
        print(
            "TEXT_AFTER:",
            machine.succeed(
                f"{ALICE_ENV} kitten @ --to {SOCK2} get-text --match all "
                "--extent all || true"
            )[-1500:],
        )
        raise
    print("LIVE:", machine.succeed("cat /home/alice/fresh-live.txt"))
    print("SIZE_AFTER:", machine.succeed("cat /home/alice/fresh-size-after.txt"))
    print("JOBS_AFTER:", machine.succeed("cat /home/alice/fresh-jobs.txt"))
    print("HISTORY_AFTER:", machine.succeed("cat /home/alice/fresh-history.txt"))
    restored_stat = stat_fields(machine, info["SHELL_PID"])
    print("RESTORED_STAT:", restored_stat)
    print("RESTORED_TREE:", *target_rows(machine, info["SHELL_PID"]), sep="\n")
    print(
        "TEXT_AFTER:",
        kc(machine, SOCK2, "get-text", "--match", "all", "--extent", "all")[-2000:],
    )
    machine.screenshot("05-restored-input")

    print(
        "FRESH_FRONTEND_RESULT token_match=%s shell_pid=%d source_tty=%s fresh_tty=%s "
        "old_kitty=%d fresh_kitty=%d restored_sid=%d tpgid=%d size=%r"
        % (
            ("TOKEN_AFTER=" + info["TOKEN"])
            in machine.succeed("cat /home/alice/fresh-live.txt"),
            info["SHELL_PID"],
            info["TTY"],
            fresh_tty,
            kitty1_pid,
            kitty2_pid,
            restored_stat["sid"],
            restored_stat["tpgid"],
            machine.succeed("cat /home/alice/fresh-size-after.txt").strip(),
        )
    )


def cleanup(machine, handoff):
    sid = handoff.info["SHELL_PID"]
    # --- guest cleanup: drop our helpers and the restored session ----------------
    # Kill by recorded pid: a -f pattern would also match this very shell.
    cleanup = (
        "touch /home/alice/fresh-child-done; "
        "waiter=$(cat /home/alice/waiter-pid 2>/dev/null || true); "
        'if [ -n "$waiter" ]; then kill "$waiter" || true; fi; sleep 1; '
        f"pkill -9 -u alice -s {sid} || true; sleep 1; "
        f"rm -f {HOLD_SCRIPT} /home/alice/restore-go; "
        "ps -eo user,pid,sid,tty,cmd | grep -E 'fresh-hold|kitty' | grep -v grep || true"
    )
    cleanup_rc, cleanup_output = machine.execute(cleanup)
    print("CLEANUP_RC:", cleanup_rc)
    print(cleanup_output)
    print("CLEANUP_DONE images kept in", DUMP_DIR)


if "start_all" in globals():  # NixOS test-driver script, rather than an import
    handoff = restore_fresh_frontend(machine, start_all)
    report_restored_shell(machine, handoff)
    cleanup(machine, handoff)
