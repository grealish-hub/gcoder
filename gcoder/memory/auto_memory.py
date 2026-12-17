"""自动记忆管理器。

使用独立 .md 文件 + frontmatter + MEMORY.md 索引的存储格式，
替代旧版集中式 memories.md。每条记忆存为一个文件，MEMORY.md
只保存索引指针。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gcoder.conversation import ConversationManager, Message

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 记忆索引文件名
ENTRYPOINT_NAME = "MEMORY.md"

# 四种记忆类型
VALID_TYPES = {"user", "feedback", "project", "reference"}

# 记忆类型到存储目录的路由：user/feedback → 用户级，project/reference → 项目级
_USER_LEVEL_TYPES = {"user", "feedback"}
_PROJECT_LEVEL_TYPES = {"project", "reference"}

# MEMORY.md 截断限制
MAX_ENTRYPOINT_LINES = 200
MAX_ENTRYPOINT_BYTES = 25_000

# frontmatter 正则
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


# ---------------------------------------------------------------------------
# 路径工具函数
# ---------------------------------------------------------------------------

def get_auto_mem_path(project_root: str) -> str:
    """返回项目级记忆目录路径：<projectRoot>/.gcoder/memory/。

    保留尾部分隔符，确保前缀匹配不会误命中类似 memoryxyz 的路径。
    支持 GCODER_REMOTE_MEMORY_DIR 环境变量覆盖。
    """
    override = os.environ.get("GCODER_REMOTE_MEMORY_DIR", "")
    if override:
        return override.rstrip(os.sep) + os.sep
    abs_root = os.path.abspath(project_root)
    return os.path.join(abs_root, ".gcoder", "memory") + os.sep


def get_user_auto_mem_path() -> str:
    """返回用户级记忆目录路径：~/.gcoder/memory/。

    用于存储 type=user / type=feedback 的记忆，跨项目跟随用户。
    如果 HOME 无法解析则返回空字符串。
    """
    try:
        home = str(Path.home())
    except RuntimeError:
        return ""
    if not home:
        return ""
    return os.path.join(home, ".gcoder", "memory") + os.sep


def is_auto_mem_path(absolute_path: str, project_root: str) -> bool:
    """检查路径是否在项目级或用户级记忆目录内。"""
    abs_p = os.path.normpath(absolute_path) + os.sep
    project_dir = get_auto_mem_path(project_root)
    if project_dir and abs_p.startswith(project_dir):
        return True
    user_dir = get_user_auto_mem_path()
    if user_dir and abs_p.startswith(user_dir):
        return True
    return False


def ensure_memory_dir_exists(memory_dir: str) -> None:
    """确保记忆目录存在，agent 可直接写入无需先 mkdir。"""
    if memory_dir:
        os.makedirs(memory_dir, exist_ok=True)


# ---------------------------------------------------------------------------
# Frontmatter 解析
# ---------------------------------------------------------------------------

@dataclass
class MemoryFile:
    """一个记忆文件的元信息。"""
    path: str = ""
    name: str = ""
    description: str = ""
    type: str = ""


def parse_frontmatter(content: str) -> MemoryFile:
    """从 YAML-ish frontmatter 中提取 name/description/type。

    只读取三个已知字段，未知字段忽略。没有 frontmatter 的文件返回空字段。
    """
    mf = MemoryFile()
    m = _FRONTMATTER_RE.match(content)
    if not m:
        return mf
    for line in m.group(1).split("\n"):
        colon = line.find(":")
        if colon < 0:
            continue
        key = line[:colon].strip()
        val = line[colon + 1:].strip()
        # 去除引号
        if len(val) >= 2 and (
            (val.startswith('"') and val.endswith('"'))
            or (val.startswith("'") and val.endswith("'"))
        ):
            val = val[1:-1]
        if key == "name":
            mf.name = val
        elif key == "description":
            mf.description = val
        elif key == "type" and val in VALID_TYPES:
            mf.type = val
    return mf


# ---------------------------------------------------------------------------
# MEMORY.md 截断
# ---------------------------------------------------------------------------

def _cut_to_bytes(data: bytes, limit: int) -> str:
    """把 UTF-8 字节串截到 limit 字节以内再解码回字符串。

    优先切在 limit 之前的最后一个换行处，这样留下的都是完整条目。UTF-8 里 ASCII
    字节不会出现在多字节字符内部，直接按字节找 b"\\n" 是安全的。

    整段没有换行时按字节硬切，errors="ignore" 丢掉末尾被劈开的半个字符，
    避免解码出替换符污染索引。
    """
    nl = data.rfind(b"\n", 0, limit)
    if nl > 0:
        return data[:nl].decode("utf-8")
    return data[:limit].decode("utf-8", errors="ignore")


def truncate_entrypoint_content(raw: str) -> str:
    """截断 MEMORY.md 内容，超过行数或字节限制时添加警告。

    先按行截断，行是索引的天然边界。行截断之后再量字节，因为单行可以很长，
    200 行仍然可能超出字节上限，中文条目尤其容易，一个汉字占三字节。
    """
    trimmed = raw.strip()
    lines = trimmed.split("\n")
    line_count = len(lines)
    byte_count = len(trimmed.encode("utf-8"))

    over_lines = line_count > MAX_ENTRYPOINT_LINES
    over_bytes = byte_count > MAX_ENTRYPOINT_BYTES

    if not over_lines and not over_bytes:
        return trimmed

    result = trimmed
    if over_lines:
        result = "\n".join(lines[:MAX_ENTRYPOINT_LINES])

    result_bytes = result.encode("utf-8")
    if len(result_bytes) > MAX_ENTRYPOINT_BYTES:
        result = _cut_to_bytes(result_bytes, MAX_ENTRYPOINT_BYTES)

    # 构建警告信息
    if over_bytes and not over_lines:
        reason = f"{_format_size(byte_count)} (limit: {_format_size(MAX_ENTRYPOINT_BYTES)}) — index entries are too long"
    elif over_lines and not over_bytes:
        reason = f"{line_count} lines (limit: {MAX_ENTRYPOINT_LINES})"
    else:
        reason = f"{line_count} lines and {_format_size(byte_count)}"

    result += (
        f"\n\n> WARNING: {ENTRYPOINT_NAME} is {reason}. "
        "Only part of it was loaded. Keep index entries to one line "
        "under ~200 chars; move detail into topic files."
    )
    return result


def _format_size(byte_count: int) -> str:
    """把字节数按 1024 的进率换算成 B/KB/MB"""
    if byte_count < 1024:
        return f"{byte_count}B"
    elif byte_count < 1024 * 1024:
        return f"{byte_count / 1024:.1f}KB"
    else:
        return f"{byte_count / (1024 * 1024):.1f}MB"


# ---------------------------------------------------------------------------
# 构建记忆系统提示
# ---------------------------------------------------------------------------

def build_memory_prompt(user_mem_dir: str, project_mem_dir: str) -> str:
    """构建记忆系统提示，包含行为指令和 MEMORY.md 索引内容。

    组合类型化记忆行为指令 + 两个 MEMORY.md
    的内容，生成完整的 '# auto memory' 系统提示段。
    """
    # 生成行为指令
    lines = _build_memory_lines(user_mem_dir, project_mem_dir)
    parts = [lines]

    if user_mem_dir:
        ep_path = os.path.join(user_mem_dir, ENTRYPOINT_NAME)
        parts.append("")
        parts.append(_build_entrypoint_section("User-level", ep_path))

    if project_mem_dir:
        ep_path = os.path.join(project_mem_dir, ENTRYPOINT_NAME)
        parts.append("")
        parts.append(_build_entrypoint_section("Project-level", ep_path))

    return "\n".join(parts)


def _build_entrypoint_section(scope_label: str, entrypoint_path: str) -> str:
    """读取一个 MEMORY.md 文件并格式化为系统提示段。"""
    header = f"## {scope_label} {ENTRYPOINT_NAME} (`{entrypoint_path}`)\n"
    try:
        data = Path(entrypoint_path).read_text(encoding="utf-8")
        if data.strip():
            return header + "\n" + truncate_entrypoint_content(data)
    except OSError:
        pass
    return header + f"\nThis {ENTRYPOINT_NAME} is currently empty. When you save new {scope_label.lower()}-level memories, add their pointers here."


def _build_memory_lines(user_mem_dir: str, project_mem_dir: str) -> str:
    """构建类型化记忆的行为指令文本（不含 MEMORY.md 内容）。"""
    dir_exists_guidance = (
        "This directory already exists — write to it directly with the Write tool "
        "(do not run mkdir or check for its existence)."
    )

    parts = ["# auto memory\n"]
    parts.append(
        "You have a persistent, file-based memory system organized into two locations by content type:\n"
    )

    if user_mem_dir:
        parts.append(
            f"- **User-level** (`{user_mem_dir}`) — memories with `type: user` or `type: feedback`. "
            f"These follow you across all projects, because they describe the human or how the human likes to work. "
            f"{dir_exists_guidance}"
        )
    if project_mem_dir:
        parts.append(
            f"- **Project-level** (`{project_mem_dir}`) — memories with `type: project` or `type: reference`. "
            f"These belong to the current repo, can be committed for team sharing or git-ignored for personal use. "
            f"{dir_exists_guidance}"
        )

    parts.append(
        "\nThe `type` field in each memory file's frontmatter determines which directory it belongs to "
        "— pick the type first, then write to the matching directory."
    )
    parts.append(
        "\nYou should build up this memory system over time so that future conversations can have "
        "a complete picture of who the user is, how they'd like to collaborate with you, what behaviors "
        "to avoid or repeat, and the context behind the work the user gives you."
    )

    # frontmatter 格式示例
    parts.append("\n## How to save memories\n")
    parts.append(
        "Saving a memory is a two-step process:\n\n"
        "**Step 1** — write the memory to its own file (e.g., `user_role.md`, `feedback_testing.md`) "
        "using this frontmatter format:\n\n"
        "```markdown\n"
        "---\n"
        "name: {{memory name}}\n"
        "description: {{one-line description}}\n"
        "type: {{user, feedback, project, reference}}\n"
        "---\n\n"
        "{{memory content}}\n"
        "```\n\n"
        f"**Step 2** — add a pointer to that file in the `{ENTRYPOINT_NAME}` index in the SAME directory "
        f"as the memory file. `{ENTRYPOINT_NAME}` is an index, not a memory — each entry should be one line, "
        "under ~150 characters: `- [Title](file.md) — one-line hook`. It has no frontmatter. "
        f"Never write memory content directly into `{ENTRYPOINT_NAME}`.\n\n"
        f"- Both `{ENTRYPOINT_NAME}` files are always loaded into your conversation context"
        f" — lines after {MAX_ENTRYPOINT_LINES} each will be truncated, so keep each index concise\n"
        "- Keep the name, description, and type fields in memory files up-to-date with the content\n"
        "- Organize memory semantically by topic, not chronologically\n"
        "- Update or remove memories that turn out to be wrong or outdated\n"
        "- Do not write duplicate memories. First check if there is an existing memory you can update "
        "before writing a new one."
    )

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# MemoryManager
# ---------------------------------------------------------------------------

class MemoryManager:
    """管理双路径自动记忆目录（用户级 + 项目级）。

    使用独立 .md 文件 + frontmatter + MEMORY.md 索引。
    实际的写入/读取通过 agent 的 Write/Read 工具完成（参考架构），
    此类提供系统提示构建和 /memory 斜杠命令支持。
    """

    def __init__(self, project_root: str) -> None:
        abs_root = os.path.abspath(project_root)
        self._project_root = abs_root
        # 用户级：~/.gcoder/memory/ — user/feedback 类型记忆
        self._user_mem_dir = get_user_auto_mem_path()
        # 项目级：<projectRoot>/.gcoder/memory/ — project/reference 类型记忆
        self._mem_dir = get_auto_mem_path(abs_root)
        self._extraction_conversation: ConversationManager | None = None
        self._extraction_anchor: Message | None = None
        self.notifications: list[str] = []

    @property
    def user_path(self) -> Path:
        """用户级 MEMORY.md 的路径（兼容旧接口）。"""
        if self._user_mem_dir:
            return Path(os.path.join(self._user_mem_dir, ENTRYPOINT_NAME))
        return Path.home() / ".gcoder" / "memory" / ENTRYPOINT_NAME

    @property
    def project_path(self) -> Path:
        """项目级 MEMORY.md 的路径（兼容旧接口）。"""
        return Path(os.path.join(self._mem_dir, ENTRYPOINT_NAME))

    @property
    def user_mem_dir(self) -> Path:
        """用户级记忆目录（~/.gcoder/memory/）。"""
        return Path(self._user_mem_dir.rstrip(os.sep)) if self._user_mem_dir else Path.home() / ".gcoder" / "memory"

    @property
    def project_mem_dir(self) -> Path:
        """项目级记忆目录（<project>/.gcoder/memory/）。"""
        return Path(self._mem_dir.rstrip(os.sep))

    def load(self) -> str:
        """构建完整的记忆系统提示。

        确保两个目录存在后，返回包含行为指令和 MEMORY.md 索引内容的
        '# auto memory' 段，用于注入系统提示。
        """
        if not self._mem_dir and not self._user_mem_dir:
            return ""
        # 确保目录存在
        if self._user_mem_dir:
            ensure_memory_dir_exists(self._user_mem_dir)
        if self._mem_dir:
            ensure_memory_dir_exists(self._mem_dir)
        return build_memory_prompt(self._user_mem_dir, self._mem_dir)

    def load_all(self) -> list[MemoryFile]:
        """扫描两个目录中所有 .md 文件（排除 MEMORY.md），解析 frontmatter。

        用户级文件在前，项目级在后。
        """
        result = _load_dir(self._user_mem_dir)
        result.extend(_load_dir(self._mem_dir))
        return result

    def get_memories(self) -> list[str]:
        """返回所有记忆文件的单行摘要，用于 /memory list。

        收集两类记忆目录下所有可解析的 .md 记忆。
        """
        files = self.load_all()
        out: list[str] = []
        for f in files:
            type_tag = f.type if f.type else "?"
            desc = f.description if f.description else Path(f.path).name
            out.append(f"[{type_tag}] {f.name} — {desc}")
        return out

    def _scan_existing_memories(self) -> str:
        """扫描已有记忆文件，生成 manifest 给 LLM 做去重。"""
        entries: list[str] = []
        for dir_path in (self._user_mem_dir, self._mem_dir):
            if not dir_path:
                continue
            d = Path(dir_path)
            if not d.is_dir():
                continue
            for f in sorted(d.iterdir()):
                if f.name == ENTRYPOINT_NAME or not f.name.endswith(".md"):
                    continue
                try:
                    mf = parse_frontmatter(f.read_text(encoding="utf-8"))
                    type_tag = mf.type or "?"
                    desc = mf.description or f.stem
                    entries.append(f"- [{type_tag}] {f.name}: {desc}")
                except OSError:
                    continue
        return "\n".join(entries)

    async def extract(
        self, client: Any, conversation: ConversationManager, protocol: str,
    ) -> None:
        """提取快照中的新消息；失败时保留游标以便下次重试。"""
        from gcoder.memory.consolidation import acquire_memory_locks
        from gcoder.tools.base import TextDelta

        history = conversation.history
        start = 0
        if self._extraction_conversation is conversation and self._extraction_anchor:
            for i, message in enumerate(history):
                if message is self._extraction_anchor:
                    start = i + 1
                    break
        recent = list(history[start:])
        if not recent:
            return
        conv_lines = [f"[{m.role}]: {m.content}" for m in recent
                      if m.role in ("user", "assistant") and m.content]
        if not conv_lines:
            return

        locks = acquire_memory_locks([self._user_mem_dir, self._mem_dir])
        if locks is None:
            return
        try:
            existing: dict[tuple[str, str], str] = {}
            sections = []
            for scope, directory in (("user", self._user_mem_dir), ("project", self._mem_dir)):
                if not directory:
                    continue
                d = Path(directory)
                for path in sorted(d.glob("*.md")):
                    if path.is_symlink() or not path.is_file():
                        continue
                    content = path.read_text(encoding="utf-8")
                    sections.append(f"## {scope}/{path.name}\n{content}")
                    if path.name != ENTRYPOINT_NAME:
                        existing[(scope, path.name)] = content
            prompt = (
                "Analyze the conversation for durable memories. Return JSON only: "
                '{"actions":[{"action":"create|update|delete", "scope":"user|project", '
                '"filename":"name.md", "type":"user|feedback|project|reference", '
                '"description":"one line", "body":"complete memory"}]}. '
                'Return {"actions":[]} if nothing is worth saving. '
                "Prefer updating existing memories to duplicates. Delete only when the conversation "
                "explicitly establishes a memory is wrong, outdated, or should be removed. "
                "user and feedback types belong to user scope; project and reference to project scope. "
                "Do not save ephemeral task details or facts readily derivable from code.\n\n"
                "Existing memory files and indexes:\n" + "\n\n".join(sections)
                + "\n\nConversation:\n" + "\n".join(conv_lines)
            )
            extract_conv = ConversationManager()
            extract_conv.history = [Message(role="user", content=prompt)]
            collected = ""
            async for event in client.stream(extract_conv, system="You are a memory extraction assistant."):
                if isinstance(event, TextDelta):
                    collected += event.text
            data = json.loads(collected)
            actions = data["actions"]
            if not isinstance(actions, list):
                raise ValueError("invalid memory actions")
            prepared = []
            seen = set()
            for action in actions:
                operation, scope = action["action"], action["scope"]
                name = action["filename"]
                if (operation not in {"create", "update", "delete"} or scope not in {"user", "project"}
                    or not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*\.md", name)
                    or name == ENTRYPOINT_NAME or (scope, name) in seen):
                    raise ValueError("invalid memory target")
                seen.add((scope, name))
                directory = self._user_mem_dir if scope == "user" else self._mem_dir
                if not directory:
                    raise ValueError("memory directory unavailable")
                path = Path(directory) / name
                if path.is_symlink() or (operation == "create") == ((scope, name) in existing):
                    raise ValueError("memory target changed or missing")
                if operation != "delete":
                    kind, desc, body = action["type"], action["description"], action["body"]
                    if (kind not in VALID_TYPES or (kind in _USER_LEVEL_TYPES) != (scope == "user")
                        or not isinstance(desc, str) or not desc.strip() or "\n" in desc
                        or not isinstance(body, str) or not body.strip()):
                        raise ValueError("invalid memory content")
                    content = f"---\nname: {path.stem}\ndescription: {desc}\ntype: {kind}\n---\n\n{body}\n"
                else:
                    desc, content = "", ""
                prepared.append((operation, path, desc, content))
            # 记录原始文件以便写入中途失败时恢复，游标只在整个批次成功后推进。
            targets = {path for _, path, _, _ in prepared}
            targets.update(path.parent / ENTRYPOINT_NAME for _, path, _, _ in prepared)
            backups = {path: path.read_bytes() if path.exists() else None for path in targets}
            changes = []
            try:
                for operation, path, desc, content in prepared:
                    index = path.parent / ENTRYPOINT_NAME
                    if index.is_symlink():
                        raise ValueError("symlinked memory index")
                    old_index = index.read_text(encoding="utf-8") if index.exists() else ""
                    lines = [line for line in old_index.splitlines()
                             if not re.search(r"\]\(" + re.escape(path.name) + r"\)", line)]
                    if operation == "delete":
                        path.unlink()
                    else:
                        path.write_text(content, encoding="utf-8")
                        lines.append(f"- [{path.stem}]({path.name}) — {desc}")
                    index.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
                    changes.append(f"{operation}: {path}")
            except Exception:
                for path, content in backups.items():
                    if content is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(content)
                raise
            if changes:
                self.notifications.append("Memory saved: " + "; ".join(changes))
            self._extraction_conversation = conversation
            self._extraction_anchor = recent[-1]
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Memory extraction failed")
        finally:
            for lock in reversed(locks):
                lock.close()

    def clear(self) -> None:
        """清除两个目录下所有 .md 文件。"""
        _clear_dir(self._user_mem_dir)
        _clear_dir(self._mem_dir)

    def get_display_text(self) -> str:
        """返回记忆摘要文本（/memory 命令显示）。"""
        memories = self.get_memories()
        if not memories:
            return "当前没有任何自动记忆。"

        parts: list[str] = []
        parts.append(f"记忆目录：")
        parts.append(f"  用户级: {self._user_mem_dir}")
        parts.append(f"  项目级: {self._mem_dir}")
        parts.append("")
        for line in memories:
            parts.append(f"  {line}")
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# 内部辅助函数
# ---------------------------------------------------------------------------

def _load_dir(dir_path: str) -> list[MemoryFile]:
    """扫描目录中的 .md 文件，解析 frontmatter 并返回 MemoryFile 列表。"""
    if not dir_path:
        return []
    d = Path(dir_path)
    if not d.is_dir():
        return []

    try:
        entries = sorted(d.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    result: list[MemoryFile] = []
    for entry in entries:
        if entry.is_dir():
            continue
        if entry.name == ENTRYPOINT_NAME or not entry.name.endswith(".md"):
            continue
        try:
            data = entry.read_text(encoding="utf-8")
        except OSError:
            continue
        mf = parse_frontmatter(data)
        mf.path = str(entry)
        if not mf.name:
            mf.name = entry.stem  # 去掉 .md 后缀
        result.append(mf)
    return result


def _extract_field(block: str, field: str) -> str:
    """从记忆提取输出的一个 block 中提取指定字段值。"""
    m = re.search(rf"{field}:\s*(.+?)(?:\n|$)", block)
    return m.group(1).strip() if m else ""


def _clear_dir(dir_path: str) -> None:
    """删除目录中所有 .md 文件（包括 MEMORY.md）。"""
    if not dir_path:
        return
    d = Path(dir_path)
    if not d.is_dir():
        return
    try:
        for entry in d.iterdir():
            if entry.is_dir() or not entry.name.endswith(".md"):
                continue
            try:
                entry.unlink()
            except OSError:
                pass
    except OSError:
        pass
