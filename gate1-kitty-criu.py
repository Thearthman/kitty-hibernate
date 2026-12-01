# Disposable Gate 1 guest: compare dump-only outcomes for one stock Kitty.
# The source stays running for inspection. Never kill or restore the source.
import os
import re
import shlex
import time
from typing import NamedTuple

ALICE_ENV = (
    "runuser -u alice -- env DISPLAY=:0 XAUTHORITY=/home/alice/.Xauthority "
    "XDG_RUNTIME_DIR=/run/user/1000 HOME=/home/alice USER=alice LOGNAME=alice"
)
SOCK = "unix:/home/alice/kitty1.sock"
SOCK_PATH = "/home/alice/kitty1.sock"
MODES = ("shell-only", "foreground-vim", "suspended-vim")
DUMP_DIR = "/root/gate1-dump"
DUMP_LOG = f"{DUMP_DIR}.log"
SEED_TO_DUMP_SECONDS = 12


class Process(NamedTuple):
    user: str
    sid: int
    pid: int
    ppid: int
    pgid: int
    tpgid: int
    tty: str
    stat: str
    comm: str
    args: str

    @property
    def running(self):
        return self.stat[0] in "RSDI"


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


def kc(machine, *args):
    return machine.succeed(
        f"{ALICE_ENV} kitten @ --to {SOCK} "
        + " ".join(shlex.quote(a) for a in args)
    )


def send(machine, text):
    return kc(machine, "send-text", "--match", "all", text)


def seed(machine):
    send(
        machine,
        "export PS1='GATE1> '; "
        "TOKEN=$(head -c 18 /dev/urandom | base64 -w0); "
        "{ echo TOKEN=$TOKEN; echo SHELL_PID=$$; echo TTY=$(tty); "
        "stat -Lc 'RDEV=%t MINOR=%T DEV=%D' /proc/$$/fd/0; } "
        "> /home/alice/gate1-oracle.txt; "
        "( n=0; while :; do n=$((n+1)); "
        "echo $n >> /home/alice/gate1-counter.txt; sleep 1; done ) & "
        "echo COUNTER_PID=$! >> /home/alice/gate1-oracle.txt; "
        "stty size > /home/alice/gate1-size-before.txt; "
        "jobs -l > /home/alice/gate1-jobs-before.txt; "
        "printf 'base\\n' > /home/alice/editor.txt; "
        "echo ready > /home/alice/gate1-seed-ready\n",
    )
    machine.wait_until_succeeds(
        "grep -Fxq ready /home/alice/gate1-seed-ready", timeout=60
    )


def oracle(machine):
    text = machine.succeed("cat /home/alice/gate1-oracle.txt")
    values = dict(re.findall(r"^(\w+)=(.*)$", text, re.M))
    match = re.search(r"^RDEV=([0-9a-f]+) MINOR=([0-9a-f]+) DEV=([0-9a-f]+)$", text, re.M)
    assert match, text
    major, minor, dev = match.groups()
    for key in ("SHELL_PID", "COUNTER_PID"):
        assert re.fullmatch(r"[1-9][0-9]*", values[key]), (key, values)
        values[key] = int(values[key])
    rdev = (int(major, 16) << 8) | int(minor, 16)
    values["EXT"] = f"tty[{rdev:x}:{dev}]"
    assert re.fullmatch(r"/dev/pts/[0-9]+", values["TTY"]), values
    return values


def target_tree(machine, pid, label):
    # One ps snapshot avoids racing the counter's short-lived sleep(1) child.
    rows = machine.succeed(
        "ps -ww -eo user=,sid=,pid=,ppid=,pgid=,tpgid=,tty=,stat=,comm=,args= "
        f"| awk '$2 == {pid}'"
    ).strip().splitlines()
    print(f"{label}: USER SID PID PPID PGID TPGID TTY STAT COMM ARGS", *rows, sep="\n")
    assert rows, f"no target processes found for {pid}"
    result = {}
    for row in rows:
        user, sid, pid, ppid, pgid, tpgid, tty, stat, comm, args = row.split(None, 9)
        assert user == "alice", f"non-alice process in target session: {row}"
        proc = Process(user, int(sid), int(pid), int(ppid), int(pgid), int(tpgid), tty, stat, comm, args)
        result[proc.pid] = proc
    return result


