# Agent Hub 本机调度验证

2026-12-23 在 Windows 上使用 Python 3.13.15 完成一次四路并发和一次依赖汇总。原始结构化记录见 [本轮报告](runs/20261223-145524-826994/report.json)。测试只发送随机加法题。脚本会实际调用模型，复测可能消耗账号额度或产生费用。

| 运行时 | 本机接入条件 | 第一轮并发任务 | 耗时 |
|---|---|---|---|
| Codex CLI 0.160.0 | ChatGPT 登录，exec 临时会话，只读，忽略用户 config.toml | 341 + 222 = 563 | 31.52 秒 |
| DeepSeek Harness 0.2.1-rc.3 | D 盘 dsh 目录下的桌面版命令，headless 使用 account.yml 加载本机已有的 deepseek-account 配置 | 462 + 349 = 811 | 5.06 秒 |
| Antigravity CLI 1.6.3 | bin/agy.exe 以独立进程运行，读取 stream-json | 201 + 183 = 384 | 24.02 秒 |
| Claude Code 2.1.353 | 现有配置指向本机 Magpie 3425 端口，模型配置为 workbuddy/hy4flash-free | 300 + 148 = 448 | 7.82 秒 |

四路进程在约 2 毫秒内开始调度。并发阶段完成后，调度器读取 DeepSeek 和 Antigravity 的实际输出，交给新建的 Codex 任务。Codex 用 24.69 秒返回 1195，五项校验全部通过。耗时包含进程启动与网络等待，单次数据不适合用于模型排名。

## 复测

在 D 盘 Agent_Hub 项目根目录运行以下命令。第一条运行全部任务，第二条仅复测 Claude Code。

```powershell
python phase0/probe.py
python phase0/probe.py claude
```

可选名称为 codex、deepseek、agy、claude。选择 deepseek 和 agy 会追加汇总步骤，未选 codex 时使用 deepseek 汇总。每次生成独立 runs 子目录。脚本在进程退出后解析事件，检查退出码、结束事件及数值答案。超时上限为每个进程 100 秒，任一失败时脚本返回非零退出码。仅保留事件类型和合成任务结果。

## 环境与范围

- 首轮 Claude Code 因 Magpie 未启动而超时。复测前需确保本机 Magpie 已启动并监听 127.0.0.1:3425。仅验证 Claude Code 客户端链路，未核实上游最终模型身份。
- DeepSeek 默认 headless 路线缺少 API Key。account.yml 仅对本次命令生效，凭证由 Harness 自行管理。不要提交任何凭证。Harness 可能在用户目录保留会话。
- Antigravity CLI 通过 Google 官方 Windows 清单下载，文件 SHA-512 与 bin/manifest.json 一致。未改 PATH。bin 和 runs 均为本机文件，被 .gitignore 排除。
- 首轮 Codex 曾超时，复测通过时使用 --ignore-user-config。未证明自定义 MCP 配置是超时的根因。
- 此脚本仅供固定的合成任务使用。独立工作目录不提供操作系统级隔离。尚未验证任意输入、工具审批、文件写入、原生取消、会话恢复、断线重试、长时间并发或主 Agent 自主规划。
