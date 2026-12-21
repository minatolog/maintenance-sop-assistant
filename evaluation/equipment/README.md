# 维册手册问答评测

请自行准备 JSON 数组或 JSONL 题集，并在本地资料库中导入对应手册。每题需有唯一的 `id` 和问题 `query`。用 `golden_evidence` 记录预期证据，具体匹配规则见[评测脚本](../../backend/tests/eval_golden.py)。

从仓库根目录运行以下命令，将示例路径换成实际路径。每次实验使用新名称，避免复用旧结果。

```bash
cd backend
python tests/eval_golden.py --dataset /path/to/cases.jsonl --exp local01 --bm25 --skip-judge
```

上述命令只用本地全文检索。去掉 `--bm25` 可使用已建好的向量索引和本地重排模型。加上 `--live` 会调用 DeepSeek 生成回答，去掉 `--skip-judge` 会调用模型评分。两者都可能外发问题、答案或手册内容并产生费用。自定义裁判地址需单独设置 `JUDGE_API_KEY`。

结果写入 `evaluation/runs/<实验名>/`，包括预测、评分、汇总和错误案例。请勿提交含业务内容的题集、数据库或实验结果。
