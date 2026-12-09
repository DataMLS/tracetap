from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


@dataclass
class Source:
    key: str  # stable id for incremental sync
    path: Path  # what parse() receives
    fingerprint: str  # changes whenever the session changes


@dataclass
class Parsed:
    meta: dict  # session-level fields (must include session_id, agent)
    steps: list[dict]


class Adapter:
    name: str = ""

    def discover(self) -> Iterable[Source]:
        raise NotImplementedError

    def parse(self, path: Path) -> list[Parsed]:
        raise NotImplementedError


def file_fingerprint(*paths: Path) -> str:
    parts = []
    for p in paths:
        try:
            st = p.stat()
            parts.append(f"{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


def iter_jsonl(path: Path) -> Iterable[dict]:
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict):
                d["__line__"] = line
                yield d


def dumps(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, default=str)


def flatten_content(content: Any) -> str | None:
    """Flatten the many 'content block' shapes into plain text."""
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if isinstance(content, list):
        out = []
        for b in content:
            if isinstance(b, str):
                out.append(b)
            elif isinstance(b, dict):
                t = b.get("type")
                if "text" in b and isinstance(b["text"], str):
                    out.append(b["text"])
                elif t in ("image", "input_image", "image_url"):
                    out.append("[image]")
                elif "content" in b:
                    out.append(flatten_content(b["content"]) or "")
                else:
                    out.append(json.dumps(b, ensure_ascii=False, default=str))
        return "\n".join(x for x in out if x)
    return str(content)
