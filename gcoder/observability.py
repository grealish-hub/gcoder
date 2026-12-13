"""Optional Langfuse tracing for GCoder's execution paths."""
from __future__ import annotations

import time
import logging
import re
from contextvars import ContextVar
import os
from contextlib import contextmanager
from dataclasses import asdict
from functools import wraps

log = logging.getLogger(__name__)
_client = None
_session_id = ContextVar("gcoder_trace_session_id", default="")


def client():
    global _client
    if os.getenv('GCODER_LANGFUSE_ENABLED', '').lower() not in ('1', 'true', 'yes', 'on'):
        return None
    if _client is None:
        try:
            from langfuse import Langfuse
            if not all(os.getenv(k) for k in ('LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY', 'LANGFUSE_BASE_URL')):
                log.warning('Langfuse enabled but configuration is incomplete')
                return None
            _client = Langfuse()
        except Exception:
            log.exception('Langfuse initialization failed')
    return _client


@contextmanager
def observation(name, kind, **kwargs):
    lf = client()
    if lf is None:
        yield None
        return
    try:
        cm = lf.start_as_current_observation(name=name, as_type=kind, **kwargs)
        span = cm.__enter__()
    except Exception:
        log.exception('Could not start Langfuse observation')
        yield None
        return
    try:
        yield span
    except BaseException as exc:
        try:
            span.update(level='ERROR', status_message=type(exc).__name__)
        except Exception:
            log.exception('Could not update Langfuse observation')
        raise
    finally:
        try:
            cm.__exit__(None, None, None)
        except Exception:
            log.exception('Could not end Langfuse observation')


def update(span, **kwargs):
    if span is not None:
        try:
            span.update(**kwargs)
        except Exception:
            log.exception('Could not update Langfuse observation')


@contextmanager
def session_context(session_id):
    token = _session_id.set(session_id or '')
    cm = None
    try:
        if session_id and client() is not None:
            try:
                from langfuse import propagate_attributes
                cm = propagate_attributes(session_id=session_id)
                cm.__enter__()
            except Exception:
                cm = None
                log.exception('Could not propagate Langfuse session')
        yield
    finally:
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                log.exception('Could not close Langfuse session context')
        _session_id.reset(token)


def message_trace_context():
    context = current_trace_context()
    if context:
        session_id = _session_id.get()
        if session_id:
            context['session_id'] = session_id
    return context


def apply_message_trace(agent, messages):
    """Use the newest message's context for a batch; reject malformed IDs."""
    agent._langfuse_parent_context = None
    for message in reversed(messages):
        data = message.trace_context
        if not isinstance(data, dict):
            continue
        trace_id, parent_id = data.get('trace_id'), data.get('parent_span_id')
        if (isinstance(trace_id, str) and re.fullmatch(r'[0-9a-f]{32}', trace_id)
                and isinstance(parent_id, str) and re.fullmatch(r'[0-9a-f]{16}', parent_id)):
            agent._langfuse_parent_context = {'trace_id': trace_id, 'parent_span_id': parent_id}
            session = data.get('session_id')
            if isinstance(session, str) and session:
                agent.session_id = session
            return


@contextmanager
def isolated_worker_context():
    """Do not reuse the creator's stale OpenTelemetry context on later turns."""
    from opentelemetry import context
    token = context.attach(context.Context())
    try:
        yield
    finally:
        context.detach(token)


def current_trace_context():
    """Capture only public trace identifiers, never credentials."""
    lf = client()
    if lf is None:
        return None
    try:
        trace_id = lf.get_current_trace_id()
        parent_id = lf.get_current_observation_id()
        if trace_id and parent_id:
            return {'trace_id': trace_id, 'parent_span_id': parent_id}
    except Exception:
        log.exception('Could not capture Langfuse trace context')
    return None


def task_stream(fn):
    @wraps(fn)
    async def wrapped(self, conversation):
        if client() is None:
            async for event in fn(self, conversation):
                yield event
            return
        messages = conversation.get_messages()
        text = next((m.content for m in reversed(messages) if m.role == 'user'), '')
        try:
            with session_context(self.session_id), observation('gcoder.task', 'agent', input={'task': text}, metadata={'agent_id': self.agent_id, 'session_id': self.session_id}) as span:
                output = []
                try:
                    async for event in fn(self, conversation):
                        if type(event).__name__ == 'StreamText':
                            output.append(event.text)
                        elif type(event).__name__ == 'ErrorEvent':
                            update(span, level='ERROR', status_message=event.message)
                        yield event
                finally:
                    update(span, output={'text': ''.join(output)})
        finally:
            flush()
    return wrapped


