# Agent Hub — AI Agent 统一调度与协作中台

**一句话介绍**：把分散在不同软件、不同协议、不同环境中的 AI Agent 接入同一个本地中枢，用一个对话入口提出目标，由主 Agent 规划、分配、监督并汇总交付。

Agent Hub 不是重新实现第三方 Agent 的能力，也不是模型 API 的聚合聊天工具，而是一个面向异构 Agent 的**注册、通信、调度、治理和成果管理平台**。

## 为什么需要

ChatGPT、Claude、Antigravity、Work Buddy，以及基于 A2A、MCP、HTTP、SDK 或 CLI 构建的 Agent 服务，各自运行在不同的软件与账号环境中。完成一件复杂任务时，用户往往要手动切换工具、搬运上下文、分配子任务、追踪进度并整理成果。

Agent Hub 把这些能力组织成一个可协作的 Agent 团队：用户只描述目标，中枢负责拆解任务、选择合适的 Agent、控制执行边界、监督结果并汇总交付。

## 设计原则

| 原则 | 含义 |
|---|---|
| 开放接入 | 不绑定单一厂商、模型或协议 |
| 统一调度 | 由主 Agent 规划、分配与监督，而非用户逐个人工调度 |
| 程序化通信 | 优先官方接口、A2A、MCP、SDK、HTTP 与 CLI，不使用键鼠模拟 |
| 有限自主 | 执行计划、外部调用与预算需经用户确认，不擅自突破边界 |
| 可观测 | 计划版本、审批、事件流、调用记录与文件版本均可追溯 |
| 安全优先 | 最小授权、隔离执行、敏感数据不进入版本库 |
| 本地优先 | 数据与应用留在用户本机，单用户、无云端依赖 |

边界说明：只接入具备合法程序化入口的 Agent；MCP Server 作为受控工具而非自主 Agent 参与调度；不假设第三方一定开放接口，也不绕过其原生权限体系。

## 它怎么工作

1. **提出目标**：用户用自然语言描述目标，指定或由系统推荐参与协作的 Agent。
2. **生成计划**：主 Agent 拆解为有依赖关系的步骤，输出候选分工与调用说明。
3. **人工确认**：用户核对执行者、外部服务、工具权限与调用预算后批准。
4. **协作执行**：按依赖关系并行调度各 Agent，通过共享工作空间与定向消息传递上下文和文件版本。
5. **验收与返工**：监督 Agent 逐项检查成果，必要时限定重跑某些节点或追加步骤，任何调整都留版本记录。
6. **汇总交付**：归档文本产物与事件记录，支持断点续跑、重试预览与后续人工验收意见。

## 核心能力

| 能力域 | 说明 |
|---|---|
| 统一接入与路由 | Agent 注册、能力画像、本机安装探测、端到端健康检查、按任务类型与成功率排序的路由预览 |
| 规划与审批 | 主 Agent 规划、手动计划、计划版本管理、两阶段授权、提交去重 |
| 调度与治理 | DAG 依赖、并发与超时控制、取消、SSE 事件流、审计日志、重启恢复 |
| 验收与返工 | 逐项判定、备用 Agent、限定重跑、调用预算上限、人工验收意见 |
| 可靠执行 | 断点续跑、重试预览、失败熔断、版本冲突检测 |
| 协作与文件 | 共享工作空间、文件版本与差异、定向消息、版本冲突保护 |
| 项目与沙箱 | 本机项目授权、Docker 隔离命令执行、测试通过后受控写回、Git 工作树并行开发与分支集成 |
| 扩展与运维 | 自定义工具、MCP stdio 工具、离线依赖缓存、二进制构建产物、加密备份与恢复 |

## 支持的 Agent 接入

| Agent | 接入方式 | 权限约束 |
|---|---|---|
| Codex | Codex CLI | 只读模式，临时会话 |
| Claude Code | Claude Code CLI | 关闭内置工具 |
| DeepSeek | DeepSeek Harness（headless） | 使用本机已有账号配置 |
| Antigravity | Antigravity CLI | 独立进程，解析 stream-json |

