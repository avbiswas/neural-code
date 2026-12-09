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

## Support

If you find this helpful, consider supporting on Patreon — it hosts all code, projects, slides, and write-ups from the YouTube channel.

[<img src="https://c5.patreon.com/external/logo/become_a_patron_button.png" alt="Become a Patron!" width="200">](https://www.patreon.com/NeuralBreakdownwithAVB)
