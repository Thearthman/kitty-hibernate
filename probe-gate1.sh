#!/usr/bin/env bash
# Preflight only: never dump, restore, contact a compositor or clear a workspace.
set -eu
umask 077

if command -v kitty >/dev/null; then
    kitty --version
    pkg=$(dirname "$(dirname "$(readlink -f "$(command -v kitty)")")")
    if [[ -f $pkg/lib/kitty/kitty/child.py ]]; then
        grep -nF -e 'master, slave = openpty()' -e 'self.child_fd = master' \
            "$pkg/lib/kitty/kitty/child.py" || true
    fi
else
    echo 'Kitty not on PATH'
fi

if ! command -v criu >/dev/null; then
    echo 'BLOCKED: CRIU not on PATH. See README for the temporary Nix shell.'
    exit 1
fi
criu --version
probe_dir=$(mktemp -d)
trap 'rmdir -- "$probe_dir" || :' EXIT
if ! (cd "$probe_dir" && timeout 30 criu check --unprivileged); then
    echo 'BLOCKED: CRIU prerequisite check failed for this invocation.'
    exit 1
fi
echo 'UNPROVEN: prerequisite check passed; no stock Kitty checkpoint/restore has been tested.'
exit 2
