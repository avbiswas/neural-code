"""Settings files: what this agent may use, and what it may do.

Three layers, later ones win:

  ~/.agents/settings.json        you, everywhere (or --home DIR/settings.json)
  ./.agents/settings.json        this project
  --settings FILE                this one run (what a harness passes in)

Then a few flags win over all of them: --tools, --append-system-prompt and
--append-system-prompt-file.

Dicts merge key by key, so a project file can add one bash rule without
restating the rest. Lists and plain values replace.

{
  "model": "deepseek/deepseek-v4-flash",
  "max_turns": 50,
  "append_system_prompt": "You are the art director of a team.",
  "append_system_prompt_file": "role.md",
  "tools": ["bash", "read_file", "write_file", "str_replace"],
  "custom_tools": [{
      "name": "paint_tile",
      "description": "Paint one tile of the shared canvas.",
      "parameters": {"type": "object", "properties": {...}, "required": [...]},
      "command": "python3 /env/tools/paint_tile.py"
  }],
  "mcp_servers": {
      "canvas": {"command": "python3", "args": ["/env/server.py"]},
      "search": {"type": "http", "url": "http://localhost:8000/mcp"}
  },
  "permissions": {
      "bash": {"npm test*": "allow", "git push*": "deny"},
      "tools": {"write_file": "ask", "paint_tile": "allow"},
      "write_paths": ["/shared/notes"]
  },
  "sandbox": {"write_paths": ["/shared/notes"], "deny_read": ["~/.ssh"], "network": false},
  "permission_mode": "auto",
  "auto_mode": {"model": "...", "soft_deny": ["..."]}
}

permission_mode "auto" sends the questions the rules would ask to a reviewer
model instead of to you (auto.py).

A custom tool is a shell command. It gets the call's arguments as JSON on
stdin, and whatever it prints is the result. It runs inside the same OS
sandbox as bash.

MCP servers (mcp_client.py) can also come from --mcp-config, a file or inline
JSON in Claude Code's {"mcpServers": {...}} shape; it can be given more than
once. Their tools are named mcp__<server>__<tool>, and "tools" and
"permissions.tools" accept wildcards such as "mcp__canvas__*".
"""

import json
from fnmatch import fnmatch
from pathlib import Path

from .home import HOME

FILES = [
    HOME / "settings.json",
    Path.cwd() / ".agents" / "settings.json",
]

SETTINGS = {}  # the merged result, for anyone who wants to look
LOADED = []  # which files it came from


def merge(base, extra):
    """Dicts merge key by key; everything else is replaced."""
    merged = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def read(path):
    try:
        return json.loads(Path(path).read_text())
    except json.JSONDecodeError as broken:
        raise SystemExit(f"settings file {path} is not valid JSON: {broken}")


def load(cli):
    """Merge every layer into SETTINGS. Missing default files are skipped."""
    settings = {}
    for path in FILES:
        if path.is_file():
            settings = merge(settings, read(path))
            LOADED.append(str(path))

    if cli.settings:
        if not Path(cli.settings).is_file():
            raise SystemExit(f"no settings file at {cli.settings}")
        settings = merge(settings, read(cli.settings))
        LOADED.append(str(Path(cli.settings).resolve()))

    for config in cli.mcp_config or []:
        from .mcp_client import read_config

        settings["mcp_servers"] = {**settings.get("mcp_servers", {}), **read_config(config)}

    if getattr(cli, "permission_mode", None):
        settings["permission_mode"] = cli.permission_mode
    if cli.tools is not None:
        settings["tools"] = [name.strip() for name in cli.tools.split(",") if name.strip()]
    if cli.append_system_prompt is not None:
        settings["append_system_prompt"] = cli.append_system_prompt
    if cli.append_system_prompt_file is not None:
        settings["append_system_prompt_file"] = cli.append_system_prompt_file

    SETTINGS.clear()
    SETTINGS.update(settings)
    return SETTINGS


def system_prompt_extra():
    """Text to add to the end of the system prompt, from settings or flags."""
    parts = []
    if SETTINGS.get("append_system_prompt"):
        parts.append(SETTINGS["append_system_prompt"])
    if SETTINGS.get("append_system_prompt_file"):
        path = Path(SETTINGS["append_system_prompt_file"]).expanduser()
        if not path.is_file():
            raise SystemExit(f"no system prompt file at {path}")
        parts.append(path.read_text())
    return "\n\n".join(part.strip() for part in parts)


