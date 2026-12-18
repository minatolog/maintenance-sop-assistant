# 维册 RAG 评测集

这是当前「设备手册与维保查询」的小样本回归集，不是旧的商户评测集。`qa_cases.jsonl` 每行一题：

- `type: "answer"`：有明确手册依据。`terms` 是答案必须包含的关键词/数字（归一化空格与大小写后比较）；`sources` 是允许被引用的原页（标题子串 + 页码），只要被 `generation.citations` 指向的任一依据页匹配即可。
- `type: "refuse"`：应拒答或无设备可定位。`states` 列出可接受的 `state`（如 `missing` / `choose`）。

从 `backend/` 运行：

```bash
python tests/evaluate_rag.py                  # 离线：只检查召回/拒答，不调用 DeepSeek
python tests/evaluate_rag.py --live           # 真实调用 DeepSeek，检查答案关键词与引用页
python tests/evaluate_rag.py --live --json /tmp/report.json
```

当前 21 题：15 个有答案问题 + 6 个拒答/澄清问题。2026-12-17 本机四份手册 + `deepseek-flash` 实测 21/21（15/15 答案，6/6 拒答；31,837 product tokens）。这是小样本回归，不能推断任意问题或任意手册的正确率；新增题型应先加入本集再调整检索/提示词，避免只对现有样例调参。答案正确性的语义仍需人工核对原页。
