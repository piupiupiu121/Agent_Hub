# 本地仓库、并行开发和构建产物

适用于后端 0.8.0。以下接口均使用已有的 Bearer 令牌。先按照 [沙箱指南](SANDBOX.md) 用 `POST /api/projects` 登记项目，指定允许读取和写入的文件、Agent、命令和脚本。`P` 表示返回的 workspace_id，`W` 表示后续创建的子工作空间 ID。

## 从同一提交并行开发

使用有提交历史的可信本地 Git 仓库，登记目录必须是仓库根目录。提交身份需在仓库本地配置 user.name 和 user.email。后端忽略系统及全局 Git 配置，关闭钩子和签名，拒绝自定义过滤器、合并驱动等配置。请避免在操作期间从其他工具切换分支或修改索引。Git 在宿主运行，工作树包含完整检出内容，Agent 仍只接收授权快照。

1. `GET /api/projects/P/git` 查看当前 head、工作区变化、本地分支、最近 20 条提交和受管工作树。先处理未提交变更。若项目登记后基线已变化，应重新登记。
2. 对每个已授权的 Agent 分别调用 `POST /api/projects/P/git/worktrees`，例如 `{"agent":"a","head":"完整提交哈希","confirm_create":true}`。服务在仓库同级创建 agent-hub-wt-… 目录及 hub/a-… 分支，校验文件基线。每个工作树仅授权一个 Agent。
3. 在各自的 W 下使用返回的 sources 创建并审批任务。不同任务可并发运行，同一运行环境的 Docker 步骤仍会排队。测试通过后，对每个文件使用 `GET /api/projects/W/diff?task=任务ID&path=文件名&version=版本` 和 `POST /api/projects/W/apply` 确认写回。
4. `GET /api/projects/W/git/review` 检查 diff、new_files、路径和摘要。用 `POST /api/projects/W/git/commit` 提交 `{"message":"完成模块修改","digest":"本次预览摘要","confirm_commit":true}`。暂存区有改动、分支被切换、出现未授权修改或摘要过期时会拒绝提交。
5. `POST /api/projects/P/git/merge-preview` 传入 `{"left":"工作空间A","right":"工作空间B"}`。需要支持 merge-tree --write-tree 的 Git。预检只比较已提交的两个分支，可能写入 Git 对象。检查 conflicts 和相对左分支的 changes。有冲突时需人工处理。无冲突时将原请求加上 digest、message、confirm_commit 为 true，发送到 `POST /api/projects/P/git/integrate`，生成双亲提交和独立的 hub/integration-… 分支。集成结果仍需单独测试。服务不切换主分支，不推送到远程。
6. 任务结束后用 `DELETE /api/projects/W/git/worktree?confirm_remove=true` 清理。工作树须干净，包括被忽略的文件。清理会撤销子项目授权并保留分支及历史记录，仍可用原 W 进行分支预检。请在撤销主项目授权之前清理工作树。撤销授权本身不会删除磁盘目录。

## 导入和复用离线依赖

在可信环境准备好与 Linux 沙箱兼容的依赖。将清单登记为项目文件，并在使用缓存的步骤中列入 reads。缓存只在选择 cache_id 时注入。

| kind | 项目根目录下的依赖目录 | 必需清单 | 适用环境 |
|---|---|---|---|
| npm | node_modules | package.json 和 package-lock.json | Node.js、npm |
| python | vendor | requirements.txt | Python 纯 Python 包 |
| maven | maven-repository | pom.xml | Maven，镜像内仓库作后备 |

- `POST /api/projects/P/caches` 传入 `{"kind":"npm","confirm_import":true}`。同一项目、清单和内容重复导入会返回原 ID。`GET /api/projects/P/caches` 列出大小、清单摘要和内容摘要。
- `POST /api/projects/W/caches/父缓存ID/copy?confirm_copy=true` 将直接父项目的缓存复制到匹配的子工作树，任务使用返回的新 ID。副本独立占用存储，可分别删除。
- `DELETE /api/projects/P/caches/缓存ID?confirm_delete=true` 删除缓存。运行中引用会阻止删除。准备续跑的任务可能仍需要原缓存，请保留到验收结束。
- 单份最多 4096 文件、16 MiB 原始数据。跳过隐藏项和 __pycache__，包括 npm 的 .bin。拒绝链接、部分敏感文件名和不支持的路径。依赖内容本身需自行审查，清单校验无法证明包的来源。容器不联网安装，受 noexec 和基础镜像限制，依赖原生程序或安装脚本的项目可能无法运行。

## 保存与传递二进制文件

`POST /api/projects/P/run-plan` 可加 artifacts 和 cache_id。多步骤任务在 steps 中声明输出及直接下游输入，例如以下两个步骤。

```json
[
  {"id":"build","agent":"@sandbox","tool":"node.run","script":"build.js","instruction":"打包","reads":["build.js","package.json","package-lock.json"],"cache_id":"替换为32位缓存ID","artifacts":["out.bin"]},
  {"id":"check","agent":"@sandbox","tool":"python.run","script":"check.py","instruction":"检查文件","needs":["build"],"reads":["check.py"],"artifact_inputs":{"out.bin":"build"}}
]
```

路径相对于 /work，必须是确定的普通文件，不能使用通配符。java.compile 输出到 classes 目录，Maven 包一般位于 target。每步最多声明 8 个输出，合计 8 MiB，缓存和上游输入合计最多 24 MiB。文件缺失、链接或超限会使步骤失败。成功后保留版本，不自动写入宿主项目。

- `GET /api/tasks/T/artifacts` 查看各轮文件、运行 ID、大小、SHA-256 和 current。
- `GET /api/tasks/T/artifacts/文件ID/download` 下载指定版本。
- `GET /api/tasks/T/artifacts/export` 导出当前版本 ZIP，按步骤 ID 分目录。

缓存和产物会增加后端备份大小。请另行备份本地仓库和工作树，恢复后端数据不会恢复 Git 文件。使用 `.\service.ps1 verify` 检查存储一致性。
