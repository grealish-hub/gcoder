import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gcoder.conversation import ConversationManager
from gcoder.memory.auto_memory import MemoryManager
from gcoder.memory.consolidation import (
    DeleteMemory, DeleteParams, MemoryConsolidator, RestrictedWrite,
    _try_acquire_lock, _validate_indexes,
)
from gcoder.tools.base import TextDelta
from gcoder.tools.write_file import Params as WriteParams


class Client:
    def __init__(self, results):
        self.results = iter(results)
        self.prompts = []

    async def stream(self, conv, **kwargs):
        self.prompts.append(conv.history[0].content)
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        yield TextDelta(json.dumps(result))


@pytest.fixture
def manager(tmp_path):
    mgr = MemoryManager(str(tmp_path / 'project'))
    mgr._user_mem_dir = str(tmp_path / 'user')
    mgr._mem_dir = str(tmp_path / 'project' / 'memory')
    return mgr


def action(operation, body='content'):
    return {'action': operation, 'scope': 'project', 'filename': 'topic.md',
            'type': 'project', 'description': 'description', 'body': body}


@pytest.mark.asyncio
async def test_extraction_create_update_delete_and_retry(manager):
    conv = ConversationManager()
    conv.add_user_message('first')
    client = Client([{'actions': [action('create')]}, ValueError('offline'),
                     {'actions': [action('update', 'new body')]},
                     {'actions': [action('delete')]}])
    await manager.extract(client, conv, 'anthropic')
    path = Path(manager._mem_dir) / 'topic.md'
    index = path.parent / 'MEMORY.md'
    assert path.exists() and 'topic.md' in index.read_text()
    conv.add_user_message('second')
    await manager.extract(client, conv, 'anthropic')
    await manager.extract(client, conv, 'anthropic')
    assert '[user]: second' in client.prompts[-1]
    assert 'content' in client.prompts[-1] and 'topic.md' in client.prompts[-1]
    assert 'new body' in path.read_text()
    conv.add_user_message('third')
    await manager.extract(client, conv, 'anthropic')
    assert not path.exists() and 'topic.md' not in index.read_text()
    assert len(manager.notifications) == 3


@pytest.mark.asyncio
async def test_extraction_snapshots_and_new_conversation(manager):
    conv = ConversationManager()
    conv.add_user_message('first')
    started, release = asyncio.Event(), asyncio.Event()

    class WaitingClient(Client):
        async def stream(self, conv, **kwargs):
            self.prompts.append(conv.history[0].content)
            started.set()
            await release.wait()
            yield TextDelta('{"actions": []}')

    client = WaitingClient([])
    task = asyncio.create_task(manager.extract(client, conv, 'anthropic'))
    await started.wait()
    conv.add_user_message('second')
    release.set()
    await task
    await manager.extract(client, conv, 'anthropic')
    assert '[user]: second' in client.prompts[-1]
    other = ConversationManager()
    other.add_user_message('different conversation')
    await manager.extract(client, other, 'anthropic')
    assert 'different conversation' in client.prompts[-1]
    other.replace_history([])
    other.add_user_message('after compact')
    await manager.extract(client, other, 'anthropic')
    assert 'after compact' in client.prompts[-1]


@pytest.mark.asyncio
async def test_extraction_rejects_invalid_target_and_retries(manager):
    conv = ConversationManager()
    conv.add_user_message('remember')
    invalid = action('create')
    invalid['filename'] = '../escape.md'
    client = Client([{'actions': [invalid]}, {'actions': [action('create')]}])
    await manager.extract(client, conv, 'anthropic')
    assert not manager.notifications
    await manager.extract(client, conv, 'anthropic')
    assert (Path(manager._mem_dir) / 'topic.md').exists()


@pytest.mark.asyncio
async def test_governance_tools_reject_outside_and_symlink(tmp_path):
    memory = tmp_path / 'memory'
    memory.mkdir()
    outside = tmp_path / 'outside.md'
    outside.write_text('safe')
    (memory / 'link.md').symlink_to(outside)
    write = RestrictedWrite([str(memory)])
    for target in [outside, memory / 'link.md', memory / '..' / 'outside.md']:
        result = await write.execute(WriteParams(file_path=str(target), content='changed'))
        assert result.is_error
    assert outside.read_text() == 'safe'
    result = await write.execute(WriteParams(file_path=str(memory / 'ok.md'), content='ok'))
    assert not result.is_error
    result = await DeleteMemory([str(memory)]).execute(DeleteParams(file_path=str(memory / 'ok.md')))
    assert not result.is_error


def test_validate_index(tmp_path):
    (tmp_path / 'MEMORY.md').write_text('- [x](missing.md)\n')
    with pytest.raises(ValueError):
        _validate_indexes([str(tmp_path)])
    (tmp_path / 'missing.md').write_text('memory')
    _validate_indexes([str(tmp_path)])
    (tmp_path / 'MEMORY.md').write_text('x\n' * 201)
    with pytest.raises(ValueError):
        _validate_indexes([str(tmp_path)])


