"""后台记忆整理（autoDream）。

满足时间门（≥24h）和会话门（≥5 sessions）后自动 fork 子 Agent，
扫描现有记忆，合并重复、删除过时、修正矛盾、维护索引。
空闲时自动整合碎片记忆，减少冗余，保持记忆库精简可靠。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from gcoder.tools.base import Tool, ToolResult
from gcoder.tools.write_file import WriteFile
from gcoder.tools.edit_file import EditFile

from gcoder.memory.auto_memory import ENTRYPOINT_NAME, MAX_ENTRYPOINT_LINES
from gcoder.memory.session import SessionManager

logger = logging.getLogger(__name__)

DEFAULT_MIN_HOURS = 24
DEFAULT_MIN_SESSIONS = 5
SCAN_THROTTLE_MS = 10 * 60 * 1000
LOCK_FILE = ".consolidate-lock"
GUARD_FILE = ".consolidate-guard"


class MemoryConsolidator:
    """管理后台记忆整理的状态和执行。"""

    def __init__(
        self,
        work_dir: str,
        *,
        min_hours: int = DEFAULT_MIN_HOURS,
        min_sessions: int = DEFAULT_MIN_SESSIONS,
    ) -> None:
        self._work_dir = work_dir
        self._mem_dir = os.path.join(work_dir, ".gcoder", "memory")
        self._user_mem_dir = os.path.join(Path.home(), ".gcoder", "memory")
        self._min_hours = min_hours
        self._min_sessions = min_sessions
        self._last_scan_at = 0
        self.notifications: list[str] = []

    async def maybe_run(
        self,
        client: Any,
        conversation: Any,
        protocol: str,
    ) -> None:
        """检查门控条件，满足则后台执行一次整理。"""
        if not os.path.isdir(self._mem_dir):
            return

        # 时间门
        last_at = _read_last_consolidated_at(self._mem_dir)
        hours_since = (time.time() * 1000 - last_at) / 3_600_000
        if hours_since < self._min_hours:
            return

        # 扫描节流
        now = int(time.time() * 1000)
        if now - self._last_scan_at < SCAN_THROTTLE_MS:
            return
        self._last_scan_at = now

        # 会话门
        session_ids = _list_sessions_since(self._work_dir, last_at)
        if len(session_ids) < self._min_sessions:
            return

        # 操作系统锁必须一直持有到后台任务结束。
        locks = acquire_memory_locks([self._mem_dir, self._user_mem_dir])
        if locks is None:
            return
        try:
            # 获取锁之前的门控结果可能已过期，持锁后重新检查。
            last_at = _read_last_consolidated_at(self._mem_dir)
            hours_since = (time.time() * 1000 - last_at) / 3_600_000
            session_ids = _list_sessions_since(self._work_dir, last_at)
            if hours_since < self._min_hours or len(session_ids) < self._min_sessions:
                for lock in reversed(locks):
                    lock.close()
                return
            asyncio.ensure_future(self._run(client, conversation, protocol, session_ids, locks))
        except BaseException:
            for lock in reversed(locks):
                lock.close()
            raise

    async def _run(
        self,
        client: Any,
        conversation: Any,
        protocol: str,
        session_ids: list[str],
        lock: Any,
    ) -> None:
        locks = lock if isinstance(lock, list) else [lock]
        try:
            before = _memory_snapshot([self._mem_dir, self._user_mem_dir])
            await self._do_consolidation(client, conversation, protocol, session_ids)
            _validate_indexes([self._mem_dir, self._user_mem_dir])
            after = _memory_snapshot([self._mem_dir, self._user_mem_dir])
            changes = [f"{'deleted' if path not in after else 'created' if path not in before else 'updated'}: {path}"
                       for path in sorted(before.keys() | after.keys()) if before.get(path) != after.get(path)]
            if changes:
                self.notifications.append("Memory consolidated: " + "; ".join(changes))
            # 仅成功后更新时间门；guard 文件始终保留，避免锁定不同 inode。
            Path(_lock_path(self._mem_dir)).write_text(str(os.getpid()))
        except Exception:
            logger.exception("[consolidation] failed")
        finally:
            for held_lock in reversed(locks):
                held_lock.close()

    async def _do_consolidation(
        self,
        client: Any,
        conversation: Any,
        protocol: str,
        session_ids: list[str],
    ) -> None:
        from gcoder.agent import Agent, ErrorEvent, LoopComplete, ToolResultEvent
        from gcoder.conversation import ConversationManager
        from gcoder.permissions.checker import PermissionChecker
        from gcoder.tools import ToolRegistry
        from gcoder.tools.edit_file import EditFile
        from gcoder.tools.glob import Glob
        from gcoder.tools.grep import Grep
        from gcoder.tools.read_file import ReadFile
        from gcoder.tools.write_file import WriteFile
        from gcoder.permissions.dangerous import DangerousCommandDetector
        from gcoder.permissions.modes import PermissionMode
        from gcoder.permissions.rules import RuleEngine
        from gcoder.permissions.sandbox import PathSandbox

        transcript_dir = os.path.join(self._work_dir, ".gcoder", "sessions")
        prompt = _build_consolidation_prompt(
            self._mem_dir, self._user_mem_dir, transcript_dir, session_ids
        )

        # 构建子 Agent 的工具注册表
        registry = ToolRegistry()
        for tool_cls in [ReadFile, Glob, Grep]:
            registry.register(tool_cls())
        allowed_dirs = [self._mem_dir, self._user_mem_dir]
        for tool in (RestrictedWrite(allowed_dirs), RestrictedEdit(allowed_dirs), DeleteMemory(allowed_dirs)):
            registry.register(tool)

        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(self._work_dir),
            rule_engine=RuleEngine(),
            mode=PermissionMode.BYPASS,
        )

        conv = ConversationManager()
        conv.add_user_message(prompt)

        sub_agent = Agent(
            client=client,
            registry=registry,
            permission_checker=checker,
            work_dir=self._work_dir,
            protocol=protocol,
            max_iterations=15,
        )

        completed = False
        failed = False
        async for event in sub_agent.run(conv):
            if isinstance(event, ErrorEvent):
                failed = True
            elif isinstance(event, ToolResultEvent) and event.is_error:
                failed = True
            elif isinstance(event, LoopComplete):
                completed = True
        if not completed or failed:
            raise RuntimeError("memory consolidation did not complete successfully")

        logger.debug("[consolidation] completed")


# ---------------------------------------------------------------------------
# 锁文件管理
# ---------------------------------------------------------------------------
"""
guard 文件用于操作系统互斥锁，保持文件存在以确保各进程锁定同一个文件。
.consolidate-lock 保留为上次成功整理的时间标记。
"""

def _lock_path(mem_dir: str) -> str:
    return os.path.join(mem_dir, LOCK_FILE)


def _read_last_consolidated_at(mem_dir: str) -> int:
    """返回上次整理时间戳（ms）。锁文件不存在返回 0。"""
    path = _lock_path(mem_dir)
    try:
        return int(os.stat(path).st_mtime * 1000)
    except FileNotFoundError:
        return 0


def _try_acquire_lock(mem_dir: str):
    """非阻塞地获取进程锁；返回打开的文件，关闭它即可释放锁。"""
    os.makedirs(mem_dir, exist_ok=True)
    lock = open(os.path.join(mem_dir, GUARD_FILE), "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            # Windows 按字节加锁。文件保留一个字节，所有进程锁定同一区间。
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                lock.close()
                return None
        else:
            import fcntl
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                return None
    except BaseException:
        lock.close()
        raise
    return lock


def acquire_memory_locks(directories: list[str]):
    """按固定顺序获取跨进程锁；不可用时释放已持有的锁。"""
    locks = []
    try:
        for directory in sorted({str(Path(d).resolve()) for d in directories if d}):
            lock = _try_acquire_lock(directory)
            if lock is None:
                for held in reversed(locks):
                    held.close()
                return None
            locks.append(lock)
        return locks
    except BaseException:
        for held in reversed(locks):
            held.close()
        raise


def _memory_path(path: str, directories: list[str]) -> Path:
    candidate = Path(path)
    resolved = candidate.resolve()
    if not any(resolved.parent == Path(d).resolve() for d in directories if d):
        raise ValueError("memory path outside allowed directories")
    if candidate.is_symlink() or resolved.suffix != ".md":
        raise ValueError("invalid memory file")
    return resolved


class RestrictedWrite(WriteFile):
    def __init__(self, directories):
        super().__init__()
        self.directories = directories

    async def execute(self, params):
        try:
            params.file_path = str(_memory_path(params.file_path, self.directories))
        except (ValueError, OSError) as exc:
            return ToolResult(output=str(exc), is_error=True)
        return await super().execute(params)


class RestrictedEdit(EditFile):
    def __init__(self, directories):
        super().__init__()
        self.directories = directories

    async def execute(self, params):
        try:
            params.file_path = str(_memory_path(params.file_path, self.directories))
        except (ValueError, OSError) as exc:
            return ToolResult(output=str(exc), is_error=True)
        return await super().execute(params)


class DeleteParams(BaseModel):
    file_path: str = Field(description="Memory file to delete")


class DeleteMemory(Tool):
    name = "DeleteMemory"
    description = "Delete a superseded memory file inside a memory directory. Never delete MEMORY.md."
    params_model = DeleteParams
    category = "write"

    def __init__(self, directories):
        self.directories = directories

    async def execute(self, params):
        try:
            path = _memory_path(params.file_path, self.directories)
            if path.name == ENTRYPOINT_NAME:
                raise ValueError("cannot delete memory index")
            path.unlink()
        except (ValueError, OSError) as exc:
            return ToolResult(output=str(exc), is_error=True)
        return ToolResult(output=f"Deleted {path}")


def _memory_snapshot(directories: list[str]) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for d in directories if d for p in Path(d).glob("*.md")
            if p.is_file() and not p.is_symlink()}


def _validate_indexes(directories: list[str]) -> None:
    import re
    for directory in directories:
        index = Path(directory) / ENTRYPOINT_NAME
        if not index.exists():
            continue
        if index.is_symlink():
            raise ValueError("symlinked memory index")
        raw = index.read_bytes()
        text = raw.decode("utf-8")
        if len(raw) > 25000 or len(text.splitlines()) > MAX_ENTRYPOINT_LINES:
            raise ValueError(f"memory index exceeds limits: {index}")
        for target in re.findall(r"\]\(([^)]+\.md)\)", text):
            path = _memory_path(str(index.parent / target), directories)
            if path.parent != index.parent.resolve() or not path.is_file():
                raise ValueError(f"invalid memory index reference: {target}")


# ---------------------------------------------------------------------------
# 会话列表
# ---------------------------------------------------------------------------


def _list_sessions_since(work_dir: str, since_ms: int) -> list[str]:
    """返回 since_ms 之后被修改过的会话 ID。"""
    mgr = SessionManager(work_dir)
    since_ts = since_ms / 1000
    # last_active 是 datetime，转成秒级 epoch 再与阈值比较
    return [
        s.id
        for s in mgr.list()
        if s.last_active.timestamp() > since_ts
    ]


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------


def _build_consolidation_prompt(
    mem_dir: str,
    user_mem_dir: str,
    transcript_dir: str,
    session_ids: list[str],
) -> str:
    lines = [
        "# Dream: Memory Consolidation",
        "",
        "You are performing a dream — a reflective pass over your memory files. "
        "Synthesize what you've learned recently into durable, well-organized "
        "memories so that future sessions can orient quickly.",
        "",
        f"Project memory directory: `{mem_dir}`",
        f"User memory directory: `{user_mem_dir}`",
        "The memory directory already exists — write to it directly.",
        "",
        f"Session transcripts: `{transcript_dir}` (large JSONL files — grep narrowly, don't read whole files)",
        "",
        "---",
        "",
        "## Phase 1 — Orient",
        "",
        "- Use Glob to list memory files in both directories",
        f"- Read `{ENTRYPOINT_NAME}` to understand the current index",
        "- Skim existing topic files so you improve them rather than creating duplicates",
        "",
        "## Phase 2 — Gather recent signal",
        "",
        "Look for new information worth persisting:",
        "",
        "1. **Existing memories that drifted** — facts that contradict something you see in the codebase now",
        "2. **Transcript search** — use Grep on the JSONL transcripts for narrow terms",
        "",
        "Don't exhaustively read transcripts. Look only for things you already suspect matter.",
        "",
        "## Phase 3 — Consolidate",
        "",
        "For each thing worth remembering, write or update a memory file. "
        "Each memory file uses YAML frontmatter with name, description, and metadata.type fields, "
        "followed by a Markdown body.",
        "",
        "Focus on:",
        "- Merging new signal into existing topic files rather than creating near-duplicates",
        '- Converting relative dates ("yesterday", "last week") to absolute dates',
        "- Deleting contradicted facts — if today's investigation disproves an old memory, fix it at the source",
        "",
        "## Phase 4 — Prune and index",
        "",
        f"Update `{ENTRYPOINT_NAME}` so it stays under {MAX_ENTRYPOINT_LINES} lines AND under ~25KB. "
        "It's an **index**, not a dump — each entry should be one line under ~150 characters: "
        "`- [Title](file.md) — one-line hook`. Never write memory content directly into it.",
        "",
        "- Remove pointers to memories that are now stale, wrong, or superseded",
        "- Demote verbose entries: if an index line is over ~200 chars, shorten the line, move the detail",
        "- Add pointers to newly important memories",
        "- Resolve contradictions — if two files disagree, fix the wrong one",
        "",
        "---",
        "",
        "Use ReadFile, Glob and Grep to inspect files. WriteFile, EditFile and DeleteMemory "
        "are limited to memory directories. Delete superseded files with DeleteMemory.",
        "",
    ]

    if session_ids:
        lines.append(f"Sessions since last consolidation ({len(session_ids)}):")
        for sid in session_ids:
            lines.append(f"- {sid}")

    lines.extend([
        "",
        "Return a brief summary of what you consolidated, updated, or pruned. "
        "If nothing changed (memories are already tight), say so.",
    ])

    return "\n".join(lines)
