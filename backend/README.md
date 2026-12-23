# Agent Hub 本地后端 0.8.0

Git 工作树、分支集成、依赖缓存与二进制产物接口见[并行开发指南](DEVELOPMENT.md)。

本机项目授权、命令沙箱、测试和写回接口见 [SANDBOX.md](SANDBOX.md)。Docker Compose 项目名为 `agent-hub`，自检容器名为 `agent-hub-sandbox`。

当前版本面向 Windows 单用户、可信的纯文本任务。服务地址为 http://127.0.0.1:8765，交互式接口文档为 [/docs](http://127.0.0.1:8765/docs)，机器可读规范为 [/openapi.json](http://127.0.0.1:8765/openapi.json)。支持在沙箱步骤中收集二进制构建产物。只运行单个进程。工作队列由这个进程独占。

项目批量导入、动态工具、MCP 服务和加密备份见 [平台操作指南](PLATFORM.md)。升级到 0.7.0 后需要执行一次 uv sync --frozen 安装新增依赖。

## 后端服务管理

在 PowerShell 中进入 backend 目录。首次安装执行 uv sync，已有虚拟环境可跳过这一步。

```powershell
Set-Location D:\Agent_Hub\backend
uv sync --frozen --cache-dir .uv-cache
.\service.ps1 doctor
.\service.ps1 start
.\service.ps1 status
```

从 0.4.0 升级时，旧进程没有管理接口。请先确认没有正在执行、验收或排队的任务，在原服务控制台按 Ctrl+C 退出旧版，再执行 start。保留 data 目录即可沿用原令牌、任务和文件。若端口由其他程序占用，请先核对其用途。

| 命令 | 行为 |
| --- | --- |
| `.\service.ps1 start` | 后台启动并等待就绪。重复启动返回当前实例的信息。 |
| `.\service.ps1 status` | 查看版本、PID、启动时间、运行秒数、活动任务数、运行步骤数和注册工具数量。 |
| `.\service.ps1 restart` | 空闲时正常关闭，再启动新实例。已停止时直接启动。 |
| `.\service.ps1 stop` | 正常关闭并等待数据库释放。重复停止也可成功。 |
| `.\service.ps1 logs -Lines 100` | 读取当前服务日志的末尾 100 行，默认 50 行。 |
| `.\service.ps1 doctor` | 报告本机 Git 是否可用，并检查 Docker 引擎、Compose 配置及五种运行环境的镜像。不会拉取镜像或实际执行工具。 |
| `.\service.ps1 verify` | 只读检查本机 SQLite 数据库和已登记文件的完整性，发现问题返回 1。 |

也可直接运行 `.\.venv\Scripts\python.exe service.py status` 等命令，查看日志时使用 `logs --lines 100`。前台调试入口仍为 `.\.venv\Scripts\python.exe main.py`。后台启动只管理当前用户会话中的进程，不注册 Windows 服务或开机自启。

- 命令成功返回 0。status 检测到未运行或 doctor 检查未通过时返回 1，端口冲突、任务繁忙等管理错误返回 2。doctor 检查磁盘上的配置，status 查询运行中的实例，两者版本可能不同。
- 管理命令核对本地实例标识，遇到旧版或未知实例会退出。端口绑定和数据目录锁位于任务恢复之前，防止重复启动打断原有任务。异常退出后系统会释放锁，无须手动删除锁文件。
- stop 和 restart 遇到排队、执行、验收或仍在清理的任务会拒绝停机。请等待任务结束或在任务中心接口明确取消。待审批计划会保留。管理命令不会强制结束进程。前台 Ctrl+C 和系统强制退出不受此保护。
- `GET /api/service/status` 和 `POST /api/service/stop?instance_id=当前实例标识` 都要求 Bearer 令牌。停机请求通过后返回 202，任务繁忙或实例不匹配返回 409。服务关闭期间拒绝新审批。
- 运行日志位于 `data/service.log`，单文件上限 1 MiB，保留 3 份历史日志。任务事件仍通过 `/api/tasks/{id}/events` 查看。若后台启动在日志初始化前失败，可用前台调试入口查看错误。

