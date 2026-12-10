from .antigravity import Antigravity
from .base import Adapter, Parsed, Source
from .claude_code import ClaudeCode
from .codex import Codex
from .cursor import Cursor
from .gemini_cli import GeminiCli
from .generic import Generic
from .opencode import OpenCode
from .pi import Pi

ADAPTERS: dict[str, Adapter] = {
    a.name: a for a in (ClaudeCode(), Codex(), Cursor(), GeminiCli(), OpenCode(), Pi(), Antigravity(), Generic())
}

ALIASES = {"claude": "claude-code", "gemini": "gemini-cli", "agy": "antigravity"}


def get(name: str) -> Adapter:
    name = ALIASES.get(name, name)
    if name not in ADAPTERS:
        raise SystemExit(f"unknown agent '{name}'. known: {', '.join(ADAPTERS)}")
    return ADAPTERS[name]


__all__ = ["ADAPTERS", "Adapter", "Parsed", "Source", "get"]
