# 本机项目与命令沙箱

## Docker 资源与工具注册表

在 backend 目录准备 Linux 容器镜像。Python、Node 和 Java 使用 Compose 中的摘要。Maven 使用本地构建的版本标签，构建时会访问 Maven Central，仅使用仓库内的固定示例。请勿将用户项目放入构建目录。

```powershell
Set-Location D:\Agent_Hub\backend
docker compose config --images | Sort-Object -Unique | Where-Object { $_ -match '@sha256:' } | ForEach-Object { docker pull $_ }
docker build -t agent-hub-maven:3.9-jdk21-v1 maven-sandbox
docker compose config -q
```

[工具注册表](hub/tool_registry.py) 定义可授权的命令和输入要求。GET /api/tools 返回 commands、各工具的 tools 元数据和各环境的 runtimes 状态。顶层 image 和 available 保留 Python 兼容语义。按工具查看 available，表示 Docker 能找到本地镜像。执行时禁止拉取镜像，不会回退到宿主机。

| 环境 | Compose 服务 | 命令 | 输入要求 |
| --- | --- | --- | --- |
| Python 3.13 | sandbox | python.check、python.run、python.unittest | .py 文件，测试发现 test*.py |
| Node.js 22 | sandbox-node | node.check、node.run、node.test | .js、.mjs、.cjs 文件，测试使用 Node 默认发现规则，如 calc.test.js |
| npm | sandbox-npm | npm.test、npm.build | 根目录 package.json 与所需源码，分别执行 test、build 脚本 |
| JDK 21 | sandbox-java | java.compile、java.run | 编译全部选中 .java 文件，运行使用单文件源码模式 |
| Maven 3.9 / JDK 21 | sandbox-maven | maven.validate、maven.compile、maven.test、maven.package | 根目录 pom.xml 及对应 src 目录下的文件 |

所有 .run 命令都要求 script 同时列入项目 scripts 和步骤 reads。npm 和 Maven 可执行项目定义的脚本或插件，授权前需检查相应清单。npm 不下载依赖，默认适合仅依赖内置模块及随步骤提供源码的项目。Maven 使用离线仓库，支持默认 JAR 生命周期和 [JUnit Jupiter 5.11.4 示例](maven-sandbox/pom.xml)。缺失依赖会导致步骤失败。

例如项目授权 node.run 和 npm.test，并将 app.js 列入 scripts 后，可以在计划中使用以下 steps。每一步都需要声明完整输入。

```json
[
  {"id":"app","agent":"@sandbox","tool":"node.run","instruction":"运行入口","script":"app.js","reads":["app.js","package.json"]},
  {"id":"tests","agent":"@sandbox","tool":"npm.test","instruction":"执行项目测试","needs":["app"],"reads":["package.json","app.js","app.test.js"]}
]
```

不同环境可在调度并发上限内并行，同一环境的步骤排队运行。每步启动独立的临时容器，退出自动清理。Node 与 npm 共用基础镜像，各有独立服务。通过标准输入传入 reads 选定的文本快照及显式指定的离线缓存和上游产物，不挂载宿主目录、账号或 Docker 套接字。仅显式声明的构建产物可跨步骤传递，见[并行开发指南](DEVELOPMENT.md)。

所有容器使用 UID 65534、只读根文件系统、无外部网络、1 CPU 和 32 MiB 的 /work 临时盘。新增服务另有独立的 32 MiB /tmp。Python、Node 和 npm 限制为 192 MiB 和 32 个进程，Java 和 Maven 为 512 MiB 和 96 个进程。输出上限 16 KiB，执行时间取步骤超时和 60 秒的较小值，后端另留 5 秒用于启动和清理。

## 授权范围

所有 /api 接口都使用 README 中的本机 Bearer 令牌。建议先运行以下一次性示例。它在临时目录构造有错误的加法函数，调用 Codex 生成修正稿，在两个临时容器里编译和测试，确认内容后仅写回本次示例目录，再撤销授权。会消耗 Codex 额度。

```powershell
.\.venv\Scripts\python.exe live_sandbox.py
```

1. GET /api/tools 查看本机 Docker 镜像和工具清单。POST /api/projects 显式登记项目，并将 files 中的现有文件复制成版本 1。以下是请求示例，请使用真实的本机项目目录。