首次运行会在 data 目录创建本地随机令牌、SQLite 数据库和工作目录。访问 /api 下的接口需要 Bearer 令牌。在可信本机打开 /docs 可通过 Authorize 填入 data/token 文件内容。请勿将令牌或 data 目录发给他人。/health 不需要令牌。Swagger UI 的前端资源依赖外部 CDN，也可直接用下列 PowerShell 命令操作。

## 先看计划，再确认

```powershell
Set-Location D:\Agent_Hub\backend
$api = 'http://127.0.0.1:8765/api'
$headers = @{Authorization = 'Bearer ' + (Get-Content .\data\token -Raw).Trim()}
Invoke-RestMethod "$api/agents" -Headers $headers
$body = @{goal='用三句话介绍任务队列'; agents=@('deepseek')} | ConvertTo-Json
$t = Invoke-RestMethod "$api/tasks/plan" -Method Post -Headers $headers -ContentType 'application/json; charset=utf-8' -Body $body
$url = "$api/tasks/$($t.id)"
$t | ConvertTo-Json -Depth 8
```

确认执行者、外部服务和任务范围后再运行下段。每次确认都可能消耗账号额度。修改计划后须检查最新版并使用对应 revision。

```powershell
$approval = @{revision=$t.revision;allow_external_processing=$true} | ConvertTo-Json
Invoke-RestMethod "$url/approve" -Method Post -Headers $headers -ContentType application/json -Body $approval
$t = Invoke-RestMethod $url -Headers $headers
$t | ConvertTo-Json -Depth 8
Invoke-RestMethod "$url/events" -Headers $headers
```

任务异步执行。完成后运行以下命令查看所有文本产物。

```powershell
$files = Invoke-RestMethod "$api/files?task=$($t.id)" -Headers $headers
foreach ($file in $files) {
    Invoke-RestMethod "$api/files/$($file.id)/download" -Headers $headers
}
```

## 提交去重与重试预览

创建任务、自动规划和重试三个 POST 接口支持可选请求头 `Idempotency-Key`。每次新操作生成一个键。网络超时后重发同一个操作时保留该键及请求内容。键为 1 至 128 个 ASCII 字母、数字、下划线、点、冒号或连字符，三个接口共享同一命名空间。

- 首次成功返回 201。相同请求重发返回 200、响应头 `Idempotency-Replayed: true` 和原任务的**最新状态**。同键用于不同接口、不同原任务或不同请求内容时返回 409。未成功创建草案的请求不占用键。
- 不传键时每次提交独立创建草案。去重记录与任务一起保存在本地数据库，重启后仍有效。此机制只覆盖本机创建操作，第三方 Agent 已产生的费用或其他外部操作仍需核对。
- `GET /api/tasks/{id}/retry-preview` 可查看失败、取消或中断任务的已完成步骤、外部 Agent 派发记录和沙箱尝试次数。该查询不会创建草案或执行任务。派发记录无法证明第三方已经收到请求或完成操作。
- `POST /api/tasks/{id}/retry` 返回带有 retry_summary 的待审批副本，批准后从头执行。普通工作空间的输入副本与新任务在同一事务中写入。授权项目仍保留版本冲突检查。

用同一份请求演示重复提交。示例需要已注册且可用的 codex，创建的草案不会自动执行。

```powershell
$headers = @{
    Authorization = 'Bearer ' + (Get-Content .\data\token -Raw).Trim()
    'Idempotency-Key' = [guid]::NewGuid().ToString()
}
$body = @{ goal = 'Review the plan'; agents = @('codex') } | ConvertTo-Json
1..2 | ForEach-Object {
    Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8765/api/tasks/plan' -Headers $headers -Body $body -ContentType 'application/json' |
        Select-Object id,status
}
```

## 数据检查与升级

`.\service.ps1 verify` 可在服务运行时使用，读取单个 SQLite 快照，检查 quick_check、任务 JSON、工作树归属、依赖缓存摘要、构建产物引用、工作空间版本和步骤产物引用、去重记录，以及 files 表中每个文件的大小和 SHA-256。报告最多显示 20 条问题示例。此命令不启动调度、不迁移数据库、不修复或删除文件，也不会检查未登记文件。首次启动前没有数据库时返回 2。

