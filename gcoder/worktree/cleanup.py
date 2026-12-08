from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from gcoder.worktree.changes import has_unpushed_commits, has_worktree_changes
from gcoder.worktree.manager import WorktreeManager

log = logging.getLogger(__name__)

EPHEMERAL_PATTERNS = [
    re.compile(r"^agent-a[0-9a-f]{7}$"),
    re.compile(r"^wf_[0-9a-f]{8}-[0-9a-f]{3}-\d+$"),
    re.compile(r"^wf-\d+$"),
    re.compile(r"^bridge-[A-Za-z0-9_]+(-[A-Za-z0-9_]+)*$"),
    re.compile(r"^job-[a-zA-Z0-9._-]{1,55}-[0-9a-f]{8}$"),
]


def _is_ephemeral(name: str) -> bool:
    return any(p.match(name) for p in EPHEMERAL_PATTERNS)


async def cleanup_stale_worktrees(manager: WorktreeManager, cutoff_hours: int) -> int:
    """清理超过指定闲置时间、且不存在未保存工作的临时 Worktree。

    跳过当前会话使用的 Worktree,以及存在未提交修改或
    未推送提交的 Worktree, 避免清理仍在使用或包含重要数据的目录。

    Args:
        manager: 管理 Git Worktree 的实例。
        cutoff_hours: 闲置时间阈值（小时）。

    Returns:
        本次计入清理数量的 Worktree 个数。
    """
    cutoff = datetime.now() - timedelta(hours=cutoff_hours)
    removed = 0
    worktree_dir = Path(manager.worktree_dir)

    if not worktree_dir.exists():
        return 0

    for entry in worktree_dir.iterdir():
        if not entry.is_dir():
            continue
        name = entry.name

        if not _is_ephemeral(name):
            continue

        # 避免清理当前会话仍在使用的 Worktree
        if manager.current_session and manager.current_session.worktree_name == name:
            continue

        try:
            mtime = datetime.fromtimestamp(entry.stat().st_mtime)
            if mtime > cutoff:
                continue
        except OSError:
            continue

        head_sha = WorktreeManager.read_worktree_head_sha(str(entry))
        if head_sha is None:
            continue

        # 删除前确认不存在未提交修改或未推送提交，降低数据丢失风险
        if has_worktree_changes(str(entry), head_sha):
            continue

        if has_unpushed_commits(str(entry)):
            continue

        try:
            flat_name = name
            if flat_name in manager.active:
                # 活跃管理的 Worktree 由 manager 统一清理内部状态
                await manager._remove_worktree(flat_name, manager.active[flat_name])
            else:
                result = manager._run_git(["worktree", "remove", "--force", str(entry)])
                if result.returncode == 0:
                    # 等待 Worktree 移除后的短暂状态同步, 0.1 是经验值
                    await asyncio.sleep(0.1)
                    manager._run_git(["branch", "-D", f"worktree-{flat_name}"])
            removed += 1
            log.info("Cleaned up stale worktree: %s", name)
        except Exception as e:
            log.warning("Failed to clean up stale worktree %s: %s", name, e)

    return removed


async def start_stale_cleanup_task(
    manager: WorktreeManager,
    interval: int,
    cutoff_hours: int,
) -> None:
    """后台定时清理 Worktree """
    while True:
        await asyncio.sleep(interval)
        try:
            count = await cleanup_stale_worktrees(manager, cutoff_hours)
            if count:
                log.info("Stale worktree cleanup removed %d worktrees", count)
        except Exception as e:
            log.warning("Stale worktree cleanup error: %s", e)