@pytest.mark.asyncio
async def test_governance_failure_does_not_mark_success(tmp_path):
    mgr = MemoryConsolidator(str(tmp_path))
    mgr._user_mem_dir = str(tmp_path / 'user')
    Path(mgr._mem_dir).mkdir(parents=True)
    async def invalid(*args):
        (Path(mgr._mem_dir) / 'MEMORY.md').write_text('- [x](missing.md)\n')
    mgr._do_consolidation = invalid
    lock = _try_acquire_lock(mgr._mem_dir)
    await mgr._run(None, None, '', [], lock)
    assert not (Path(mgr._mem_dir) / '.consolidate-lock').exists()
    assert not mgr.notifications


@pytest.mark.asyncio
async def test_memory_locks_block_extraction_and_preserve_pending(manager):
    from gcoder.memory.consolidation import acquire_memory_locks
    lock = acquire_memory_locks([manager._mem_dir, manager._user_mem_dir])
    conv = ConversationManager()
    conv.add_user_message('remember this')
    client = Client([{'actions': [action('create')]}])
    try:
        await manager.extract(client, conv, 'anthropic')
        assert not client.prompts
    finally:
        for held in lock:
            held.close()
    await manager.extract(client, conv, 'anthropic')
    assert (Path(manager._mem_dir) / 'topic.md').exists()


@pytest.mark.asyncio
async def test_governance_error_event_does_not_count_as_success(tmp_path, monkeypatch):
    from gcoder.agent import Agent, ErrorEvent
    mgr = MemoryConsolidator(str(tmp_path))
    mgr._user_mem_dir = str(tmp_path / 'user')
    Path(mgr._mem_dir).mkdir(parents=True)

    async def failed_run(self, conv):
        yield ErrorEvent(message='maximum iterations')

    monkeypatch.setattr(Agent, 'run', failed_run)
    lock = _try_acquire_lock(mgr._mem_dir)
    await mgr._run(None, None, 'anthropic', [], lock)
    assert not (Path(mgr._mem_dir) / '.consolidate-lock').exists()
    assert not mgr.notifications


@pytest.mark.asyncio
async def test_governance_success_notifies_changes(tmp_path):
    mgr = MemoryConsolidator(str(tmp_path))
    mgr._user_mem_dir = str(tmp_path / 'user')
    Path(mgr._mem_dir).mkdir(parents=True)
    async def change(*args):
        (Path(mgr._mem_dir) / 'topic.md').write_text('updated')
    mgr._do_consolidation = change
    lock = _try_acquire_lock(mgr._mem_dir)
    await mgr._run(None, None, '', [], lock)
    assert (Path(mgr._mem_dir) / '.consolidate-lock').exists()
    assert 'created:' in mgr.notifications[0] and 'topic.md' in mgr.notifications[0]


@pytest.mark.asyncio
async def test_extraction_rolls_back_on_index_write_failure(manager, monkeypatch):
    conv = ConversationManager()
    conv.add_user_message('remember')
    client = Client([{'actions': [action('create')]}, {'actions': [action('create')]}])
    original = Path.write_text
    failed = False

    def flaky_write(path, *args, **kwargs):
        nonlocal failed
        if path.name == 'MEMORY.md' and not failed:
            failed = True
            raise OSError('write failed')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'write_text', flaky_write)
    await manager.extract(client, conv, 'anthropic')
    assert not (Path(manager._mem_dir) / 'topic.md').exists()
    assert not manager.notifications
    await manager.extract(client, conv, 'anthropic')
    assert (Path(manager._mem_dir) / 'topic.md').exists()


@pytest.mark.asyncio
async def test_governance_checks_gate_and_throttle(tmp_path, monkeypatch):
    from gcoder.memory import consolidation
    mgr = MemoryConsolidator(str(tmp_path))
    mgr._user_mem_dir = str(tmp_path / 'user')
    calls = []
    monkeypatch.setattr(consolidation.time, 'time', lambda: 1000000.0)
    monkeypatch.setattr(consolidation, '_list_sessions_since',
                        lambda *args: calls.append(args) or ['one'])
    await mgr.maybe_run(None, None, '')
    assert not calls  # 项目记忆目录不存在
    Path(mgr._mem_dir).mkdir(parents=True)
    (Path(mgr._mem_dir) / '.consolidate-lock').write_text('last success')
    import os
    os.utime(Path(mgr._mem_dir) / '.consolidate-lock', (1000000, 1000000))
    await mgr.maybe_run(None, None, '')
    assert not calls  # 未到 24 小时
    os.utime(Path(mgr._mem_dir) / '.consolidate-lock', (900000, 900000))
    await mgr.maybe_run(None, None, '')
    assert len(calls) == 1  # 不足五个会话
    await mgr.maybe_run(None, None, '')
    assert len(calls) == 1  # 十分钟扫描节流
