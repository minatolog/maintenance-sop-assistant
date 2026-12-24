# 维册 RAG 评测工作台

## 启动与使用

使用项目现有 Python 环境和 backend 依赖。在 commercial-property 根目录执行以下命令。

```sh
.venv/bin/python backend/eval_dashboard.py
```

打开 [本机工作台](http://127.0.0.1:8022/)。无需启动问答网站。只查看历史结果时，仅需本地 evaluation/runs/ 数据。运行新评测须按原脚本要求准备 data/ 中的黄金集和已入库的设备资料。历史结果、数据库、日志和密钥均不随 Git 分发。

1. 按汇总文件修改时间倒序选择当前实验。选择对比基线后，每张卡显示基线值和当前减基线的差。百分比差用百分点，耗时差用毫秒。题号不同或配置不同会提示。即便题号相同，题文、索引和模型版本也可能变化，比较前请核对实验记录。
2. 切换题型或设备文档，输入部分名称筛选，点列标题切换升降序。窄屏可横向滚动。旧版缺少 by_doc 时保留空态。
3. 在单题分析中按题号、问题、题型或行为判定筛选。点击问题查看回答、参考答案、裁判理由、要点和可展开的检索原文。行为未达标仅指 behavior_pass 为 false。检索片段不等同于回答实际引用的片段。
4. 新建评测先选择黄金题集，再选择首题、全部样本或任一文档组。默认本地 BM25，另一种本地模式使用引擎默认检索，两者都跳过裁判。在线模式使用 --live 和原脚本默认裁判，需要配置 DeepSeek 及相应裁判凭据。确认后会发送资料并可能计费。
5. 页面轮询任务状态，完成后自动选择新实验。命令行另跑的实验点击刷新后从列表选择。失败时检查 evaluation/runs/ 对应实验目录的 engine.log。日志可能含敏感内容，仅供本机排查。

## 设计与接口

独立 FastAPI 服务仅监听本机，沿用静态 HTML、CSS 和原生 JavaScript。仅挂载 frontend/evaluation/。不接入主站。保留 app.equipment.ask 和 ragkit，评测脚本与工作台共用 backend/eval_catalog.py 解析题集及归组。仅供受信任的本机用户使用，无账号隔离，勿代理到公网。

| 接口 | 作用 |
| --- | --- |
| GET /api/datasets | 每次打开新建评测时扫描本地题集，返回相对路径、总题数和各文档题数 |
| GET /api/runs | 每次扫描 evaluation/runs/，返回 items 和 skipped。未生成有效 summary.json 的目录不进入下拉列表 |
| GET /api/runs/{name} | 返回 summary、ids、rows、warnings。按 id 合并 predictions.jsonl 与 scored.jsonl，后者优先。基线使用 ?cases=false 省略行内容 |
| POST /api/jobs | 同源请求带 X-Eval 头，值为 start。JSON 字段 dataset 为列表返回的路径，scope 可为 one、document、all（旧接口兼容 doc09），document 模式另传 document 分组名，mode 可为 local、dense、live。返回 202 和新实验 id，并发请求返回 409 |
| GET /api/jobs | 当前服务最近一次任务的 status 为 idle、running、done 或 failed。total 取 config.json 的 case_ids 数量，predictions 与 scored 取两个 JSONL 的已写入行数 |

服务单进程运行，一次启动一个子进程。使用新目录和固定参数，不接受任意命令、输出路径或密钥。进度按推理与算分各占一半显示，不能据此估算剩余时间。服务重启会丢失任务跟踪，运行中应保持服务开启。已有结果保留在磁盘。任务完成依据为脚本成功退出且可读取汇总。

## 统计口径

总览、题型、设备文档直接读取 overall、by_category、by_doc。历史实验沿用已保存的分组，新实验按下文的目标文档规则归组。缺失数值显示为 —，引擎记录的数字 0 原样显示。

| 展示 | summary 字段 |
| --- | --- |
| 行为达标、综合正确性 | behavior_pass_rate、correctness_5（满分 5） |
| 文档命中、证据覆盖 | doc_hit、evidence_recall |
| 忠实度、要点覆盖 | faithfulness、key_point_recall |
| 全库无资料题拒答 | refusal_acc_state 统计 missing 或 choose，refusal_acc_judge 统计有裁判结果时的拒答正确性 |
| P95 与生成 Token | p95_latency_ms、total_answer_tokens。后者不含裁判调用，不代表总费用 |

## 开发与验收记录

- 第一阶段核对脚本、实验目录和字段，新增 backend/eval_dashboard.py。通过 API 执行首题本地评测 web_20261222_161656_665276，推理和算分各 1 条。
- 第二阶段实现 frontend/evaluation/ 的总览、基线差值、分组、单题弹窗与执行进度。Chrome 实测 1360 × 900 和 390 × 844。手机页面宽度 390，表格内部可滚动。浏览器启动 web_20261222_161859_f049da，资料 09 本地 BM25 推理与算分各 10 条，自动打开结果。
- 第三阶段核对 v4_1_all100 与 v4_opt_all100。行为达标率从 86% 到 89%，正确性从 4.33 到 4.41，证据覆盖从 89.17% 到 89.35%。当前实验筛出 11 道行为未达标题，展开其中一题的第 9 页检索证据。设备文档共 10 组，排序后搜索客梯得到 1 组。6 个旧实验无 by_doc，已用 baseline_doc09_native 验证提示与刷新。
- backend/tests/test_eval_dashboard.py 的 4 项测试通过，覆盖静态资源、空目录与无效汇总、启动参数与并发保护、18 份本地汇总和对应评分字段核对。无历史数据时最后一项跳过。未发起在线付费调用，未新跑向量模式和全量百题。

复测命令如下。

```sh
PYTHONPATH=backend .venv/bin/python -m unittest discover -s backend/tests -p test_eval_dashboard.py -v
node --check frontend/evaluation/dashboard.js
```

## 后续增加手册

1. 先在维册资料库上传手册，确认已完成索引。尽量将同次评测的手册放在同一工作区，原脚本每次只自动选择一个 owner，优先公共库。仅上传 PDF 不会产生黄金题或评测分数。
2. 可向原题集追加题目，也可在 data/ 下另存一份 JSON 数组或 JSONL。建议保留旧题集便于复测。参照[题目字段说明](../evaluation/equipment/README.md)，每题使用非空且唯一的字符串 id、非空 query，按真实资料填写参考答案、评分要点及 golden_evidence。题集至少一题含 golden_evidence 或 target_doc。重复题号或格式无效的文件不会列出。
3. 文档名以实际入库文件名为准。有证据时默认使用 golden_evidence 中的 doc_name，多文档按名称组合成一组。可用题目顶层字符串 target_doc 明确指定归属，尤其适用于空证据拒答题。该字段只影响归组和选题，不充当检索证据。缺少归属时列为“未标注文档”。原始 5311 文件中 CASE-010 至 CASE-100 的整十题仅在前九题一致时沿用旧归属。另存为新文件时请显式标注这些拒答题。
4. 重新打开新建评测，选择题集和文档即可。网页显式传 --dataset 和按需传 --ids，不要求特定题号或固定题数。命令行运行新题集也请显式传 --dataset，原 CLI 自动发现仍依赖 CASE-081。只有无证据题的任务建议从 CLI 指定 --owner。
5. 新实验使用新分组，旧结果不重写。若需统一新旧统计口径，请用相同题集重跑。

扩展验收通过 5 项测试。浏览器实际选择第二份设备文档并完成 10 题本地 BM25 评测。另用原始 CASE-001、CASE-011、CASE-002 在临时目录跑原评测脚本，分别得到客梯 2 题、扶梯控制器 1 题。未添加虚构手册或题目。
