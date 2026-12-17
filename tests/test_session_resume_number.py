"""Numbered session selection must survive rebuilding the command context."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from datetime import datetime, timedelta, timezone

import pytest

from gcoder.app import GCoderApp
from gcoder.commands.handlers.session import handle_session
from gcoder.conversation import Message
from gcoder.memory.session import SessionManager


def make_app(tmp_path):
    messages = []
    app = SimpleNamespace(
        _resume_candidates=[], agent=None, conversation=None, session=None,
        session_manager=SessionManager(str(tmp_path)), memory_manager=None,
        command_registry=None, skill_loader=None, skill_executor=None,
        _clear_chat=lambda: None, _render_restored_messages=AsyncMock(),
        add_system_message=messages.append,
    )
    app._set_session = lambda session: setattr(app, "session", session)
    app._set_conversation = lambda conversation: setattr(app, "conversation", conversation)
    return app, messages


def context(app, args):
    return GCoderApp._build_command_context(app, args)


@pytest.mark.asyncio
async def test_resume_three_uses_displayed_order_across_commands(tmp_path):
    app, output = make_app(tmp_path)
    for i in range(4):
        session = app.session_manager.create()
        session.append(Message(role="user", content=f"saved message {i}"))
        session.close()

    listing = context(app, "resume")
    await handle_session(listing)
    expected = app._resume_candidates[2]
    # Later creation changes the current sort order, but displayed numbering stays fixed.
    later = app.session_manager.create()
    later.close()
    resumed = context(app, "resume 3")
    assert resumed.config is not listing.config
    await handle_session(resumed)
    try:
        assert app.session.session_id == expected
        assert app.conversation.history[0].content.startswith("saved message")
        app._render_restored_messages.assert_awaited_once()
        assert "会话已恢复" in output[-1]
    finally:
        if app.session:
            app.session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["0", "4"])
async def test_invalid_number_does_not_restore_session(tmp_path, number):
    app, output = make_app(tmp_path)
    session = app.session_manager.create()
    session.close()
    await handle_session(context(app, "resume"))
    await handle_session(context(app, f"resume {number}"))
    assert "序号超出范围" in output[-1]
    assert app.session is None


@pytest.mark.asyncio
async def test_number_requires_list_and_full_id_still_works(tmp_path):
    app, output = make_app(tmp_path)
    session = app.session_manager.create()
    session_id = session.session_id
    session.close()
    await handle_session(context(app, "resume 3"))
    assert "请先使用 /session resume" in output[-1]
    await handle_session(context(app, f"resume {session_id}"))
    try:
        assert app.session.session_id == session_id
    finally:
        if app.session:
            app.session.close()


@pytest.mark.asyncio
async def test_empty_list_clears_previous_candidates(tmp_path):
    app, output = make_app(tmp_path)
    app._resume_candidates.append("deleted-session")
    await handle_session(context(app, "resume"))
    assert not app._resume_candidates
    assert "没有已保存" in output[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("age,expected", [
    (timedelta(hours=23), False),
    (timedelta(hours=24), False),
    (timedelta(hours=24, microseconds=1), True),
])
async def test_resume_time_gap_reminder(tmp_path, monkeypatch, age, expected):
    from gcoder.commands.handlers import session as session_handler

    now = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(session_handler, "datetime", FixedDatetime)
    app, _ = make_app(tmp_path)
    session = app.session_manager.create()
    session.append(Message(role="user", content="saved message"))
    session.meta.last_active = now - age
    session.meta.save(app.session_manager._sessions_dir / f"{session.session_id}.meta")
    session_id = session.session_id
    session.close()
    jsonl = app.session_manager._sessions_dir / f"{session_id}.jsonl"
    original = jsonl.read_text(encoding="utf-8")

    try:
        for _ in range(2):
            await handle_session(context(app, f"resume {session_id}"))
            history = app.conversation.history
            assert history[0].content == "saved message"
            assert len(history) == (2 if expected else 1)
            if expected:
                assert (now - age).isoformat() in history[-1].content
                assert "重新读取相关文件" in history[-1].content
                assert "<system-reminder>" in history[-1].content
            assert len(app._render_restored_messages.await_args.args[0]) == 1
            assert jsonl.read_text(encoding="utf-8") == original
    finally:
        if app.session:
            app.session.close()


@pytest.mark.asyncio
async def test_resume_time_gap_accepts_naive_timestamp(tmp_path, monkeypatch):
    from gcoder.commands.handlers import session as session_handler

    now = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(session_handler, "datetime", FixedDatetime)
    app, _ = make_app(tmp_path)
    session = app.session_manager.create()
    session.meta.last_active = (now - timedelta(days=2)).replace(tzinfo=None)
    session.meta.save(app.session_manager._sessions_dir / f"{session.session_id}.meta")
    session_id = session.session_id
    session.close()
    try:
        await handle_session(context(app, f"resume {session_id}"))
        assert "2025-12-31T12:00:00+00:00" in app.conversation.history[-1].content
    finally:
        if app.session:
            app.session.close()