def check_job_state(tree, info, mode, vim_pid=None):
    shell = tree[info["SHELL_PID"]]
    tty = info["TTY"].removeprefix("/dev/")
    assert shell.sid == shell.pid == shell.pgid and shell.tty == tty, shell
    assert shell.running, f"source shell is not running: {shell}"
    counter = tree[info["COUNTER_PID"]]
    assert counter.ppid == shell.pid and counter.sid == shell.sid, counter
    assert counter.pgid == counter.pid and counter.tty == tty and counter.running, counter
    editors = [proc for proc in tree.values() if proc.comm == "vim"]
    if mode == "shell-only":
        assert not editors, f"unexpected editor: {editors}"
        foreground = shell.pgid
        editor = None
    else:
        assert len(editors) == 1, f"expected one Vim: {editors}"
        editor = editors[0]
        assert editor.ppid == shell.pid and editor.sid == shell.sid, editor
        assert editor.pgid == editor.pid and editor.tty == tty, editor
        assert vim_pid is None or editor.pid == vim_pid, f"original Vim {vim_pid} replaced: {editor}"
        if mode == "suspended-vim":
            assert editor.stat.startswith("T"), f"Vim is not job-control stopped: {editor}"
            foreground = shell.pgid
        else:
            assert mode == "foreground-vim", mode
            assert editor.running, f"foreground Vim is not running: {editor}"
            foreground = editor.pgid
        assert editor.tpgid == foreground, editor
    assert shell.tpgid == counter.tpgid == foreground, (shell, counter)
    return editor.pid if editor is not None else None


def check_disk_file(machine):
    assert machine.succeed("cat /home/alice/editor.txt") == "base\n", "editor file changed"


def wait_for_vim_state(machine, vim_pid, foreground, state_pattern):
    machine.wait_until_succeeds(
        f"ps -p {vim_pid} -o tpgid=,stat= | "
        f"awk '$1 == {foreground} && $2 ~ /^{state_pattern}/ {{ found = 1 }} "
        "END { exit !found }'",
        timeout=30,
    )


def prepare_vim(machine, info, mode):
    send(machine, "vim /home/alice/editor.txt\n")
    machine.wait_until_succeeds(
        f"{ALICE_ENV} kitten @ --to {SOCK} get-text | grep -qx base", timeout=30
    )
    send(machine, "GoUNSAVED-GATE-ONE")
    send(machine, "\\x1b")
    send(machine, ":call writefile([getline('$')], 'editor-before')\r")
    machine.wait_until_succeeds(
        "grep -Fxq UNSAVED-GATE-ONE /home/alice/editor-before", timeout=30
    )
    check_disk_file(machine)
    tree = target_tree(machine, info["SHELL_PID"], "EDITOR_READY")
    vim_pid = check_job_state(tree, info, "foreground-vim")
    if mode == "suspended-vim":
        send(machine, "\\x1a")
        wait_for_vim_state(machine, vim_pid, info["SHELL_PID"], "T")
    return vim_pid


def verify_original(machine, info, mode, vim_pid):
    shell_pid = info["SHELL_PID"]
    machine.succeed(f"test -c {info['TTY']}")
    tree = target_tree(machine, shell_pid, "TARGET_TREE_AFTER_DUMP")
    check_job_state(tree, info, mode, vim_pid)
    if mode == "shell-only":
        send(machine, 'printf "%s:%s\\n" "$$" "$TOKEN" > /home/alice/gate1-shell-after\n')
        expected = shlex.quote(f"{shell_pid}:{info['TOKEN']}")
        machine.wait_until_succeeds(f"grep -Fxq {expected} /home/alice/gate1-shell-after", timeout=30)
        print("ORIGINAL_SHELL_INPUT_OK", flush=True)
        return
    if mode == "suspended-vim":
        send(machine, "fg\n")
        wait_for_vim_state(machine, vim_pid, vim_pid, "[RSDI]")
    send(machine, ":call writefile([getline('$')], 'editor-after')\r")
    machine.wait_until_succeeds("grep -Fxq UNSAVED-GATE-ONE /home/alice/editor-after", timeout=30)
    send(machine, "u:call writefile([getline('$')], 'editor-undone')\r")
    machine.wait_until_succeeds("grep -Fxq base /home/alice/editor-undone", timeout=30)
    send(machine, "\\x12:call writefile([getline('$')], 'editor-redone')\r")
    machine.wait_until_succeeds("grep -Fxq UNSAVED-GATE-ONE /home/alice/editor-redone", timeout=30)
    check_disk_file(machine)
    tree = target_tree(machine, shell_pid, "ORIGINAL_EDITOR_FOREGROUND")
    check_job_state(tree, info, "foreground-vim", vim_pid)
    print("ORIGINAL_EDITOR_UNDO_REDO_OK", flush=True)


