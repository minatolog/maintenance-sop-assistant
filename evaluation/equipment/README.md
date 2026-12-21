# 维册手册问答评测

请自行准备 JSON 数组或 JSONL 题集，并在本地资料库中导入对应手册。每题需有唯一的 `id` 和问题 `query`。用 `golden_evidence` 记录预期证据，具体匹配规则见[评测脚本](../../backend/tests/eval_golden.py)。

从仓库根目录运行以下命令，将示例路径换成实际路径。每次实验使用新名称，避免复用旧结果。

```bash
cd backend
python tests/eval_golden.py --dataset /path/to/cases.jsonl --exp local01 --bm25 --skip-judge
```

上述命令只用本地全文检索。去掉 `--bm25` 可使用已建好的向量索引和本地重排模型。加上 `--live` 会调用 DeepSeek 生成回答，去掉 `--skip-judge` 会调用模型评分。两者都可能外发问题、答案或手册内容并产生费用。自定义裁判地址需单独设置 `JUDGE_API_KEY`。

结果写入 `evaluation/runs/<实验名>/`，包括预测、评分、汇总和错误案例。请勿提交含业务内容的题集、数据库或实验结果。

## 用一条样例检查本机链路

在网页添加型号 `TEST-01`，设备名称填「测试展示柜」，类别选「使用手册」。上传 UTF-8 文本文件 `sample.txt`，内容为「TEST-01 测试展示柜整机保修期为 1 年。」。以下数字仅用于测试。

将下方代码块单独保存为仓库根目录下的 `data/sample.jsonl`，在 `backend/` 执行 `python tests/eval_golden.py --dataset ../data/sample.jsonl --exp sample01 --bm25 --skip-judge`。

```json
{"id":"CASE-001","category":"业务条件","query":"TEST-01 整机保修期多久？","doc_coverage":"完全覆盖","golden_evidence":[{"doc_name":"sample.txt","evidence_text":"整机保修期为 1 年"}],"expected_behavior":"依据手册回答","key_points":["整机保修期为 1 年"],"reference_answer":"整机保修期为 1 年。"}
```

检查 `evaluation/runs/sample01/summary.json` 的 `overall.doc_hit` 和 `overall.evidence_recall`。本例均应为 1。若已有同名文件，请改用唯一文件名并同步修改 `doc_name`。只有无资料问题时，脚本无法从文件名推断工作区，需提供 `--owner`。

## 如何解读结果

- **文档命中**按文件名、文件名主干或标题包含关系匹配。缺少 `golden_evidence` 的题不计入文档命中和证据覆盖。命中不能证明引用页正确。
- **证据覆盖**按字符三元组计算。每条标注与单条或合并后的检索文本比较，最高召回达到 0.45 即算覆盖，再按题求平均。
- **行为达标、忠实度和综合评分**依赖模型裁判。未启用裁判时不要把空值当零分。全库无资料的题请填写 `"doc_coverage":"全库无资料"`，状态拒答统计接受 `missing` 或 `choose`。
- **多轮追问**通过 `history` 数组传入，每条包含 `role` 和 `content`。默认已单独传递历史，`--with-history` 会额外把历史拼入问题文本。
- **复跑对比**请固定文档版本、题目、工作区、模型和检索设置。复用实验名会跳过已有预测。对照[历史结果](../../docs/rag.md#日志与效果评测)时，请区分同一题集调优与新手册的独立测试。
