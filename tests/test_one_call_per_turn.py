"""The one-call-per-turn gate (hooks.py) in the agent loop (agent.py).

Replays the Qwen3 1.7B T1 failure from 2026-11-25: the model sends a whole
flight in one turn. With the gate on, only the first call may reach the
server, every other call must still get an answer, and the model must get a
second turn to act on what it saw.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from droneserver.llm.agent import run_agent, transcript_lines
from droneserver.llm.hooks import one_call_per_turn, pre_tool_use_hooks_from_env, trim_history_enabled
from droneserver.llm.mcp_session import CallRecord
from droneserver.llm.prompts import SYSTEM_PROMPT, STEP_PARAGRAPH, system_prompt
from droneserver.llm.providers import AnthropicSession, ModelTurn, OpenAICompatibleSession, ToolCall, ToolSpec
from droneserver.llm.runner import _log_event

TOOLS = [ToolSpec(name=n, description=n, parameters={"type": "object", "properties": {}}) for n in
         ("arm_drone", "takeoff", "land", "disarm_drone", "get_position")]


def _call(i: int, name: str) -> ToolCall:
    return ToolCall(call_id=f"c{i}", name=name, arguments={}, raw_arguments="{}")


def _turn(calls: list[ToolCall], text: str = "") -> ModelTurn:
    return ModelTurn(
        text=text,
        tool_calls=calls,
        finish_reason="tool_calls" if calls else "stop",
        input_tokens=0,
        output_tokens=0,
        decision_latency_ms=1.0,
    )


class ScriptedModel:
    """Replies from a fixed script and remembers every tool result it was given."""

    def __init__(self, turns: list[ModelTurn]):
        self._turns = list(turns)
        self.results: list[tuple[str, dict]] = []
        self.trim_calls = 0

    def keep_first_tool_call_only(self):
        self.trim_calls += 1
        return {"role": "assistant", "tool_calls": ["(as sent)"]}

    def start(self, system: str, user: str) -> None:
        self.system = system

    async def next_turn(self, tools):
        return self._turns.pop(0)

    def record_tool_result(self, call: ToolCall, result) -> None:
        self.results.append((call.call_id, result if isinstance(result, dict) else json.loads(result)))


class FakeServer:
    def __init__(self):
        self.sent: list[str] = []

    async def call(self, name, arguments, turn, seq, timeout_s):
        self.sent.append(name)
        result = {"status": "success"}
        return result, CallRecord(turn=turn, seq=seq, tool=name, arguments=arguments,
                                  started_at=0.0, wall_ms=1.0, status="success", result=result)


def _fly(hooks, trim=False):
    batch = [_call(1, "arm_drone"), _call(2, "takeoff"), _call(3, "land"), _call(4, "disarm_drone")]
    model = ScriptedModel([_turn(batch), _turn([], "MISSION COMPLETE")])
    server = FakeServer()
    run = asyncio.run(
        run_agent(model, server, TOOLS, "sys", "user", pre_tool_use=hooks, trim_gated_history=trim)
    )
    return run, model, server


def test_without_gate_every_call_runs_as_before():
    run, model, server = _fly(hooks=None)
    assert server.sent == ["arm_drone", "takeoff", "land", "disarm_drone"]
    assert run.gated == []


def test_gate_sends_only_the_first_call_and_answers_the_rest():
    run, model, server = _fly(hooks=[one_call_per_turn])
    assert server.sent == ["arm_drone"]
    # Every tool call in the model's message still got exactly one answer.
    assert [cid for cid, _ in model.results] == ["c1", "c2", "c3", "c4"]
    for _, result in model.results[1:]:
        assert result["status"] == "not_executed"
        assert "NOT EXECUTED" in result["error"] and "arm_drone" in result["error"]
    assert [(g.seq, g.tool, g.rule) for g in run.gated] == [
        (2, "takeoff", "one_call_per_turn"), (3, "land", "one_call_per_turn"), (4, "disarm_drone", "one_call_per_turn")
    ]
    # Gated calls are not counted as attempted calls.
    assert [c.tool for c in run.calls] == ["arm_drone"]
    # And the model got another turn to act on what it saw.
    assert len(run.turns) == 2


def test_env_switch(monkeypatch):
    monkeypatch.delenv("LLM_ONE_CALL_PER_TURN", raising=False)
    assert pre_tool_use_hooks_from_env() == []
    monkeypatch.setenv("LLM_ONE_CALL_PER_TURN", "1")
    assert pre_tool_use_hooks_from_env() == [one_call_per_turn]
    monkeypatch.delenv("LLM_GATE_TRIM_HISTORY", raising=False)
    assert trim_history_enabled() is False
    monkeypatch.setenv("LLM_GATE_TRIM_HISTORY", "1")
    assert trim_history_enabled() is True


# -- change 2: trim the held-back calls out of the model's history ----------


def test_trim_sends_first_call_and_answers_only_it():
    run, model, server = _fly(hooks=[one_call_per_turn], trim=True)
    assert server.sent == ["arm_drone"]
    assert model.trim_calls == 1
    # Only the call left in the history gets a result; the rest were cut out.
    assert [cid for cid, _ in model.results] == ["c1"]
    assert all(g.removed_from_history for g in run.gated)
    assert [g.tool for g in run.gated] == ["takeoff", "land", "disarm_drone"]
    assert run.untrimmed_replies == {1: {"role": "assistant", "tool_calls": ["(as sent)"]}}
    assert len(run.turns) == 2


def test_trim_does_nothing_without_the_gate():
    run, model, server = _fly(hooks=None, trim=True)
    assert model.trim_calls == 0
    assert server.sent == ["arm_drone", "takeoff", "land", "disarm_drone"]


def _bare(cls, messages):
    session = object.__new__(cls)  # skip network setup: only the history matters here
    session._messages = messages
    return session


def test_openai_shaped_history_keeps_only_first_call():
    reply = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "a", "function": {"name": "arm_drone"}}, {"function": {"name": "takeoff"}}],
    }
    session = _bare(OpenAICompatibleSession, [{"role": "user", "content": "go"}, reply])
    original = session.keep_first_tool_call_only()
    assert [c["function"]["name"] for c in session.messages[-1]["tool_calls"]] == ["arm_drone"]
    assert len(original["tool_calls"]) == 2  # the reply as sent is preserved
    assert session.keep_first_tool_call_only() is None  # nothing left to cut


def test_anthropic_shaped_history_keeps_text_and_first_call():
    reply = {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "plan"},
            {"type": "tool_use", "id": "a", "name": "arm_drone", "input": {}},
            {"type": "tool_use", "id": "b", "name": "takeoff", "input": {}},
        ],
    }
    session = _bare(AnthropicSession, [reply])
    original = session.keep_first_tool_call_only()
    assert [b.get("name", b["type"]) for b in session.messages[-1]["content"]] == ["text", "arm_drone"]
    assert len(original["content"]) == 3


# -- change 1: turn numbers in the log, and the transcript lists held-back calls


def test_log_lines_carry_turn_numbers():
    run, _, _ = _fly(hooks=[one_call_per_turn], trim=True)
    lines: list[str] = []
    for call in run.calls:
        _log_event(lines.append, "call", call)
    for gated in run.gated:
        _log_event(lines.append, "gated", gated)
    _log_event(lines.append, "turn", run.turns[-1])
    assert lines[0].strip().startswith("[turn 1] call arm_drone")
    assert "[turn 1] call takeoff() -> NOT EXECUTED (removed from history)" in lines[1]
    assert lines[-1].strip().startswith("[turn 2] model replied without tool calls")


def test_transcript_lists_held_back_calls():
    run, _, _ = _fly(hooks=[one_call_per_turn], trim=True)
    text = transcript_lines(run, [])
    assert "Calls the model requested that were NOT executed" in text
    assert "turn 1, call 2: `takeoff`" in text and "removed from the model's history" in text


def test_benchmark_prompt_unchanged_when_step_line_off():
    assert system_prompt() == SYSTEM_PROMPT
    assert STEP_PARAGRAPH not in SYSTEM_PROMPT
    with_step = system_prompt(step_by_step=True)
    assert STEP_PARAGRAPH in with_step
    assert with_step.replace(STEP_PARAGRAPH, "") == SYSTEM_PROMPT


@pytest.mark.parametrize("real", [False, True])
def test_step_line_sits_inside_how_to_work(real):
    text = system_prompt(real_aircraft=real, step_by_step=True)
    assert text.index("Leave the aircraft safe") < text.index("Work one step at a time") < text.index("How to finish")