0.5.1 首次启动会在原有数据库上新增 submissions 表、任务状态索引和更新时间索引，并将 SQLite user_version 更新到 5。0.6.0 增加 agent_health 表，结构版本更新到 6。0.7.0 增加 extensions 表，结构版本更新到 7。0.8.0 增加工作树、依赖缓存和构建产物表，结构版本更新到 8。verify 兼容结构版本 4 至 8。服务遇到更新的数据库结构会拒绝启动。升级前可在后端完全退出后备份整个 data 目录，妥善保护其中的令牌和项目数据。

## Agent 健康检查

GET /api/agents 和 GET /api/agents/{id} 只读取本机状态和上次探测结果。POST /api/agents/{id}/health-check 不带请求体时保留原安装检查行为。以下示例真实调用一次指定 Agent，可能产生费用。先将 codex 替换为已注册的 Agent ID。

```powershell
Set-Location D:\Agent_Hub\backend
$base = 'http://127.0.0.1:8765/api'
$headers = @{Authorization = 'Bearer ' + (Get-Content .\data\token -Raw).Trim()}
$agentId = 'codex'
$probe = @{allow_external_processing = $true; timeout = 45} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$base/agents/$agentId/health-check" -Headers $headers -ContentType 'application/json' -Body $probe
```

探测在临时目录发送一次随机回显请求，无项目输入，无自动重试。timeout 为 1 到 120 秒，默认 45 秒。CLI 沿用本地账号与原有权限。服务只保存时间、耗时和结果码，不记录回显内容或 CLI 诊断原文。请求返回 HTTP 200 时仍应读取 last_probe.ok。探测只能确认当前配置下的端到端调用，不能据此确定账号余额、具体供应商或登录失败原因。

- available 表示 CLI 文件是否存在。health 为 unknown、checking、healthy、unhealthy、stale、missing 或 disabled。routable 表示是否具备调度资格，具体分配还取决于并发与授权。
- 同一适配器的别名共享检测结果和并发名额。探测占用一个执行名额，忙碌或禁用时返回 409。探测过程中服务管理命令拒绝停机。
- 探测失败后 5 分钟内暂停向该适配器分派任务。可主动复测，成功后立即恢复。过期后结果标为 stale，解除本次探测的限制。没有后台定时调用。

## 断点续跑

已审批且进入 FAILED、CANCELLED 或 INTERRUPTED 的任务可以请求续跑。服务重启不会自动重新调用状态不明的外部步骤。使用上面的 $base 和 $headers 先查看预览。

```powershell
$taskId = '替换为原任务ID'
$preview = Invoke-RestMethod -Uri "$base/tasks/$taskId/resume-preview" -Headers $headers
$preview | ConvertTo-Json -Depth 6
```

核对 reuse 中的已完成步骤、pending 中的剩余步骤、review_required 和新增调用预算 additional_calls。check_external_state 列出的步骤可能已经在外部产生费用或写入，先到相应服务核对。以下命令会立即批准并执行剩余工作，只有在接受预览列出的全部权限和调用预算后才运行。

```powershell
$approval = @{
    revision = $preview.revision
    confirm_replay = $true
    allow_external_processing = $preview.requires_external_processing
    allow_tools = $preview.requires_tools
    allow_mcp = $preview.requires_mcp
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$base/tasks/$taskId/resume" -Headers $headers -ContentType 'application/json' -Body $approval
```

- 续跑沿用原任务 ID，增加 revision 并记录 RESUMED 事件和 resumptions。已完成的步骤保留原输出文件、版本和消息。验收中断时可单独重新验收。后续验收仍可按原策略要求返工。
- 已用调用次数不清零。原预算不足时只补足剩余步骤和一次必要验收，额外返工预算不重置。确认范围包含整个计划所需的外部处理和工具权限。重复使用旧 revision 会被拒绝。
- 服务在预览与提交时检查依赖、产物归属和校验和、版本冲突、已成功的工具记录和项目权限。若上一次运行仍在清理，请等待后重新预览。已拒绝的验收、验收预算耗尽或只记录了裁决却未应用的任务不可直接续跑。
- 续跑以已提交的步骤为单位。运行中断的单个步骤从头执行，无法恢复原 CLI 进程、容器或其临时文件。需要完整重做时使用 retry 新建待审批副本。

