"""Claude model layer, running on a Claude subscription (Pro/Max) via Claude Code.

Every model call is a headless `claude -p` run of the pinned CLI in ./tools,
signed in with CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`). Usage
counts against the same subscription limits as the rest of your Claude work,
so the pipeline:
  - uses Haiku for the cheap, high-volume steps and Sonnet for the rest
    (Opus can be switched on per step with env vars, see STEP_MODELS),
  - stops a campaign cleanly when the subscription limit is reached instead
    of retrying into it,
  - lets the coder and fixer edit page.tsx in place with the Edit tool, so a
    fix costs a few hundred output tokens instead of a full rewrite.

Each run is locked down: --restricted (no shell, settings files ignored),
--strict-mcp-config (no MCP servers), only the file tools a step needs,
confined to that step's working directory, and no saved session.
"""

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Type

from pydantic import BaseModel

import usage

CLAUDE_BIN = Path(__file__).parent / "tools" / "node_modules" / ".bin" / "claude"


@dataclass(frozen=True)
class StepModel:
    model: str
    effort: str
    tools: str = ""          # comma-separated Claude Code tools, "" = none
    timeout_s: int = 900
    fallback: str = ""        # --fallback-model when the main one is overloaded


def _env(step: str, default: str) -> str:
    return os.environ.get(f"AGENCY_MODEL_{step.upper()}", default)


STEP_MODELS: dict[str, StepModel] = {
    # Screenshot + scraped text -> yes/no, for every candidate. Cheapest model.
    "qualify": StepModel(_env("qualify", "haiku"), "medium", tools="Read", timeout_s=300),
    # Pure extraction of menu/services into JSON.
    "curate": StepModel(_env("curate", "haiku"), "low", timeout_s=600),
    # Hallmark direction: picks the dealt theme, plans the page, writes outreach.
    "direct": StepModel(_env("direct", "sonnet"), "high", tools="Read", fallback="haiku"),
    # Writes page.tsx + page.css under Hallmark's rules.
    "code": StepModel(_env("code", "sonnet"), "high", tools="Read,Write,Edit", timeout_s=1800),
    # Hallmark's finish review on the render tier's screenshots.
    "review": StepModel(_env("review", "sonnet"), "medium", tools="Read", timeout_s=600),
    # Outreach: sort a reply (and older leads' one-line problem), then draft an answer.
    "triage": StepModel(_env("triage", "haiku"), "low", timeout_s=180),
    "reply": StepModel(_env("reply", "sonnet"), "medium", timeout_s=300),
    # Small targeted edits: build errors, sloplint findings, review findings.
    "fix": StepModel(_env("fix", "sonnet"), "medium", tools="Read,Edit", timeout_s=900),
}

API_METRICS = {
    "success": 0,
    "rate_limit_429": 0,      # subscription usage limit hits
    "server_busy_503": 0,
    "hard_fails": 0,
    "fallbacks": 0,
    "refusals": 0,
    "input_tokens": 0,
    "output_tokens": 0,
    "cache_read_tokens": 0,
    "equivalent_api_usd": 0.0,  # what the same calls would cost on the API; a gauge of plan usage
}


class StepFailed(RuntimeError):
    pass


class UsageLimitReached(StepFailed):
    """The subscription's usage window is used up. Stop, don't retry."""


_LIMIT_MARKERS = ("usage limit", "hit your limit", "limit reached", "rate limit", "rate_limit", "429")


def _looks_like_limit(text: str) -> bool:
    low = text.lower()
    return any(m in low for m in _LIMIT_MARKERS)


