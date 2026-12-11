"""Settings: real environment variables first, then the env file in neural-code's home."""

import os

from .home import HOME

ENV_FILE = HOME / "env"

if ENV_FILE.exists():
    for line in ENV_FILE.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())

missing = [key for key in ("BASE_URL", "API_KEY") if key not in os.environ]
if missing:
    raise SystemExit(f"no {' or '.join(missing)}: set it in the environment or in {ENV_FILE}")

BASE_URL = os.environ["BASE_URL"]
API_KEY = os.environ["API_KEY"]
MODEL = os.environ.get("MODEL", "deepseek/deepseek-v4-flash")
# Sampling temperature; unset means the provider's default. Some models ignore it.
TEMPERATURE = float(os.environ["TEMPERATURE"]) if os.environ.get("TEMPERATURE") else None
# How hard a reasoning model thinks (low, medium, high), through OpenRouter; unset: its default.
REASONING_EFFORT = os.environ.get("REASONING_EFFORT") or None

# How much room the model has, and how we spend it.
CONTEXT_WINDOW = int(os.environ.get("CONTEXT_WINDOW", 128_000))
COMPACT_AT = 0.85  # compact once the prompt crosses this much of the window
COMPACT_TO = 0.35  # and cut back to this much, so it does not retrigger soon
