"""Kernel-enforced limits on what bash can touch.

One policy - read anything except what settings hide, write only inside the
project, network on unless settings turn it off - and a different enforcement
mechanism per OS. The idea ports; the mechanism never does.

The macOS profile is adapted from openai/codex (Apache-2.0), simplified.
https://github.com/openai/codex
"""

import shutil
import subprocess
import sys
from pathlib import Path

PROJECT = Path.cwd().resolve()

# Settings files change the policy (settings.py): more places to write, places
# nothing may read or write (DENY_READ), folders inside those that stay
# readable (ALLOW_READ), and network. Where these nest, the deepest one wins:
# hide a whole folder, open one folder inside it again.
WRITE_PATHS = []
DENY_READ = []
ALLOW_READ = []
NETWORK = True


def layers():
    """(path, "hide" | "read" | "write") for every path that says something,
    shallowest first, so each one overrides the ones above it."""
    marked = [(p, "hide") for p in DENY_READ] + [(p, "read") for p in ALLOW_READ]
    marked += [(p, "write") for p in [PROJECT, *WRITE_PATHS]]
    return sorted(marked, key=lambda m: len(m[0].parts))


def hidden(path):
    """True if the deepest rule covering the path hides it. Symlinks are
    followed first, so a link in the project can't reach in either."""
    resolved = Path(path).expanduser().resolve()
    verdict = "read"
    for place, kind in layers():
        if resolved == place or place in resolved.parents:
            verdict = kind
    return verdict == "hide"

# With network on, HTTPS also needs Apple's system services (name lookup and
# certificate checks go through several of them), so those open up too. This
# only happens with network on; writes stay fenced either way.
NETWORK_SERVICES = r"""(allow network*)
(allow system-socket)
(allow mach-lookup (global-name-regex #"^com\.apple\."))"""


def profile():
    # In a sandbox profile the later rule wins where two match, so the layers
    # go shallowest first. file-link is fenced too, or a hard link made in the
    # project would be a way into a hidden folder.
    rules = {
        "hide": '(deny file-read* file-write* file-link (subpath "{}"))',
        "read": '(allow file-read* (subpath "{}"))\n(deny file-write* file-link (subpath "{}"))',
        "write": '(allow file-read* file-write* file-link (subpath "{}"))',
    }
    layered = "\n".join(rules[kind].format(path, path) for path, kind in layers())
    return f"""(version 1)
(deny default)
(allow process-exec process-fork signal)
(allow file-read*)
(allow sysctl-read)
{NETWORK_SERVICES if NETWORK else "(deny network*)"}
(allow file-write* (literal "/dev/null"))
{layered}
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
        for path, kind in layers():  # shallowest first: later mounts cover earlier ones
            if kind == "write":
                binds += ["--bind", str(path), str(path)]
            elif kind == "read" and path.exists():
                binds += ["--ro-bind", str(path), str(path)]
            elif path.is_dir():
                binds += ["--tmpfs", str(path)]
            elif path.exists():
                binds += ["--ro-bind", "/dev/null", str(path)]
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