## 接入和调度

- 新数据库从空注册表开始。POST /api/agents/discover 检测本机路径，POST /api/agents 传入如 `{"id":"codex","adapter":"codex"}` 完成注册。四个内置适配器为 codex、claude、deepseek、agy。默认检查安装状态，可按需发起真实模型探测。禁用会阻止后续分派，要中断在途任务请另行取消。
- 本机使用 npm 安装的 Codex、PATH 中的 Claude Code、D 盘 dsh 桌面版和 ../phase0/bin/agy.exe。DeepSeek 使用 ../phase0/account.yml 的账号路线，Claude Code 验证时走 Magpie。路由提示来自本机初始配置，实际模型由各 CLI 当前配置决定。
- POST /api/tasks/plan 未提供 master 时按 agents 列表并行生成相同目标的步骤。省略 agents 时，普通任务选推荐的第一名，主 Agent 规划最多提供排名靠前的 4 个候选。第 1 版批准生成计划，第 2 版批准执行和验收。模型输出须通过结构、Agent 白名单和依赖校验。
- POST /api/tasks 可直接提交计划，例如 `{"goal":"数字计算","timeout":120,"steps":[{"id":"a","agent":"deepseek","instruction":"计算 33+12"},{"id":"b","agent":"codex","instruction":"将输入翻倍","needs":["a"]}]}`。每次最多 8 步，依赖需列在前面。只将直接上游文本结果交给下游。全局最多 4 路，每种运行时最多 1 路。超时按每步计算，取值 5 到 600 秒。上下文超出适配器限制会失败。
- GET /api/tasks/{id}/plans 查看版本，PUT /api/tasks/{id}/plan?revision=1 用完整计划替换待确认草案。POST /api/tasks/{id}/cancel 取消，POST /api/tasks/{id}/retry 新建待审批副本并从头执行。重复执行可能产生费用。重启时恢复排队任务，执行中任务标为 INTERRUPTED，不盲目重放。
- GET /api/tasks/{id}/stream 通过 SSE 推送事件类型，不输出模型思考内容。支持 after 或 Last-Event-ID。到达待审批或终态时结束，批准后重新连接。GET /api/audit 查看最近 200 条操作事件。
- COMPLETED 表示技术执行成功，内容质量仍需人工验收。结果以 UTF-8 文本保存，下载前复核 SHA-256。任务、计划、审批、文件元数据和事件保存在 SQLite WAL 数据库。采用 Python 自带 sqlite3，暂未接入 Alembic。

## 主 Agent 和结果验收

以下请求可提交至 POST /api/tasks/plan。示例允许 Codex 和 DeepSeek 接收任务文本，DeepSeek 还会收到每一步的完整结果。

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

指定 master 时默认由它验收，默认没有备用 Agent，额外允许两次调用。手动计划和普通并发任务可显式添加 supervision 开启同一套机制。修改草案时省略 supervision 会沿用原有执行计划的验收设置，显式传 null 可关闭。第一个规划请求单独计一次调用。执行阶段上限为原步骤数加一次验收再加 extra_calls（0 到 10），限制 CLI 调用次数，无法限制厂商实际费用或单次模型内部调用次数。

