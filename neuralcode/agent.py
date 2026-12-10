import argparse

from . import auto
from . import commands
from . import compact
from . import history
from . import session
from .context import reminder
from .home import HOME
from .llm import call_llm
from . import sandbox
from . import settings
from .todos import active_form
from .tools import execute
from .ui import ui


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--resume", nargs="?", const="latest", metavar="ID",
        help="continue the last session, or the one with this id",
    )
    parser.add_argument(
        "--home", metavar="DIR",
        help="neural-code's own folder for keys, settings, skills and sessions (default ~/.agents)",
    )
    parser.add_argument("--debug", action="store_true", help="show the raw model response")
    parser.add_argument(
        "-p", "--print", metavar="PROMPT",
        help="headless: run one prompt and exit (use - to read it from stdin)",
    )
    parser.add_argument(
        "--acp", action="store_true",
        help="run as an Agent Client Protocol agent over stdin/stdout (for editors and harnesses)",
    )
    parser.add_argument(
        "--output-format", choices=["text", "json", "stream-json"], default="text",
        help="headless: just the answer, one JSON record, or JSON lines as it runs",
    )
    parser.add_argument(
        "--ask", choices=["deny", "allow"], default="deny",
        help="headless: what to do with tool calls that would ask for permission",
    )
    parser.add_argument(
        "--permission-mode", choices=["default", "auto"], default=None,
        help="auto: a reviewer model answers permission questions; you hear only about repeated blocks",
    )
    parser.add_argument(
        "--max-turns", type=int, default=None,
        help="headless: stop after this many model calls (default 50)",
    )
    parser.add_argument(
        "--settings", metavar="FILE",
        help="a settings file, merged over HOME/settings.json and ./.agents/settings.json",
    )
    parser.add_argument(
        "--tools", metavar="NAMES",
        help="comma-separated tools the agent may use (built-in or custom); default all",
    )
    parser.add_argument(
        "--mcp-config", metavar="FILE_OR_JSON", action="append",
        help='MCP servers, as a file or inline JSON: {"mcpServers": {...}}. Repeatable',
    )
    parser.add_argument("--append-system-prompt", metavar="TEXT", help="add text to the system prompt")
    parser.add_argument(
        "--append-system-prompt-file", metavar="FILE", help="add a file's text to the system prompt"
    )
    cli = parser.parse_args()

    settings.load(cli)
    settings.apply()

    if cli.acp:
        from . import acp
        raise SystemExit(acp.run(cli))

    if cli.print is not None:
        from . import headless
        raise SystemExit(headless.run(cli))

    ui.banner(sandbox.name(), home=cli.home and str(HOME), auto=auto.ON)

    messages = [settings.system_message()]
    if cli.resume:
        saved = session.all_sessions()
        chosen = cli.resume if cli.resume != "latest" else (saved[0]["id"] if saved else None)
        if chosen and session.path_for(chosen).exists():
            messages = session.open_session(chosen)
            history.strip(messages)
            ui.resumed(messages)
            ui.replay(messages)

    while True:
        user_input = ui.ask()
        if not user_input:
            break

        if user_input.startswith("/"):
            messages = commands.handle(user_input, messages)
            session.save(messages)
            continue

        messages.append({"role": "user", "content": user_input})

        while True:
            injection = reminder()
            ui.injection(injection["content"])

            if history.fit(messages):
                ui.note("dropped old tool output to make this request fit")

            with ui.working(active_form()):
                message, usage = call_llm(messages + [injection])

            messages.append(message.model_dump(exclude_none=True))
            session.save(messages)
            ui.usage(usage)

            if cli.debug:
                ui.debug(message.model_dump(exclude_none=True))

            if message.content:
                ui.agent(message.content)

            if not message.tool_calls:
                break

            auto.watch(messages)
            for tool_call in message.tool_calls:
                args, result = execute(tool_call)
                ui.tool(tool_call.function.name, args, result)

                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": result,
                })
                session.save(messages)

        history.sweep()   # the turn is over: bin its temp files
        history.strip(messages)  # ...and shrink the tool output it produced

        if compact.needed(usage):
            messages = commands.compact(messages)

    ui.summary()


if __name__ == "__main__":
    main()