def collect_dump_log(machine):
    status, tail = machine.execute(f"tail -80 {DUMP_LOG} 2>&1")
    print(f"DUMP_LOG_TAIL (tail rc={status}):\n{tail}", flush=True)
    machine.succeed(f"test -s {DUMP_LOG}")
    machine.copy_from_machine(DUMP_LOG)


def compare_dump(machine, mode):
    assert mode in MODES, f"unknown GATE1_MODE: {mode!r}"
    print(f"GATE1_MODE: {mode}", flush=True)
    login(machine)
    machine.wait_for_file(SOCK_PATH, timeout=60)
    machine.wait_until_succeeds(
        f"{ALICE_ENV} kitten @ --to {SOCK} ls >/dev/null", timeout=60
    )
    time.sleep(3)
    kc(machine, "resize-os-window", "--width=100", "--height=30")
    time.sleep(2)
    print("GUEST_VERSIONS:", machine.succeed("uname -sr; criu --version; kitty --version; vim --version | sed -n '1p'"))
    # These paths must not already hold evidence from another attempt.
    machine.succeed(f"test ! -e {DUMP_LOG} && mkdir -m 700 {DUMP_DIR}")
    seed(machine)
    seeded_at = time.monotonic()
    info = oracle(machine)
    print("ORACLE:", info)
    size = machine.succeed("cat /home/alice/gate1-size-before.txt").strip()
    assert size == "30 100", f"unexpected source PTY size: {size}"
    print("SIZE_JOBS_BEFORE:", size, machine.succeed("cat /home/alice/gate1-jobs-before.txt"))
    vim_pid = prepare_vim(machine, info, mode) if mode != "shell-only" else None
    delay = SEED_TO_DUMP_SECONDS - (time.monotonic() - seeded_at)
    assert delay > 0, "fixture setup overran the common pre-dump delay"
    time.sleep(delay)
    print("COUNTER_BEFORE:", machine.succeed("tail -5 /home/alice/gate1-counter.txt"))
    tree = target_tree(machine, info["SHELL_PID"], "TARGET_TREE_BEFORE_DUMP")
    check_job_state(tree, info, mode, vim_pid)
    dump_cmd = (
        f"timeout 120 criu dump -t {info['SHELL_PID']} -D {DUMP_DIR} "
        f"--external {shlex.quote(info['EXT'])} --leave-running -v4 -o {DUMP_LOG}"
    )
    print(f"DUMP_CMD ({time.monotonic() - seeded_at:.2f}s after seed): {dump_cmd}", flush=True)
    try:
        rc, output = machine.execute(dump_cmd)
        print(f"DUMP_RC: {rc}\nDUMP_OUTPUT: {output!r}", flush=True)
    finally:
        try:
            collect_dump_log(machine)
        finally:
            verify_original(machine, info, mode, vim_pid)
    if rc == 0:
        machine.succeed(f"test -s {DUMP_DIR}/inventory.img")
        print("DUMP_INVENTORY_NONEMPTY", flush=True)
    elif not 0 < rc < 124:
        raise AssertionError(f"timeout wrapper could not report a normal CRIU exit: {rc}")
    machine.screenshot("03-after-dump")
    return rc


def run_case(machine, start_all, mode):
    try:
        start_all()
        rc = compare_dump(machine, mode)
    except Exception:
        print(f"GATE1_CASE_RESULT {mode} harness-failed", flush=True)
        raise
    if rc != 0:
        print(f"GATE1_CASE_RESULT {mode} dump-failed", flush=True)
        raise AssertionError(f"CRIU dump failed rc={rc}; original verified, see {DUMP_LOG}")
    print(f"GATE1_CASE_RESULT {mode} dump-ok", flush=True)


# The NixOS test driver injects the machine and start_all symbols.
if "start_all" in globals():
    run_case(machine, start_all, os.environ.get("GATE1_MODE", "suspended-vim"))