1. POST /api/routing/preview 传入 goal 和可选 agents，返回类别、负载、样本和排序。PUT /api/agents/{id}/profile 可提交 `{"skills":["code","review"]}`。支持 frontend、review、architecture、code、writing、planning、analysis 和 general。默认标签为可调整的经验值。按关键词分类，匹配加 40 分，近 30 次同类技术执行的成功率按 (成功数 + 2) / (样本数 + 4) 平滑后乘 40，繁忙减 15。任务详情中的 ranking 和 rationale 展示候选及模型提供的分工说明。
2. 明确失败时优先在批准的 fallback_agents 中按步骤类型重新选择，无可用替代时可原地重试一次。超时或外部状态不明不自动重放。只分配已启用的本地适配器。
3. 工作步骤全部结束后进入 VERIFYING。验收者逐项返回布尔值和说明。accept 要求所有检查通过。revise 只重跑指定节点及依赖它的下游，保留无关分支，返工时提供旧稿和未满足的标准。supplement 只能提议追加一个依赖已有结果的步骤，进入 WAITING_APPROVAL，核对后按新 revision 确认或取消。补充审批期间不可覆盖计划。reject、非法判定、剩余预算不足均停止任务。支持最多 8 个业务节点，结果过长会触发上下文限制。
4. 通过 GET /api/tasks/{id} 查看 calls、call_limit、reviews、adjustments、steps 和 planning_record。每次调整有版本记录，旧稿保留供追溯。GET /api/tasks/{id}/plans 查看历史。最终交付文件从当前 steps 取 file_id，文件列表还包含计划、验收记录与旧稿。
5. 模型判断仍可能出错。完成后可用 POST /api/tasks/{id}/acceptance 提交一次独立人工意见，例如 `{"accepted":false,"comment":"需补充引用"}`。人工意见不会改写技术状态或自动触发外部调用。

## 消息、共享工作空间和文件版本

支持通过 Hub 在有依赖关系的步骤之间发送定向消息。工作空间可以跨任务复用。未指定 workspace_id 的写入任务自动获得独立空间。文件只通过后端读写，各 CLI 接收指定版本的 UTF-8 文本。原有纯文本任务仍然可用。

以下 PowerShell 示例创建一个共享空间，上传输入文件并生成待审批计划。先启动服务，运行后检查返回的 plan 和 routes，确认时再使用上文的 approve 命令。

```powershell
Set-Location D:\Agent_Hub\backend
$api = 'http://127.0.0.1:8765/api'
$headers = @{Authorization = 'Bearer ' + (Get-Content .\data\token -Raw).Trim()}
$opts = @{Headers=$headers; ContentType='application/json; charset=utf-8'}
$ws = Invoke-RestMethod "$api/workspaces" @opts -Method Post -Body '{"name":"协作报告"}'
$space = "$api/workspaces/$($ws.id)"
$source = @{path='brief.txt';base_version=0;content='为首次使用者写三条文件协作说明'}
Invoke-RestMethod "$space/files" @opts -Method Put -Body ($source | ConvertTo-Json)
$body = @{
    goal='交付一份简短的 Markdown 文件协作指南'
    workspace_id=$ws.id
    sources=@{'brief.txt'=1}
    steps=@(
        @{id='draft';agent='agy';instruction='根据需求写初稿，给编辑留言说明希望核对的内容';reads=@('brief.txt');writes=@('guide.md');send_to=@('edit')}
        @{id='edit';agent='codex';instruction='按留言审校并提交完整新版，回信说明修改';needs=@('draft');reads=@('guide.md');writes=@('guide.md');send_to=@('confirm')}
        @{id='confirm';agent='agy';instruction='根据回信和新版指南给出确认意见';needs=@('edit');reads=@('guide.md')}
    )
}
$t = Invoke-RestMethod "$api/tasks" @opts -Method Post -Body ($body | ConvertTo-Json -Depth 8)
$url = "$api/tasks/$($t.id)"
$t | ConvertTo-Json -Depth 8
```

运行结束后可查看消息、历史版本、差异并下载整个工作空间。

```powershell
Invoke-RestMethod "$url/messages" -Headers $headers | ConvertTo-Json -Depth 6
Invoke-RestMethod "$space/versions?path=guide.md" -Headers $headers
Invoke-RestMethod "$space/diff?path=guide.md&old=1&new=2" -Headers $headers
Invoke-WebRequest "$space/download?path=guide.md&number=2" -Headers $headers -OutFile ".\data\$($t.id)-guide.md"
Invoke-WebRequest "$space/export" -Headers $headers -OutFile ".\data\$($t.id)-workspace.zip"
```

