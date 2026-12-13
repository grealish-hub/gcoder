# GCoder 使用说明

GCoder 是一个使用 Python 编写的终端 AI 编程助手。它通过模型调用文件读取、搜索、编辑和 Shell 工具，协助理解项目、修改代码、生成文件以及执行开发命令。

项目提供终端交互界面、单次命令行提问和远程浏览器界面，并包含会话管理、上下文压缩、记忆、Skills、MCP、子 Agent、团队协作和 Git worktree 等功能。

本文是第一版使用说明，以当前代码为依据。不同运行模式接入的功能可能不同，日常使用建议先从终端交互模式开始。

## 1. 安装与快速启动

### 环境要求

- Python 3.11 或更高版本。
- uv，用于创建虚拟环境、安装依赖和运行项目。
- 可用的模型服务地址、模型名称和 API 密钥。
- Git：使用 Git 历史、worktree 等功能时需要。

在项目目录安装依赖：

```bash
cd /home/ubuntu/gcoder
uv sync
```

首次使用时，在项目下创建 `.gcoder/config.yaml`：

```bash
mkdir -p .gcoder
```

将以下内容保存到 `.gcoder/config.yaml`，替换服务地址和模型名称：

```yaml
providers:
  - name: my-model
    protocol: openai-compat
    base_url: https://your-provider.example/v1
    model: your-model-name
```

在同一个终端设置密钥并启动：

```bash
export OPENAI_API_KEY='替换为你的密钥'
uv run gcoder
```

进入界面后可以输入：

```text
请先阅读当前项目，解释它的主要入口和模块关系。
```

如果配置多个 provider，终端界面会先显示选择列表。

## 2. 模型服务配置

完整配置样例见 [gcoder/config.yaml.example](gcoder/config.yaml.example)，可复制到工作目录的 `.gcoder/config.yaml` 后按注释修改。

### 支持的协议

GCoder 按 API 协议选择客户端；`base_url` 和 `model` 决定实际使用的服务及模型。

| protocol | 使用的接口 | 默认密钥环境变量 |
| --- | --- | --- |
| `anthropic` | Anthropic Messages API | `ANTHROPIC_API_KEY` |
| `openai` | OpenAI Responses API | `OPENAI_API_KEY` |
| `openai-compat` | OpenAI Chat Completions API | `OPENAI_API_KEY` |

第三方服务如果只支持 Chat Completions，应选择 `openai-compat`。具体能否使用工具调用、思考内容等能力，取决于服务端实现和所选模型。

Anthropic 协议配置示例：

```yaml
providers:
  - name: anthropic-model
    protocol: anthropic
    base_url: https://api.anthropic.com
    model: your-claude-model-name
    thinking: false
```

对应的密钥设置：

```bash
export ANTHROPIC_API_KEY='替换为你的密钥'
```

OpenAI Responses 协议配置示例：

```yaml
providers:
  - name: openai-model
    protocol: openai
    base_url: https://api.openai.com/v1
    model: your-openai-model-name
```

### 配置项

| 字段 | 说明 |
| --- | --- |
| `name` | 界面显示的 provider 名称 |
| `protocol` | API 协议，必填 |
| `base_url` | 服务地址，必填；是否包含 `/v1` 按服务要求填写 |
| `model` | 服务端模型名称，必填 |
| `api_key` | 可选；填写后优先于默认环境变量 |
| `thinking` | 是否请求思考能力；当前主要在 Anthropic 客户端构造请求时使用 |
| `context_window` | 可选；显式指定上下文窗口大小 |
| `max_output_tokens` | 可选；输出上限，目前 Anthropic 和 Chat Completions 请求使用该值，Responses 请求尚未传入 |

`context_window` 未指定时，程序尝试自动获取或使用内置模型映射及默认值；自动获取目前仅用于 Anthropic 协议。

### 配置文件位置

程序依次加载：

1. `~/.gcoder/config.yaml`：用户配置。
2. `<工作目录>/.gcoder/config.yaml`：项目配置。
3. `<工作目录>/.gcoder/config.local.yaml`：项目本地覆盖。

