"""数据类型定义。Hook、Action、HookContext、ToolRejectedError"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from gcoder.hooks.conditions import ConditionGroup

# 大 Union 设计, 不同的 type 只用到部分字段
@dataclass
class Action:
    type: str
    command: str = ""
    message: str = ""
    url: str = ""
    method: str = "POST"
    body: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    prompt: str = ""
    timeout: int = 30


@dataclass
class ActionResult:
    output: str = ""
    success: bool = True


@dataclass
class Hook:
    id: str
    event: str
    action: Action
    condition: ConditionGroup | None = None
    reject: bool = False  # 为 true 时拦截工具执行,只能用在 pre_tool_use 上
    once: bool = False  # 为 true 时只执行一次
    async_exec: bool = False  # 为 true 时异步执行,默认同步
    executed: bool = False  # 运行时状态标记,配合 once

    # 两个方法配合实现了 "只跑一次" 的逻辑
    def should_run(self) -> bool:
        if self.once and self.executed:
            return False
        return True

    def mark_executed(self) -> None:
        self.executed = True

# 钩子上下文, 触发事件时, 调用方把上下文打包成 HookContext
@dataclass
class HookContext:
    event_name: str = ""
    tool_name: str = ""
    tool_args: dict[str, Any] = field(default_factory=dict)
    file_path: str = ""
    message: str = ""
    error: str = ""

    def get_field(self, name: str) -> str:
        """获取上下文字段值,可获取字段:tool, event, args.xxx"""
        if name == "tool":
            return self.tool_name
        if name == "event":
            return self.event_name
        if name.startswith("args."):
            key = name[5:]
            value = self.tool_args.get(key, "")
            return str(value) if value else ""
        return ""

    def expand(self, template: str) -> str:
        """模板变量替换"""
        result = template
        result = result.replace("$EVENT", self.event_name)
        result = result.replace("$TOOL_NAME", self.tool_name)
        result = result.replace("$FILE_PATH", self.file_path)
        result = result.replace("$MESSAGE", self.message)
        result = result.replace("$ERROR", self.error)
        for key, value in self.tool_args.items():
            result = result.replace(f"$TOOL_ARGS.{key}", str(value))
        return result


class ToolRejectedError(Exception):
    def __init__(self, tool: str, reason: str, hook_id: str) -> None:
        self.tool = tool
        self.reason = reason
        self.hook_id = hook_id
        super().__init__(f"Tool '{tool}' rejected by hook '{hook_id}': {reason}")
