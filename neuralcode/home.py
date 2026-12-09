"""Where neural-code keeps its own files.

By default that's ~/.agents: your keys (env), settings.json, skills/,
sessions/ and the input history. A harness running a team of agents wants
each agent to have its own copy - its own keys, its own skills, its own
sessions - kept apart from yours. So the whole folder can be swapped:

  neuralcode --home ./agents/painter-1      (flag)
  NEURALCODE_HOME=./agents/painter-1 ...    (environment variable)

The flag wins over the variable. The project's own ./.agents folder is still
read on top, as always.

This has to be decided before anything else is imported: config.py reads the
keys the moment it is loaded. So we peek at sys.argv here instead of waiting
for argparse in agent.py (which also knows the flag, for --help and errors).
"""

import os
import sys
from pathlib import Path


def from_argv():
    for index, arg in enumerate(sys.argv):
        if arg == "--home" and index + 1 < len(sys.argv):
            return sys.argv[index + 1]
        if arg.startswith("--home="):
            return arg.split("=", 1)[1]
    return None


HOME = Path(
    from_argv() or os.environ.get("NEURALCODE_HOME") or Path.home() / ".agents"
).expanduser().resolve()
