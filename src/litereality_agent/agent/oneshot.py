"""One-shot agent sessions through the provider seam, with a stream you can audit.

Several stages need only this: "here is a prompt, read these files, answer in text or JSON" —
layout repair, merge adjudication, the chair-type judge, the complexity classifier. They used to
shell out to `claude -p` directly, which hard-wired those stages to one harness; when that CLI's
endpoint went away, the stages died with no way to point them elsewhere.

`ask()` keeps the same shape but resolves the harness the way the rest of the repo does
(`LR_<ROLE>_PROVIDER` > `LR_AGENT_PROVIDER`). It returns the final text **and** the normalised
events, so a caller that used to capture the CLI's `stream-json` (the layout batch's Audit) can
still write its `agent_00N.events.jsonl` without knowing which harness ran.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from litereality_agent import REPO_ROOT
from litereality_agent.agent import providers
from litereality_agent.agent.providers import base as provider_base


@dataclass
class Answer:
    """The final text plus a claude-stream-shaped record of what happened on the way."""

    text: str
    harness: str
    events: list[dict] = field(default_factory=list)

    @property
    def stream(self) -> str:
        """The events as newline-delimited JSON — the shape `agent_00N.events.jsonl` has."""
        import json

        return "".join(json.dumps(event) + "\n" for event in self.events)


def _normalise(block) -> list[dict]:
    """One AgentMessage's blocks → claude stream-json event fragments.

    Consumers keyed on the CLI's vocabulary (`assistant` / `tool_use` / `result`), so the mapping
    keeps that vocabulary rather than inventing a third one.
    """
    import json

    kind = type(block).__name__
    if kind == "ToolUseBlock":
        return [{"type": "assistant",
                 "message": {"content": [{"type": "tool_use", "name": block.name,
                                          "input": block.input}]}}]
    if kind == "ToolResultBlock":
        content = block.content
        return [{"type": "user",
                 "message": {"content": [{"type": "tool_result",
                                          "content": content if isinstance(content, str)
                                          else json.dumps(content, default=str)[:4000],
                                          "is_error": bool(block.is_error)}]}}]
    text = getattr(block, "text", "")
    if text:
        return [{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}]
    return []


def ask(
    prompt: str,
    *,
    role: str = "layout",
    cwd: Path | None = None,
    timeout: float = 180.0,
    max_turns: int = 8,
    step_budget: int = 12,
    allow_edit: bool = False,
    sink: Callable[[dict], None] | None = None,
) -> Answer:
    """Run one prompt on the configured harness.

    Read-only by default: these callers want an answer, not file edits. `sink` receives each
    normalised event as it arrives, for callers that log the session while it runs.
    """
    file_tools = ("Read", "Edit", "Write", "Glob") if allow_edit else ("Read",)
    spec = providers.SessionSpec(
        prompt=prompt,
        cwd=Path(cwd) if cwd else Path(REPO_ROOT),
        read_only=not allow_edit,
        file_tools=file_tools,
        max_turns=max_turns,
        step_budget=step_budget,
        timeout_seconds=timeout,
    )
    harness = providers.resolve(role)
    events: list[dict] = []

    def record(event: dict) -> None:
        events.append(event)
        if sink is not None:
            sink(event)

    async def _run() -> str:
        reply = ""
        finished = False
        async for message in harness.run(spec):
            if isinstance(message, provider_base.SessionResult):
                if message.is_error:
                    raise RuntimeError(
                        f"{harness.name} one-shot failed: {message.stopped or message.result}"
                    )
                finished = True
                reply = message.result or ""
                continue
            for block in getattr(message, "content", []):
                for event in _normalise(block):
                    record(event)
        if not finished or not reply.strip():
            raise RuntimeError(f"{harness.name} one-shot returned no result")
        record({"type": "result", "result": reply, "is_error": False})
        return reply

    text = asyncio.run(_run())
    return Answer(text=text, harness=harness.name, events=events)