- sources 固定授权的输入版本。reads 声明步骤所需文件，直接上游写入的版本优先。writes 限定输出，更新同名文件必须读取旧版并依赖上一写入者。若文件在审批前或执行期间被别人更新，返回 VERSION_CONFLICT。失败任务经 retry 后会将原始授权输入复制到新空间，重新审批，不覆盖旧成果。
- send_to 填写直接下游步骤 ID。回信通过后续步骤回到原 Agent。消息正文由 Agent 生成，发送者身份、版本、投递对象由服务端确定。消息接口支持 recipient 和 after 参数。current 表示发送步骤的产物仍有效，deliveries 表示接收方携带此消息完成了一次步骤。普通事件流不包含正文。未获批准的文件或收件人会导致 INVALID_HANDOFF。
- 用户可用 PUT /api/workspaces/{space}/files 提交文本，base_version 为当前版本号，新文件填 0。POST /api/workspaces/{space}/restore?path=guide.md&number=1&base_version=2 会将第 1 版复制为第 3 版。下载时不传 number 可取最新版。导出包含该空间所有最新文件，可能包括其他任务的文件和未验收草稿。
- 每步最多读取 8 个文件、写入 4 个，单个文件最多 16000 字符。文件名使用相对路径，例如 docs/说明.md。整次调用还受 CLI 上下文限制，超限会失败。验收者能看到各步骤生成文件的最终版本。普通步骤仍会收到直接上游文本答复，私有留言应只放在指定消息里。
- 目前按步骤完成时转发消息，不提供任意运行中进程间的即时聊天。仅支持文本文件。生成的代码作为文本保存，不自动执行。运行 `.\.venv\Scripts\python.exe live_collaboration.py` 会在独立测试库中实际调用 Antigravity 与 Codex 共三次，可能消耗额度。

## 权限边界

工作空间由后端管理。只有授权项目的 @sandbox 步骤可运行 Docker 命令，执行前逐项核对计划允许的文件、命令和脚本。Docker 隔离适用于这些命令。@mcp 步骤需要单独批准，所配置的 stdio 服务在宿主机运行。第三方 Agent CLI 仍在 Windows 上运行，使用原有账号和本机权限。Codex 使用只读模式，Claude Code 关闭内置工具，DeepSeek 和 Antigravity 仍受其原生权限设置影响。只提交可信且允许发送至对应服务的文本，避免秘密和敏感文件。取消无法保证云端同步停止。持有本机令牌的用户可以授权本机项目、查看所有空间并批准写回。令牌与业务数据在本机明文保存。

## 测试和验收

版本 0.2.0 的测试在 tests/test_supervision.py 中覆盖了备用 Agent、限定重试、并行分支保留、版本确认、无效验收结果、调用预算、重启和取消。以下命令可在本机查看已有的返工验收记录，不触发任何模型调用。

```powershell
Set-Location D:\Agent_Hub\backend
$api = 'http://127.0.0.1:8765/api'
$headers = @{Authorization = 'Bearer ' + (Get-Content .\data\token -Raw).Trim()}
$id = 'b9577a50425c42ecb16d7f82b1caea22'
$task = Invoke-RestMethod "$api/tasks/$id" -Headers $headers
$task.reviews | Format-Table revision, decision, target, reason
$task.adjustments | ConvertTo-Json -Depth 6
$task.steps | ConvertTo-Json -Depth 6
```

判断失败时先查看任务的 error 和 reviews。INVALID_VERDICT 表示验收响应格式、检查项或目标不合规，REVIEW_REJECTED 表示成果被判定不可交付，REVIEW_BUDGET_EXHAUSTED 表示剩余次数不足以完成整轮修订和复验。TIMEOUT 和 INTERRUPTED 需先核实外部执行状态。失败不会自动扩充预算。手动 retry 会新建另一份需要确认的完整任务。

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\ruff.exe check hub tests main.py live_check.py
```

自动化测试使用隔离数据库和测试执行器。另运行 `.\.venv\Scripts\python.exe live_check.py` 会实际调用四个 CLI 并消耗额度。实测四路均成功下载 557。正式本机数据库内保留一条 HTTP 验收任务 `d4d9c6b7c42241fdbbbe7d920c482af2`，DeepSeek 规划后暂停，第二次确认后两个步骤分别产出 45 和 90。

hub/workspace.py 管理文件版本与工作空间接口，hub/collaboration.py 负责消息、上下文分发和产物校验，tests/test_collaboration.py 覆盖协作流程及异常场景。
