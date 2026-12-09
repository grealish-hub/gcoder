from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".tox", ".mypy_cache"}


ToolCategory = Literal["read", "write", "command"]


@dataclass
class ToolResult:
    output: str
    is_error: bool = False


class Tool(ABC):
    name: str
    description: str
    params_model: type[BaseModel]
    category: ToolCategory = "read"
    is_concurrency_safe: bool = False # 并发安全

    # 要不要延迟加载。延迟的工具不出现在初始 tool list 里，模型得先用 ToolSearch
    # 把 schema 捞出来才能调。只有 MCP 工具覆盖成 True：MCP 是按项目配的，一个服务器
    # 动辄几十个工具，schema 又长，全塞进初始 tool list 会把上下文占掉一大块，而且
    # 大部分工具这次会话根本用不上。内建工具是固定的那几十个，数量可控，藏起来只会
    # 让模型多绕一次 ToolSearch，所以一律不延迟，直接给全量 schema。
    should_defer: bool = False

    @property
    def is_read_only(self) -> bool:
        return self.category == "read"


    def get_schema(self) -> dict[str, Any]:
        '''把一个工具(Tool)转成符合工具调用(tool calling)协议格式的JSON Schema,

        适配Anthropic格式,其他格式在消费端进行适配
        '''
        schema = self.params_model.model_json_schema()
        schema.pop("title", None) # 删除 Pydantic 默认基于模型类名生成的顶层 title 字段
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": schema,
        }

    @abstractmethod
    async def execute(self, params: BaseModel) -> ToolResult: ...


# --- 流式事件 ---


@dataclass
class TextDelta:
    '''文本增量'''
    text: str


@dataclass
class ToolCallStart:
    '''工具调用开始'''
    tool_name: str
    tool_id: str


@dataclass
class ToolCallDelta:
    '''工具调用增量'''
    text: str


@dataclass
class ToolCallComplete:
    '''工具调用完成,携带完整的信息'''
    tool_id: str
    tool_name: str
    arguments: dict[str, Any]


@dataclass
class ThinkingDelta:
    '''思考增量'''
    text: str


@dataclass
class ThinkingComplete:
    '''思考完成,携带完整的信息'''
    thinking: str
    signature: str


@dataclass
class StreamEnd:
    '''流结束 + 用量统计,携带完整的信息'''
    stop_reason: str
    input_tokens: int = 0
    output_tokens: int = 0
    # API 返回的 prompt cache 用量。Anthropic 把缓存前缀 token 分为
    # "read"（cache 命中，按 10% 计费）和 "creation"（cache 写入）。
    # input_tokens 已排除这两部分，因此实际 prompt 大小 =
    # input + cache_read + cache_creation。OpenAI 系列只暴露
    # cache_read（通过 *_tokens_details.cached_tokens），没有 creation
    # 计数，所以 cache_creation 在那边始终为 0。
    cache_read: int = 0
    cache_creation: int = 0

# 7种事件合并成一个类型别名,消费端使用 isinstance(event, ...)进行分流
StreamEvent = TextDelta | ThinkingDelta | ThinkingComplete | ToolCallStart | ToolCallDelta | ToolCallComplete | StreamEnd
