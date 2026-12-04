"""Pre-tool-use hooks: checks the harness runs on a tool call *before* it is sent.

**Who this is for:** anyone changing how the agent loop is allowed to act, and
reviewers who need to know every place the harness can stop a call.

**The pattern.** This is the same idea as Anthropic's ``PreToolUse`` hooks in
Claude Code and the Claude Agent SDK: deterministic code that sees each tool
call after the model has chosen it and before it runs, and either lets it
through or blocks it with a reason the model reads. The model here is Qwen on
Ollama, not Claude, so this is a small re-implementation of that pattern inside
our own loop (``agent.run_agent``), not a use of Anthropic's SDK.

A hook never chooses a tool and never changes an argument. It can only answer
"run it" or "don't run it, and here is why". A blocked call gets a tool result
that says plainly it was NOT executed, so the transcript stays honest and the
model is never told something happened that didn't.

**Why the first hook exists (2026-11 onboard work).** Qwen3 1.7B, given T1,
sent all six of its calls in a single turn: arm, take off, "hover", land,
disarm, get position. It planned the whole flight before seeing any result, so
it disarmed while still descending and then declared the mission finished
with the aircraft armed in the air. We asked for ``parallel_tool_calls=false``,
but Ollama's OpenAI-compatible endpoint does not list that field and appears to
ignore it. :func:`one_call_per_turn` enforces it on the harness side instead:
the first call of each turn runs, and the rest are handed back unexecuted. That
turns every turn into one act -> observe step (ReAct-style), which is the
"prompt chaining with a gate between steps" pattern from Anthropic's *Building
effective agents*.

**It is a disclosed change to the benchmark**, off by default, switched on with
``LLM_ONE_CALL_PER_TURN=1`` and printed in every trial log, like the tool
allowlist and the per-model ``parallel_tool_calls`` overrides.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass

from droneserver.llm.providers import ToolCall


@dataclass(frozen=True)
class HookContext:
    """What a hook gets to look at. Read-only."""

    turn: int
    #: 1-based position of this call within the model's turn.
    seq: int
    call: ToolCall
    #: Names of every call the model put in this turn, in order.
    calls_in_turn: tuple[str, ...]


@dataclass(frozen=True)
class HookDecision:
    """A hook's verdict on one call. ``None`` from a hook means "no objection"."""

    allow: bool
    #: Short machine-readable name, recorded in logs and results.
    rule: str
    #: Sent to the model verbatim as the tool result when the call is blocked.
    reason: str = ""


#: A pre-tool-use hook: return ``None`` to let the call through, or a
#: :class:`HookDecision` with ``allow=False`` to block it.
PreToolUseHook = Callable[[HookContext], "HookDecision | None"]


def one_call_per_turn(ctx: HookContext) -> HookDecision | None:
    """Gate: only the first tool call of a turn may run.

    The model gets the first call's real result, plus a "not executed" result
    for each later call, and must decide its next step after seeing what the
    first one did. The message says what happened and what the rule is, and
    nothing about which tool to call next.
    """
    if ctx.seq == 1:
        return None
    first = ctx.calls_in_turn[0]
    return HookDecision(
        allow=False,
        rule="one_call_per_turn",
        reason=(
            f"NOT EXECUTED. This flight runs one tool call per turn. Only your first call this turn "
            f"({first}) was executed; its result is above. Nothing was sent to the aircraft for "
            f"{ctx.call.name}. Read the result of {first}, then send your next call on its own."
        ),
    )


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def one_call_per_turn_enabled() -> bool:
    """``LLM_ONE_CALL_PER_TURN=1`` switches the gate on. Unset = off, as before."""
    return _env_flag("LLM_ONE_CALL_PER_TURN")


def step_prompt_enabled() -> bool:
    """``LLM_STEP_PROMPT=1`` adds the one-step-at-a-time line to the system prompt.

    Kept separate from the gate so the two can be measured apart: gate alone,
    prompt alone, both, or neither.
    """
    return _env_flag("LLM_STEP_PROMPT")


def trim_history_enabled() -> bool:
    """``LLM_GATE_TRIM_HISTORY=1``: cut held-back calls out of the model's history.

    Only does anything with the one-call-per-turn gate on. Without it, a model
    that batches sees its own multi-call plan plus a "NOT EXECUTED" reply for
    each held-back call on every later turn; Qwen3 1.7B gave up after seven of
    those (2026-11-25). With it, the model's reply is rewritten to contain only
    the call that ran, so the history reads as one call, one result. The reply
    as sent is kept in the run record and the transcript.
    """
    return _env_flag("LLM_GATE_TRIM_HISTORY")


def pre_tool_use_hooks_from_env() -> list[PreToolUseHook]:
    """The hooks this run uses, chosen by environment settings."""
    hooks: list[PreToolUseHook] = []
    if one_call_per_turn_enabled():
        hooks.append(one_call_per_turn)
    return hooks


def run_pre_tool_use(hooks: list[PreToolUseHook], ctx: HookContext) -> HookDecision | None:
    """Run hooks in order. The first one that blocks wins; otherwise ``None``."""
    for hook in hooks:
        decision = hook(ctx)
        if decision is not None and not decision.allow:
            return decision
    return None
