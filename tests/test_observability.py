import pytest

from gcoder import observability
from gcoder.agent import Agent, ToolResultEvent
from gcoder.conversation import ConversationManager
from gcoder.tools import create_default_registry
from gcoder.tools.base import StreamEnd, TextDelta, ToolCallComplete


class Span:
    def __init__(self, name, parent, kwargs):
        self.name, self.parent, self.kwargs = name, parent, kwargs
        self.updates = []

    def update(self, **kwargs):
        self.updates.append(kwargs)


class Context:
    def __init__(self, recorder, name, kwargs):
        self.recorder, self.name, self.kwargs = recorder, name, kwargs

    def __enter__(self):
        self.span = Span(self.name, self.recorder.active, self.kwargs)
        self.recorder.spans.append(self.span)
        self.recorder.active = self.span
        return self.span

    def __exit__(self, *args):
        self.recorder.active = self.span.parent


class Recorder:
    def __init__(self):
        self.spans, self.active = [], None

    def start_as_current_observation(self, *, name, **kwargs):
        return Context(self, name, kwargs)

    def flush(self):
        pass


class FakeModel:
    model = 'synthetic'

    def __init__(self):
        self.calls = 0

    @observability.model_stream
    async def stream(self, conversation, system='', tools=None):
        self.calls += 1
        if self.calls == 1:
            yield ToolCallComplete('id-1', 'ReadFile', {'file_path': '/nonexistent/gcoder-fixture'})
        else:
            yield TextDelta('done')
        yield StreamEnd('end_turn', input_tokens=2, output_tokens=3)