def system_message():
    """The system prompt, plus whatever settings or flags add to its end."""
    from .llm import SYSTEM_PROMPT

    extra = system_prompt_extra()
    return {"role": "system", "content": SYSTEM_PROMPT + ("\n\n" + extra if extra else "")}


def command_tool(spec):
    """Turn a custom tool spec into a function the executor can call."""
    from . import history
    from . import sandbox

    def run(**args):
        result = sandbox.run(
            spec["command"], timeout=spec.get("timeout", 60), input=json.dumps(args)
        )
        output = (result.stdout + result.stderr) or "(no output)"
        if result.returncode != 0:
            output = f"Error: {spec['name']} exited with {result.returncode}\n{output}"
        return history.cap(output)

    return run


def add_mcp_tools(servers, filtered=True):
    """Start MCP servers and offer their tools. Returns the names added.

    Used at startup, and again by ACP mode when a client hands servers to a
    new session. A server already running is not started twice. When
    `filtered`, a `tools` allowlist from settings decides what gets in, so
    servers that arrive late can't widen what the agent may use.
    """
    from . import mcp_client
    from .tools import TOOL_SCHEMAS, TOOLS

    fresh = {name: spec for name, spec in servers.items() if name not in mcp_client.SERVERS.clients}
    added = []
    for schema in mcp_client.SERVERS.connect(fresh) if fresh else []:
        name = schema["function"]["name"]
        if filtered and "tools" in SETTINGS and not any(fnmatch(name, p) for p in SETTINGS["tools"]):
            continue
        TOOL_SCHEMAS.append(schema)
        TOOLS[name] = mcp_client.tool_function(name)
        added.append(name)
    return added


def apply():
    """Push the merged settings into the modules that use them."""
    from . import auto
    from . import config
    from . import permissions
    from . import sandbox
    from .tools import TOOL_SCHEMAS, TOOLS

    if SETTINGS.get("model"):
        config.MODEL = SETTINGS["model"]

    # Custom tools first, so an allowlist can name them too.
    for spec in SETTINGS.get("custom_tools", []):
        missing = {"name", "description", "command"} - spec.keys()
        if missing:
            raise SystemExit(f"custom tool is missing {', '.join(sorted(missing))}: {spec}")
        TOOL_SCHEMAS.append({
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec["description"],
                "parameters": spec.get("parameters", {"type": "object", "properties": {}}),
            },
        })
        TOOLS[spec["name"]] = command_tool(spec)

    # MCP servers: start them and add what they offer.
    if SETTINGS.get("mcp_servers"):
        add_mcp_tools(SETTINGS["mcp_servers"], filtered=False)

    # An allowlist removes everything it doesn't name - from what the model is
    # offered AND from what the executor will run, so it can't be talked around.
    # Entries may be wildcards: "mcp__canvas__*".
    if "tools" in SETTINGS:
        patterns = SETTINGS["tools"]
        unknown = [p for p in patterns if not any(fnmatch(name, p) for name in TOOLS)]
        if unknown:
            raise SystemExit(f"unknown tools in settings: {', '.join(unknown)}")

        def allowed(name):
            return any(fnmatch(name, p) for p in patterns)

        TOOL_SCHEMAS[:] = [s for s in TOOL_SCHEMAS if allowed(s["function"]["name"])]
        for name in list(TOOLS):
            if not allowed(name):
                del TOOLS[name]

    rules = SETTINGS.get("permissions", {})
    permissions.BASH_RULES.update(rules.get("bash", {}))
    permissions.TOOL_RULES.update(rules.get("tools", {}))
    permissions.WRITE_PATHS.extend(
        Path(p).expanduser().resolve() for p in rules.get("write_paths", [])
    )

    auto.configure(SETTINGS)

    box = SETTINGS.get("sandbox", {})
    sandbox.WRITE_PATHS.extend(Path(p).expanduser().resolve() for p in box.get("write_paths", []))
    sandbox.DENY_READ.extend(Path(p).expanduser().resolve() for p in box.get("deny_read", []))
    sandbox.ALLOW_READ.extend(Path(p).expanduser().resolve() for p in box.get("allow_read", []))
    if "network" in box:
        sandbox.NETWORK = bool(box["network"])
    # With no network, curl and wget can only fail; say so up front. A rule for
    # them in a settings file still wins.
    if not sandbox.NETWORK:
        for pattern in ("curl *", "wget *"):
            permissions.BASH_RULES.setdefault(pattern, "deny")