async def call_claude(
    step: str,
    system: str,
    prompt: str,
    log: Callable[[str, str], None],
    output_format: Optional[Type[BaseModel]] = None,
    workdir: Optional[Path] = None,
    model: Optional[str] = None,
):
    """Run one pipeline step through `claude -p`.

    Images and files are passed by path inside `workdir`; the prompt tells
    the model to Read them. Returns (parsed_model_or_text, model_used).
    """
    cfg = STEP_MODELS[step]
    chosen_model = model or cfg.model
    if not CLAUDE_BIN.exists():
        raise StepFailed("Claude Code CLI missing: run `npm install` in control-plane/tools")
    if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        raise StepFailed("CLAUDE_CODE_OAUTH_TOKEN is not set in control-plane/.env (run `claude setup-token`)")

    cwd = Path(workdir or Path(__file__).parent / ".work" / "scratch")
    cwd.mkdir(parents=True, exist_ok=True)

    args = [
        str(CLAUDE_BIN), "-p",
        "--model", chosen_model,
        "--effort", cfg.effort,
        "--output-format", "json",
        "--system-prompt", system,
        "--tools", cfg.tools,
        "--restricted",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
    ]
    if cfg.tools:
        args += ["--allowedTools", cfg.tools]
    if "Write" in cfg.tools or "Edit" in cfg.tools:
        args += ["--permission-mode", "acceptEdits"]
    if cfg.fallback:
        args += ["--fallback-model", cfg.fallback]
    if output_format is not None:
        args += ["--json-schema", json.dumps(output_format.model_json_schema())]

    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}  # never bill an API key by accident
    env["PATH"] = f"{CLAUDE_BIN.parent}:{env.get('PATH', '')}"

    proc = await asyncio.create_subprocess_exec(
        *args, cwd=str(cwd), env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), timeout=cfg.timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        API_METRICS["server_busy_503"] += 1
        raise StepFailed(f"{step}: timed out after {cfg.timeout_s}s")

    raw_out, raw_err = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    try:
        result = json.loads(raw_out.strip().splitlines()[-1]) if raw_out.strip() else {}
    except (json.JSONDecodeError, IndexError):
        result = {}

    text = str(result.get("result", "")) or raw_err or raw_out
    if proc.returncode != 0 or result.get("is_error") or not result:
        if _looks_like_limit(text):
            API_METRICS["rate_limit_429"] += 1
            raise UsageLimitReached(f"Claude subscription limit reached during {step}: {text[:160]}")
        API_METRICS["hard_fails"] += 1
        raise StepFailed(f"{step}: {result.get('subtype') or 'error'}: {text[:200]}")

    usage_dict = result.get("usage") or {}
    API_METRICS["input_tokens"] += int(usage_dict.get("input_tokens") or 0) + int(usage_dict.get("cache_creation_input_tokens") or 0)
    API_METRICS["cache_read_tokens"] += int(usage_dict.get("cache_read_input_tokens") or 0)
    API_METRICS["output_tokens"] += int(usage_dict.get("output_tokens") or 0)
    API_METRICS["equivalent_api_usd"] = round(API_METRICS["equivalent_api_usd"] + float(result.get("total_cost_usd") or 0), 4)

    models_used = list((result.get("modelUsage") or {}).keys())
    model_used = models_used[0] if models_used else chosen_model
    usage.record(
        "claude", step=step, model=model_used,
        input=int(usage_dict.get("input_tokens") or 0),
        cache_write=int(usage_dict.get("cache_creation_input_tokens") or 0),
        cache_read=int(usage_dict.get("cache_read_input_tokens") or 0),
        output=int(usage_dict.get("output_tokens") or 0),
        api_usd=float(result.get("total_cost_usd") or 0),
        seconds=round(float(result.get("duration_ms") or 0) / 1000, 1),
    )
    if cfg.fallback and len(models_used) > 1:
        API_METRICS["fallbacks"] += 1
        log("FALLBACK", f"{step} used {', '.join(models_used)}")

    if output_format is None:
        API_METRICS["success"] += 1
        return text.strip(), model_used

    data = result.get("structured_output")
    if data is None:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            API_METRICS["hard_fails"] += 1
            raise StepFailed(f"{step}: no structured output returned")
    try:
        parsed = output_format.model_validate(data)
    except Exception as e:
        API_METRICS["hard_fails"] += 1
        raise StepFailed(f"{step}: output did not match schema: {str(e)[:160]}")
    API_METRICS["success"] += 1
    return parsed, model_used
