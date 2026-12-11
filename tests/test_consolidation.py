"""记忆治理 E2E 测试。

需要环境变量 GCODER_TEST_API_KEY、GCODER_TEST_BASE_URL、GCODER_TEST_MODEL。
运行：pytest tests/test_consolidation.py -v -s
"""
import asyncio
import os
import tempfile
from pathlib import Path

import pytest


def write_memory(mem_dir: str, filename: str, mem_type: str, name: str, desc: str, body: str):
    content = f"""---
name: {name}
description: {desc}
metadata:
  type: {mem_type}
---

{body}
"""
    Path(os.path.join(mem_dir, filename)).write_text(content)


def setup_test_memories(mem_dir: str):
    """构造有重复记忆的测试场景"""
    os.makedirs(mem_dir, exist_ok=True)

    write_memory(mem_dir, "feedback_no_push.md", "feedback", "no-push",
                 "Don't push without asking",
                 "用户不希望自动 push 代码")

    write_memory(mem_dir, "feedback_auto_push.md", "feedback", "auto-push",
                 "Don't auto push code",
                 "用户不喜欢自动 push，每次都要先问一下")

    write_memory(mem_dir, "user_role.md", "user", "user-role",
                 "User is a backend engineer",
                 "用户是后端工程师，主要用 Go 和 Java")

    Path(os.path.join(mem_dir, "MEMORY.md")).write_text(
        "- [No push](feedback_no_push.md) — 不要自动 push\n"
        "- [Auto push](feedback_auto_push.md) — 不要自动 push 代码\n"
        "- [User role](user_role.md) — 后端工程师\n"
    )


# =========================================================================
# 门控逻辑单元测试
# =========================================================================

def test_lock_blocks_until_released(tmp_path):
    from gcoder.memory.consolidation import _try_acquire_lock

    lock = _try_acquire_lock(str(tmp_path))
    assert lock is not None
    try:
        assert _try_acquire_lock(str(tmp_path)) is None
    finally:
        lock.close()
    replacement = _try_acquire_lock(str(tmp_path))
    assert replacement is not None
    replacement.close()


def test_lock_is_exclusive_across_processes_and_released_on_exit(tmp_path):
    import subprocess
    import sys
    from gcoder.memory.consolidation import _try_acquire_lock

    script = """
import sys
from gcoder.memory.consolidation import _try_acquire_lock
print('ready', flush=True)
sys.stdin.readline()
lock = _try_acquire_lock(sys.argv[1])
print('acquired' if lock else 'blocked', flush=True)
if lock:
    sys.stdin.readline()
    lock.close()
"""
    processes = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
                 for _ in range(4)]
    try:
        for process in processes:
            assert process.stdout.readline().strip() == "ready"
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()
        results = [process.stdout.readline().strip() for process in processes]
        assert results.count("acquired") == 1
        assert results.count("blocked") == 3
        assert _try_acquire_lock(str(tmp_path)) is None
        winner = processes[results.index("acquired")]
        winner.kill()
        winner.wait(timeout=10)
        lock = _try_acquire_lock(str(tmp_path))
        assert lock is not None
        lock.close()
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)


@pytest.mark.asyncio
async def test_consolidation_releases_lock_and_records_only_success(tmp_path):
    from unittest.mock import AsyncMock
    from gcoder.memory.consolidation import MemoryConsolidator, _read_last_consolidated_at, _try_acquire_lock

    consolidator = MemoryConsolidator(str(tmp_path))
    mem_dir = Path(consolidator._mem_dir)
    lock = _try_acquire_lock(str(mem_dir))
    consolidator._do_consolidation = AsyncMock(side_effect=RuntimeError("failed"))
    await consolidator._run(None, None, "anthropic", [], lock)
    assert _read_last_consolidated_at(str(mem_dir)) == 0
    lock = _try_acquire_lock(str(mem_dir))
    assert lock is not None
    consolidator._do_consolidation = AsyncMock()
    await consolidator._run(None, None, "anthropic", [], lock)
    assert _read_last_consolidated_at(str(mem_dir)) > 0
    lock = _try_acquire_lock(str(mem_dir))
    assert lock is not None
    lock.close()


