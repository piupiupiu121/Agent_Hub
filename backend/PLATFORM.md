# Agent Hub 0.8 操作指南

以下命令均在 Windows PowerShell 的 backend 目录运行。首次升级需执行 `uv sync --frozen --cache-dir .uv-cache`。先核对 `.\service.ps1 status` 返回的运行版本。旧进程如何切换见 [服务管理](README.md)。

## 加密备份和恢复演练

可在线备份本地 SQLite 数据，文件来自同一数据库快照登记的不可变版本。备份目录须已存在，文件名不能重复。以下操作不依赖后台服务。

```powershell
Set-Location D:\Agent_Hub\backend
$stamp = Get-Date -Format yyyyMMdd-HHmmss
$archive = Join-Path $HOME "agent-hub-$stamp.hub"
.\service.ps1 backup -Archive $archive
.\service.ps1 restore -Archive $archive -Destination (Join-Path $HOME "hub-check-$stamp")
```

密码在终端交互输入，至少 12 个字符，遗失后无法重置。使用 scrypt 派生密钥，Fernet 对归档加密并验证完整性。备份覆盖任务、项目授权、Agent 配置、动态工具记录、审计记录和版本文件。数据库及文件合计上限为 128 MiB，打包时需要内存及临时磁盘空间。归档输出所在磁盘需支持硬链接。

恢复只写入新目录。恢复目录含明文数据，应妥善保管。检查报告的 ok、checked_files 和 issues。恢复前仍在排队、运行或验收的任务会标为 INTERRUPTED，待用户检查后再续跑。恢复目录不会自动替换正式 data。正式切换时先停止后端，保留原 data 目录的副本，再把校验过的恢复目录作为 backend 下的新 data，执行 verify 后启动。启动时会生成新的本地 API 令牌。

备份不包含第三方账号、API 令牌文件、宿主机 MCP 启动配置、外部项目原目录、Docker 镜像、工作临时目录及服务日志。仅恢复自己信任的归档。切换后重新核对本地项目路径、写入范围和服务配置。

## 目录扫描与项目级 Docker 任务

扫描接口只返回候选文件名和大小，不自动授权、写回或运行命令。扫描过滤隐藏目录、依赖目录、构建缓存、链接、部分敏感文件名和未支持的扩展名。仍须自行检查文本是否包含秘密。单次最多 256 个 UTF-8 文件、单文件 256 KiB、合计 4 MiB。更大的仓库请选择具体模块或手动指定 files。

```powershell
$api = 'http://127.0.0.1:8765/api'
$headers = @{Authorization = 'Bearer ' + (Get-Content .\data\token -Raw).Trim()}
function Invoke-HubPost($Path, $Body) {
    Invoke-RestMethod -Method Post -Uri "$api/$Path" -Headers $headers -ContentType 'application/json; charset=utf-8' -Body ($Body | ConvertTo-Json -Depth 12)
}
$root = 'D:\Projects\example'
$scan = Invoke-HubPost 'projects/scan' @{root=$root;confirm_local_access=$true}
$scan.files
```

核对文件清单后，为一个包含 package.json 且定义了 lint 脚本的项目创建任务。自定义 npm 命令仅在隔离的 npm 容器中执行，格式固定为 npm --offline run 加脚本名。请检查 package.json 中的生命周期脚本。依赖须事先可用。

```powershell
Invoke-HubPost 'tools' @{id='custom.lint';npm_script='lint'}
$project = Invoke-HubPost 'projects' @{
    name='Lint demo'; root=$root; files=$scan.files
    commands=@('custom.lint'); confirm_local_access=$true
}
$task = Invoke-HubPost "projects/$($project.workspace_id)/run-plan" @{tool='custom.lint'}
$task.plan | ConvertTo-Json -Depth 12
```

run-plan 将该工作空间内全部最新已登记版本作为输入，创建待审批的单步任务。不会重新读取宿主目录。也支持内置 Docker 工具，运行入口需按 [沙箱文档](SANDBOX.md) 授权 script。容器只保留本轮临时文件，返回执行报告，可按[并行开发指南](DEVELOPMENT.md)指定离线缓存和需导出的构建产物。仍禁止联网安装依赖。

```powershell
Invoke-HubPost "tasks/$($task.id)/approve" @{
    revision=$task.revision; allow_external_processing=$false; allow_tools=$true
}
Invoke-RestMethod "$api/tasks/$($task.id)/tools" -Headers $headers
```

GET /api/tools 查看注册表。PUT /api/tools/custom.lint/enabled?enabled=false 禁用，再传 true 启用。已有工具 ID 不能覆盖，修改脚本或目标时用新 ID 并重新授权。禁用后阻止后续分派，已在运行的任务需另外取消。自定义脚本成功退出不构成写回测试证据。

## MCP stdio 工具

仅使用可信本地服务。MCP 服务直接在宿主机上运行，具有该账号的本机权限，可能访问文件或网络。HTTP 请求不能指定可执行程序或命令行。每次发现或调用都会启动一个新的子进程。此版本提供 stdio 客户端，不支持远程 HTTP MCP 或把 MCP 服务注册成自主 Agent。

在 data/mcp-servers.json 中手动配置服务器，保留已有条目。参数使用绝对路径，避免把密钥写入参数。以下示例匹配仓库中的 [本地加法服务](examples/math_server.py)。

```json
{
  "math": {
    "command": "D:/Agent_Hub/backend/.venv/Scripts/python.exe",
    "args": ["D:/Agent_Hub/backend/examples/math_server.py"],
    "allow": ["add"]
  }
}
```

复用上方的 $api、$headers 和 Invoke-HubPost。发现操作需要确认启动，只展示 allow 中列出的方法和输入约束。登记时绑定服务配置摘要，配置更改后需重新登记为新 ID。摘要不校验磁盘上的程序本身。

```powershell
Invoke-RestMethod -Method Post "$api/mcp/math/discover?confirm_start=true" -Headers $headers
Invoke-HubPost 'tools' @{id='mcp.sum';server='math';method='add'}
```

在项目根目录预先准备 args.json，内容为 `{"a":17,"b":25}`。MCP 仅接受一个只读 JSON 文件的初始版本作为参数，不会发送整个项目或 Agent 生成的参数。按服务提供的 JSON Schema 验证参数，接收文本或结构化结果。工具输出上限为 16 KiB。

```powershell
$project = Invoke-HubPost 'projects' @{
    name='MCP demo'; root=$root; files=@('args.json')
    commands=@('mcp.sum'); confirm_local_access=$true
}
$task = Invoke-HubPost 'tasks' @{
    workspace_id=$project.workspace_id; sources=$project.sources; goal='Add'
    steps=@(@{id='sum';agent='@mcp';tool='mcp.sum';instruction='Add';reads=@('args.json')})
}
$task.plan | ConvertTo-Json -Depth 12
```

确认服务及参数后，再提交以下授权。若使用 resume 续跑，预览中 requires_mcp 为 true 时同样需要 allow_mcp。MCP 操作可能有外部副作用，续跑前请核对上次执行情况。

```powershell
Invoke-HubPost "tasks/$($task.id)/approve" @{
    revision=$task.revision; allow_external_processing=$true; allow_tools=$true; allow_mcp=$true
}
Invoke-RestMethod "$api/tasks/$($task.id)/tools" -Headers $headers
```
