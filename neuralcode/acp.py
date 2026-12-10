"""ACP mode: neural-code as an Agent Client Protocol agent.

`neuralcode -p` is one prompt in, one record out, then the process exits.
`neuralcode --acp` stays running and talks to whoever started it - an editor
like Zed, or a harness running a team of agents - in the Agent Client
Protocol (https://agentclientprotocol.com, version 1).

The wire is JSON-RPC 2.0 over stdin/stdout, one JSON object per line, and
requests go both ways:

  client -> agent   initialize      agree on a version and on what each side can do
                    session/new     start a chat: working directory, MCP servers,
                                    optionally extra system prompt
                    session/load    reopen a saved chat (its history is replayed)
                    session/prompt  one user turn; answered when the turn is over
                    session/cancel  stop the turn that is running (a notification)

  agent -> client   session/update              what is happening, as it happens:
                                                text, tool calls, the plan, usage
                    session/request_permission  "may I run this?" - and wait

That last one is the reason this mode exists. Headless mode has nobody to
ask, so it refuses (or allows) everything the rules would ask about. Here the
question goes to the client, which can show it to a person, or - in a swarm -
pass it up to whoever makes those decisions.

This is the same agent loop as agent.py and headless.py. The client replaces
the keyboard, and a Reporter replaces the screen.
"""

import itertools
import json
import os
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import auto
from . import compact
from . import config
from . import history
from . import session
from . import settings
from . import todos
from . import ui as ui_module
from .context import reminder
from .llm import call_llm
from .tools import execute

PROTOCOL_VERSION = 1

# JSON-RPC error codes
PARSE_ERROR = -32700
INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603

