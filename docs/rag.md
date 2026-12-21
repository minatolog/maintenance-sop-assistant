# 从手册到可核对的答复

[返回主纲领](../README.md) · [本地 API](http://127.0.0.1:8000/docs) · [评测集与脚本](../evaluation/equipment/README.md)

## 链路总览

```mermaid
flowchart TD
  A[企业数据源 PDF / Word / Excel / TXT / Markdown / HTML] --> B[文档解析与清洗]
  B --> C[按定位单元智能分块]
  C --> D[元数据与版本]
  C --> E[(SQLite FTS5 全文索引)]
  C --> F[(本地 BGE 向量)]
  Q[用户提问] --> I[意图识别与 Query 改写]
  Q -->|无设备：问候/能力/反馈| CH[对话兜底 DeepSeek 短回复]
  I --> K[BM25 关键词召回]
  I --> V[向量语义召回]
  E --> K
  F --> V
  K --> R[RRF 多路召回融合]
  V --> R
  R --> X[Cross-Encoder 重排]
  X --> C2[上下文去重与补全]
  C2 --> G{证据是否充分}
  G -->|充分| L[LLM 生成答案]
  G -->|不足| M[回退原页指引 / 拒答]
  L --> J[答案校验与来源引用]
  J --> U[返回用户]
  U --> Z[日志记录与效果评测]
```

- [ragkit](../backend/ragkit/) 只依赖解析、索引与模型库，不导入 Web 服务、设备型号或供应商。应用传入可信工作区、检索范围与设备词表。
- [intent.py](../backend/app/intent.py) 负责规则化的意图识别、设备标签清理和 Query 改写；[qa.py](../backend/app/qa.py) 负责证据门槛、提示词、调用 DeepSeek 和答案校验；[chat.py](../backend/app/chat.py) 只处理未解析到型号的问候/能力/系统反馈；[equipment.py](../backend/app/equipment.py) 把设备业务规则、SOP/联系人特殊分支与通用问答连起来。
- [pipeline.py](../backend/ragkit/pipeline.py) 编排 BM25、向量、RRF、重排和上下文；[rerank.py](../backend/ragkit/rerank.py) 使用本机 Cross-Encoder；[context.py](../backend/ragkit/context.py) 负责页级去重与补全。
- [API](../backend/app/api/app.py) 处理本机工作区、上传、原件预览和查询；[qa_log.py](../backend/app/qa_log.py) 写本地评测日志。[前端](../frontend/) 只消费服务结果，不包含手写设备答案。

## 输入、分块与元数据

1. [解析](../backend/ragkit/extract.py)按 PDF 物理页、Word 段落、Excel 工作表行、HTML 段落或文本段落生成定位单元（`loc`）。PDFium 同时负责文字解析和原页渲染；HTML 使用标准库 `HTMLParser`，跳过 `script/style/template/head` 等非正文内容，表格单元格用 ` | ` 连接。页码按文件顺序从 1 开始，可能与印刷页码不同。
2. [入库](../backend/ragkit/store.py)校验原件 SHA-256，按定位单元以 `380` 字符（`overlap=48`）分块，不跨物理页截断，保证每条引用可精确回跳原页；对复杂错乱表格或文字转曲 PDF，可通过 [apply_parsed.py](../backend/scripts/apply_parsed.py) 注入高保真页级补丁（保留原始 PDF 预览）。原件、片段、全文索引及可选向量在同一事务内发布。
3. 文件级 metadata 有型号范围 `scopes`、类别 `kind`、版本 `revision`、摘要 `sha` 和上传属性；片段保留 `file_id`、`loc` 与源文本。型号与可见范围先于召回过滤，最新版优先；旧版保留用于回看。
4. 全文索引按中文双字和英文/数字词构建 FTS5；[可选本地 BGE](../backend/ragkit/embedding.py) `BAAI/bge-small-zh-v1.5` 把查询和文档编码为归一化向量，按内积计算相似度。模型只从本地缓存读取，不联网下载。

## 意图识别与 Query 改写

本地无法确定型号时，可由[设备路由](../backend/app/router.py)结合最近 4 条消息与最多 15 张候选设备名片判断是否需要澄清、检索或闲聊。网页提交最近最多 6 条消息，接口最多接受 12 条。

`intent.plan(question, asset)` 是纯函数，返回 `intent`、`lexical_query`、`semantic_query`、`rerank_query`。意图优先顺序：`identity → sop → incident → contact → install → fault → maintenance → attribute → general`。

| 例子 | intent | 改写要点 |
|---|---|---|
| HSH-E 防护等级 | attribute | 关键词 `防护等级 IP 等级`；自然问句 `HSH-E 室外温湿度传感器的防护等级是多少？` |
| CR 水泵故障 | fault | 追加 `fault finding chart cause remedy`；自然问句按「故障查找表、故障原因和处理方法」改写 |
| 格兰富水泵保养 | maintenance | 追加 `maintenance service`；自然问句带 `maintenance` |
| CR 泵可以输送什么液体？ | general | 追加 `pumped liquids liquid applications`，并把完整设备名补进自然问句 |
| HSH-E 接线 | install | 追加 `wiring diagram installation`，自然问句按安装、接线与安全要求改写 |
| HSH-E 找谁 / 现场 SOP | contact / sop | 留给本地联系人 / SOP 分支，不调用模型 |

`lexical_query` 用于 BM25，`semantic_query` 用于向量召回和 Cross-Encoder（`rerank_query` 默认相同）。中文问英文手册时，关键词改写补英文检索词；重排使用自然问句而不是关键词串。Query 改写是确定性规则，可单测、可离线复跑，不额外消耗模型调用。

## 召回、重排与上下文

1. **BM25 关键词召回**：FTS5 按 `words(lexical_query)` 的中文双字与英文词做 OR 查询，取前 40 个候选。
2. **向量语义召回**：用本地 BGE 对 `semantic_query` 编码，在型号和可见范围内取相似度 ≥ 0.52 的前 40 个候选。
3. **RRF 多路召回融合**：两路各自按名次计分并求和
   `score = Σ 1 / (60 + rank)`（两路都命中则相加），取前 20 个融合候选。公式参考 RRF；同一候选保留 `bm25_rank`、`dense_rank` 和 `rrf_score`。
4. **Cross-Encoder 重排**：本地 `BAAI/bge-reranker-base` 对「重排问句 ×（标题 + 候选文本）」打分，取 sigmoid 概率；模型缺失或推理异常时保留 RRF 顺序并标记 `reranked=false`，请求不失败。实际排序不只看最高分：一页的 `group_score` 是该页候选前两个重排分之和，大于只拿一个高分的目录页。
5. **上下文去重与补全**：重排后先多聚合候选页并降权封面/版权/目录/致用户信等扉页噪声（`× 0.65`），再截取前 5 组页级上下文（按 `(file_id, loc)` 合并同页全部 chunk 并去除 overlap 重复）；随后对 Router `sub_queries` 或带多问号的长问句执行本地子查询补搜，并对前 4 组高分页通过 `expand_continuations` 自动补入跨页续表/连续步骤，总计封顶 8 组。`hits` 每组保留真实 chunk 元数据与页码，点击依据仍打开原页。
6. 单测在 `backend/tests/test_rag_pipeline.py`，覆盖 RRF 数值、重排与 `confidence`、重排回退、上下文合并、过滤与跨范围隔离。

## 证据充分性与拒答

[qa.py](../backend/app/qa.py) 的 `assess(hits, lexical_query, confidence)` 是本地门槛：

- 用 `words()` 取出改写后 query 的内容词（过滤问句虚词）；`coverage` 是这些词出现在页级 `hits` 文本中的比例。
- 返回语义优先的充分性判定：存在 Cross-Encoder 重排分时，`confidence < 0.20` 直接拦截；`confidence >= 0.65` 直接放行给 LLM 结合原文精判（允许模型主动拒答）；中间灰区 `[0.20, 0.65)` 或纯 BM25 降级时要求 `coverage >= 0.25`。同时返回 `coverage`、`missing`、`confidence`、`reason`。
- 证据不足时不调用模型。安装类问题回退到「打开安装原图并核对图注」或缺少安装说明的提示；故障/保养给出「现有文字依据不足…核对原页」；参数/一般问题明确拒答。
- 对多问句或跨章节场景，支持在主检索后基于 Router `sub_queries` 或本地多问号拆分做互补检索与跨页续接补全（封顶 8 页）。

## 生成与验证

- **普通问答（网页默认）**：前端请求带 `generate=true`。`ask()` 在证据充分时调用 `qa.generate()`，把问题、意图、改写问句和带标题/页码的证据编号交给 `ragkit.deepseek.complete`。成功返回 `method="deepseek"`、`text=answer` 和 `generation`；页面标注「AI 生成」。`/api/ask` 不传 `generate` 时默认 false，保留本地摘录/原页提示，方便离线调用和测试。
- 提示词要求只依据证据、中文回答、数字/单位/型号与证据一致、结论后用 `[n]` 标注、`citations` 只列实际使用的编号；安全、接线、故障排查和拆装只陈述证据并提醒授权人员核对原页，不能把安装说明当作现场 SOP。
- **答案校验与主动拒答**：`qa.generate()` 使用 `max_tokens=1400`、`allow_refusal=True`，允许模型在证据未记载具体参数/条款时返回 `sufficient=false, citations=[]` 主动诚实拒答；当手册未涵盖完整现场应急/运营处置时，要求显式分出 `【通用建议】` 段落并与手册依据严格隔离。`qa.validate` 检查答案长度（8–2400）、`citations` 合法性、正文 `[n]` 编号一致性，并对 `【通用建议】` 之前的证据段做严格数字校验（允许复述用户原问句自带型号数字与列表序号），不通过时自动触发 1 次带纠错提示的重试；仍失败则安全回退本地结果。
- **回退**：缺少密钥、网络失败、输出不合法或数字校验失败时保留本地结果；普通问答的 `generation_error` 和回退提示会在页面显示，结果不包含模型失败输出。缺密钥时普通问答仍可用，只是没有「AI 生成」。
- **隐私与发送范围**：普通问答会把用户问题和命中的**产品资料/安装说明/使用手册**摘录发给 DeepSeek；维保联系人/登记资料和现场 SOP 不进入该上下文。浏览器上传的普通手册也可能被发送；配置密钥即启用（网页默认），清空 `DEEPSEEK_API_KEY` 可关闭。报修建议仍是单独点击，且只允许已核验公开传感器资料，单独发送标准化报修问题和安全摘录。密钥不进入前端或日志。
- **报修分支**：`identity`、`incident`、`contact`、`sop` 先走本地设备/资料规则；有报修证据时显示登记状态与「用 DeepSeek 生成报修建议」按钮。普通问答的生成不替代这个安全点击。`report_evidence` 仍按公开 SHA、型号和安全语句筛选；`report.py` 的严格校验（型号、引用覆盖、禁止操作建议）保持原样。

### 无型号的对话兜底

`resolve()` 没有给出型号且没有型号错误原因时，`equipment.ask` 会交给 `chat.is_chat()`：

- 问候、致谢、能力/使用方式、对系统回复的反馈、询问是否能发图片等，不再经过型号门禁；有 `DEEPSEEK_API_KEY` 时由 `ragkit.deepseek.chat` 调 DeepSeek 纯文本回复（`intent=chat`、`method=deepseek_chat`、无引用、无 `hits`，页面显示「维册助手 · AI 生成」）；无密钥时用本地友好回复（`method=chat_local`），失败时同样回退。
- `HSH？` 这类不完整型号片段会进入对话层，由模型根据当前可用型号请用户补全（HSH-E / HSH-S 等），而不是重复固定拒答。
- 不含上述对话特征、但含“设备 / 型号 / 手册 / 水泵 / 传感器 / 消防栓 / 故障 / 参数 / 联系人 / 保修”等设备词的请求仍走原来的型号澄清/RAG 证据流程：例如“消防栓怎么用”仍是 `choose`，不会变成模型自由问答；带问候的能力问题（如“你好，怎么上传手册”）仍走对话层。
- 对话层只拿到当前型号列表、能力与边界提示，不拿手册/联系人，不做引用；不能回答设备事实。它不会凭空报出参数、电话或页码。聊天问题/回复同样写本地 `qa_log`。目前不支持直接发图片或 OCR，仅支持上传带文字层的 PDF/Word/Excel/TXT/Markdown/HTML。

## 日志与效果评测

每次 `/api/ask`（含选型、拒答和报错）会向 `data/equipment/qa_log.jsonl` 追加一条 JSONL；可用 `EQUIPMENT_QA_LOG` 改路径。记录包括时间、问题、state、intent、改写、mode、`reranked`、`confidence`、trace、充分性、命中页摘要、method、generation_error、引用、答案、耗时；不写 Cookie 或密钥。日志只在本机，可能含业务提问和答复，不应外发。

使用 [eval_golden.py](../backend/tests/eval_golden.py) 对本地黄金评测集运行端到端评测（原生模式，含检索指标与 LLM-as-a-Judge 忠实度/要点覆盖/行为达标/拒答准确）。准备要求、离线命令和云端调用范围见[评测指南](../evaluation/equipment/README.md)。

### 10 类商场设备 · 100 题黄金评测集实测进展（纯原生模式）

| 指标 | `baseline_all100_raw` | `v2_all100_opt` | **`v4_1_all100`（当前）** |
| --- | :---: | :---: | :---: |
| 型号误拦截（`state=choose`） | 7.0% | 1.0% | **0.0%** |
| 证据门槛通过（`qa.assess`） | 93.3% | 98.9% | **100.0%** |
| 文档命中率（`Doc Hit`） | 92.2% | 98.9% | **100.0%** |
| 文档排序（`Doc MRR`） | 0.92 | 0.99 | **1.00** |
| 证据覆盖（`Evidence Recall`） | 83.1% | 87.9% | **89.3%** |
| 忠实度（`Faithfulness`） | 99.4% | 99.7% | **99.9%** |
| 要点覆盖（`KeyPoint Recall`） | 76.3% | 84.5% | **86.8%** |
| 行为达标率（`Behavior Pass`） | 73.0% | 84.0% | **89.0%** |
| 无答案拒答（State / Judge） | 90.0% / 90.0% | 100.0% / 100.0% | **100.0% / 100.0%** |
| 综合得分（`Correctness /5`） | 4.04 | 4.44 | **4.41** |

## 接口检查

从网页打开资料库或调用 `GET /api/catalog` 建立工作区。后续沿用该 Cookie，写入和查询 POST 都需 `X-Equipment: local`。请勿把 Cookie 或原件发到外部。

| 路由 | 输入及用途 |
|---|---|
| GET /api/catalog | 型号、当前资料、厂家与个人登记 |
| POST /api/ask | JSON：`question`；消歧可传 `code`；`generate=true` 请求通用 RAG 模型答案；`deepseek=true` 请求公开传感器报修建议。后两者默认 false，网页普通提问会自动带 `generate=true` |
| POST /api/files | multipart：file、code、kind；新型号加 name 和 brand，现场 SOP 加 approved=true；HTML 支持 `.html`/`.htm` |
| POST /api/supplier | JSON：code、company、person、phone、source |
| GET /api/files/{id} | 可见的文件元数据、历史版本与片段 |
| GET /api/files/{id}/pages/{page} | PDF 原页 PNG |
| GET /api/files/{id}/original | 下载原始字节 |

`POST /api/ask` 的回答字段保留兼容：`state`、`asset`、`files`、`hits`、`mode`、`text`、`method`、`ref`、`report_available`、`generation`、`generation_error`；新增 `intent`、`rewrite`、`reranked`、`confidence`、`retrieval`、`evidence` 便于回看。`method` 可能是 `extract`、`page_notice`、`deepseek`、`deepseek_chat`、`chat_local` 或 `local_notice`（报修流程）；`intent=chat` 时无 `asset`、无 `hits`。

## 已知限制

- 解析不做 OCR、公式求值或自动翻译；扫描件需先补文字层。故障表为英文图片/表格时，回答依赖抽取到的文字和原页核对。
- 重排和向量依赖本机缓存；缺依赖或缓存会退化为 BM25/RRF，检索质量会下降但仍能拒绝无依据问题。查看响应中的 `reranked` 判断是否实际重排。
- 意图和同义词表是规则；新说法可能落为 `general`，需要补充词表并重跑评测。证据门槛是启发式，`0.20 / 0.65 / 0.25` 针对当前商场设备手册标定。
- 数字校验只验证答案中的数字出现在被引用摘录里，不能验证推理、单位换算或整句语义；模型答案必须对照原页复核，不能替代现场 SOP。
- 普通问答启用云端生成后，问题、近期对话、设备名片和命中手册摘录会离开本机到 DeepSeek；如资料不允许外发，应清空密钥或使用本地回退。
- 尚未验证真实浏览器退出/重启后 localStorage、真机、多浏览器、并发写入和更大语料。数据库原件未加密，当前没有团队登录、权限审批或多人共享。
