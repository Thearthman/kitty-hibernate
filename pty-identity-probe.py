#!/usr/bin/env python3
"""Disposable-PTY probe for kitty-hibernate feasibility gate 1.

Question this probe answers with on-host evidence:

    Is a terminal's identity and job-control state carried by the kernel tty
    object (reachable through its master open file description) rather than by
    the process that created it?

This is a live PTY control, not a frontend or checkpoint test. It cannot
measure screen/history fidelity or demonstrate that a tty survives reboot.

Safety: this probe allocates its own private PTY pair and its own child shell
(`bash --norc --noprofile -i`). It never touches an existing terminal, never
uses sudo, never changes host configuration, and never signals any process it
did not create. Everything is torn down before exit.

Each assertion prints `OBSERVED:` or `FAILED:` plus `RESULT <id> PASS|FAIL`.
Exit code is 0 only when every assertion passes.
"""

from __future__ import annotations

import array
import fcntl
import os
import pty
import select
import signal
import socket
import struct
import sys
import termios
import tempfile
import time

TIMEOUT = 8.0
BASH = "/run/current-system/sw/bin/bash"
PROMPT = b"PROBE-RDY> "

failures: list[str] = []


def observe(msg: str) -> None:
    print(f"OBSERVED: {msg}", flush=True)


def fail(msg: str) -> None:
    failures.append(msg)
    print(f"FAILED: {msg}", flush=True)


def result(rid: str, ok: bool, note: str = "") -> None:
    print(f"RESULT {rid} {'PASS' if ok else 'FAIL'}" + (f" {note}" if note else ""), flush=True)


def set_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def get_winsize(fd: int) -> tuple[int, int]:
    rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    return rows, cols


def proc_state(pid: int) -> str:
    """Single-letter process state from /proc, or 'gone'."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return "gone"
    # comm may contain spaces and parens; state follows the last ')'.
    return chr(data[data.rindex(b")") + 2])


class PtyReader:
    """Accumulating reader for one master fd with deadline-bounded matching."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.buf = b""

    def reset(self) -> None:
        self.buf = b""

    def read_until(self, marker: bytes, timeout: float = TIMEOUT) -> bool:
        deadline = time.monotonic() + timeout
        while marker not in self.buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            r, _, _ = select.select([self.fd], [], [], remaining)
            if not r:
                return False
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                return False
            if not chunk:
                return False
            self.buf += chunk
        return True