后层提供 `providers` 时，会替换前层整个 provider 列表。每个参与加载的配置文件都需要包含有效的 `providers` 列表；其他字段按各自的合并规则处理。

## 3. 运行方式

### 终端交互模式

```bash
uv run gcoder
```

输入自然语言描述任务，例如：

```text
解释 gcoder/agent.py 中的工具调用流程。
在 output 目录创建一个 hello.py，输出 Hello World。
查找项目中所有创建模型客户端的位置。
```

输入框使用 Enter 提交，Shift+Enter 或 Ctrl+J 换行；上下方向键可以查阅输入历史。输入 `/help` 查看命令。

### 单次提问模式

```bash
uv run gcoder -p "介绍一下当前项目"
```

该模式执行一次任务并输出结果，使用配置列表中的第一个 provider。

需要结构化流式输出时：

```bash
uv run gcoder -p "介绍一下当前项目" --output-format stream-json
```

输出为逐行 JSON（NDJSON）事件。

### 远程模式

```bash
uv run gcoder --remote
```

浏览器访问 `http://localhost:18888`。服务默认监听 `0.0.0.0:18888`，因此可访问范围还取决于主机网络配置。文件工具仍在运行 GCoder 的主机上执行。

## 4. 工作目录与文件位置

启动 GCoder 时所在的目录就是默认工作目录。例如：

```bash
cd /home/ubuntu/gcoder
uv run gcoder
```

此时读取 `gcoder/agent.py` 对应 `/home/ubuntu/gcoder/gcoder/agent.py`；生成 `output/result.json` 对应 `/home/ubuntu/gcoder/output/result.json`。

生成文件没有统一的输出目录，由工具参数中的路径决定。可以在任务中明确指定相对路径或绝对路径：

```text
在当前项目的 output 目录生成 result.json。
```

文件工具的默认路径允许范围为工作目录及其子目录，以及系统临时目录（Linux 通常为 `/tmp`）。范围外访问通常触发用户确认，具体还受权限模式和规则影响。

如需处理另一个项目，可以从目标目录调用已经安装的 GCoder：

```bash
cd /home/ubuntu/your-project
/home/ubuntu/gcoder/.venv/bin/gcoder
```

此时需要目标项目下的配置，或通用的 `~/.gcoder/config.yaml`。

## 5. 权限模式

启动时可以通过 `--mode` 指定模式，也可以通过配置中的 `permission_mode` 设置默认值。

```bash
uv run gcoder --mode acceptEdits
```

| 模式 | 主要行为 |
| --- | --- |
| `default` | 范围内读取通常自动允许，写文件和命令通常请求确认 |
| `acceptEdits` | 范围内读写通常自动允许，命令通常请求确认 |
| `plan` | 用于分析和规划；写入及命令通常请求确认，计划文件等有例外 |
| `bypassPermissions` | 自动允许模式兜底，并跳过文件路径越界确认；危险命令、显式拒绝规则和系统权限仍可能限制操作 |

安全命令、权限规则、路径检查和模式共同决定实际行为。`plan` 并不是操作系统级只读隔离。

权限规则可以来自：

- `~/.gcoder/permissions.yaml`
- `<工作目录>/.gcoder/permissions.yaml`
- `<工作目录>/.gcoder/permissions.local.yaml`

在界面内使用 `/permission` 查看和管理权限。路径检查与 Bash 命令检查不同：未启用 OS 沙箱时，获准执行的命令仍具有当前系统用户的访问能力。

## 6. 操作系统沙箱

OS 沙箱用于限制 Bash 子进程的文件写入和网络访问。Linux 使用 bubblewrap，macOS 使用 sandbox-exec。

Ubuntu 安装依赖：

```bash
sudo apt update
sudo apt install bubblewrap
```

在现有模型配置文件中，和 `providers` 同级添加：

```yaml
sandbox:
  enabled: true
  auto_allow: false
  network_enabled: false
```

- `enabled`：启用 OS 沙箱。
- `auto_allow`：是否自动放行通过检查的 Bash 命令；关闭时保留常规权限确认。
- `network_enabled`：是否允许 Bash 子进程联网，不影响 GCoder 自身调用模型 API。

