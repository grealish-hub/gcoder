"""工具调度的实际并发、顺序和权限确认行为。"""
import asyncio

import pytest
from pydantic import BaseModel

from gcoder.agent import Agent, PermissionRequest, PermissionResponse, ToolResultEvent
from gcoder.client import LLMClient
from gcoder.conversation import ConversationManager
from gcoder.permissions import Decision, PermissionMode
from gcoder.tools import ToolRegistry
from gcoder.tools.base import Tool, ToolCallComplete, ToolResult, StreamEnd, TextDelta


class Params(BaseModel):
    label: str


class ScriptedClient(LLMClient):
    def __init__(self, calls):
        self.calls = calls
        self.round = 0

    async def stream(self, conversation, system="", tools=None):
        self.round += 1
        if self.round == 1:
            for label, name in self.calls:
                yield ToolCallComplete(label, name, {"label": label})
        else:
            yield TextDelta("done")
        yield StreamEnd("end_turn", input_tokens=1, output_tokens=1)


class ControlledTool(Tool):
    description = "Controlled test tool"
    params_model = Params

    def __init__(self, name, safe, log, rendezvous=None):
        self.name = name
        self.is_concurrency_safe = safe
        self.log = log
        self.rendezvous = rendezvous or {}

    async def execute(self, params):
        label = params.label
        self.log.append(f"start {label}")
        if label in self.rendezvous:
            own, other = self.rendezvous[label]
            own.set()
            await asyncio.wait_for(other.wait(), timeout=2)
        self.log.append(f"end {label}")
        return ToolResult(output=label)


def setup_agent(calls, log, rendezvous=None, checker=None):
    registry = ToolRegistry()
    registry.register(ControlledTool("Safe", True, log, rendezvous))
    registry.register(ControlledTool("Unsafe", False, log, rendezvous))
    return Agent(ScriptedClient(calls), registry, "anthropic", permission_checker=checker)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interactive", "noninteractive"])
async def test_parallel_batches_and_exclusive_unsafe_tool(mode):
    log = []
    a, b, d, e = (asyncio.Event() for _ in range(4))
    rendezvous = {"A": (a, b), "B": (b, a), "D": (d, e), "E": (e, d)}
    calls = [("A", "Safe"), ("B", "Safe"), ("C", "Unsafe"),
             ("D", "Safe"), ("E", "Safe")]
    agent = setup_agent(calls, log, rendezvous)
    conversation = ConversationManager()
    if mode == "interactive":
        conversation.add_user_message("run")
        results = []
        async for event in agent.run(conversation):
            if isinstance(event, ToolResultEvent):
                results.append(event)
        assert [r.tool_id for r in results] == list("ABCDE")
        assert all(not r.is_error for r in results)
    else:
        await agent.run_to_completion("run", conversation)

    assert set(log[:2]) == {"start A", "start B"}
    assert set(log[2:4]) == {"end A", "end B"}
    assert log[4:6] == ["start C", "end C"]
    assert set(log[6:8]) == {"start D", "start E"}
    assert set(log[8:10]) == {"end D", "end E"}
    messages = conversation.get_messages()
    results = next(m.tool_results for m in messages if m.tool_results)
    assert [r.tool_use_id for r in results] == list("ABCDE")
    assert all(not r.is_error for r in results)


class AskForB:
    mode = PermissionMode.DEFAULT

    def check(self, tool, arguments):
        return Decision("ask" if arguments["label"] == "B" else "allow", "test")


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [PermissionResponse.ALLOW, PermissionResponse.DENY])
async def test_permission_request_is_ordered_barrier(answer):
    log = []
    agent = setup_agent([("A", "Safe"), ("B", "Safe"), ("C", "Safe")], log, checker=AskForB())
    conversation = ConversationManager()
    conversation.add_user_message("run")
    results = []
    async for event in agent.run(conversation):
        if isinstance(event, PermissionRequest):
            assert log == ["start A", "end A"]
            log.append("permission B")
            event.future.set_result(answer)
        elif isinstance(event, ToolResultEvent):
            results.append(event)
    expected = ["start A", "end A", "permission B"]
    if answer == PermissionResponse.ALLOW:
        expected += ["start B", "end B"]
    expected += ["start C", "end C"]
    assert log == expected
    assert [r.tool_id for r in results] == list("ABC")
    assert results[1].is_error == (answer == PermissionResponse.DENY)
