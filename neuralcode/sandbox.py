"""Kernel-enforced limits on what bash can touch.

One policy - read anything, write only inside the project, no network - and a
different enforcement mechanism per OS. The idea ports; the mechanism never does.

The macOS profile is adapted from openai/codex (Apache-2.0), simplified.
https://github.com/openai/codex
"""

import shutil
import subprocess
import sys
from pathlib import Path

PROJECT = Path.cwd().resolve()

# Settings files can widen the policy (settings.py): more places to write,
# and network access. The defaults are the same as before.
WRITE_PATHS = []
NETWORK = False

# With network on, HTTPS also needs Apple's system services (name lookup and
# certificate checks go through several of them), so those open up too. This
# only happens when a settings file turns network on; writes stay fenced.
NETWORK_SERVICES = r"""(allow network*)
(allow system-socket)
(allow mach-lookup (global-name-regex #"^com\.apple\."))"""


def profile():
    writable = " ".join(f'(subpath "{path}")' for path in [PROJECT, *WRITE_PATHS])
    return f"""(version 1)
(deny default)
(allow process-exec process-fork signal)
(allow file-read*)
(allow sysctl-read)
{NETWORK_SERVICES if NETWORK else "(deny network*)"}
(allow file-write* {writable} (literal "/dev/null"))
(deny file-write* (subpath "{PROJECT}/.git"))
"""


def wrap(command):
    """Wrap a shell command in an OS sandbox. None means we have no sandbox."""
    if sys.platform == "darwin":
        # Inline (-p), not a shared temp file: several agents can run at once,
        # each with its own write paths.
        return ["sandbox-exec", "-p", profile(), "/bin/sh", "-c", command]

    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        binds = []
        for path in [PROJECT, *WRITE_PATHS]:
            binds += ["--bind", str(path), str(path)]
        return [
            "bwrap",
            "--ro-bind", "/", "/",
            *binds,
            "--dev", "/dev", "--proc", "/proc",
            *([] if NETWORK else ["--unshare-net"]),
            "--die-with-parent",
            "/bin/sh", "-c", command,
        ]

    return None  # Windows, or Linux without bubblewrap


def name():
    if sys.platform == "darwin":
        return "seatbelt"
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        return "bubblewrap"
    return "none"


def run(command, timeout=60, input=None):
    """Run a command, sandboxed when the OS lets us."""
    sandboxed = wrap(command)
    return subprocess.run(
        sandboxed or command,
        shell=sandboxed is None,
        capture_output=True,
        text=True,
        timeout=timeout,
        input=input,
    )
