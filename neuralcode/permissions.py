"""Which tool calls need a human.

The sandbox decides what is *possible*. These rules only decide what is worth
interrupting you for - so read-only commands run silently, and the risky ones
still stop and ask.
"""

from fnmatch import fnmatch
from pathlib import Path

from . import sandbox

PROJECT = Path.cwd().resolve()

# Filled in from settings files (settings.py). Empty means: just the defaults.
TOOL_RULES = {}  # tool name -> allow | ask | deny
WRITE_PATHS = []  # extra places write_file and str_replace may touch unasked

# Last matching rule wins, so put the catch-all first.
BASH_RULES = {
    "*": "ask",
    # read-only: let them through
    "ls*": "allow",
    "pwd": "allow",
    "cd *": "allow",
    "echo *": "allow",
    "sort*": "allow",
    "uniq*": "allow",
    "cut *": "allow",
    "basename *": "allow",
    "dirname *": "allow",
    "date*": "allow",
    "env": "allow",
    "cat *": "allow",
    "head *": "allow",
    "tail *": "allow",
    "wc *": "allow",
    "file *": "allow",
    "which *": "allow",
    "grep *": "allow",
    "rg *": "allow",
    "find *": "allow",
    "tree*": "allow",
    "git status*": "allow",
    "git diff*": "allow",
    "git log*": "allow",
    "git show*": "allow",
    "git ls-files*": "allow",
    "pytest*": "allow",
    "python -m pytest*": "allow",
    # risky: never, even if the user says yes
    "rm *": "deny",
    "sudo *": "deny",
    "chmod *": "deny",
    "chown *": "deny",
    "git push*": "deny",
    "git reset*": "deny",
    "git clean*": "deny",
}

def split_command(command):
    """Split a compound command on the separators that actually separate.

    A naive split on | and ; also cuts inside quotes, so `rg "cap|max"` breaks
    into fragments that match no rule and fall through to "ask". Anything
    quoted or backslash-escaped is an argument, not a separator, and so is the
    & in a redirection like 2>&1.
    """
    parts, current, quote = [], [], None
    index = 0
    while index < len(command):
        char = command[index]
        if quote:
            current.append(char)
            quote = None if char == quote else quote
        elif char == "\\":
            current.append(char)
            index += 1
            if index < len(command):
                current.append(command[index])
        elif char in "\"'":
            quote = char
            current.append(char)
        elif char == "&" and ((current and current[-1] in "<>") or command[index + 1:index + 2] == ">"):
            current.append(char)  # a redirection (2>&1, >&2, &>file), not "run in the background"
        elif char in "&|;":
            parts.append("".join(current))
            current = []
            while index + 1 < len(command) and command[index + 1] in "&|":
                index += 1
        else:
            current.append(char)
        index += 1

    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def decide(command):
    """Rate every part of a compound command; the strictest verdict wins."""
    verdicts = []
    for part in split_command(command):
        action = "ask"
        for pattern, rule in BASH_RULES.items():
            if fnmatch(part, pattern):
                action = rule
        verdicts.append(action)

    for strictest in ("deny", "ask"):
        if strictest in verdicts:
            return strictest
    return "allow"


def inside_project(path):
    resolved = Path(path).resolve()
    return any(root == resolved or root in resolved.parents for root in [PROJECT, *WRITE_PATHS])


STRICTNESS = ["allow", "ask", "deny"]


def tool_rule(name):
    """The settings rule for a tool, if any. Wildcards work; last match wins."""
    verdict = None
    for pattern, rule in TOOL_RULES.items():
        if fnmatch(name, pattern):
            verdict = rule
    return verdict


def check(name, args):
    """Return (action, reason). Action is allow, ask or deny.

    A tool rule from settings replaces the default verdict - except for bash,
    where the per-command rules still apply and the tool rule can only make
    things stricter ("bash": "deny" turns bash off; "allow" changes nothing).
    """
    # Hidden places beat every rule and every yes: same fence as the sandbox's.
    if name in ("read_file", "write_file", "str_replace") and sandbox.hidden(args["path"]):
        return "deny", f"{args['path']} is somewhere you may not read"

    if name == "bash":
        action = decide(args["command"])
        rule = tool_rule("bash")
        if rule and STRICTNESS.index(rule) > STRICTNESS.index(action):
            action = rule
        return action, f"run: {args['command']}"

    rule = tool_rule(name)
    if rule:
        return rule, f"{name} {args}"

    if name in ("write_file", "str_replace") and not inside_project(args["path"]):
        return "ask", f"{name} outside {PROJECT}: {args['path']}"

    return "allow", None