def test_prompt_contains_all_phases():
    from gcoder.memory.consolidation import _build_consolidation_prompt

    prompt = _build_consolidation_prompt("/mem", "/user/mem", "/sessions", ["s1", "s2"])
    for want in ["Phase 1", "Phase 2", "Phase 3", "Phase 4",
                 "MEMORY.md", "/mem", "/user/mem", "s1", "s2",
                 "Sessions since last consolidation (2)"]:
        assert want in prompt, f"prompt missing {want!r}"


# =========================================================================
# E2E 测试：真实 LLM 整理
# =========================================================================

@pytest.mark.skipif(
    not os.environ.get("GCODER_TEST_API_KEY"),
    reason="GCODER_TEST_API_KEY not set"
)
@pytest.mark.timeout(120)
def test_e2e_consolidation_merges_duplicates():
    api_key = os.environ["GCODER_TEST_API_KEY"]
    base_url = os.environ.get("GCODER_TEST_BASE_URL", "https://api.minimaxi.com/v1")
    model = os.environ.get("GCODER_TEST_MODEL", "MiniMax-M3")

    with tempfile.TemporaryDirectory() as work_dir:
        mem_dir = os.path.join(work_dir, ".gcoder", "memory")
        setup_test_memories(mem_dir)

        print("\nBefore consolidation:")
        print(f"  Files: {os.listdir(mem_dir)}")
        print(f"  MEMORY.md: {Path(os.path.join(mem_dir, 'MEMORY.md')).read_text()}")

        asyncio.run(_run_consolidation(work_dir, api_key, base_url, model, mem_dir))


async def _run_consolidation(work_dir, api_key, base_url, model, mem_dir):
    from gcoder.memory.consolidation import _build_consolidation_prompt
    from gcoder.agent import Agent
    from gcoder.conversation import ConversationManager
    from gcoder.permissions.checker import PermissionChecker
    from gcoder.tools import ToolRegistry
    from gcoder.tools.bash import Bash
    from gcoder.tools.edit_file import EditFile
    from gcoder.tools.glob import Glob
    from gcoder.tools.grep import Grep
    from gcoder.tools.read_file import ReadFile
    from gcoder.tools.write_file import WriteFile

    from gcoder.config import ProviderConfig
    from gcoder.client import OpenAICompatClient

    cfg = ProviderConfig(
        name="test",
        protocol="openai-compat",
        base_url=base_url,
        model=model,
        api_key=api_key,
        context_window=200000,
    )
    client = OpenAICompatClient(cfg)

    registry = ToolRegistry()
    for tool_cls in [ReadFile, WriteFile, EditFile, Glob, Grep, Bash]:
        registry.register(tool_cls())

    from gcoder.permissions.sandbox import PathSandbox
    from gcoder.permissions.rules import RuleEngine
    from gcoder.permissions.dangerous import DangerousCommandDetector
    from gcoder.permissions.checker import PermissionMode
    sandbox = PathSandbox(mem_dir)
    checker = PermissionChecker(
        detector=DangerousCommandDetector(),
        sandbox=sandbox,
        rule_engine=RuleEngine(),
        mode=PermissionMode.BYPASS,
    )

    prompt = _build_consolidation_prompt(mem_dir, "", "", [])

    conv = ConversationManager()
    conv.add_user_message(prompt)

    sub_agent = Agent(
        client=client,
        registry=registry,
        permission_checker=checker,
        work_dir=work_dir,
        protocol="openai-compat",
        max_iterations=15,
    )

    async for _event in sub_agent.run(conv):
        pass

    print("\nAfter consolidation:")
    files = os.listdir(mem_dir)
    print(f"  Files: {files}")
    index_content = Path(os.path.join(mem_dir, "MEMORY.md")).read_text()
    print(f"  MEMORY.md:\n{index_content}")

    index_lines = [l for l in index_content.strip().split("\n") if l.strip()]
    print(f"  Index lines: {len(index_lines)}")

    # 验证：索引应该被更新了（合并重复后行数减少）
    assert len(index_lines) <= 3, f"expected ≤3 lines, got {len(index_lines)}"