普通终端交互模式会根据此配置挂载沙箱。成功挂载后，工作目录和 `/tmp` 可写，项目下部分配置文件受只读保护，其他文件系统保持只读。沙箱仍允许读取系统用户有权读取的文件。

也可以在终端界面内操作：

```text
/sandbox
/sandbox on
/sandbox on-auto
/sandbox off
```

分别用于查看状态、开启并保留常规确认、开启并自动放行、关闭沙箱。通过命令开启时，当前实现固定关闭沙箱内网络。

当前实现的边界：

- OS 沙箱只包装 Bash，文件工具仍使用应用层权限检查。
- `-p` 模式尚未挂载这套 OS 沙箱；不要假设所有运行模式都会应用该配置。
- 启动时找不到沙箱后端会跳过挂载；安装后端、确认实际挂载前保持 `auto_allow: false`。
- `/sandbox` 状态中的“OS 沙箱”文字目前与自动放行标志共用状态；判断挂载情况时需要同时看后端及可用信息。

## 7. 常用交互命令

| 命令 | 用途 |
| --- | --- |
| `/help` | 查看可用命令 |
| `/help <命令名>` | 查看具体命令用法 |
| `/status` | 查看当前状态 |
| `/clear` | 清理当前对话上下文 |
| `/compact [保留重点]` | 手动压缩上下文 |
| `/plan [任务描述]` | 切换到规划模式 |
| `/session list` | 列出会话 |
| `/session resume <id>` | 恢复会话 |
| `/session new` | 新建会话 |
| `/memory list` | 查看记忆 |
| `/permission` | 管理权限 |
| `/sandbox` | 查看沙箱状态 |
| `/mcp` | 查看 MCP 服务器状态 |
| `/skill list` | 列出技能 |
| `/skill info <name>` | 查看技能说明 |
| `/skill reload` | 重新加载技能 |
| `/rewind` | 查看和使用检查点回退功能 |

实际可用命令以界面中的 `/help` 为准，部分命令会按已加载的功能动态注册。

## 8. 项目指令与扩展能力

### 项目指令

可以在项目根目录的 `GCODER.md` 或 `AGENTS.md` 中描述代码规范、项目背景和协作要求。程序还会加载用户目录 `~/.gcoder/` 下的同名指令文件，以及当前工作目录的 `GCODER.local.md`。

### Skills

Skills 用于保存可复用的任务说明。项目级技能放在 `.gcoder/skills/`，用户级技能放在 `~/.gcoder/skills/`。可通过 `/skill list`、`/skill info` 和 `/skill reload` 查看和管理。

### MCP

MCP 用于接入外部工具服务。配置模型的同一个 YAML 文件可以包含 `mcp_servers`；代码支持通过本地命令或远程 URL 连接。连接状态通过 `/mcp` 查看，具体服务的启动参数和认证方式需要按该服务要求配置。

### 子 Agent、团队与 worktree

项目包含子 Agent、团队任务协作以及 Git worktree 隔离能力，可用于委派探索、规划或编码任务。这些功能涉及额外配置和运行后端，本版先提供概览，具体工作流后续补充。

## 9. 常见问题

### 启动提示 No config file found

检查当前工作目录下的 `.gcoder/config.yaml` 或用户目录下的 `~/.gcoder/config.yaml` 是否存在，并确认包含有效的 `providers` 列表。

### 提示 API key not found 或认证失败

确认密钥在启动 GCoder 的同一个终端中可用；Anthropic 使用 `ANTHROPIC_API_KEY`，OpenAI 和 OpenAI 兼容协议使用 `OPENAI_API_KEY`。如果配置了 `api_key`，程序优先使用配置中的值。

### 接口不存在或请求格式不匹配

确认服务实际支持 Responses、Chat Completions 还是 Anthropic Messages，并选择对应的 `protocol`。同时检查 `base_url` 和 `model`。

### 读取或写入需要确认

