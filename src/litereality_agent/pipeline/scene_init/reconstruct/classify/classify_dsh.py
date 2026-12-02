"""Local DSH vision classifier — the same one-shot shape as the Claude backend, no hosted key.

Why this exists: `classify_complexity` asks a VLM, per object, whether the geometry is regular
enough to build from primitives. That call used to go to the logged-in `claude` CLI, whose
`ANTHROPIC_BASE_URL` here points at a dead local gateway, so every object fell through to the
"default trellis" fallback — which is how a round table ended up routed to image-to-3D.

`dsh` (DeepSeek Harness) answers the same question locally: the harness hands it the reference
PNG through its `read_image` tool, the model answers with the routing JSON. Measured on a
synthetic probe (a random string plus known shapes) it reads pixels rather than guessing from
context.

Selection is unchanged: `LR_CLASSIFY_PROVIDER=dsh` picks this module via
`classify/classification.py`.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from litereality_agent import REPO_ROOT as _ROOT


def _parse(out: str) -> dict:
    """The JSON object in a free-form answer (models like to wrap it in prose or fences)."""
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", out, re.S)
        if match:
            return json.loads(match.group(0))
        raise


async def _ask(image_path: Path, prompt: str) -> str:
    from litereality_agent.agent import providers
    from litereality_agent.agent.providers import base as provider_base

    request = (
        "Use the read_image tool on this file first, then answer.\n"
        f"- IMAGE: {image_path}\n\n{prompt}\n\n"
        "Reply with ONLY the JSON object — no prose, no code fences."
    )
    # `classify` is a role like any other; the explicit override keeps this module independent of
    # whatever the authoring roles are set to.
    harness = providers.resolve("classify", "dsh")
    spec = providers.SessionSpec(
        prompt=request,
        cwd=Path(_ROOT),
        read_only=True,
        file_tools=("Read",),
        max_turns=8,
        step_budget=12,
        timeout_seconds=300,
    )
    output = ""
    done = False
    async for message in harness.run(spec):
        if isinstance(message, provider_base.SessionResult):
            if message.is_error or message.stopped:
                raise RuntimeError(
                    f"dsh classify incomplete: {message.stopped or message.result}"
                )
            done = True
            output = message.result or ""
    if not done or not output.strip():
        raise RuntimeError("dsh classify returned no completed result")
    return output


def classify_image(
    image_path: Path,
    prompt: str,
    response_schema: dict,
    *,
    model: str | None = None,  # accepted for signature parity; the harness picks the model
    api_key: str | None = None,  # unused — dsh runs on the local credential
    timeout: int = 300,
    retries: int = 2,
) -> dict:
    """One image + prompt to a local dsh session; returns the parsed JSON decision."""
    image_path = Path(image_path)
    last_err = None
    for _attempt in range(max(1, retries)):
        try:
            decision = _parse(asyncio.run(_ask(image_path, prompt)))
            for required in response_schema.get("required", []):
                decision.setdefault(required, None)
            return decision
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
    raise RuntimeError(f"dsh classify failed after {retries} tries: {last_err}")