PERMISSION_OPTIONS = [
    {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
    {"optionId": "allow_always", "name": "Allow for this session", "kind": "allow_always"},
    {"optionId": "reject_once", "name": "Deny", "kind": "reject_once"},
    {"optionId": "reject_always", "name": "Deny for this session", "kind": "reject_always"},
]

# What kind of thing each tool is, so a client can pick an icon for it.
KINDS = {
    "bash": "execute",
    "read_file": "read",
    "read_skill": "read",
    "write_file": "edit",
    "str_replace": "edit",
    "write_todos": "think",
    "task": "think",
}

USAGE_KEYS = ("prompt_tokens", "completion_tokens", "reasoning_tokens", "cached_tokens")


class ProtocolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Connection:
    """Both ends of JSON-RPC: answer the client, and ask it things."""

    def __init__(self, out):
        self.out = out
        self.lock = threading.Lock()  # the turn thread and the reader both write
        self.ids = itertools.count(1)
        self.waiting = {}  # our request id -> (event, slot for the answer)

    def send(self, message):
        with self.lock:
            self.out.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            self.out.flush()

    def notify(self, method, params):
        self.send({"method": method, "params": params})

    def reply(self, request_id, result):
        self.send({"id": request_id, "result": result})

    def fail(self, request_id, code, message):
        self.send({"id": request_id, "error": {"code": code, "message": message}})

    def request(self, method, params):
        """Ask the client something and block until it answers."""
        request_id = next(self.ids)
        done, slot = threading.Event(), {}
        self.waiting[request_id] = (done, slot)
        self.send({"id": request_id, "method": method, "params": params})
        done.wait()
        if "error" in slot:
            raise ProtocolError(slot["error"].get("code", INTERNAL_ERROR), slot["error"].get("message", ""))
        return slot["result"]

    def answered(self, message):
        """A response to one of our requests arrived: wake whoever asked."""
        done, slot = self.waiting.pop(message.get("id"), (None, None))
        if done:
            slot.update(message)
            done.set()

    def hang_up(self):
        """The client is gone: nobody will answer what we are waiting on."""
        for request_id in list(self.waiting):
            self.answered({"id": request_id, "error": {"message": "client disconnected"}})


class Reporter:
    """Stands in for the terminal UI while a session's turn runs.

    tools.execute and the subagent look up `ui` at call time, so they report
    here without knowing it. Their permission questions become
    session/request_permission, and a subagent's tool calls and usage are
    passed on too.
    """

    def __init__(self, conn, chat):
        self.conn = conn
        self.chat = chat
        self.current = None  # the tool call being executed: (id, name, args)
        self.nested = itertools.count(1)

    def update(self, update):
        self.conn.notify("session/update", {"sessionId": self.chat.id, "update": update})

    # --- what tools.execute and the subagent call

    def approve(self, reason):
        """Ask the client. "for this session" answers are remembered."""
        # Bash answers are per command; every other tool's are per tool.
        key = reason if reason.startswith("run: ") else reason.split()[0]
        if key in self.chat.always:
            return self.chat.always[key]
        if self.chat.cancelled.is_set():
            return False

        call_id, name, args = self.current or ("unknown", key, {})
        try:
            answer = self.conn.request("session/request_permission", {
                "sessionId": self.chat.id,
                "toolCall": {
                    "toolCallId": call_id,
                    "title": reason,
                    "kind": KINDS.get(name, "other"),
                    "status": "pending",
                    "rawInput": args,
                },
                "options": PERMISSION_OPTIONS,
            })
        except ProtocolError:
            return False

        outcome = answer.get("outcome") or {}
        if outcome.get("outcome") != "selected":  # "cancelled"
            return False
        choice = outcome.get("optionId")
        if choice in ("allow_always", "reject_always"):
            self.chat.always[key] = choice == "allow_always"
        return choice in ("allow_once", "allow_always")

    def reviewed(self, reason, decision, why, usage):
        """Auto mode's reviewer decided. Its tokens count toward the session."""
        self.chat.count(usage)

    def tool(self, name, args, result, nested=False):
        """A subagent's tool call. The main loop reports its own, live."""
        self.update({
            "sessionUpdate": "tool_call",
            "toolCallId": f"sub-{next(self.nested)}",
            "title": f"subagent: {title_for(name, args)}",
            "kind": KINDS.get(name, "other"),
            "status": "failed" if failed(result) else "completed",
            "rawInput": args,
            "content": [text_content(result)],
        })

    def usage(self, stats):
        """A subagent's model call. It counts toward the session's usage."""
        self.chat.count(stats)

    def subagent(self, description):
        pass

    @contextmanager
    def working(self, label="thinking"):
        yield

    def note(self, text):
        pass


class Chat:
    """One ACP session: its transcript and what has been decided in it."""

    def __init__(self, chat_id, messages):
        self.id = chat_id
        self.messages = messages
        self.written = len(messages)  # how much of it is already on disk
        self.todos = []
        self.always = {}  # permission key -> True/False, from "for this session"
        self.cancelled = threading.Event()
        self.usage = Counter()  # whole session, subagents included
        self.turn_usage = Counter()

    def count(self, stats):
        for key in USAGE_KEYS:
            self.usage[key] += stats.get(key) or 0
            self.turn_usage[key] += stats.get(key) or 0
        self.usage["llm_calls"] += 1
        self.turn_usage["llm_calls"] += 1


def text_content(text):
    return {"type": "content", "content": {"type": "text", "text": text}}


def failed(result):
    return result.startswith(("Error", "Blocked by policy", "The user denied", "Cancelled"))


def title_for(name, args):
    if name == "bash":
        return args.get("command", "bash")
    if name in ("read_file", "write_file", "str_replace"):
        return f"{name} {args.get('path', '')}"
    if name == "task":
        return f"task: {str(args.get('description', ''))[:80]}"
    return name


def loose_args(raw):
    """The model's arguments as a dict when they parse, as text when they don't."""
    try:
        args = json.loads(raw)
        return args if isinstance(args, dict) else {"value": args}
    except json.JSONDecodeError:
        return {"raw": raw}


def prompt_text(blocks):
    """ACP prompts are content blocks. We take text, and inline what's linked or embedded."""
    parts = []
    for block in blocks:
        kind = block.get("type")
        if kind == "text":
            parts.append(block.get("text", ""))
        elif kind == "resource_link":
            parts.append(f"[file: {block.get('uri')}]")
        elif kind == "resource":
            resource = block.get("resource", {})
            if "text" in resource:
                parts.append(f"<file uri=\"{resource.get('uri')}\">\n{resource['text']}\n</file>")
            else:
                parts.append(f"[binary resource: {resource.get('uri')}]")
        else:
            raise ProtocolError(INVALID_PARAMS, f"content type {kind!r} is not supported")
    return "\n\n".join(p for p in parts if p)


def mcp_servers(entries):
    """ACP's list of servers -> the {name: spec} shape mcp_client.py takes."""
    servers = {}
    for entry in entries or []:
        name = entry["name"]
        if entry.get("type") in ("http", "streamable-http"):
            headers = {h["name"]: h["value"] for h in entry.get("headers", [])}
            servers[name] = {"type": "http", "url": entry["url"], "headers": headers}
        elif entry.get("type") in (None, "stdio"):
            env = {e["name"]: e["value"] for e in entry.get("env", [])}
            servers[name] = {"command": entry["command"], "args": entry.get("args", []), "env": env}
        else:
            raise ProtocolError(INVALID_PARAMS, f"MCP transport {entry.get('type')!r} is not supported")
    return servers


class Agent:
    def __init__(self, conn):
        self.conn = conn
        self.chats = {}
        self.turn = threading.Lock()  # one turn at a time: tools share process state
        self.max_turns = settings.SETTINGS.get("max_turns", 50)

    # --- setup

    def initialize(self, params):
        # We speak version 1. A client asking for another gets told that.
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                "mcpCapabilities": {"http": True, "sse": False},
                "sessionCapabilities": {"systemPrompt": {}},
            },
            "agentInfo": {"name": "neuralcode", "title": "neural-code", "version": "0.1.0"},
            "authMethods": [],
        }

    def authenticate(self, params):
        return {}

    def check_cwd(self, params):
        """Paths, permissions and the sandbox are fixed to where the process started."""
        if Path(params.get("cwd", ".")).resolve() != Path.cwd().resolve():
            raise ProtocolError(
                INVALID_PARAMS,
                f"this agent runs in {Path.cwd()}; start `neuralcode --acp` in {params.get('cwd')}",
            )

    def connect_mcp(self, params):
        try:
            settings.add_mcp_tools(mcp_servers(params.get("mcpServers")))
        except SystemExit as failure:  # a server that won't start
            raise ProtocolError(INTERNAL_ERROR, str(failure))

    def new_id(self):
        base = datetime.now().strftime("%Y%m%d-%H%M%S")
        chat_id, n = base, 1
        while chat_id in self.chats or session.path_for(chat_id).exists():
            n += 1
            chat_id = f"{base}-{n}"
        return chat_id

    def session_new(self, params):
        self.check_cwd(params)
        self.connect_mcp(params)
        messages = [settings.system_message()]

        extra = params.get("systemPrompt")
        if extra:
            if extra.get("mode") != "append":
                raise ProtocolError(INVALID_PARAMS, f"system prompt mode {extra.get('mode')!r} is not supported")
            text = prompt_text(extra.get("content", []))
            messages[0] = {"role": "system", "content": f"{messages[0]['content']}\n\n{text}"}

        chat = Chat(self.new_id(), messages)
        self.chats[chat.id] = chat
        return {"sessionId": chat.id}

    def session_load(self, params):
        """Reopen a saved chat and replay it, so the client can show it."""
        self.check_cwd(params)
        chat_id = params["sessionId"]
        if not session.path_for(chat_id).exists():
            raise ProtocolError(INVALID_PARAMS, f"no saved session named {chat_id}")
        self.connect_mcp(params)
        messages = session.load(chat_id)
        history.strip(messages)
        chat = Chat(chat_id, messages)
        self.chats[chat_id] = chat

        reporter = Reporter(self.conn, chat)
        calls = {}
        for message in messages:
            role = message.get("role")
            if role == "user":
                reporter.update({"sessionUpdate": "user_message_chunk",
                                 "content": {"type": "text", "text": str(message.get("content") or "")}})
            elif role == "assistant":
                if (message.get("content") or "").strip():
                    reporter.update({"sessionUpdate": "agent_message_chunk",
                                     "content": {"type": "text", "text": message["content"]}})
                for call in message.get("tool_calls") or []:
                    calls[call["id"]] = (call["function"]["name"], loose_args(call["function"]["arguments"]))
            elif role == "tool":
                name, args = calls.get(message.get("tool_call_id"), ("tool", {}))
                result = str(message.get("content") or "")
                reporter.update({
                    "sessionUpdate": "tool_call",
                    "toolCallId": message.get("tool_call_id") or "unknown",
                    "title": title_for(name, args),
                    "kind": KINDS.get(name, "other"),
                    "status": "failed" if failed(result) else "completed",
                    "rawInput": args,
                    "content": [text_content(result)],
                })
        return {}

    # --- turns

    def cancel(self, params):
        chat = self.chats.get(params.get("sessionId"))
        if chat:
            chat.cancelled.set()

    def prompt(self, request_id, params):
        """Runs on its own thread, so the reader can still take cancels and answers."""
        try:
            chat = self.chats.get(params.get("sessionId"))
            if chat is None:
                raise ProtocolError(INVALID_PARAMS, f"unknown session {params.get('sessionId')}")
            if not self.turn.acquire(blocking=False):
                raise ProtocolError(INTERNAL_ERROR, "a turn is already running; cancel it first")
            try:
                result = self.run_turn(chat, prompt_text(params.get("prompt", [])))
            finally:
                self.turn.release()
            self.conn.reply(request_id, result)
        except ProtocolError as error:
            self.conn.fail(request_id, error.code, str(error))
        except Exception as failure:  # noqa: BLE001 - report it, keep serving
            self.conn.fail(request_id, INTERNAL_ERROR, f"{type(failure).__name__}: {failure}")

    def switch_to(self, chat):
        """Process-wide state (the session file, the plan) now belongs to this chat."""
        session.CURRENT, session.WRITTEN = chat.id, chat.written
        todos.TODOS[:] = chat.todos

    def leave(self, chat):
        chat.written = session.WRITTEN
        chat.todos = list(todos.TODOS)

    def run_turn(self, chat, text):
        self.switch_to(chat)
        reporter = Reporter(self.conn, chat)
        ui_module.ui = reporter  # tools.execute and the subagent now report here
        chat.cancelled.clear()
        chat.turn_usage = Counter()
        messages = chat.messages
        messages.append({"role": "user", "content": text})
        session.save(messages)

        stop, usage = "max_turn_requests", None
        try:
            # The same loop as agent.py and headless.py.
            for _ in range(self.max_turns):
                if chat.cancelled.is_set():
                    stop = "cancelled"
                    break

                history.fit(messages)
                message, usage = call_llm(messages + [reminder()])
                messages.append(message.model_dump(exclude_none=True))
                session.save(messages)
                chat.count(usage)
                self.report_usage(reporter, chat, usage)

                if message.content and message.content.strip():
                    reporter.update({"sessionUpdate": "agent_message_chunk",
                                     "content": {"type": "text", "text": message.content}})

                if not message.tool_calls:
                    stop = "end_turn"
                    break

                auto.watch(messages)
                for tool_call in message.tool_calls:
                    output = self.run_tool(reporter, chat, tool_call)
                    messages.append({"role": "tool", "tool_call_id": tool_call.id, "content": output})
                    session.save(messages)

                if chat.cancelled.is_set():
                    stop = "cancelled"
                    break
        finally:
            reporter.current = None
            history.sweep()
            history.strip(messages)
            if usage and compact.needed(usage):
                try:
                    chat.messages = compact.compact(messages)
                    session.compacted(chat.messages)
                except Exception:  # noqa: BLE001 - the turn itself already finished
                    pass
            self.leave(chat)

        return {
            "stopReason": stop,
            "usage": {  # unstable in the spec, but it is exactly what a budget needs
                "inputTokens": chat.turn_usage["prompt_tokens"],
                "outputTokens": chat.turn_usage["completion_tokens"],
                "totalTokens": chat.turn_usage["prompt_tokens"] + chat.turn_usage["completion_tokens"],
                "thoughtTokens": chat.turn_usage["reasoning_tokens"],
                "cachedReadTokens": chat.turn_usage["cached_tokens"],
            },
            "_meta": {"neuralcode": {"model": config.MODEL, "session_usage": dict(chat.usage)}},
        }

    def run_tool(self, reporter, chat, tool_call):
        name = tool_call.function.name
        args = loose_args(tool_call.function.arguments)
        reporter.update({
            "sessionUpdate": "tool_call",
            "toolCallId": tool_call.id,
            "title": title_for(name, args),
            "kind": KINDS.get(name, "other"),
            "status": "in_progress",
            "rawInput": args,
        })

        if chat.cancelled.is_set():
            output = "Cancelled by the user before it ran."
        else:
            reporter.current = (tool_call.id, name, args)
            _, output = execute(tool_call)
            reporter.current = None

        reporter.update({
            "sessionUpdate": "tool_call_update",
            "toolCallId": tool_call.id,
            "status": "failed" if failed(output) else "completed",
            "content": [text_content(output)],
            "rawOutput": output,
        })

        if name == "write_todos" and not failed(output):
            status = {"pending": "pending", "in_progress": "in_progress", "done": "completed"}
            reporter.update({"sessionUpdate": "plan", "entries": [
                {"content": t["content"], "priority": "medium", "status": status.get(t["status"], "pending")}
                for t in todos.TODOS
            ]})
        return output

    def report_usage(self, reporter, chat, usage):
        """Context fill after each model call, plus running totals for budgets."""
        reporter.update({
            "sessionUpdate": "usage_update",
            "used": (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0),
            "size": config.CONTEXT_WINDOW,
            "_meta": {"neuralcode": {"last_call": usage, "session_usage": dict(chat.usage)}},
        })

    # --- the reader

    def handle(self, message):
        if "method" not in message:  # an answer to session/request_permission
            self.conn.answered(message)
            return

        method, params, request_id = message["method"], message.get("params") or {}, message.get("id")

        if method == "session/prompt":
            threading.Thread(target=self.prompt, args=(request_id, params), daemon=True).start()
            return
        if method == "session/cancel":
            self.cancel(params)
            return

        handler = {
            "initialize": self.initialize,
            "authenticate": self.authenticate,
            "session/new": self.session_new,
            "session/load": self.session_load,
        }.get(method)

        if request_id is None:  # a notification we don't know: ignore it
            return
        if handler is None:
            self.conn.fail(request_id, METHOD_NOT_FOUND, f"method not found: {method}")
            return
        try:
            self.conn.reply(request_id, handler(params))
        except ProtocolError as error:
            self.conn.fail(request_id, error.code, str(error))
        except (KeyError, TypeError) as bad:
            self.conn.fail(request_id, INVALID_PARAMS, f"bad params: {bad}")
        except Exception as failure:  # noqa: BLE001
            self.conn.fail(request_id, INTERNAL_ERROR, f"{type(failure).__name__}: {failure}")


def run(cli):
    # stdin and stdout belong to the protocol now. Keep private copies, then
    # point the real ones elsewhere: a stray print, or a bash command that
    # reads stdin, must not corrupt the JSON stream or eat the client's messages.
    wire_in = os.fdopen(os.dup(0), "r")
    wire_out = os.fdopen(os.dup(1), "w")
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    conn = Connection(wire_out)
    agent = Agent(conn)

    for line in wire_in:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as broken:
            conn.send({"id": None, "error": {"code": PARSE_ERROR, "message": str(broken)}})
            continue
        agent.handle(message)

    # The client closed the pipe: stop whatever is running and leave.
    for chat in agent.chats.values():
        chat.cancelled.set()
    conn.hang_up()
    return 0
