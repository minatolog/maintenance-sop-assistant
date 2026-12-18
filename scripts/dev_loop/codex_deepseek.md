# Codex 与 DeepSeek 协作

## 本机派工和结算示例

在仓库根目录按[开发流程](../../WORKFLOW.md)操作。命令按阶段选用。登记会返回本轮目录，已登记则沿用该目录。

```sh
D=$(.venv/bin/python scripts/dev_loop/team.py start "导出检索结果。AC1 DeepSeek 实现与测试 90%，字段与已批准样例一致。AC2 Codex 复验 10%，检查空结果和越权访问。")
```

在返回的目录单独准备 `brief.md`。核对脱敏简报和随请求附上的 WORKFLOW.md 后再发送。每次实际派工有费用。检视候选差异，在本地应用并独立复验。

```sh
.venv/bin/python scripts/dev_loop/team.py send < "$D/brief.md"
```

其他途径发生的真实调用才补录。将示例编号换成唯一编号。标准输入提供单次 usage 对象，保留输入、输出、总量和缓存命中读数。仅在确有调用且缺读数时传 `null`。

```sh
.venv/bin/python scripts/dev_loop/team.py record dev abc123 < usage.json
printf '%s' 'null' | .venv/bin/python scripts/dev_loop/team.py record product p123
```

有有效回执且采用了成果时执行

`.venv/bin/python scripts/dev_loop/team.py finish --adopted "采纳范围" --verified "复验结果"`

未采用、未派工或阻塞时改用

`.venv/bin/python scripts/dev_loop/team.py finish --reason "未派工或阻塞原因" --verified "已做验证与未验证项"`

## 用量与复核

纯问答或刷新预览执行 `.venv/bin/python scripts/dev_loop/team.py usage`。工作目录为 `tmp/dev_loop/runs/<turn_id>/`。找不到日志时，在所有子命令前加同一个 `--turn` 编号。用量缺失保留未知。原会话重算示例为 `.venv/bin/python scripts/dev_loop/team.py --turn "$turn_id" usage`，其中 turn_id 取原轮次编号。

本机配置的 Stop 钩子只辅助核对与提醒。回归命令为 `.venv/bin/python -m unittest discover -s scripts/dev_loop`。

[旧版 Windows 脚本](dev_loop.ps1) 用 Claude 做审查，可能跳过测试仍退出 0，批准匹配偏松且未充分核对工作区，不能作为通过依据，须独立复验。
