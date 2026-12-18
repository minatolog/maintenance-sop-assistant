当前默认入口为 [Codex 与 DeepSeek 本机派工和结算](codex_deepseek.md#本机派工和结算示例)。下方为旧 Windows 工具，不能代替当前计量和交付检查。

# 可选的 Windows 开发脚本

[开发流程主纲领](../../WORKFLOW.md) · [项目主纲领](../../README.md) · [Codex 与 DeepSeek 协作示例](codex_deepseek.md)

这两个 PowerShell 脚本仅用于开发协作。项目的运行、测试与离线评测均不需要它们。它们会把任务和相关源码交给外部模型，消耗模型额度。仅在允许使用外部服务的工作区中主动运行。

## 使用前

- 两个脚本每次启动都从仓库根目录读取 `WORKFLOW.md`，缺失或空白时在调用模型前停止。新会话收到全文，同一次编码会话返工时沿用上下文。脚本只负责传入流程，最终验收仍须核对实际差异和测试证据。
- 准备 Git、Claude Code 命令行和 DeepSeek 凭据。脚本从环境变量或根目录 `.env` 读取 `DEEPSEEK_API_KEY`，Claude 审查使用独立登录。
- Windows 上的默认 Python 路径为 `D:/anacada/envs/commercial-agent/python.exe`。若本机不同，需同时核对脚本的命令白名单和默认测试命令。
- 在仓库根目录的 `tmp/dev_loop/` 准备本次任务单或复查要求。输入、报告、临时快照和运行日志都放在这个被 Git 忽略的目录，避免把一次性材料当作设计文档。

## 两种操作

```powershell
.\scripts\dev_loop\dev_loop.ps1 -TaskFile tmp\dev_loop\task.md -MaxRounds 3
.\scripts\dev_loop\dev_review.ps1 -PromptFile tmp\dev_loop\review-task.md -ReportFile tmp\dev_loop\report.md
```

- [编码循环](dev_loop.ps1)依次执行 DeepSeek 编码、本地测试、Claude 审查。默认最多三轮，可用 `-MaxRounds` 调整。退出码 0 表示脚本收到批准且测试退出码为 0，1 表示达到轮数上限，2 表示执行或工作区检查异常。使用[编码模板](coder_prompt.md)和[审查模板](reviewer_prompt.md)。
- [独立复查](dev_review.ps1)使用[复查模板](independent_review_prompt.md)，由 DeepSeek 生成报告。默认不覆盖已有报告。退出码 0 表示完成且未检测到改动，1 表示前置检查失败，2 表示执行异常、报告缺失或检测到改动。

脚本会核对工作区快照、HEAD、分支与 stash。允许 Python 执行意味着它仍能读写其他文件或调用网络，快照只能事后发现部分变化。请保护凭据和运行日志，提交前自行复核差异。
