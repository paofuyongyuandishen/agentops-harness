"""Model clients behind one interface, so a run can be replayed without the model."""
from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .config import ModelConfig


@dataclass
class ToolCall:
    name: str
    arguments: str
    id: str = field(default_factory=lambda: f"call_{uuid.uuid4().hex[:8]}")


@dataclass
class ModelResponse:
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0
    model: str | None = None
    error: str | None = None
    # A thinking model rejects its own conversation if the reasoning is dropped on the way
    # back, so it is carried alongside the content rather than thrown away.
    reasoning_content: str | None = None
    # The provider stopped the reply at max_tokens. This is not a model mistake and must not be
    # scored as one: a reasoning model spends output tokens on thinking first, so a budget that
    # was generous for a chat model can leave it with nothing left to say or call. Counting it
    # is the only way a comparison can tell "weaker model" from "budget too small for this one".
    truncated: bool = False


class ModelClient(Protocol):
    def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse: ...


class OpenAICompatClient:
    """Talks to any OpenAI-compatible endpoint. No key means no run: it fails loudly."""

    def __init__(self, config: ModelConfig):
        self.config = config
        if not config.configured:
            raise RuntimeError(
                f"no API key in env {config.api_key_env}; real-model runs are disabled "
                "until one is provided (put it in .env)")
        from openai import OpenAI
        self.client = OpenAI(api_key=config.api_key, base_url=config.base_url)
        self.name = config.model

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        started = time.perf_counter()
        try:
            resp = self.client.chat.completions.create(
                model=self.config.model, messages=messages, tools=tools,
                temperature=self.config.temperature,
                max_tokens=self.config.max_output_tokens, seed=7)
        except Exception as exc:  # transport errors become data, not crashes
            return ModelResponse(error=f"{type(exc).__name__}: {exc}", model=self.config.model,
                                 latency_ms=int((time.perf_counter() - started) * 1000))
        msg = resp.choices[0].message
        usage = getattr(resp, "usage", None)
        return ModelResponse(
            content=msg.content,
            tool_calls=[ToolCall(name=c.function.name, arguments=c.function.arguments, id=c.id)
                        for c in (msg.tool_calls or [])],
            tokens_in=getattr(usage, "prompt_tokens", 0) or 0,
            tokens_out=getattr(usage, "completion_tokens", 0) or 0,
            latency_ms=int((time.perf_counter() - started) * 1000),
            model=self.config.model,
            reasoning_content=getattr(msg, "reasoning_content", None),
            truncated=(getattr(usage, "completion_tokens", 0) or 0) >= self.config.max_output_tokens,
        )


class ScriptedClient:
    """Replays a fixed script. This is what CI runs: the loop must be deterministic."""

    name = "scripted"

    def __init__(self, script: list[dict]):
        self.script = list(script)
        self.index = 0

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        if self.index >= len(self.script):
            return ModelResponse(content="脚本已用尽。", model="scripted")
        entry = self.script[self.index]
        self.index += 1
        return ModelResponse(
            content=entry.get("content"),
            tool_calls=[ToolCall(name=c["name"], arguments=json.dumps(c.get("arguments", {}),
                                                                     ensure_ascii=False),
                                 id=c.get("id") or f"call_{self.index}_{i}")
                        for i, c in enumerate(entry.get("tool_calls", []))],
            tokens_in=entry.get("tokens_in", 100), tokens_out=entry.get("tokens_out", 40),
            latency_ms=0, model="scripted", error=entry.get("error"),
            reasoning_content=entry.get("reasoning_content"),
        )


class RecordingClient:
    """Wraps a real client and writes every exchange, so a failure can be replayed later."""

    def __init__(self, inner: ModelClient, path: str | Path, *, redact: bool | None = None):
        self.inner = inner
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.name = getattr(inner, "name", "unknown")
        # A cassette is a file that gets committed and mailed around, so it is the wrong
        # place for prose lifted out of somebody's real ticket. Redaction keeps the shape of
        # the exchange -- which tool, which arguments, which state -- and replaces free text
        # with its length. Tool arguments stay verbatim on purpose: they are what a replay
        # re-executes and what the grader reads, so masking them would leave a file that
        # looks safe and proves nothing.
        if redact is None:
            redact = os.environ.get("AGENTOPS_CASSETTE_REDACT", "1") != "0"
        self.redact = redact
        # The id the server had signed before this exchange. Recording it is what lets a
        # replay tell "the model reused the id it was given" (a server artifact -- must be
        # re-signed on replay) from "the model made an id up" (the model's own error -- must
        # be replayed verbatim, otherwise replaying the failure would erase it).
        self.issued: str | None = None

    def note_issued(self, operation_id: str | None) -> None:
        if operation_id:
            self.issued = operation_id

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        issued = self.issued
        resp = self.inner.complete(messages, tools)
        row = {"content": resp.content,
               "tool_calls": [{"name": c.name, "arguments": c.arguments, "id": c.id}
                              for c in resp.tool_calls],
               "issued_operation": issued,
               "tokens_in": resp.tokens_in, "tokens_out": resp.tokens_out,
               "model": resp.model, "error": resp.error,
               "reasoning_content": resp.reasoning_content}
        if self.redact:
            # Free text only. The tool calls above are the recording's evidence and are
            # replayed verbatim, so they keep their arguments.
            recorded = {"request": _scrub(messages), "response": _scrub(row)}
        else:
            recorded = {"request": messages, "response": row}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(recorded, ensure_ascii=False, default=str) + "\n")
        return resp


_FREE_TEXT = ("content", "reasoning_content")


def _scrub_text(value):
    """A string becomes its length: the exchange stays readable, the words do not."""
    if not isinstance(value, str) or not value:
        return value
    return f"[redacted {len(value)} chars]"


def _scrub(value):
    """Replace free text anywhere in a request or response, leave structure alone."""
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, dict):
        out = {}
        for key, val in value.items():
            out[key] = _scrub_text(val) if key in _FREE_TEXT else _scrub(val)
        return out
    return value


def replay_cassette(path: str | Path) -> list[dict]:
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line)["response"])
    return rows
