"""MCP client: tools that live in other programs.

An MCP server is a program that offers tools over a small protocol. We start
it (or connect to it over HTTP), ask what tools it has, and offer them to the
model next to our own. When the model calls one, the call goes to the server
and its answer comes back as the tool result.

Servers are configured in the same shape Claude Code uses, so one config file
works for both:

{
  "mcpServers": {
    "canvas": {"command": "python3", "args": ["server.py"], "env": {"X": "1"}, "cwd": "/env"},
    "search": {"type": "http", "url": "http://localhost:8000/mcp", "headers": {"Authorization": "Bearer ..."}}
  }
}

Each tool is offered as mcp__<server>__<tool>, so two servers can both have a
tool called "search" without clashing.

The SDK is async and the agent loop is not, so the servers live on an event
loop in a background thread. Each server gets one task that opens the
connection, keeps it open for the whole run, and closes it at exit - opening
and closing in the same task is what the SDK's transports need.
"""

import asyncio
import atexit
import concurrent.futures
import json
import re
import tempfile
import threading
from pathlib import Path

START_TIMEOUT = 30  # seconds for a server to start and list its tools
CALL_TIMEOUT = 120  # default seconds for one tool call


def tool_name(server, tool):
    """mcp__server__tool, squeezed into what model APIs accept for a name."""
    name = re.sub(r"[^a-zA-Z0-9_-]", "_", f"mcp__{server}__{tool}")
    return name[:64]


def transport(name, spec):
    """What to connect to: a subprocess over stdio, or a URL over HTTP."""
    import httpx2
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.client.streamable_http import streamable_http_client

    kind = spec.get("type", "http" if "url" in spec else "stdio")
    if kind == "stdio":
        if "command" not in spec:
            raise ValueError("a stdio server needs a command")
        params = StdioServerParameters(
            command=spec["command"],
            args=spec.get("args", []),
            env=spec.get("env"),
            cwd=spec.get("cwd"),
        )
        # The server's own logging goes to a file, not over the chat.
        log = open(Path(tempfile.gettempdir()) / f"neuralcode-mcp-{name}.log", "a")
        return stdio_client(params, errlog=log)
    if kind in ("http", "streamable-http"):
        client = httpx2.AsyncClient(headers=spec.get("headers", {}), timeout=CALL_TIMEOUT)
        return streamable_http_client(spec["url"], http_client=client)
    raise ValueError(f"unsupported server type {kind!r} (use stdio or http)")


def as_text(result):
    """Flatten an MCP tool result into the string the model reads."""
    parts = []
    for item in result.content or []:
        kind = getattr(item, "type", None)
        if kind == "text":
            parts.append(item.text)
        elif kind == "image":
            parts.append(f"[image: {item.mime_type}, {len(item.data)} base64 chars]")
        elif kind == "audio":
            parts.append(f"[audio: {getattr(item, 'mime_type', '?')}]")
        elif kind == "resource":
            resource = item.resource
            parts.append(getattr(resource, "text", None) or f"[resource: {resource.uri}]")
        elif kind == "resource_link":
            parts.append(f"[resource link: {item.uri}]")
        else:
            parts.append(f"[{kind} content]")

    if not parts and result.structured_content is not None:
        parts.append(json.dumps(result.structured_content))

    text = "\n".join(parts) or "(no output)"
    return f"Error: {text}" if result.is_error else text


class Servers:
    def __init__(self):
        self.loop = None
        self.clients = {}  # server name -> connected mcp.Client
        self.stops = {}  # server name -> event that ends its task
        self.tasks = {}
        self.routes = {}  # offered tool name -> (server, tool)

    def start_loop(self):
        if self.loop:
            return
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        atexit.register(self.close)

    async def serve(self, name, spec, ready):
        """Open the connection, report the tools, hold it open until close()."""
        from mcp import Client

        try:
            async with Client(transport(name, spec), mode="auto") as client:
                tools, cursor = [], None
                while True:
                    page = await client.list_tools(cursor=cursor)
                    tools.extend(page.tools)
                    cursor = page.next_cursor
                    if not cursor:
                        break
                self.clients[name] = client
                self.stops[name] = asyncio.Event()
                ready.set_result(tools)
                await self.stops[name].wait()
        except BaseException as failure:  # noqa: BLE001 - report it to the caller instead
            if not ready.done():
                ready.set_exception(failure)

    def connect(self, servers):
        """Start every server and return the tool schemas they offer.

        A server that won't start stops the agent with a clear message: an
        agent quietly missing the tools it was told about is worse.
        """
        self.start_loop()
        schemas = []
        for name, spec in servers.items():
            ready = self.loop.create_future()

            def launch(name=name, spec=spec, ready=ready):
                self.tasks[name] = self.loop.create_task(self.serve(name, spec, ready))

            self.loop.call_soon_threadsafe(launch)
            try:
                tools = asyncio.run_coroutine_threadsafe(
                    asyncio.wait_for(asyncio.shield(ready), START_TIMEOUT), self.loop
                ).result(START_TIMEOUT + 5)
            except Exception as failure:  # noqa: BLE001
                raise SystemExit(f"MCP server '{name}' did not start: {type(failure).__name__}: {failure}")

            for tool in tools:
                offered = tool_name(name, tool.name)
                self.routes[offered] = (name, tool.name)
                schema = dict(tool.input_schema or {})
                schema.setdefault("type", "object")
                schema.setdefault("properties", {})
                schemas.append({
                    "type": "function",
                    "function": {
                        "name": offered,
                        "description": tool.description or tool.title or f"{tool.name} from {name}",
                        "parameters": schema,
                    },
                })
        return schemas

    def call(self, offered, args, timeout=CALL_TIMEOUT):
        """Run one tool call on its server and return the text result."""
        server, tool = self.routes[offered]
        client = self.clients[server]
        future = asyncio.run_coroutine_threadsafe(
            client.call_tool(tool, args, read_timeout_seconds=timeout), self.loop
        )
        try:
            return as_text(future.result(timeout + 5))
        except concurrent.futures.TimeoutError:
            future.cancel()
            return f"Error: {offered} timed out after {timeout}s"

    def close(self):
        """Let each server task leave its `async with`, then stop the loop."""
        if not self.loop:
            return
        for stop in self.stops.values():
            self.loop.call_soon_threadsafe(stop.set)
        if self.tasks:
            done = asyncio.run_coroutine_threadsafe(
                asyncio.wait(list(self.tasks.values()), timeout=5), self.loop
            )
            try:
                done.result(7)
            except Exception:  # noqa: BLE001 - we are exiting anyway
                pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop = None


SERVERS = Servers()


def read_config(value):
    """--mcp-config takes a file path or inline JSON, with or without the mcpServers wrapper."""
    text = value if value.lstrip().startswith("{") else Path(value).expanduser().read_text()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as broken:
        raise SystemExit(f"MCP config {value[:60]} is not valid JSON: {broken}")
    return data.get("mcpServers", data)


def tool_function(offered):
    """A plain function the executor can call, like any built-in tool."""
    from . import history

    def run(**args):
        return history.cap(SERVERS.call(offered, args))

    return run
