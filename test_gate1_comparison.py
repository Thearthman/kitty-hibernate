"""Focused Gate 1 checks that do not boot a guest or contact a display."""
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

PROJECT = Path(__file__).resolve().parent
PROBE = runpy.run_path(str(PROJECT / "gate1-kitty-criu.py"))
check_job_state = PROBE["check_job_state"]
verify_original = PROBE["verify_original"]
Process = PROBE["Process"]
INFO = {"SHELL_PID": 10, "COUNTER_PID": 11, "TTY": "/dev/pts/0", "TOKEN": "test-token"}


def tree(tpgid, vim_stat=None, shell_stat="Ss"):
    rows = {
        10: Process("alice", 10, 10, 2, 10, tpgid, "pts/0", shell_stat, "bash", "bash"),
        11: Process("alice", 10, 11, 10, 11, tpgid, "pts/0", "S", "bash", "bash"),
    }
    if vim_stat:
        rows[12] = Process("alice", 10, 12, 10, 12, tpgid, "pts/0", vim_stat, "vim", "vim editor.txt")
    return rows


class Gate1JobStateTests(unittest.TestCase):
    def test_expected_and_incorrect_job_states(self):
        self.assertIsNone(check_job_state(tree(10), INFO, "shell-only"))
        self.assertEqual(check_job_state(tree(12, "Sl+"), INFO, "foreground-vim"), 12)
        self.assertEqual(check_job_state(tree(10, "Tl"), INFO, "suspended-vim"), 12)
        for mode, rows in (
            ("shell-only", tree(10, "T")),
            ("shell-only", tree(10, shell_stat="T")),
            ("foreground-vim", tree(10, "Sl+")),
            ("foreground-vim", tree(12, "T")),
            ("suspended-vim", tree(10, "Sl")),
            ("suspended-vim", tree(12, "Tl")),
        ):
            with self.subTest(mode=mode, rows=rows), self.assertRaises(AssertionError):
                check_job_state(rows, INFO, mode)
        with self.assertRaisesRegex(AssertionError, "original Vim 13 replaced"):
            check_job_state(tree(12, "Sl+"), INFO, "foreground-vim", vim_pid=13)

    def test_original_input_resumes_only_suspended_vim(self):
        foreground = tree(12, "Sl+")
        for mode, before, vim_pid in (
            ("shell-only", tree(10), None),
            ("foreground-vim", foreground, 12),
            ("suspended-vim", tree(10, "Tl"), 12),
        ):
            with self.subTest(mode=mode):
                machine = Mock()
                machine.succeed.return_value = "base\n"
                with patch.dict(verify_original.__globals__, {
                    "target_tree": Mock(side_effect=[before, foreground]),
                    "send": Mock(),
                    "wait_for_vim_state": Mock(),
                    "print": Mock(),
                }) as probe:
                    verify_original(machine, INFO, mode, vim_pid)
                    inputs = [call.args[1] for call in probe["send"].call_args_list]
                    self.assertEqual("fg\n" in inputs, mode == "suspended-vim")
                    if mode == "shell-only":
                        self.assertIn('"$$" "$TOKEN"', inputs[0])
                    else:
                        self.assertTrue(inputs[-3].startswith(":call writefile"))
                        self.assertTrue(inputs[-2].startswith("u:call writefile"))
                        self.assertTrue(inputs[-1].startswith("\\x12:call writefile"))


class Gate1ComparisonRunnerTests(unittest.TestCase):
    def test_harness_failure_does_not_mask_other_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            build = bin_dir / "nix-build"
            build.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$FAKE_DRIVER"\n')
            build.chmod(0o700)
            driver = bin_dir / "nixos-test-driver"
            driver.write_text('''#!/usr/bin/env bash
set -eu
[[ ! -v DISPLAY && ! -v WAYLAND_DISPLAY && $QEMU_OPTS == '-display none' ]]
[[ ! -v NIX_DISK_IMAGE && ! -v QEMU_KERNEL_PARAMS ]]
[[ ${PWD##*/} == "$GATE1_MODE" && $* == *"-o $PWD/out" ]]
printf '%s %s\\n' "$GATE1_MODE" "$PWD" >> "$RUNS"
case $GATE1_MODE in
    shell-only) result="$SHELL_OUTCOME"; rc="$SHELL_RC" ;;
    foreground-vim) result=dump-ok; rc=0 ;;
    suspended-vim) result=dump-failed; rc=1 ;;
esac
printf 'GATE1_CASE_RESULT %s %s\\n' "$GATE1_MODE" "$result"
exit "$rc"
''')
            driver.chmod(0o700)
            for outcome, rc, expected_exit in (
                ("harness-failed", 1, 2),
                ("dump-ok", 124, 2),  # Timeout after a success marker is not a success.
                ("dump-ok", 0, 1),
            ):
                with self.subTest(shell_outcome=outcome, shell_rc=rc):
                    runs = root / "runs"
                    runs.write_text("")
                    env = dict(os.environ, FAKE_DRIVER=tmp, TMPDIR=tmp, RUNS=str(runs),
                               DISPLAY="unsafe", WAYLAND_DISPLAY="unsafe", QEMU_OPTS="-display gtk",
                               NIX_DISK_IMAGE="existing.qcow2", QEMU_KERNEL_PARAMS="override",
                               PATH=f"{bin_dir}:{os.environ['PATH']}",
                               SHELL_OUTCOME=outcome, SHELL_RC=str(rc))
                    completed = subprocess.run(["bash", str(PROJECT / "compare-gate1.sh")],
                                               env=env, capture_output=True, text=True, timeout=10)
                    output = completed.stdout + completed.stderr
                    self.assertEqual(completed.returncode, expected_exit, output)
                    expected_outcome = "dump-ok" if rc == 0 else "harness-failed"
                    self.assertIn(f"shell-only: {expected_outcome} (driver rc={rc})", output)
                    self.assertIn("foreground-vim: dump-ok (driver rc=0)", output)
                    self.assertIn("suspended-vim: dump-failed (driver rc=1)", output)
                    self.assertEqual(
                        [line.split()[0] for line in runs.read_text().splitlines()],
                        ["shell-only", "foreground-vim", "suspended-vim"],
                    )


if __name__ == "__main__":
    unittest.main()