def wait_for_file_line(path: str, needle: bytes, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open(path, "rb") as f:
                if needle in f.read():
                    return True
        except FileNotFoundError:
            pass
        time.sleep(0.05)
    return False


def make_winch_helper(directory: str) -> tuple[str, str]:
    """Foreground helper that records readiness and every received SIGWINCH."""
    script = os.path.join(directory, "winch.sh")
    outfile = os.path.join(directory, "winch.log")
    with open(script, "w") as f:
        f.write(
            "#!/bin/bash\n"
            'trap \'echo WINCH >> "$1"\' WINCH\n'
            'echo READY >> "$1"\n'
            "for _ in $(seq 1 60); do sleep 0.1; done\n"
        )
    os.chmod(script, 0o700)
    return script, outfile


def spawn_shell(slave: int) -> int:
    """Fork a shell that owns `slave` as controlling tty in its own session."""
    pid = os.fork()
    if pid == 0:  # child
        try:
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            for target in (0, 1, 2):
                os.dup2(slave, target)
            if slave > 2:
                os.close(slave)
            os.execve(
                BASH,
                [BASH, "--norc", "--noprofile", "-i"],
                {"PATH": "/run/current-system/sw/bin:/usr/bin:/bin", "HOME": "/nonexistent", "HISTFILE": "/dev/null", "INPUTRC": "/dev/null", "TERM": "xterm-256color", "PS1": PROMPT.decode()},
            )
        except BaseException:
            os._exit(127)
    return pid


def recv_fd(sock: socket.socket) -> int:
    fds = array.array("i")
    msg, ancdata, _, _ = sock.recvmsg(1, socket.CMSG_LEN(fds.itemsize))
    for level, ctype, cdata in ancdata:
        if level == socket.SOL_SOCKET and ctype == socket.SCM_RIGHTS:
            fds.frombytes(cdata[: len(cdata) - (len(cdata) % fds.itemsize)])
    if not fds:
        raise RuntimeError(f"no fd received (msg={msg!r})")
    return fds[0]


def run_holder(master: int, report_fd: int, shell_pid: int, tty_path: str,
               helper_script: str, helper_outfile: str) -> None:
    """Second owner of the tty: everything below happens via a handed-off master."""
    lines: list[str] = []

    def emit(line: str) -> None:
        lines.append(line)
        os.write(report_fd, (line + "\n").encode())

    def done() -> None:
        emit("HOLDER-DONE")
        os._exit(0)

    try:
        print(f"HOLDER: received master fd {master}, isatty={os.isatty(master)}", flush=True)
        emit(f"HOLDER isatty after handoff: {os.isatty(master)}")
        emit(f"HOLDER master fd path: {os.ttyname(master)}")

        reader = PtyReader(master)

        # -- A2: the same tty instance, still owned by the original session.
        fg_pgrp = os.tcgetpgrp(master)
        emit(f"HOLDER tty fg pgrp seen by foreign owner: {fg_pgrp} (original shell pid: {shell_pid})")
        reader.reset()
        os.write(master, b"tty\n")
        same_tty = reader.read_until(tty_path.encode(), TIMEOUT) and reader.read_until(PROMPT, TIMEOUT)
        emit(f"HOLDER shell reports original pty path {tty_path}: {same_tty}")
        reader.reset()
        os.write(master, b"echo ALIVE-MARK\n")
        alive = reader.read_until(b"ALIVE-MARK") and reader.read_until(PROMPT)
        emit(f"HOLDER shell interactive after handoff: {alive}")

        # -- A3: foreground job control driven by the new owner.
        reader.reset()
        os.write(master, b"sleep 30\n")
        time.sleep(0.4)
        in_fg = os.tcgetpgrp(master) not in (0, shell_pid)
        os.write(master, b"\x03")  # VINTR -> tty delivers SIGINT to fg pgrp
        interrupted = reader.read_until(PROMPT, TIMEOUT)
        emit(f"HOLDER fg job running before ^C: {in_fg}; prompt returned after ^C: {interrupted}")

        # -- A4: dimensions and SIGWINCH driven by the new owner.
        reader.reset()
        os.write(master, f"bash {helper_script} {helper_outfile}\n".encode())
        ready = wait_for_file_line(helper_outfile, b"READY", TIMEOUT)
        before = get_winsize(master)
        set_winsize(master, 40, 100)
        after = get_winsize(master)
        winch = wait_for_file_line(helper_outfile, b"WINCH", TIMEOUT)
        emit(f"HOLDER winsize before/after TIOCSWINSZ: {before} -> {after}")
        emit(f"HOLDER SIGWINCH delivered to fg pgrp via foreign master: {winch}")
        os.write(master, b"\x03")
        reader.read_until(PROMPT, TIMEOUT)
        reader.reset()
        os.write(master, b"stty size\n")
        stty_ok = reader.read_until(b"40 100", TIMEOUT)
        emit(f"HOLDER stty size reports propagated dimension: {stty_ok} (helper ready={ready})")

        # -- A5: what happens to the session when the last master fd closes.
        emit(f"HOLDER shell state before final close: {proc_state(shell_pid)}")
        os.close(master)
        deadline = time.monotonic() + TIMEOUT
        state = "unknown"
        while time.monotonic() < deadline:
            state = proc_state(shell_pid)
            if state in ("Z", "gone"):
                break
            time.sleep(0.05)
        emit(f"HOLDER shell state after last master close: {state}")
        done()
    except BaseException as e:  # keep the parent unblocked on any holder fault
        emit(f"HOLDER-ERROR {type(e).__name__}: {e}")
        os._exit(1)


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="kitty-hibernate-gate1-")
    helper_script, helper_outfile = make_winch_helper(workdir)

    master, slave = pty.openpty()
    set_winsize(master, 24, 80)
    tty_path = os.ttyname(slave)
    shell_pid = spawn_shell(slave)
    os.close(slave)

    # Bound total runtime so a wedged shell can never hang the probe.
    def on_alarm(signum, frame):
        raise TimeoutError("global probe timeout")

    signal.signal(signal.SIGALRM, on_alarm)
    signal.alarm(120)

    reader = PtyReader(master)
    holder_pid = -1
    try:
        if not reader.read_until(PROMPT, TIMEOUT):
            fail(f"shell did not produce prompt on {tty_path}")
            return 1

        # -- A1 (pre-handoff baseline): the tty instance and its job control state.
        rows, cols = get_winsize(master)
        fg_pgrp = os.tcgetpgrp(master)
        sid = os.getsid(shell_pid)
        observe(f"fresh pty: path={tty_path} size={rows}x{cols} shell_pid={shell_pid} sid={sid} fg_pgrp={fg_pgrp}")
        observe(f"shell is session leader of its own session: {sid == shell_pid}")
        attach = os.readlink(f"/proc/{shell_pid}/fd/0")
        observe(f"shell fd0 resolves to: {attach} (matches allocated pty: {attach == tty_path})")
        baseline_ok = fg_pgrp == shell_pid and sid == shell_pid and attach == tty_path

        # -- baseline job control from the creating process.
        reader.reset()
        os.write(master, b"sleep 30\n")
        time.sleep(0.4)
        fg_baseline = os.tcgetpgrp(master) not in (0, shell_pid)
        os.write(master, b"\x03")
        ctrl_c_baseline = reader.read_until(PROMPT, TIMEOUT)
        observe(f"creating process fg control: job started={fg_baseline} interrupted_by_^C={ctrl_c_baseline}")

        # -- Hand the master to an unrelated process, then drop our own copy.
        parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        report_r, report_w = os.pipe()
        holder_pid = os.fork()
        if holder_pid == 0:  # holder process
            parent_sock.close()
            os.close(report_r)
            # Drop the duplicate of the master inherited across fork(); only the
            # fd received via SCM_RIGHTS may keep this tty instance alive, so
            # that closing it later really is the last reference.
            os.close(master)
            received = recv_fd(child_sock)
            child_sock.close()
            run_holder(received, report_w, shell_pid, tty_path, helper_script, helper_outfile)
            os._exit(0)

        child_sock.close()
        os.close(report_w)
        socket.send_fds(parent_sock, [b"m"], [master])
        parent_sock.close()
        os.close(master)
        master = -1  # this process no longer owns or can use the tty
        observe("creating process sent master via SCM_RIGHTS and closed its own copy")

        alive = proc_state(shell_pid) not in ("Z", "gone")
        observe(f"shell alive while master is owned only by the holder: {alive}")

        lines: list[str] = []
        buffer = b""
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            r, _, _ = select.select([report_r], [], [], max(0.0, deadline - time.monotonic()))
            if not r:
                break
            chunk = os.read(report_r, 4096)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                text = line.decode()
                print(f"HOLDER: {text}", flush=True)
                lines.append(text)
                if text == "HOLDER-DONE":
                    break
            if lines and lines[-1] == "HOLDER-DONE":
                break
        os.close(report_r)

        def holder_flag(prefix: str) -> str:
            for line in lines:
                if line.startswith(prefix):
                    return line
            return ""

        isatty_line = holder_flag("HOLDER isatty after handoff:")
        fgpgrp_line = holder_flag("HOLDER tty fg pgrp seen by foreign owner:")
        same_tty_line = holder_flag(f"HOLDER shell reports original pty path {tty_path}:")
        identity_ok = (
            isatty_line.endswith("True")
            and f": {shell_pid} " in fgpgrp_line
            and same_tty_line.endswith("True")
        )
        interactive_ok = holder_flag("HOLDER shell interactive after handoff:").endswith("True")
        jobctl_line = holder_flag("HOLDER fg job running before ^C:")
        jobctl_ok = fg_baseline and ctrl_c_baseline and jobctl_line.endswith("before ^C: True; prompt returned after ^C: True")
        winch_line = holder_flag("HOLDER SIGWINCH delivered to fg pgrp via foreign master:")
        dims_line = holder_flag("HOLDER stty size reports propagated dimension:")
        dims_ok = winch_line.endswith("True") and dims_line.endswith(": True (helper ready=True)")
        hangup_line = holder_flag("HOLDER shell state after last master close:")
        hangup_state = hangup_line.rsplit(": ", 1)[-1] if hangup_line else "unknown"
        hangup_ok = hangup_state in ("Z", "gone")

        result("A1-fresh-tty-identity", baseline_ok, f"tty={tty_path}")
        result("A2-tty-survives-owner-handoff", identity_ok and interactive_ok)
        result("A3-fg-job-control-from-foreign-owner", jobctl_ok)
        result("A4-dimensions-sigwinch-from-foreign-owner", dims_ok)
        result("A5-last-master-close-hangs-up-session", hangup_ok, f"state={hangup_state}")

        for rid, ok in (
            ("A1-fresh-tty-identity", baseline_ok),
            ("A2-tty-survives-owner-handoff", identity_ok and interactive_ok),
            ("A3-fg-job-control-from-foreign-owner", jobctl_ok),
            ("A4-dimensions-sigwinch-from-foreign-owner", dims_ok),
            ("A5-last-master-close-hangs-up-session", hangup_ok),
        ):
            if not ok:
                fail(f"assertion {rid} did not hold")

        print(
            "\nINTERPRETATION: the kernel keeps the tty instance, foreground process group, "
            "input path and dimensions alive as long as one master open file description "
            "exists. Ownership by the creating process is not required.",
            flush=True,
        )
        return 0 if not failures else 1
    finally:
        signal.alarm(0)
        if master >= 0:
            os.close(master)
        # Tear down only processes this probe created.
        if holder_pid > 0:
            try:
                os.kill(holder_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                os.waitpid(holder_pid, 0)
            except ChildProcessError:
                pass
        try:
            os.killpg(shell_pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            os.kill(shell_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(shell_pid, 0)
        except ChildProcessError:
            pass
        for name in ("winch.sh", "winch.log"):
            try:
                os.unlink(os.path.join(workdir, name))
            except FileNotFoundError:
                pass
        try:
            os.rmdir(workdir)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
