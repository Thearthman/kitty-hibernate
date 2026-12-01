"""Host-side checks of the replay boundary and exact viewport oracle."""
import io
import unittest
from contextlib import redirect_stdout
from importlib import import_module

fidelity = import_module("terminal-fidelity")


class ReplayBytesTests(unittest.TestCase):
    def test_replay_bytes_replays_only_the_exact_fixture_suffix(self):
        captured = "\x1b[31mstartup and command echo\n" + "\n".join(fidelity.CONTENTS) + "\n"
        self.assertEqual(fidelity.replay_bytes(captured, 100), "\n".join(fidelity.CONTENTS).encode("ascii"))

    def test_replay_bytes_rejects_non_fixture_text_or_controls_in_suffix(self):
        for replacement in ("wrong", "\x1b[H" + fidelity.OFFSCREEN, "\r" + fidelity.OFFSCREEN):
            with self.subTest(replacement=replacement):
                lines = list(fidelity.CONTENTS)
                lines[24] = replacement
                with self.assertRaisesRegex(AssertionError, "exact synthetic fixture"):
                    fidelity.replay_bytes("\n".join(lines) + "\n", 100)

    def test_replay_bytes_rejects_lines_that_can_wrap(self):
        with self.assertRaisesRegex(AssertionError, "would wrap"):
            fidelity.replay_bytes("\n".join(fidelity.CONTENTS) + "\n", len(fidelity.OFFSCREEN))


class ViewportOracleTests(unittest.TestCase):
    def test_validate_viewport_rejects_moved_visible_or_unhidden_offscreen_marker(self):
        rows = fidelity.SOURCE_SIZE[0]
        expected = fidelity.CONTENTS[-rows:]
        moved = list(expected)
        moved[7], moved[8] = moved[8], moved[7]
        unhidden = (fidelity.OFFSCREEN,) + expected[1:]
        with redirect_stdout(io.StringIO()):
            fidelity.validate_viewport("\n".join(expected) + "\n", expected, "bottom")
            for actual in (moved, unhidden):
                with self.subTest(actual=actual), self.assertRaises(fidelity.FidelityMismatch):
                    fidelity.validate_viewport("\n".join(actual) + "\n", expected, "bottom")


if __name__ == "__main__":
    unittest.main()
