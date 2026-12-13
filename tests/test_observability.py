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
    assert any(update.get('usage_details') == {'input': 2, 'output': 3} for update in models[0].updates)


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
