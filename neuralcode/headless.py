"""Headless mode: one prompt in, one machine-readable record out.

`neuralcode -p "..."` runs the same loop as the chat, with nobody at the
keyboard. That makes it something other programs can drive - a script, a CI
job, or a harness running a whole team of agents - because everything the
agent did comes back as data instead of being drawn on a screen:

  - the final answer
  - any text it wrote along the way
  - every tool call, with its arguments, result and outcome
  - every permission question, and what was decided
  - token usage, per call and in total (subagents included)

Three output formats:

  text         just the final answer
  json         one object at the end with everything above
  stream-json  one JSON object per line as things happen, then that same
               final object - so a caller can watch usage live and stop the
               agent mid-run

Nobody is there to answer "allow? (y/n)", so calls the rules would ask about
are refused by default. `--ask allow` lets them through. Deny rules always win.
"""

import json
import sys
import time
from contextlib import contextmanager

from . import auto
from . import compact
from . import config
from . import history
from . import session
from . import settings
from . import ui as ui_module
from .context import reminder
from .llm import call_llm
from .tools import TOOLS, execute

USAGE_KEYS = ("prompt_tokens", "completion_tokens", "reasoning_tokens", "cached_tokens")


def status_of(result):
    """execute() reports refusals as plain text, so read the outcome from it."""
    if result.startswith("Blocked by policy"):
        return "blocked"
    if result == "The user denied this tool call.":
        return "denied"
    if result.startswith("Error"):
        return "error"
    return "ok"


class Recorder:
    """Stands in for the terminal UI. It draws nothing; it writes things down.

    tools.execute and the subagent look up `ui` at call time, so swapping this
    in is enough to capture the permission questions and everything a subagent
    does, without either of them knowing they are running headless.
    """

    def __init__(self, output_format, ask):
        self.stream = output_format == "stream-json"
        self.ask = ask
        self.turn = 0
        self.text = []
        self.tool_calls = []
        self.permissions = []
        self.usage_log = []

    def emit(self, event):
        if self.stream:
            print(json.dumps(event), flush=True)

    # --- what the main loop reports

    def agent_text(self, text):
        entry = {"turn": self.turn, "text": text}
        self.text.append(entry)
        self.emit({"type": "text", **entry})

    def tool_call(self, call_id, name, args, result, agent="main"):
        entry = {
            "turn": self.turn,
            "agent": agent,
            "id": call_id,
            "name": name,
            "args": args,
            "result": result,
            "status": status_of(result),
        }
        self.tool_calls.append(entry)
        self.emit({"type": "tool_call", **entry})

    def usage(self, stats, agent="subagent"):
        entry = {"turn": self.turn, "agent": agent, **stats}
        self.usage_log.append(entry)
        self.emit({"type": "usage", **entry})

    # --- the UI methods execute() and the subagent call

    def approve(self, reason):
        allowed = self.ask == "allow"
        entry = {"turn": self.turn, "reason": reason, "decision": "allow" if allowed else "deny"}
        self.permissions.append(entry)
        self.emit({"type": "permission", **entry})
        return allowed

    def reviewed(self, reason, decision, why, usage):
        """Auto mode's reviewer settled a question instead of --ask."""
        entry = {"turn": self.turn, "reason": reason, "decision": decision,
                 "by": "reviewer", "why": why}
        self.permissions.append(entry)
        self.emit({"type": "permission", **entry})
        self.usage(usage, agent="reviewer")

    def tool(self, name, args, result, nested=False):
        self.tool_call(None, name, args, result, agent="subagent" if nested else "main")

    def subagent(self, description):
        pass

    @contextmanager
    def working(self, label="thinking"):
        yield

    def note(self, text):
        pass

    # --- the final record

    def totals(self):
        totals = {key: sum(u.get(key) or 0 for u in self.usage_log) for key in USAGE_KEYS}
        totals["llm_calls"] = len(self.usage_log)
        return totals


def read_prompt(prompt):
    """`-p -` reads the prompt from stdin, so it can be piped in."""
    if prompt == "-":
        return sys.stdin.read().strip()
    return prompt


def load_messages(resume):
    """A fresh chat, or a saved one: `--resume` for the newest, `--resume ID` for that one."""
    if not resume:
        return [settings.system_message()]
    if resume == "latest":
        saved = session.all_sessions()
        if not saved:
            return [settings.system_message()]
        resume = saved[0]["id"]
    if not session.path_for(resume).exists():
        raise SystemExit(f"no saved session named {resume}")
    messages = session.open_session(resume)
    history.strip(messages)
    return messages


def run(cli):
    started = time.monotonic()
    max_turns = cli.max_turns or settings.SETTINGS.get("max_turns", 50)
    recorder = Recorder(cli.output_format, cli.ask)
    ui_module.ui = recorder  # tools.execute and the subagent now report here

    prompt = read_prompt(cli.print)
    messages = load_messages(cli.resume)
    messages.append({"role": "user", "content": prompt})
    session.save(messages)
    recorder.emit({
        "type": "start",
        "session_id": session.CURRENT,
        "model": config.MODEL,
        "tools": list(TOOLS),
        "mcp_servers": list(settings.SETTINGS.get("mcp_servers", {})),
        "settings_files": settings.LOADED,
        "prompt": prompt,
    })

    result, stop_reason, error, usage = "", "done", None, None

    # The same loop as the chat in agent.py, minus the screen.
    while True:
        if recorder.turn >= max_turns:
            stop_reason, error = "max_turns", f"stopped after {max_turns} turns"
            break
        recorder.turn += 1

        history.fit(messages)
        try:
            message, usage = call_llm(messages + [reminder()])
        except Exception as failure:  # noqa: BLE001 - report it, don't crash the caller
            stop_reason, error = "error", f"{type(failure).__name__}: {failure}"
            break

        messages.append(message.model_dump(exclude_none=True))
        session.save(messages)
        recorder.usage(usage, agent="main")

        if message.content and message.content.strip():
            recorder.agent_text(message.content)

        if not message.tool_calls:
            result = (message.content or "").strip()
            break

        auto.watch(messages)
        for tool_call in message.tool_calls:
            args, output = execute(tool_call)
            recorder.tool_call(tool_call.id, tool_call.function.name, args, output)
            messages.append({
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": output,
            })
            session.save(messages)

    history.sweep()
    history.strip(messages)

    # Leave the saved session small enough to resume.
    if usage and compact.needed(usage):
        try:
            messages = compact.compact(messages)
            session.compacted(messages)
        except Exception:  # noqa: BLE001 - the run itself already finished
            pass

    # The final answer is reported once, as `result`, not again as text.
    intermediate = recorder.text
    if stop_reason == "done" and intermediate and intermediate[-1]["text"].strip() == result:
        intermediate = intermediate[:-1]

    record = {
        "type": "result",
        "ok": stop_reason == "done",
        "stop_reason": stop_reason,
        "error": error,
        "result": result,
        "intermediate_text": intermediate,
        "tool_calls": recorder.tool_calls,
        "permissions": recorder.permissions,
        "usage": recorder.totals(),
        "usage_per_call": recorder.usage_log,
        "num_turns": recorder.turn,
        "session_id": session.CURRENT,
        "model": config.MODEL,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }

    if cli.output_format == "text":
        if error:
            print(error, file=sys.stderr)
        print(result)
    else:
        print(json.dumps(record, indent=None if recorder.stream else 2), flush=True)

    return 0 if record["ok"] else 1