查看文件是否位于工作目录以外，以及当前权限模式、权限规则和受保护路径设置。默认模式下写文件会要求确认。

### 日志在哪里

普通启动会将日志写入当前工作目录的 `.gcoder/debug.log`；启动时使用覆盖写入，因此需要保留的旧日志应提前另存。

## 10. 代码入口速查

| 位置 | 职责 |
| --- | --- |
| `gcoder/__main__.py` | 命令行入口与运行模式选择 |
| `gcoder/app.py` | 终端界面与交互流程 |
| `gcoder/config.py` | 配置加载 |
| `gcoder/client.py` | 模型协议与流式响应适配 |
| `gcoder/agent.py` | Agent 对话和工具调用循环 |
| `gcoder/tools/` | 文件、Shell 和其他工具 |
| `gcoder/permissions/` | 权限规则与路径检查 |
| `gcoder/sandbox/` | 操作系统沙箱 |
| `gcoder/memory/`、`gcoder/context/` | 会话记忆与上下文管理 |
| `gcoder/skills/`、`gcoder/mcp/` | 扩展能力 |
| `gcoder/agents/`、`gcoder/teams/`、`gcoder/worktree/` | 子 Agent、团队与工作树管理 |

## Langfuse 追踪

项目使用 Langfuse Python SDK v4，兼容当前本地 Langfuse v3。启动前在同一个终端加载项目密钥并开启追踪：

```bash
set -a
source /home/ubuntu/gcoder/.gcoder/langfuse.env
set +a
export GCODER_LANGFUSE_ENABLED=true
uv run gcoder
```

单次命令使用相同的环境变量：`uv run gcoder -p "你的任务"`。关闭追踪可执行 `unset GCODER_LANGFUSE_ENABLED`。密钥配置方式和连接验证见 `scripts/check_langfuse.py`；配置文件位于 Git 忽略的 `.gcoder/` 目录。

启用后，轨迹记录 Agent 任务、模型请求以及工具参数和结果，包括项目上下文、文件内容和命令输出。请仅在信任的 Langfuse 实例中使用。终端交互和远程模式使用各自的 session ID 关联 Langfuse Sessions。tmux/iTerm2 队友的首次任务和通过邮箱发送的后续任务会关联发送方的轨迹。同一轮合并多条邮箱消息时，使用最后一条带有效追踪信息的消息作为父节点。跨进程接入要求主 Agent 工作目录下存在 `.gcoder/langfuse.env`，并且队友进程能够访问该文件。

工具节点支持阶段子节点与 Metadata 耗时汇总。展开 `tool.Bash` 等节点，可以看到实际经过的 `permission.check`、`permission.wait`、`tool.validate` 和 `tool.execute`。匹配到工具 Hook 时，还会记录 `hook.pre_tool_use` 与 `hook.post_tool_use`。交互串行、并行及非交互工具入口均有覆盖。

在工具父节点的 Run Fields → Metadata 中，可以查看以下字段，时间单位均为秒。

| 字段 | 含义 |
| --- | --- |
| `elapsed_seconds` | 工具处理总时间，包含审批等待 |
| `permission_check_seconds` | 权限规则检查时间 |
| `approval_wait_seconds` | 发出审批事件到获得响应的时间，包含 UI 处理和调度 |
| `validation_seconds` | 参数校验时间 |
| `execution_seconds` | 工具 execute 方法时间，Bash 包含进程启动、命令运行及输出处理 |
| `pre_hook_seconds` / `post_hook_seconds` | 等待前置和后置 Hook 分发执行的时间 |
| `other_seconds` | 总时间扣除已测阶段的剩余时间 |
| `approval_required` | 权限检查是否要求审批 |
| `permission_decision` | 权限检查结果 |
| `approval_result` | 实际收到的审批响应 |

未发生的阶段没有对应子节点和耗时字段。拒绝或取消审批时不会创建工具执行节点。后台异步 Hook 的运行时间不会全部包含在 Hook 分发阶段内。父节点 Metadata 总时间与 Langfuse 的节点起止时间可能存在少量计时边界差异。已有历史 Trace 无法补算分项耗时。
