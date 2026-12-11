# NeuralCode

A minimal coding agent harness in Python, built to show how the pieces of a coding agent fit together. 

This is the repo for the Neural Breakdown video on building Codign Agent from scratch. [You can watch the full ~50 minute step-by-step walkthrough here.](https://youtu.be/Lu1UWqVTbQg) You can cycle through individual commits of this repo (other than the README edits) and see how the full project came to life.

https://github.com/user-attachments/assets/e4aaa9e4-69ec-40e3-8f5a-e4ec8c5b7208


## Features

- Interactive terminal chat 
- Tools for running shell commands, reading and writing files, and making targeted edits.
- Configurable model and OpenAI-compatible API endpoint.
- Tool permissions and shell sandboxing on macOS and Linux
- Skills loaded from project and user `.agents/skills` directories.
- Subagents for exploring a codebase in a separate context window.
- Todo tracking for tasks with multiple steps.
- Saved chat sessions, with `/sessions` to reopen them and `/rewind` to go back in the conversation.
- Automatic context compaction, plus `/compact` to trigger it manually.
- Git branch context and reminders when files change between turns.
- Headless mode (`-p`) for scripts and other programs, with text, JSON or streaming JSON output.
- Settings files for tools, custom tools, extra system prompt, permission rules and sandbox limits.
- MCP client: connect stdio or HTTP MCP servers and use their tools.
- ACP mode: run as an Agent Client Protocol agent, so editors and harnesses can drive it and answer its permission questions.
- Auto permission mode: a reviewer model answers permission questions, and you only hear about repeated blocks.
- Directory mode (`--home DIR`): keys, settings, skills and sessions from a folder of your choice instead of `~/.agents`.

## Headless mode

Run one prompt without the chat UI:

```bash
neuralcode -p "what does this repo do?"                              # just the answer
neuralcode -p "fix the failing test" --output-format json            # one JSON record
neuralcode -p "fix the failing test" --output-format stream-json     # JSON lines as it runs
echo "summarise README.md" | neuralcode -p -                         # prompt from stdin
neuralcode -p "now add a test" --resume 20261209-175254              # continue a session
```

The JSON record contains the final answer (`result`), any text written along the way (`intermediate_text`), every tool call with its arguments, result and status (`tool_calls`, subagent calls included), permission decisions (`permissions`), token usage in total and per model call (`usage`, `usage_per_call`), and the `session_id` to resume from. `stream-json` prints `start`, `text`, `tool_call`, `permission` and `usage` events as they happen, then the same record.

Nobody is there to approve risky commands, so tool calls the permission rules would ask about are refused by default. `--ask allow` runs them; deny rules always apply. `--max-turns` (default 50) caps the number of model calls. The exit code is 0 when the run finished and 1 when it stopped early.

## Auto permission mode

`--permission-mode auto` (or `"permission_mode": "auto"` in settings) hands the questions the permission rules would ask you to a reviewer model instead. Deny rules still block, and read-only commands and edits inside the project still run without asking. Everything else goes to the reviewer, which allows the call or blocks it with a reason the agent can read. After 3 blocks in a row, or 20 in total, the question comes back to whoever normally answers: you in the chat, the client in ACP mode (`session/request_permission`), `--ask` in headless mode.

The reviewer sees your messages and the agent's tool calls, but not the agent's own text or the tool results. So the agent can't argue its way past it, and a file it read can't give the reviewer orders either. It follows a plain-language policy: built-in allow, soft-deny (only if you asked for exactly that) and hard-deny (never, even if you asked) lists, plus your own additions:

```json
{
  "permission_mode": "auto",
  "auto_mode": {
    "model": "deepseek/deepseek-v4-pro",
    "environment": ["The repos under github.com/me are mine"],
    "allow": ["Installing packages with uv add"],
    "soft_deny": ["Editing CI config"],
    "hard_deny": ["Anything touching the prod database"]
  }
}
```

`model` defaults to the agent's own model. Reviewer calls count toward the token usage reported in JSON output and ACP. In headless JSON, each decision shows up in `permissions` with `"by": "reviewer"` and its reason.

## Directory mode

neural-code keeps its own files in `~/.agents`: your keys (`env`), `settings.json`, `skills/`, `sessions/` and the input history. `--home DIR` (or the `NEURALCODE_HOME` environment variable) swaps that whole folder for another, so a harness can give each agent its own keys, skills and sessions, apart from yours:

```bash
neuralcode --home ./agents/painter-1 -p "paint tile 3"
NEURALCODE_HOME=./agents/painter-1 neuralcode --acp
```

The flag wins over the variable. Real environment variables still win over the folder's `env` file, and the project's own `.agents/` folder is still read on top.

## Settings

Settings files decide which tools the agent gets, what it may do, and what it is told. They work in the chat and in headless mode. Three layers, later ones win: `~/.agents/settings.json` (or `--home DIR/settings.json`), then the project's `.agents/settings.json`, then `--settings FILE`. Dicts merge key by key; lists and values replace.

```json
{
  "model": "deepseek/deepseek-v4-flash",
  "max_turns": 30,
  "append_system_prompt": "You are the reviewer on a team of agents.",
  "append_system_prompt_file": "role.md",
  "tools": ["bash", "read_file", "paint_tile"],
  "custom_tools": [{
    "name": "paint_tile",
    "description": "Paint one tile of the shared canvas.",
    "parameters": {"type": "object", "properties": {"tile": {"type": "integer"}, "svg": {"type": "string"}}, "required": ["tile", "svg"]},
    "command": "python3 /env/tools/paint_tile.py",
    "timeout": 60
  }],
  "permissions": {
    "bash": {"npm test*": "allow", "git push*": "deny"},
    "tools": {"write_file": "ask"},
    "write_paths": ["/shared/notes"]
  },
  "sandbox": {"write_paths": ["/shared/notes"], "deny_read": ["~/.ssh"], "network": true}
}
```

- `tools` is an allowlist of built-in and custom tools. Anything not named is removed from both what the model sees and what will run.
- A custom tool is a shell command: it gets the call's arguments as JSON on stdin, and what it prints is the result. It runs in the same sandbox as bash.
- `permissions.bash` rules are added to the defaults (last match wins). `permissions.tools` sets allow, ask or deny per tool; for bash it can only make things stricter. `permissions.write_paths` are extra places `write_file` and `str_replace` may write without asking.
- `sandbox.write_paths` are extra places shell commands may write. `sandbox.deny_read` are places nothing may read or write: not shell commands, not `read_file`, not hard links. `sandbox.allow_read` opens a folder inside a hidden one again (read only). Where these and the write paths nest, the deepest one wins. `sandbox.network` is on by default; set it to `false` to cut shell commands off from the internet (`curl` and `wget` are then denied up front).
- The extra system prompt is added when a session starts, so it stays with the session when you resume it.

Flags for one-off use, overriding every file: `--settings FILE`, `--tools bash,read_file`, `--append-system-prompt TEXT`, `--append-system-prompt-file FILE`.

## MCP servers

neuralcode can use tools from MCP servers, configured in the same shape as Claude Code, so one file works for both:

```json
{
  "mcpServers": {
    "canvas": {"command": "python3", "args": ["server.py"], "env": {"CANVAS": "/world"}, "cwd": "/env"},
    "search": {"type": "http", "url": "http://localhost:8000/mcp", "headers": {"Authorization": "Bearer ..."}}
  }
}
```

Pass it with `--mcp-config FILE` (or inline JSON, and more than once if you like), or put the inner object under `mcp_servers` in a settings file. Each tool is offered as `mcp__<server>__<tool>`. `--tools` and `permissions.tools` accept wildcards, so `--tools "bash,mcp__canvas__*"` gives the agent bash plus everything from the canvas server, and `{"permissions": {"tools": {"mcp__canvas__*": "ask"}}}` makes them ask first. MCP tools are allowed by default.

Servers start when the agent starts and stay up for the whole run. A server that fails to start stops the agent with an error. A stdio server's own log goes to `neuralcode-mcp-<name>.log` in the temp directory.

## ACP mode

`neuralcode -p` runs one prompt and exits. `neuralcode --acp` stays running and speaks the [Agent Client Protocol](https://agentclientprotocol.com) (version 1) over stdin/stdout: JSON-RPC, one message per line. That's how editors like Zed drive agents, and how a harness can run neural-code next to Claude Code, Codex or OpenCode through one client.

What it supports:

- `initialize`, `session/new`, `session/prompt`, `session/cancel`.
- `session/load`: reopen a saved chat. Its history is replayed to the client first.
- Updates as the turn runs: text, tool calls with their results, the todo list as a plan, and a `usage_update` after every model call.
- **Permission questions go to the client** (`session/request_permission`) instead of being refused. "Allow/deny for this session" answers are remembered: per command for bash, per tool otherwise. Deny rules still win without asking.
- MCP servers passed in `session/new` (stdio or HTTP), on top of any from settings. A `tools` allowlist applies to them too.
- Extra system prompt in `session/new` (`systemPrompt` with mode `append`).
- Token usage for each turn in the `session/prompt` response (`usage`, still unstable in the spec), with session totals under `_meta.neuralcode`.

Start it in the project folder. A session's `cwd` must match, because paths, permission rules and the sandbox are fixed to where the process started. Settings files and flags (`--settings`, `--tools`, `--mcp-config`, ...) work the same as in the other modes. One turn runs at a time.

## Support

If you find this helpful, consider supporting on Patreon — it hosts all code, projects, slides, and write-ups from the YouTube channel.

[<img src="https://c5.patreon.com/external/logo/become_a_patron_button.png" alt="Become a Patron!" width="200">](https://www.patreon.com/NeuralBreakdownwithAVB)