def task_async(fn):
    @wraps(fn)
    async def wrapped(self, task, *args, **kwargs):
        trace_context = getattr(self, '_langfuse_parent_context', None)
        self._langfuse_parent_context = None
        context_args = {'trace_context': trace_context} if trace_context else {}
        try:
            with session_context(self.session_id), observation('gcoder.agent', 'agent', input={'task': task}, metadata={'agent_id': self.agent_id, 'session_id': self.session_id}, **context_args) as span:
                result = await fn(self, task, *args, **kwargs)
                update(span, output={'text': result})
                return result
        finally:
            flush()
    return wrapped



_tool_timings = ContextVar("gcoder_tool_timings", default=None)


@contextmanager
def tool_timing(span):
    """Keep each concurrent tool's summary isolated, including early exits."""
    timings = {"approval_required": False}
    token = _tool_timings.set(timings)
    started = time.monotonic()
    try:
        yield
    finally:
        total = time.monotonic() - started
        measured = sum(v for k, v in timings.items() if k.endswith("_seconds"))
        update(span, metadata={**timings, "elapsed_seconds": total,
                               "other_seconds": max(0.0, total - measured)})
        _tool_timings.reset(token)


@contextmanager
def tool_phase(name, *, enabled=True):
    """Record a sequential phase and add its duration to the enclosing tool."""
    if not enabled:
        yield None
        return
    timings = _tool_timings.get()
    key = {
        "permission.check": "permission_check_seconds",
        "permission.wait": "approval_wait_seconds",
        "tool.validate": "validation_seconds",
        "tool.execute": "execution_seconds",
        "hook.pre_tool_use": "pre_hook_seconds",
        "hook.post_tool_use": "post_hook_seconds",
    }[name]
    if timings is not None and name == "permission.wait":
        timings["approval_required"] = True
    started = time.monotonic()
    with observation(name, "span") as span:
        try:
            yield span
        finally:
            elapsed = time.monotonic() - started
            if timings is not None:
                timings[key] = timings.get(key, 0.0) + elapsed
            update(span, metadata={"elapsed_seconds": elapsed})


def record_permission(decision=None, response=None):
    timings = _tool_timings.get()
    fields = {}
    if decision is not None:
        fields["permission_decision"] = decision
        fields["approval_required"] = decision == "ask"
    if response is not None:
        fields["approval_result"] = getattr(response, "value", response)
    if timings is not None:
        timings.update(fields)


def tool_async(fn):
    @wraps(fn)
    async def wrapped(self, tc):
        with observation('tool.' + tc.tool_name, 'tool', input=tc.arguments, metadata={'tool_id': tc.tool_id}) as span, tool_timing(span):
            result = await fn(self, tc)
            value = getattr(result, 'result', result)
            update(span, output={'output': value.output, 'is_error': value.is_error}, **({'level': 'ERROR'} if value.is_error else {}))
            return result
    return wrapped


def tool_stream(fn):
    @wraps(fn)
    async def wrapped(self, tc):
        with observation('tool.' + tc.tool_name, 'tool', input=tc.arguments, metadata={'tool_id': tc.tool_id}) as span, tool_timing(span):
            async for item in fn(self, tc):
                if isinstance(item, tuple):
                    result, elapsed = item
                    update(span, output={'output': result.output, 'is_error': result.is_error}, metadata={'tool_id': tc.tool_id, 'elapsed_seconds': elapsed}, **({'level': 'ERROR'} if result.is_error else {}))
                yield item
    return wrapped


def model_stream(fn):
    @wraps(fn)
    async def wrapped(self, conversation, system='', tools=None):
        from gcoder.tools.base import TextDelta, ToolCallComplete, StreamEnd
        if client() is None:
            async for event in fn(self, conversation, system=system, tools=tools):
                yield event
            return
        inputs = {'system': system, 'messages': [asdict(m) for m in conversation.get_messages()], 'tools': tools}
        with observation('llm.request', 'generation', model=self.model, input=inputs, metadata={'protocol': type(self).__name__}) as span:
            text, calls = [], []
            try:
                async for event in fn(self, conversation, system=system, tools=tools):
                    if isinstance(event, TextDelta):
                        text.append(event.text)
                    elif isinstance(event, ToolCallComplete):
                        calls.append(asdict(event))
                    elif isinstance(event, StreamEnd):
                        # Keep cache hits separate so Langfuse can apply their
                        # lower per-token price. Cache creation is treated as
                        # regular input because the configured price table has
                        # no separate cache-write rate.
                        update(
                            span,
                            usage_details={
                                'input': event.input_tokens + event.cache_creation,
                                'input_cached_tokens': event.cache_read,
                                'output': event.output_tokens,
                            },
                            metadata={
                                'protocol': type(self).__name__,
                                'stop_reason': event.stop_reason,
                                'cache_read': event.cache_read,
                                'cache_creation': event.cache_creation,
                            },
                        )
                    yield event
            finally:
                update(span, output={'text': ''.join(text), 'tool_calls': calls})
    return wrapped


def flush():
    lf = client()
    if lf is not None:
        try:
            lf.flush()
        except Exception:
            log.exception('Could not flush Langfuse traces')