此外，MCP stdio 服务与 Docker 命令沙箱作为**工具节点**参与计划，不占用自主 Agent 名额。

---

## 环境要求与安装

| 依赖 | 要求 | 用途 |
|---|---|---|
| 操作系统 | Windows（单用户本机） | 服务端与 CLI 运行时 |
| Python | ≥ 3.13 | 后端运行 |
| [uv](https://docs.astral.sh/uv/) | 任意新版 | 依赖与虚拟环境管理 |
| Git | 可选 | 项目级 Git 工作树与分支集成 |
| Docker Engine + Compose | 可选 | `@sandbox` 命令隔离执行；不装也能用普通 Agent 任务 |

首次安装依赖：

```powershell
Set-Location D:\Agent_Hub\backend
uv sync --frozen --cache-dir .uv-cache
```

依赖由 `pyproject.toml` 与 `uv.lock` 固定，已存在 `.venv` 时可跳过此步。升级后如新增依赖，需重新执行一次 `uv sync --frozen --cache-dir .uv-cache`。

### 数据目录与令牌

首次启动会自动在 `backend/data/` 创建：

| 文件 | 作用 |
|---|---|
| `token` | 本机随机 Bearer 令牌（64 位十六进制），访问 `/api` 必需 |
| `hub.sqlite3` | SQLite WAL 主库：任务、计划、事件、文件、工作空间、项目授权等 |
| `service.log` | 服务日志，单文件上限 1 MiB，保留 3 份历史 |
| `service.lock` / `service.instance` | 单进程独占锁与实例标识，异常退出后由系统自动释放 |
| `mcp-servers.json` | 可选，手动维护的 MCP stdio 服务配置 |

**切勿**将 `backend/data/` 提交到版本库或发送给他人。

---

## 启动与服务管理

推荐用后台服务脚本管理（仅管理当前用户会话进程，不注册 Windows 服务或开机自启）：

```powershell
Set-Location D:\Agent_Hub\backend
.\service.ps1 doctor    # 检查 Git、Docker、Compose 与沙箱镜像（不拉取、不执行）
.\service.ps1 start     # 后台启动并等待就绪，重复启动返回当前实例信息
.\service.ps1 status    # 版本、PID、运行时长、活动任务数、运行步骤数、工具数
.\service.ps1 logs -Lines 100
```

| 命令 | 行为 |
|---|---|
| `start` | 后台启动并等待 `/health` 就绪；重复调用返回当前实例 |
| `status` | 查看运行状态；未运行返回 1，端口被其他程序占用返回 2 |
| `stop` | 正常关闭并等待数据库释放；存在排队/执行/验收/清理中的任务时拒绝停机 |
| `restart` | 空闲时正常关闭再启动新实例；繁忙时拒绝 |
| `logs -Lines N` | 读取服务日志末尾 N 行（默认 50，最大 1000） |
| `doctor` | 只读检查 Git、Docker、Compose 与镜像是否就绪；不通过返回 1 |
| `verify` | 只读检查数据库与登记文件完整性；发现问题返回 1 |
| `backup` / `restore` | 交互式加密备份与恢复，详见下文 |

前台调试可直接运行 `.\.venv\Scripts\python.exe main.py`（Ctrl+C 退出）。服务固定监听 `http://127.0.0.1:8765`，接口文档 `/docs`，健康检查 `/health`（无需令牌）。Swagger UI 的前端资源依赖外部 CDN，离线时可直接用下面的 PowerShell 示例调用接口。

只有单个进程运行，工作队列由该进程独占；端口绑定与数据目录锁先于任务恢复，防止重复启动打断在途任务。管理命令核对实例标识，遇到旧版或未知实例会拒绝操作。

---

## 配置

### 1. 通用请求头

后续示例统一使用以下变量（在 PowerShell 的 `backend` 目录执行）：

```powershell
$api = 'http://127.0.0.1:8765/api'
$headers = @{Authorization = 'Bearer ' + (Get-Content .\data\token -Raw).Trim()}
$opts = @{Headers = $headers; ContentType = 'application/json; charset=utf-8'}
function Invoke-Hub($Method, $Path, $Body) {
    if ($null -eq $Body) { Invoke-RestMethod -Method $Method -Uri "$api/$Path" @opts }
    else { Invoke-RestMethod -Method $Method -Uri "$api/$Path" @opts -Body ($Body | ConvertTo-Json -Depth 12) }
}
```

### 2. Agent 发现、注册与能力配置

新数据库从空注册表开始。先探测本机已安装的适配器，再注册要使用的 Agent：

```powershell
Invoke-Hub Post 'agents/discover' $null           # 查看 codex/claude/deepseek/agy 安装状态
Invoke-Hub Post 'agents' @{id='codex'; adapter='codex'}
Invoke-Hub Post 'agents' @{id='deepseek'; adapter='deepseek'}
Invoke-Hub Get  'agents' $null                    # 查看可用性与健康状态
```

适配器必须在本机可用，否则注册返回 `422 INVALID_ADAPTER`。注册后可通过能力画像影响路由排序（可用标签：`frontend`、`review`、`architecture`、`code`、`writing`、`planning`、`analysis`、`general`）：

```powershell
Invoke-Hub Put 'agents/codex/profile' @{skills=@('code','review')}
Invoke-Hub Post 'routing/preview' @{goal='用三句话解释任务队列'; agents=@('codex','deepseek')}
```

路由按关键词分类（匹配 +40 分）、近 30 次同类技术执行的平滑成功率（×40）与繁忙惩罚（-15）排序。健康检查分两种：不传请求体只读取安装状态与上次探测结果；带请求体则真实调用一次随机回显（可能产生费用，失败后 5 分钟内暂停向该适配器分派）：

```powershell
Invoke-Hub Post 'agents/codex/health-check' @{allow_external_processing=$true; timeout=45}
```

`health` 可能为 `unknown / checking / healthy / unhealthy / stale / missing / disabled`；`routable` 表示是否具备调度资格。可用 `POST /api/agents/{id}/enable`、`disable` 或 `DELETE /api/agents/{id}` 管理。

### 3. Docker 沙箱镜像（可选）

命令沙箱通过 `backend/compose.yaml` 定义 5 种运行时：Python 3.13、Node.js 22、npm、JDK 21、Maven 3.9/JDK 21。容器统一无外网、只读根文件系统、UID 65534、1 CPU、32 MiB `/work` 临时盘，禁止运行时拉取镜像。

```powershell
Set-Location D:\Agent_Hub\backend
docker compose config --images | Sort-Object -Unique | Where-Object { $_ -match '@sha256:' } | ForEach-Object { docker pull $_ }
docker build -t agent-hub-maven:3.9-jdk21-v1 maven-sandbox
docker compose config -q
.\service.ps1 doctor
```

`GET /api/tools` 可查看工具清单与各运行时镜像是否就绪。

### 4. MCP stdio 工具与自定义工具（可选）

MCP 服务直接在宿主机以当前账号权限运行，仅使用可信本地服务。在 `backend/data/mcp-servers.json` 中手动配置（保留已有条目），参数使用绝对路径，不要把密钥写进参数：

```json
{
  "math": {
    "command": "D:/Agent_Hub/backend/.venv/Scripts/python.exe",
    "args": ["D:/Agent_Hub/backend/examples/math_server.py"],
    "allow": ["add"]
  }
}
```

发现并登记工具（配置摘要会绑定服务，改动后需以新 ID 重新登记）：

```powershell
Invoke-RestMethod -Method Post -Uri "$api/mcp/math/discover?confirm_start=true" -Headers $headers
Invoke-Hub Post 'tools' @{id='mcp.sum'; server='math'; method='add'}
Invoke-Hub Get  'tools' $null
```

MCP 仅接受一个只读 JSON 文件的初始版本作为参数，输出上限 16 KiB；调用需单独批准 `allow_mcp`。也可注册自定义 npm 脚本工具：`Invoke-Hub Post 'tools' @{id='custom.lint'; npm_script='lint'}`，通过 `PUT /api/tools/{id}/enabled?enabled=false` 禁用。

---

## 使用流程

### 1. 生成计划并批准执行

规划为第 1 版，批准后先生成执行计划（第 2 版），再次确认才执行。每次确认都可能消耗账号额度。

```powershell
$body = @{goal='用三句话介绍任务队列'; agents=@('deepseek')}
$t = Invoke-Hub Post 'tasks/plan' $body
$t | ConvertTo-Json -Depth 8

# 核对计划中的执行者、外部服务与调用预算后，批准生成执行计划
$t = Invoke-Hub Post "tasks/$($t.id)/approve" @{revision=$t.revision; allow_external_processing=$true}
$t | ConvertTo-Json -Depth 8

# 核对第 2 版步骤后批准执行
$approved = Invoke-Hub Post "tasks/$($t.id)/approve" @{revision=$t.revision; allow_external_processing=$true}
```

任务异步执行。可通过 `GET /api/tasks/{id}` 查看状态、`GET /api/tasks/{id}/events` 查看事件、`GET /api/tasks/{id}/stream` 订阅 SSE（到达待审批或终态时结束）、`GET /api/files?task={id}` 与 `/api/files/{id}/download` 获取产物。

三个提交接口（`POST /api/tasks`、`POST /api/tasks/plan`、`POST /api/tasks/{id}/retry`）支持 `Idempotency-Key` 请求头去重；网络超时重发同一操作时保留同一个键与请求内容，重复提交返回原任务最新状态。

### 2. 主 Agent 监督与验收

指定 `master` 时默认由它验收；也可在手动计划中显式添加 `supervision`：

```json
{
  "goal": "用三句话解释任务队列，并给出一个排队例子",
  "master": "deepseek",
  "agents": ["deepseek", "codex"],
  "supervision": {
    "reviewer": "deepseek",
    "criteria": ["中文正文恰好三句", "包含一个具体的排队例子"],
    "fallback_agents": ["codex"],
    "extra_calls": 2
  }
}
```

验收者逐项判定并给出 `accept / revise / supplement / reject`；`revise` 只重跑指定节点及下游，`supplement` 进入新一轮待审批，`extra_calls` 限制额外调用次数（0–10）。完成后还可用 `POST /api/tasks/{id}/acceptance` 提交一次独立人工意见，不改写技术状态。

### 3. 共享工作空间与项目写回

普通任务可用工作空间跨任务复用文件与定向消息；涉及本机项目时，先显式登记授权范围，再创建计划：

```powershell
$project = Invoke-Hub Post 'projects' @{
    name='Python 加法示例'; root='D:/Projects/add-demo'
    files=@('calc.py','test_calc.py'); writable=@('calc.py')
    agents=@('codex'); commands=@('python.check','python.unittest')
    scripts=@('calc.py'); confirm_local_access=$true
}
```

- `files` 上限 256 个 UTF-8 文本文件、单文件 256 KiB、合计 4 MiB；`writable` 列出允许写回的文件。
- 步骤通过 `reads` / `writes` 声明文件访问，通过 `send_to` 向直接下游发送定向消息；更新同名文件必须读取旧版并依赖上一写入者，版本冲突返回 `VERSION_CONFLICT`。
- 含外部 Agent 需 `allow_external_processing=$true`；含工具节点需 `allow_tools=$true`；含 MCP 节点需 `allow_mcp=$true`。
- 只有已完成任务中经成功测试步骤实际选作输入的最新版文件，才能通过 `GET /api/projects/{id}/diff` 预览、`POST /api/projects/{id}/apply` 写回本机；`POST /api/projects/{id}/revoke` 撤销授权。

详细示例见 [SANDBOX.md](backend/SANDBOX.md)、[PLATFORM.md](backend/PLATFORM.md) 与 [DEVELOPMENT.md](backend/DEVELOPMENT.md)。

### 4. 断点续跑与加密备份

任务失败、取消或中断后，先读取预览确认范围，再决定是否续跑：

```powershell
Invoke-Hub Get  "tasks/$taskId/resume-preview" $null
Invoke-Hub Post "tasks/$taskId/resume" @{
    revision=$preview.revision; confirm_replay=$true
    allow_external_processing=$preview.requires_external_processing
    allow_tools=$preview.requires_tools; allow_mcp=$preview.requires_mcp
}
```

`POST /api/tasks/{id}/retry-preview` 与 `retry` 可新建从头执行的待审批副本。备份与恢复在交互式终端运行，密码至少 12 个字符，遗失无法重置（scrypt 派生密钥 + Fernet 加密），恢复只写入新目录：

```powershell
$stamp = Get-Date -Format yyyyMMdd-HHmmss
.\service.ps1 backup -Archive (Join-Path $HOME "agent-hub-$stamp.hub")
.\service.ps1 restore -Archive (Join-Path $HOME "agent-hub-$stamp.hub") -Destination (Join-Path $HOME "hub-check-$stamp")
```

备份覆盖任务、项目授权、Agent 配置、动态工具、审计记录与版本文件；不包含第三方账号、API 令牌文件、宿主机 MCP 配置、外部项目原目录、Docker 镜像与工作临时目录。

### 5. 校验与测试

```powershell
Set-Location D:\Agent_Hub\backend
.\service.ps1 verify
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\ruff.exe check hub tests main.py live_check.py
```

自动化测试使用隔离数据库和测试执行器，不触发真实模型调用；设置 `$env:HUB_TEST_DOCKER = '1'` 可启用 Docker 相关测试。`phase0/probe.py`、`live_check.py`、`live_sandbox.py`、`live_collaboration.py` 会真实调用本机 CLI 并消耗额度，请按需运行。

---

## 文档索引

| 文档 | 内容 |
|---|---|
| [Agent_Hub_PRD_V1.0.md](Agent_Hub_PRD_V1.0.md) | 产品需求文档：目标、原则、功能范围与阶段规划 |
| [backend/README.md](backend/README.md) | 接口与日常使用：审批、去重、健康检查、断点续跑 |
| [backend/DEVELOPMENT.md](backend/DEVELOPMENT.md) | Git 工作树、并行开发、依赖缓存与构建产物 |
| [backend/PLATFORM.md](backend/PLATFORM.md) | 项目导入、动态工具、MCP 服务与加密备份恢复 |
| [backend/SANDBOX.md](backend/SANDBOX.md) | 本机项目授权、Docker 命令沙箱与写回接口 |
| `phase0/README.md` | 本机运行时探测脚本与验证说明 |

## 安全与隐私

- 服务仅绑定 `localhost / 127.0.0.1`，`/api` 接口使用本机随机 Bearer 令牌。
- 令牌与业务数据在本机明文保存，请勿将 `backend/data/` 或 `phase0/account.yml` 提交到版本库或发送给他人。
- 只有已授权项目的 `@sandbox` 步骤可运行 Docker 命令：无外网、只读根文件系统、UID 65534、资源与输出受限。
- 第三方 Agent CLI 以宿主机原有账号权限运行，只提交可信且允许发送至对应服务的文本，避免秘密与敏感文件。取消任务无法保证云端同步停止。
- 本仓库的 `.gitignore` 已排除令牌、数据库、账号配置、二进制与虚拟环境；上传前仍建议执行 `git status` 复核。
