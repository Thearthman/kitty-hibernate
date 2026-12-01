# Stock Kitty checkpoint and restore

**Workspace hibernation remains blocked.** Linux 6.18.50 in a disposable NixOS KVM guest ran CRIU 4.1.1 and stock Kitty 0.48.2. LightDM logged in the test user through IceWM. The host ran Linux 7.1.5. Each run covers one window within a single guest boot.

## Fresh frontend

`fresh-frontend.py` dumps an interactive Bash and its background counter. The source window uses the ordinary user shell. After checking the dump, the probe starts a second Kitty process with a restore-side child holding a different PTY slave. Guest-root CRIU maps the external tty in the image onto the new slave using `--inherit-fd`. The test uses Kitty remote control inside the guest to send input and collect observations.

In the first successful handoff the shell moved from `/dev/pts/0` to `/dev/pts/1`. Input through the second Kitty elicited the original shell's random token. Its jobs table listed the original counter, which continued from the checkpointed value. The shell owned the foreground group. `stty size` returned the saved 30 rows and 100 columns although the new window had been sized to 32 rows and 120 columns. Bash command history survived. The separate main-screen test below checks a bounded reconstruction path rather than preservation by CRIU. With `--leave-running` the original counter continued writing after the checkpoint and the restored counter repeated those values. The fixture therefore exposes an outstanding requirement for consistent save and retry behavior.

The headless repeat ran with host `DISPLAY` and `WAYLAND_DISPLAY` unset and `QEMU_OPTS='-display none'`. The driver exited 0. Its result recorded `token_match=True`, source `/dev/pts/0`, destination `/dev/pts/1`, and distinct Kitty PIDs (963 and 1175). The guest shut down after the test. For this run the headless setting is evidenced by the invocation and driver configuration, not by a live capture of QEMU's argument vector.

## Controlled dump comparison

`./compare-gate1.sh` exited **1**: the shell-only dump succeeded, both Vim dumps failed, and no case reported a harness failure. It ran the same driver in three fresh guests with Vim 9.2 installed, a 30-row by 100-column stock Kitty PTY, the same Bash and background counter seed, and `--external 'tty[8800:21]' --leave-running -v4` on `/dev/pts/0`. The dump commands were submitted 12.08–12.14 seconds after observing seed readiness; the latest counter value at each pre-dump sample was 13. Host display variables were unset and the runner supplied `QEMU_OPTS='-display none'` (invocation and driver configuration, not a live QEMU argument capture).

| Case | Observed state before dump | Dump / driver status | Original after dump |
| --- | --- | --- | --- |
| Shell only | Bash SID/PGID 1009; TTY foreground group 1009 | `0 / 0`; nonempty `inventory.img`; `Dumping finished successfully` | Same Bash foreground; fresh Kitty input returned its PID and in-memory token |
| Foreground Vim | Bash SID/PGID 1008; Vim PGID and TTY foreground group 1100; Vim `Sl+` | `1 / 1`; parasite page-splice error in Vim PID 1100 | Same Vim remained foreground; unsaved line, undo and redo verified |
| Suspended Vim | Bash SID/PGID and TTY foreground group 1004; Vim PGID 1098; Vim `Tl` | `1 / 1`; parasite page-splice error in Vim PID 1098 | Same Vim remained stopped until `fg` through Kitty; unsaved line, undo and redo verified |

In both Vim cases `editor.txt` still contained only `base`; the in-memory last line was `UNSAVED-GATE-ONE` before and after the dump, `base` after undo, and `UNSAVED-GATE-ONE` after redo. Both CRIU logs report:

```text
Error (criu/pie/parasite.c:104): Can't splice all pages to pipe (3751936/922)
Error (criu/mem.c:672): Can't dump page with parasite
Error (criu/cr-dump.c:2111): Dumping FAILED.
```

The matching error on the foreground Vim PID shows that suspension is not required to reproduce this failure on the tested fixture. The comparison does not establish its root cause or a workaround. The probe did not kill or restore the sources; the driver cleaned up the disposable guests after verification.

Local evidence for this run: `/tmp/kitty-gate1-comparison.8qy02qjy/`, with `driver.log` and `out/gate1-dump.log` under each of `shell-only/`, `foreground-vim/`, and `suspended-vim/`. The runner prints a new evidence directory for each reproduction.

## Plain-text terminal fidelity

`./probe-terminal-fidelity.sh` exited **0** (NixOS driver **0**) in one disposable guest boot. Live QEMU argv had `-display none` and `-no-reboot`; its environment had neither `DISPLAY` nor `WAYLAND_DISPLAY`. The guest ran Linux 6.18.50, CRIU 4.1.1 and stock Kitty 0.48.2. CRIU dump and restore both returned **0** with a nonempty `inventory.img`. The source Kitty (PID 962, `/dev/pts/0`) and destination Kitty (PID 1303, `/dev/pts/1`) were separate processes and PTYs.

| Check | Observed result |
| --- | --- |
| Source oracle | `cat` of a guest fixture produced the marker lines; the typed command contained none of them. Each marker occurred once in `get-text --extent all`. The 30-row bottom viewport had `VISIBLE-199FB2-ACTUAL-OUTPUT` at row 8 and `VISIBLE-7F8CD9-ACTUAL-OUTPUT` at row 25; the off-screen line was absent. |
| Raw handoff, before input or replay | The restored shell was foreground on the new slave. Both destination `get-text --extent screen` and `--extent all` were blank, with none of the source markers. CRIU did not bring over the terminal transcript. |
| Bounded reconstruction | A guest helper wrote the verified 1,803-byte ASCII suffix from source `get-text --extent all` to the new PTY slave as output. The bottom viewport matched the source byte for byte. After `scroll-window 30l-`, `OFFSCREEN-4EC102-ACTUAL-OUTPUT` was visible at row 20, and that viewport also matched the source byte for byte. `scroll-window end` recovered the same bottom viewport. |
| New shell input and real resize | Both Kitty and `stty` reported 30 rows × 100 columns immediately after restore and 24 × 84 after `resize-os-window`. New shell input returned the original in-memory token and PID 975 on `/dev/pts/1` before and after the resize, with matching shell-run `stty size`. |

Evidence: `/tmp/kitty-terminal-fidelity.bjOyElx8/driver.log` and `out/{source-,baseline-,reconstructed-}*.txt` under that directory. The captures show the source fixture, blank raw destination, and matching reconstructed viewports. The driver terminated the guest; no checkpoint images were exported. The older standalone `fresh-frontend.py` invocation also exited **0** with `token_match=True` (`/tmp/kitty-fresh-regression.pklEIH9m/driver.log`). A concurrent auxiliary invocation timed out while starting the driver VLANs, before reaching the probe (`/tmp/kitty-fresh-regression.1ZNizqYW/driver.log`); this did not affect the fidelity result.

## Acceptance status

The editor dump failure still blocks workspace hibernation. The fidelity test reconstructs only a bounded, unwrapped synthetic main-screen text transcript and its scrollback at a matched grid size. It does not restore arbitrary scrollback, styling, cursor or terminal modes, the alternate screen, foreground editor state or job control, placement and focus, or anything across reboot. The size agreement and resize are for this shell fixture only. The guest uses a root test driver for CRIU, so privilege isolation for a deployed helper also remains open.