@pytest.mark.asyncio
async def test_trace_records_model_tool_error_and_parent(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(observability, 'client', lambda: recorder)
    agent = Agent(FakeModel(), create_default_registry(), 'anthropic')
    conversation = ConversationManager()
    conversation.add_user_message('read missing file')
    events = [event async for event in agent.run(conversation)]
    assert any(isinstance(event, ToolResultEvent) and event.is_error for event in events)
    root = next(span for span in recorder.spans if span.name == 'gcoder.task')
    models = [span for span in recorder.spans if span.name == 'llm.request']
    tool = next(span for span in recorder.spans if span.name == 'tool.ReadFile')
    assert len(models) == 2
    assert all(span.parent is root for span in models + [tool])
    assert any(update.get('level') == 'ERROR' for update in tool.updates)
    assert any(update.get('usage_details') == {'input': 2, 'input_cached_tokens': 0, 'output': 3} for update in models[0].updates)


def test_teammate_command_carries_trace_without_secrets(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from gcoder.tools.agent_tool import AgentTool
    from gcoder.teams.models import BackendType
    import gcoder.teams.spawn_tmux as spawn_tmux

    config_dir = tmp_path / '.gcoder'
    config_dir.mkdir()
    (config_dir / 'langfuse.env').write_text("LANGFUSE_SECRET_KEY='secret-value'\n")
    parent = SimpleNamespace(work_dir=str(tmp_path), session_id='session-123')
    commands = []
    manager = SimpleNamespace(
        get_mailbox=lambda name: None,
        register_pane_id=lambda agent_id, pane: None,
    )
    agent_tool = object.__new__(AgentTool)
    agent_tool._parent_agent = parent
    agent_tool._team_manager = manager
    monkeypatch.setattr(observability, 'current_trace_context', lambda: {
        'trace_id': 'a' * 32, 'parent_span_id': 'b' * 16,
    })
    monkeypatch.setattr(spawn_tmux, 'spawn_tmux_teammate', lambda **kwargs: (
        commands.append(kwargs['cli_command']) or SimpleNamespace(pane_id='pane')
    ))
    result = agent_tool._spawn_pane_teammate(
        SimpleNamespace(prompt=''), SimpleNamespace(name='team'), None,
        BackendType.TMUX, SimpleNamespace(path=str(tmp_path)), 'agent-id', 'worker',
    )
    assert not result.is_error
    assert 'GCODER_LANGFUSE_TRACE_ID=' + 'a' * 32 in commands[0]
    assert 'GCODER_LANGFUSE_PARENT_SPAN_ID=' + 'b' * 16 in commands[0]
    assert 'GCODER_LANGFUSE_SESSION_ID=session-123' in commands[0]
    assert 'secret-value' not in commands[0]


def test_mailbox_context_round_trip_and_latest_valid(tmp_path):
    from types import SimpleNamespace
    from gcoder.teams.mailbox import Mailbox, create_message
    from gcoder.observability import apply_message_trace

    mailbox = Mailbox(tmp_path)
    first = {'trace_id': 'a' * 32, 'parent_span_id': 'b' * 16, 'session_id': 'first'}
    second = {'trace_id': 'c' * 32, 'parent_span_id': 'd' * 16, 'session_id': 'second'}
    mailbox.write('worker', create_message('lead', 'one', trace_context=first))
    mailbox.write('worker', create_message('lead', 'two', trace_context=second))
    mailbox.write('worker', create_message('lead', 'bad', trace_context={'trace_id': 'invalid'}))
    messages = mailbox.consume('worker')
    assert messages[0].trace_context == first
    agent = SimpleNamespace(session_id='')
    apply_message_trace(agent, messages)
    assert agent._langfuse_parent_context == {'trace_id': 'c' * 32, 'parent_span_id': 'd' * 16}
    assert agent.session_id == 'second'
    apply_message_trace(agent, [create_message('lead', 'without context')])
    assert agent._langfuse_parent_context is None


@pytest.mark.asyncio
async def test_followup_message_carries_new_context(tmp_path):
    import asyncio
    from gcoder.teams.mailbox import Mailbox, create_message
    from gcoder.teams.spawn_inprocess import spawn_inprocess_teammate

    class Worker:
        agent_id = 'worker'
        session_id = ''
        plan_mode = False
        def __init__(self):
            self.calls = []
        async def run_to_completion(self, task, conversation, event_callback=None):
            self.calls.append((task, self._langfuse_parent_context, self.session_id))
            self._langfuse_parent_context = None
            return 'done'

    worker = Worker()
    mailbox = Mailbox(tmp_path)
    handle = spawn_inprocess_teammate(worker, 'initial', 'worker', mailbox=mailbox)
    try:
        async with asyncio.timeout(5):
            while not mailbox.read('lead'):
                await asyncio.sleep(.02)
            context = {'trace_id': 'e' * 32, 'parent_span_id': 'f' * 16, 'session_id': 'later'}
            mailbox.write('worker', create_message('lead', 'follow-up', trace_context=context))
            while len(worker.calls) < 2:
                await asyncio.sleep(.02)
        assert worker.calls[1][1] == {'trace_id': 'e' * 32, 'parent_span_id': 'f' * 16}
        assert worker.calls[1][2] == 'later'
    finally:
        handle.cancel()
        try:
            await handle.task
        except asyncio.CancelledError:
            pass


def test_pane_initial_message_uses_member_id(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from gcoder.teams.mailbox import Mailbox
    from gcoder.tools.agent_tool import AgentTool
    from gcoder.teams.models import BackendType
    import gcoder.teams.spawn_tmux as spawn_tmux

    mailbox = Mailbox(tmp_path / 'inboxes')
    manager = SimpleNamespace(
        get_mailbox=lambda team: mailbox,
        register_pane_id=lambda agent_id, pane: None,
    )
    tool = object.__new__(AgentTool)
    tool._parent_agent = SimpleNamespace(work_dir=str(tmp_path), session_id='')
    tool._team_manager = manager
    monkeypatch.setattr(observability, 'current_trace_context', lambda: None)
    monkeypatch.setattr(observability, 'message_trace_context', lambda: None)
    monkeypatch.setattr(spawn_tmux, 'spawn_tmux_teammate', lambda **kwargs: SimpleNamespace(pane_id='pane'))
    result = tool._spawn_pane_teammate(
        SimpleNamespace(prompt='first task'), SimpleNamespace(name='team'), None,
        BackendType.TMUX, SimpleNamespace(path=str(tmp_path)), 'worker-id', 'worker-name',
    )
    assert not result.is_error
    assert [message.text for message in mailbox.consume('worker-id')] == ['first task']
    assert not mailbox.consume('worker-name')


@pytest.mark.asyncio
async def test_worker_reads_id_inbox_with_display_name(tmp_path):
    import asyncio
    from gcoder.teams.mailbox import Mailbox, create_message
    from gcoder.teams.spawn_inprocess import spawn_inprocess_teammate

    class Worker:
        agent_id = 'worker-id'
        session_id = ''
        plan_mode = False
        def __init__(self):
            self.calls = []
        async def run_to_completion(self, task, conversation, event_callback=None):
            self.calls.append(task)
            return 'done'

    mailbox = Mailbox(tmp_path)
    agent = Worker()
    handle = spawn_inprocess_teammate(agent, 'initial', 'worker-name', mailbox=mailbox, inbox_key='worker-id')
    try:
        async with asyncio.timeout(5):
            while not mailbox.read('lead'):
                await asyncio.sleep(.02)
            mailbox.write('worker-id', create_message('lead', 'follow-up'))
            while len(agent.calls) < 2:
                await asyncio.sleep(.02)
        assert 'follow-up' in agent.calls[1]
    finally:
        handle.cancel()
        try:
            await handle.task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["allow", "deny"])
async def test_approval_phase_includes_yield_wait(monkeypatch, answer):
    import asyncio
    import time
    from gcoder.agent import PermissionRequest, PermissionResponse
    from gcoder.permissions import Decision, PermissionMode

    class Checker:
        mode = PermissionMode.DEFAULT

        def check(self, *args):
            return Decision("ask", "test")

    recorder = Recorder()
    monkeypatch.setattr(observability, "client", lambda: recorder)
    agent = Agent(FakeModel(), create_default_registry(), "anthropic",
                  permission_checker=Checker())
    tc = ToolCallComplete("test", "Bash", {"command": "printf trace-test"})
    started = time.monotonic()
    async for event in agent._execute_tool(tc):
        if isinstance(event, PermissionRequest):
            await asyncio.sleep(0.06)
            event.future.set_result(PermissionResponse.ALLOW if answer == "allow"
                                    else PermissionResponse.DENY)
    tool = recorder.spans[0]
    children = [s for s in recorder.spans if s.parent is tool]
    assert any(s.name == "permission.wait" for s in children)
    summary = tool.updates[-1]["metadata"]
    assert summary["approval_required"] is True
    assert summary["approval_wait_seconds"] >= 0.05
    assert summary["elapsed_seconds"] <= time.monotonic() - started
    assert summary["approval_result"] == answer
    assert any(s.name == "tool.execute" for s in children) == (answer == "allow")
    if answer == "allow":
        execution = next(s for s in children if s.name == "tool.execute")
        assert not any(u.get("level") == "ERROR" for u in execution.updates)
    assert observability._tool_timings.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["_execute_single_tool_direct", "_execute_tool_noninteractive"])
async def test_execution_error_phase_and_summary(monkeypatch, method):
    recorder = Recorder()
    monkeypatch.setattr(observability, "client", lambda: recorder)
    agent = Agent(FakeModel(), create_default_registry(), "anthropic")
    await getattr(agent, method)(ToolCallComplete("id", "ReadFile", {"file_path": "/nonexistent/test"}))
    tool = recorder.spans[0]
    execution = next(s for s in recorder.spans if s.name == "tool.execute")
    assert execution.parent is tool
    assert any(u.get("level") == "ERROR" for u in execution.updates)
    assert tool.updates[-1]["metadata"]["execution_seconds"] >= 0
    assert not any(s.name.startswith("hook.") for s in recorder.spans)


@pytest.mark.asyncio
async def test_phase_summaries_are_isolated_between_concurrent_tools(monkeypatch):
    import asyncio

    # The timing state uses ContextVar, so overlapping tasks cannot share a dict.
    monkeypatch.setattr(observability, "client", lambda: None)

    @observability.tool_async
    async def run(self, tc):
        with observability.tool_phase("tool.execute"):
            observability.record_permission(response=tc.tool_id)
            await asyncio.sleep(0.01)
            assert observability._tool_timings.get()["approval_result"] == tc.tool_id
        return type("Result", (), {"output": "", "is_error": False})()

    await asyncio.gather(*(run(None, ToolCallComplete(str(i), "Test", {})) for i in range(4)))
    assert observability._tool_timings.get() is None


@pytest.mark.asyncio
async def test_cancelled_approval_closes_phase_and_restores_context(monkeypatch):
    import asyncio
    from gcoder.agent import PermissionRequest
    from gcoder.permissions import Decision, PermissionMode

    class Checker:
        mode = PermissionMode.DEFAULT

        def check(self, *args):
            return Decision("ask", "test")

    recorder = Recorder()
    monkeypatch.setattr(observability, "client", lambda: recorder)
    agent = Agent(FakeModel(), create_default_registry(), "anthropic", permission_checker=Checker())

    async def consume():
        async for item in agent._execute_tool(ToolCallComplete("id", "Bash", {"command": "true"})):
            if isinstance(item, PermissionRequest):
                item.future.cancel()

    with pytest.raises(asyncio.CancelledError):
        await consume()
    assert recorder.active is None
    assert observability._tool_timings.get() is None
    assert any(u.get("metadata", {}).get("approval_wait_seconds", -1) >= 0
               for u in recorder.spans[0].updates)
