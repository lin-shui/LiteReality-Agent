"""DSH harness — DeepSeek Harness driven non-interactively via `dsh headless --json`.

Why this exists: this repo's two shipped harnesses (`claude`, `codex`) are installed CLIs that can
break independently of us — a dead local gateway behind `ANTHROPIC_BASE_URL`, or a Codex build that
refuses subscription auth for `exec`. DSH is a third loop with the same shape (file tools, a
workspace policy, an NDJSON event stream), so it slots into the same seam.

Like Codex it runs as a separate program, so the same caveats apply:

  • capability tools  NOT bridged in this version. `supports` says so, and callers that need
                      `inproc_tools` (refine_objects' per-object `render_object`) must pick another
                      harness — the registry-based tools are simply absent from a DSH session.
  • no pre-tool hook  the step budget is a hard stop, emulated by counting `tool_call` events.
  • no cost           DSH reports token usage, not dollars.
  • no skills         the playbook has to arrive as prompt text, like the Codex path.

Event stream (`dsh headless --json`, verified against dsh 1.x):

    {"type":"session","sessionId":…,"cwd":…}
    {"type":"status","phase":"turn_start","turn":1}
    {"type":"thinking","text":…}
    {"type":"tool_call","callId":…,"tool":"read","input":{"file_path":…}}
    {"type":"tool_result","callId":…,"status":"completed","result":…}
    {"type":"text","text":…}
    {"type":"final","text":…}

Tool names are normalised into the Claude vocabulary (`Read`/`Edit`/`Write`/`Bash`) because
`author.py` checkpoints `Room.py` when it sees an Edit/Write/Bash result.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import sys
from collections.abc import AsyncIterator
from pathlib import Path

from litereality_agent.agent.providers.base import (
    AgentMessage,
    SessionResult,
    SessionSpec,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)

_EVENT_LINE_LIMIT = 64 * 1024 * 1024

# DSH's own tool ids -> the vocabulary the rest of this repo speaks.
_TOOL_ALIASES = {
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "multi_edit": "Edit",
    "apply_patch": "Edit",
    "patch": "Edit",
    "bash": "Bash",
    "shell": "Bash",
    "pwsh": "Bash",
    "glob": "Glob",
    "grep": "Grep",
    "ls": "LS",
    "job_output": "Bash",
    "job_kill": "Bash",
}

_CREDENTIAL_FILE = Path.home() / ".dsh" / ".credentials.yaml"


def _dsh_model() -> str:
    return os.environ.get("LR_DSH_MODEL", "").strip() or "deepseek-flash"


def _profile() -> str:
    """Which dsh profile to boot the session in.

    `headless` is the shipped one-shot profile and has no Blender bundle, so a session that needs
    to build or render the room would be blind. `lr` is that profile plus `dsh-blender` (created
    with `dsh --profile lr --from-default-profile headless` + `dsh plugin --profile lr add
    dsh-blender`), which is what this repo's authoring/reconstruction work wants.
    """
    explicit = os.environ.get("LR_DSH_PROFILE", "").strip()
    if explicit:
        return explicit
    candidate = Path.home() / ".dsh" / "profiles" / "lr"
    return "lr" if candidate.is_dir() else "headless"


def _session_seconds() -> float:
    raw = os.environ.get("LR_DSH_SESSION_SECONDS", "1800")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 1800.0


def _deepseek_key() -> str:
    """The key DSH itself authenticates with.

    An exported `DEEPSEEK_API_KEY` wins (what `dsh headless` documents). Otherwise read the
    launch-time store the GUI keeps, so the pipeline runs from a fresh shell without the caller
    having to re-export a secret. Never logged.
    """
    exported = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if exported:
        return exported
    try:
        for line in _CREDENTIAL_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "DEEPSEEK_API_KEY" in line:
                value = line.split(":", 1)[1].strip().strip('"').strip("'")
                if value.startswith("sk-"):
                    return value
    except OSError:
        pass
    return ""


def _budgeted(prompt: str, spec: SessionSpec, seconds: float) -> str:
    limits = []
    if seconds > 0:
        limits.append(f"{seconds:g} wall-clock seconds")
    if spec.step_budget > 0:
        limits.append(f"{spec.step_budget} tool calls (a hard stop — there is no wind-down here)")
    if not limits:
        return prompt
    return f"{prompt}\n\n[budget] {', '.join(limits)}."


class DshHarness:
    """`dsh headless --json` behind the repo's AgentHarness seam."""

    name = "dsh"
    # No in-process tools, no MCP bridge yet, no hook, no cost, no skill loader, no allowlist.
    supports = frozenset()

    def effective_model(self, spec: SessionSpec) -> str:
        return _dsh_model()

    async def run(self, spec: SessionSpec) -> AsyncIterator[AgentMessage | SessionResult]:
        binary = shutil.which("dsh")
        if binary is None:
            raise RuntimeError(
                "dsh not on PATH — install DeepSeek Harness, or set LR_AGENT_PROVIDER to "
                "claude/codex."
            )
        env = dict(os.environ)
        key = _deepseek_key()
        if key:
            env.setdefault("DEEPSEEK_API_KEY", key)
        env.setdefault("NO_COLOR", "1")

        seconds = spec.timeout_seconds or _session_seconds()
        cmd = [
            binary,
            "--profile",
            _profile(),
            "headless",
            "--json",
            _budgeted(spec.prompt, spec, seconds),
        ]
        cwd = Path(spec.cwd)
        cwd.mkdir(parents=True, exist_ok=True)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_EVENT_LINE_LIMIT,
            start_new_session=True,
        )

        calls = 0
        turns = 0
        stopped = ""
        final_text = ""
        session_id = ""

        async def drain() -> None:
            assert proc.stdout is not None
            nonlocal calls, turns, stopped, final_text, session_id
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    yield AgentMessage([TextBlock(text=line)])
                    continue
                kind = event.get("type")
                if kind == "session":
                    session_id = event.get("sessionId", "")
                elif kind == "status":
                    if event.get("phase") == "turn_start":
                        turns = max(turns, int(event.get("turn") or 0))
                elif kind == "thinking":
                    text = (event.get("text") or "").strip()
                    if text:
                        yield AgentMessage([TextBlock(text=text)], raw=event)
                elif kind == "tool_call":
                    calls += 1
                    if spec.step_budget and calls > spec.step_budget and not stopped:
                        stopped = f"step budget ({spec.step_budget} tool calls) reached"
                        self._terminate(proc)
                        return
                    name = _TOOL_ALIASES.get((event.get("tool") or "").lower(), event.get("tool"))
                    yield AgentMessage(
                        [ToolUseBlock(id=event.get("callId", ""), name=name,
                                      input=event.get("input") or {})],
                        raw=event,
                    )
                elif kind == "tool_result":
                    status = (event.get("status") or "").lower()
                    yield AgentMessage(
                        [ToolResultBlock(tool_use_id=event.get("callId", ""),
                                         content=event.get("result"),
                                         is_error=status not in ("", "completed", "success"))],
                        raw=event,
                    )
                elif kind in ("text", "final"):
                    text = event.get("text") or ""
                    if kind == "final":
                        final_text = text
                    if text:
                        yield AgentMessage([TextBlock(text=text)], raw=event)

        try:
            async for message in drain():
                yield message
            # A budget stop kills the child; the generator ends, not the stream.
            deadline = asyncio.get_running_loop().time() + max(seconds, 1)
            while proc.returncode is None:
                if asyncio.get_running_loop().time() > deadline and not stopped:
                    stopped = f"wall-clock budget ({seconds:g}s) reached"
                    self._terminate(proc)
                await asyncio.sleep(0.5)
            await proc.wait()
        finally:
            if proc.returncode is None:
                self._terminate(proc)
                await proc.wait()

        stderr = b""
        if proc.stderr is not None:
            try:
                stderr = await asyncio.wait_for(proc.stderr.read(), timeout=5)
            except asyncio.TimeoutError:
                stderr = b""
        if stderr and proc.returncode not in (0, -signal.SIGTERM):
            tail = stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
            print(f"  [dsh] {' | '.join(tail)}", file=sys.stderr, flush=True)

        yield SessionResult(
            result=final_text,
            total_cost_usd=None,
            is_error=bool(proc.returncode not in (0, -signal.SIGTERM)) and not stopped,
            num_turns=turns or (calls + 1),
            stopped=stopped,
            raw={"session_id": session_id, "returncode": proc.returncode},
        )

    @staticmethod
    def _terminate(proc: asyncio.subprocess.Process) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, AttributeError):
            proc.terminate()