```json
{
  "name": "Python 加法示例",
  "root": "D:/Projects/add-demo",
  "files": ["calc.py","test_calc.py"],
  "writable": ["calc.py"],
  "agents": ["codex"],
  "commands": ["python.check","python.unittest","python.run"],
  "scripts": ["calc.py"],
  "confirm_local_access": true
}
```

files 最多 256 个 UTF-8 文本文件，单文件最多 256 KiB，合计最多 4 MiB。普通 Agent 每步最多读取 8 个文件，Agent 写入仍限单文件 16000 字符。项目级操作见 [平台操作指南](PLATFORM.md)。writable 是可写文件名清单。已存在的可写文件也要列在 files 中。新文件的父目录须存在。拒绝父级跳转、绝对文件名、符号链接、重解析点、硬链接及部分敏感文件名。文件名过滤不能识别内容中的秘密。授权期间使用固定快照，不自动跟踪本机变更。

2. 使用返回的 workspace_id、sources 创建计划。POST /api/tasks/plan 支持指定 master 规划，主 Agent 也须在 agents 授权范围内。以下为直接 POST /api/tasks 的手动计划示例。

```json
{
  "workspace_id": "替换为登记返回的32位ID",
  "goal": "修正加法并验证",
  "sources": {"calc.py":1,"test_calc.py":1},
  "steps": [
    {"id":"fix","agent":"codex","instruction":"修正 add 函数，只修改运算符","reads":["calc.py"],"writes":["calc.py"]},
    {"id":"check","agent":"@sandbox","tool":"python.check","instruction":"语法检查","reads":["calc.py"],"needs":["fix"]},
    {"id":"tests","agent":"@sandbox","tool":"python.unittest","instruction":"运行测试","reads":["calc.py","test_calc.py"],"needs":["fix","check"]}
  ]
}
```

python.check 编译选定的 Python 文本。python.unittest 使用标准库按 test*.py 发现测试，零测试或全部跳过视为失败。python.run 须指定 script 且脚本同时出现在项目 scripts 与步骤 reads 中。当前镜像仅含 Python 标准库。命令节点不会将产生的临时文件直接写回本机。命令输出可传递给依赖该节点的 Agent 和验收者，请检查数据去向。

3. 核对任务计划后 POST /api/tasks/{id}/approve。含工具步骤必须显式设置 allow_tools 为 true。含外部 Agent 时还须设置 allow_external_processing 为 true。纯本地测试可将其设为 false。主 Agent 规划完成后需再次批准新版本。工具节点、授权脚本和本轮允许的返工都会包含在计划审批范围内。

```json
{"revision":1,"allow_external_processing":true,"allow_tools":true}
```

4. GET /api/tasks/{id}/tools 查看环境、服务、镜像、容器名称、输入版本、退出码、耗时和输出。失败后任务停止，使用工作空间版本接口检查候选稿。未通过测试的候选文件不能通过本机写回接口提交。若已生成新的文件版本，重新创建计划时请更新 sources，避免过期版本冲突。

5. GET /api/projects/{workspace_id}/diff?task={id}&path=calc.py&version=2 返回差异、完整候选文本与 digest。仅对已完成任务、该任务中被成功的 python.unittest、node.test 或 maven.test 步骤实际选作输入的最新版文件开放写回。npm.test 只检查脚本退出状态，不能单独满足写回条件。测试报告来自项目运行输出，测试通过不能保证覆盖所有代码或证明生成内容安全。逐项核对完整内容后 POST /api/projects/{workspace_id}/apply。每次只写一个文件。

```json
{"task":"任务ID","path":"calc.py","version":2,"digest":"差异接口返回的摘要","confirm_write":true}
```

写回前再次检查授权、版本和本地文件内容。使用同目录临时文件替换已有文件，不提供任意删除。若本机文件有变更，停止并重新登记快照。请勿在操作时让其他进程并发替换项目目录。原始版本可从工作空间下载。POST /api/projects/{workspace_id}/revoke 撤销该项目授权并取消相关在途任务。撤销不会删除已保留的历史文件或日志。

## 验证

```powershell
$env:HUB_TEST_DOCKER = '1'
.\.venv\Scripts\python.exe -m pytest -q
```

参考 [Docker 运行选项](https://docs.docker.com/reference/cli/docker/container/run/)、[网络隔离](https://docs.docker.com/engine/network/drivers/none/) 和 [资源限制](https://docs.docker.com/engine/containers/resource_constraints/)。
