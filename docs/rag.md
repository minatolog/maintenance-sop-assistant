# 从手册到可核对的答复

[返回主纲领](../README.md) · [本地 API](http://127.0.0.1:8000/docs) · [评测集与脚本](../evaluation/equipment/README.md) · [实验与纠错日志](rag_experiment_log.md)

## 链路总览

```mermaid
flowchart TD
  A[企业数据源 PDF / Word / Excel / TXT / Markdown / HTML] --> B[文档解析与清洗]
  B --> C[按页或段落切分至最多 380 字符]
  C --> D[元数据与版本]
  C --> E[(SQLite FTS5 全文索引)]
  C --> F[(本地 BGE 向量)]
  Q[用户提问] --> T[型号匹配与按需模型路由]
  T --> I[规则识别意图与查询改写]
  I -->|现场 SOP 或联系人| LOCAL[本地登记查询]
  T -->|无设备：问候/能力/反馈| CH[对话兜底 DeepSeek 短回复]
  I --> K[BM25 最多 40 条]
  I --> V[向量召回最多 40 条]
  E --> K
  F --> V
  K --> R[RRF 融合取前 20 条]
  V --> R
  R --> X[Cross-Encoder 重排]
  X --> C2[主检索取 5 组并补全至最多 8 组]
  C2 --> G{证据是否充分}
  G -->|充分| L[LLM 生成答案]
  G -->|不足| M[回退原页指引 / 拒答]
  L --> J[答案校验与来源引用]
  J --> U[返回用户]
  CH --> U
  LOCAL --> U
  M --> U
  U --> Z[日志记录与效果评测]
```

- [ragkit](../backend/ragkit/) 只依赖解析、索引与模型库，不导入 Web 服务、设备型号或供应商。应用传入可信工作区、检索范围与设备词表。
- [intent.py](../backend/app/intent.py) 负责规则化的意图识别、设备标签清理和 Query 改写；[qa.py](../backend/app/qa.py) 负责证据门槛、提示词、调用 DeepSeek 和答案校验；[chat.py](../backend/app/chat.py) 只处理未解析到型号的问候/能力/系统反馈；[equipment.py](../backend/app/equipment.py) 把设备业务规则、SOP/联系人特殊分支与通用问答连起来。
- [pipeline.py](../backend/ragkit/pipeline.py) 编排 BM25、向量、RRF、重排和上下文；[rerank.py](../backend/ragkit/rerank.py) 使用本机 Cross-Encoder；[context.py](../backend/ragkit/context.py) 负责页级去重与补全。
- [API](../backend/app/api/app.py) 处理本机工作区、上传、原件预览和查询；[qa_log.py](../backend/app/qa_log.py) 写本地评测日志。[前端](../frontend/) 只消费服务结果，不包含手写设备答案。

## 输入、分块与元数据

1. [解析](../backend/ragkit/extract.py)按 PDF 物理页、Word 段落、Excel 工作表行、HTML 段落或文本段落生成定位单元（`loc`）。PDFium 同时负责文字解析和原页渲染；HTML 使用标准库 `HTMLParser`，跳过 `script/style/template/head` 等非正文内容，表格单元格用 ` | ` 连接。页码按文件顺序从 1 开始，可能与印刷页码不同。
2. [入库](../backend/ragkit/store.py)校验原件 SHA-256，普通上传按定位单元以 `380` 字符（`overlap=48`）分块，不跨物理页截断，保证每条引用可精确回跳原页；对复杂版面、多列表格、文字转曲或纯扫描 PDF，可通过离线 [mineru_batch.py](../backend/scripts/mineru_batch.py)（MinerU VLM 解析，超 180 页自动无损拆段并按物理页缝合）配合 [chunk.py](../backend/ragkit/chunk.py)（表格按行边界切分并自动重复表头、按真实标题分段）和 [apply_parsed.py](../backend/scripts/apply_parsed.py) 批量以新 revision 升级索引，同时完整保留原 PDF 预览、联系人与现场 SOP。原件、片段、全文索引及可选向量在同一事务内发布。
3. 文件级 metadata 有型号范围 `scopes`、类别 `kind`、版本 `revision`、摘要 `sha` 和上传属性；片段保留 `file_id`、`loc` 与源文本。型号与可见范围先于召回过滤，最新版优先；旧版保留用于回看。
4. 全文索引按中文双字和英文/数字词构建 FTS5；[可选本地 BGE](../backend/ragkit/embedding.py) `BAAI/bge-small-zh-v1.5` 把查询和文档编码为归一化向量，按内积计算相似度。模型只从本地缓存读取，不联网下载。

普通网页上传直接解析原文。分块器在长度上限的后半段寻找换行或句末，找不到时按上限截断。网页上传现场 SOP 时重叠为 0。此版本不自动识别章节层级，跨页续接发生在检索阶段。

**MinerU 离线清洗与结构化升级**　先备份数据库，再在 `backend/` 下执行：
- 批量解析 PDF：`python scripts/mineru_batch.py --pdf-dir /path/to/pdfs --parsed-dir ../data/mineru_parsed`（需配置 `MINERU_API_KEY`，>180 页自动拆段缝合）；
- 单文件或整目录结构化入库：`python scripts/apply_parsed.py ../data/mineru_parsed --mode struct --db ../data/equipment/manuals.sqlite`（自动识别 MinerU `blocks` 做表格保表头切块；纯文本或局部补丁 `.parsed.json` 自动回退 `pages`/`patch_pages`）。脚本按文件名匹配最新版本记录并发布新 revision，不覆盖旧版历史，也不影响已登记的联系人或现场 SOP。

## 意图识别与 Query 改写

本地无法确定型号、或出现未在目录中直接登记的字母数字编号（如系列子型号、扩展订货码、外形/端子/故障代号）时，有密钥场景下交由[设备路由](../backend/app/router.py)结合最近 4 条消息与最多 15 张候选设备名片判断属于“同系列放行检索”“跨设备澄清”“真正未收录型号拒答”还是“闲聊”；无密钥离线时保持本地 fail-closed 拦截。网页提交最近最多 6 条消息，接口最多接受 12 条。

`intent.plan(question, asset)` 是纯函数，返回 `intent`、`lexical_query`、`semantic_query`、`rerank_query`。意图优先顺序：`identity → sop → incident → contact → install → fault → maintenance → attribute → general`（含更换、费用、报价、上门、安全、故障等复合问题会自动排除出纯 `contact` 短路，进入正常手册检索）。

| 例子 | intent | 改写要点 |
|---|---|---|
| SC-386 保修期 | attribute | 补充关键词「保修」，生成带型号的参数问句 |
| SJT-WVF5-F 故障 15 | fault | 保留故障码，扩展故障查找表、原因和处理等关键词 |
| T300E 保养 | maintenance | 追加「维护」和 `maintenance service` |
| H3 自动门安装 | install | 扩展安装、接线和图示等检索词 |
| T300E 找谁 | contact | 查询登记的维保联系人和厂家渠道 |
| T300E 现场 SOP | sop | 仅查询该型号已登记的现场规程 |

`lexical_query` 用于 BM25，`semantic_query` 用于向量召回和 Cross-Encoder（`rerank_query` 默认相同）。中文问英文手册时，关键词改写补英文检索词；重排使用自然问句而不是关键词串。Query 改写是确定性规则，可单测、可离线复跑，不额外消耗模型调用。

## 召回、重排与上下文

1. **BM25 关键词召回**：FTS5 按 `words(lexical_query)` 的中文双字与英文词做 OR 查询，取前 40 个候选。
2. **向量语义召回**：用本地 BGE 对 `semantic_query` 编码，在型号和可见范围内取相似度 ≥ 0.52 的前 40 个候选。
3. **RRF 融合取前 20 条**：两路各自按名次计分并求和
   `score = Σ 1 / (60 + rank)`（两路都命中则相加），取前 20 个融合候选。公式参考 RRF；同一候选保留 `bm25_rank`、`dense_rank` 和 `rrf_score`。
4. **Cross-Encoder 重排**：本地 `BAAI/bge-reranker-base` 对「重排问句 ×（标题 + 候选文本）」打分，取 sigmoid 概率；模型缺失或推理异常时保留 RRF 顺序并标记 `reranked=false`，请求不失败。实际排序不只看最高分：一页的 `group_score` 是该页候选前两个重排分之和，大于只拿一个高分的目录页。
5. **页级合并与长页居中截断**。普通问答按文件和位置合并片段；当单页合并文本超过 5000 字符上限（如跨页拼接的大型参数表）时，[context.py](../backend/ragkit/context.py) 精确计算被检索命中的最高分片段在合并页中的字符区间，并以该片段中心展开 5000 字窗口，避免截断丢掉靠前或靠尾的命中内容。重排成功时先取最多 8 组，按每组最高两项分数之和排序。含版权或目录等标记的组乘以 0.65，最后保留最多 5 组。无重排时直接保留最多 5 组。
   - 主检索有结果时，优先使用路由器给出的子问题。否则按问号拆分，至少两个有效问句才补搜。最多检索 3 个子问题，每个取前 4 组，最多新增 1 组。子查询有重排分时，低于 0.72 的候选被跳过。
   - 检查前 4 组是否需要跨页续接，最多追加 2 组。主检索、补搜和续接合计最多 8 组，结果数量不保证每个子问题都有证据。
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
- **答案校验与主动拒答**：`qa.generate()` 使用 `max_tokens=1400`、`allow_refusal=True`，允许模型在证据未记载具体参数/条款时返回 `sufficient=false, citations=[]` 主动诚实拒答；当手册未涵盖完整现场应急/运营处置时，要求显式分出 `【通用建议】` 段落并与手册依据严格隔离。`qa.validate` 检查答案长度（8–2400）、`citations` 合法性、正文 `[n]` 编号一致性，并对 `【通用建议】` 之前的证据段做数字匹配（仅规范化 LaTeX 数学块内数字空格、上标数字与千分位逗号，跳过列表序号，放行原问句中出现的数字），不通过时把具体校验失败原因带入 1 次自愈重试提示；仍失败则安全回退本地结果。
- **回退**：缺少密钥、网络失败、输出不合法或数字校验失败时保留本地结果；普通问答的 `generation_error` 和回退提示会在页面显示，结果不包含模型失败输出。缺密钥时普通问答仍可用，只是没有「AI 生成」。
- **隐私与发送范围**：路由和生成可能发送近期对话、候选设备及文档标题、用户问题和命中的**产品资料/安装说明/使用手册**摘录发给 DeepSeek；维保联系人和现场 SOP 不作为普通手册摘录，但历史消息可能包含相关信息。浏览器上传的普通手册也可能被发送；配置密钥即启用（网页默认），清空 `DEEPSEEK_API_KEY` 可关闭。报修建议仍是单独点击，且只允许已核验公开传感器资料，单独发送标准化报修问题和安全摘录。密钥不进入前端或日志。
- **报修分支**：`identity`、`incident`、`contact`、`sop` 先走本地设备/资料规则；有报修证据时显示登记状态与「用 DeepSeek 生成报修建议」按钮。普通问答的生成不替代这个安全点击。`report_evidence` 仍按公开 SHA、型号和安全语句筛选；`report.py` 的严格校验（型号、引用覆盖、禁止操作建议）保持原样。

### 无型号的对话兜底

`resolve()` 没有给出型号且没有型号错误原因时，`equipment.ask` 会交给 `chat.is_chat()`：

- 问候、致谢、能力/使用方式、对系统回复的反馈、询问是否能发图片等，不再经过型号门禁；有 `DEEPSEEK_API_KEY` 时由 `ragkit.deepseek.chat` 调 DeepSeek 纯文本回复（`intent=chat`、`method=deepseek_chat`、无引用、无 `hits`，页面显示「维册助手 · AI 生成」）；无密钥时用本地友好回复（`method=chat_local`），失败时同样回退。
- 型号不完整时，需根据当前工作区可见的设备清单确认候选。
- 不含上述对话特征、但含“设备 / 型号 / 手册 / 故障 / 参数 / 联系人 / 保修”等设备词的请求仍走原来的型号澄清/RAG 证据流程：带问候的能力问题（如“你好，怎么上传手册”）仍走对话层。
- 对话层只拿到当前型号列表、能力与边界提示，不拿手册/联系人，不做引用；不能回答设备事实。它不会凭空报出参数、电话或页码。聊天问题/回复同样写本地 `qa_log`。目前不支持直接发图片或 OCR，仅支持上传带文字层的 PDF/Word/Excel/TXT/Markdown/HTML。

## 日志与效果评测

每次 `/api/ask`（含选型、拒答和报错）会向 `data/equipment/qa_log.jsonl` 追加一条 JSONL；可用 `EQUIPMENT_QA_LOG` 改路径。记录包括时间、问题、state、intent、改写、mode、`reranked`、`confidence`、trace、充分性、命中页摘要、method、generation_error、引用、答案、耗时；不写 Cookie 或密钥。日志只在本机，可能含业务提问和答复，不应外发。

使用 [eval_golden.py](../backend/tests/eval_golden.py) 对本地黄金评测集运行端到端评测（原生模式，含检索指标与 LLM-as-a-Judge 忠实度/要点覆盖/行为达标/拒答准确）。准备要求、离线命令和云端调用范围见[评测指南](../evaluation/equipment/README.md)。

### 10 类设备的 100 题本地回归

各轮均为历史运行结果。下表用实验目录名标识配置，便于回查。未固定用户选择的型号，启用了本地向量和在线生成。实验间同时调整了多项策略，不能单独归因于分块长度。

| 实验 | 文档命中 | 证据覆盖 | 要点覆盖 | 行为达标 | 综合评分 / 5 | P95 秒 |
|---|---:|---:|---:|---:|---:|---:|
| `baseline_all100_raw` | 92.22% | 83.06% | 76.32% | 73% | 4.04 | 11.05 |
| `v2_all100_opt` | 98.89% | 87.87% | 84.45% | 84% | 4.44 | 6.83 |
| `v3_chunking_all100` | 97.78% | 86.02% | 81.85% | 78% | 4.31 | 7.56 |
| `v4_opt_all100` | 100.00% | 89.17% | 84.85% | 86% | 4.33 | 7.27 |
| `v4_1_all100` | 100.00% | 89.35% | 86.77% | 89% | 4.41 | 7.08 |
| `v5a_mineru_clean` | 100.00% | 90.80% | 89.10% | 92% | 4.51 | 9.06 |
| `v5b_mineru_struct` | 100.00% | 90.60% | 88.20% | 92% | 4.50 | 10.21 |
| **`v6_old100_mineru_struct`** | **100.00%** | **90.60%** | **88.40%** | **91%** | **4.50** | **7.55** |

### 全新 10 类盲测手册的 100 题泛化评测（989 页、零手工补丁）

为检验防过拟合能力，另选 10 份未见公开商场设备手册（共 989 页，含 303 页 NVR、236 页制冰机、52 页纯扫描件及两台不同品牌变频器）按同分布构造 100 题盲测集；`v6` 修复严格遵循“零硬编码 + 仅诊断前 50 题、封存后 50 题终考”。

| 实验 | 误拦截 | 文档命中 | 证据覆盖 | 忠实度 | 行为达标 | 综合评分 / 5 | P95 秒 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `blind_raw_100` | 22.0% | 72.2% | 62.2% | 100.0% | 68% | 3.90 | 11.07 |
| `blind_mineru_100` | 13.0% | 81.1% | 72.0% | 99.6% | 73% | 3.98 | 9.97 |
| `blind_mineru_struct_100` | 13.0% | 81.1% | 75.8% | 99.4% | 75% | 4.02 | 9.63 |
| `blind_mineru_pc_100` | 13.0% | 81.1% | 76.1% | 99.2% | 73% | 4.01 | 7.95 |
| **`blind_mineru_struct_v6_100`** | **3.0%** | **90.0%** | **84.3%** | **100.0%** | **86%** | **4.42** | **7.40** |

`v6` 在完全封存未看的后 50 题（16~20 号）上同样实现同步泛化提升（误拦截 `16.0% → 4.0%`、文档命中 `73.3% → 82.2%`、行为达标 `72.0% → 80.0%`、综合评分 `3.90 → 4.22`，303 页海康 NVR 达 `5.00/5` 满分）。详细复盘见[实验与纠错日志](rag_experiment_log.md)。

最新一轮有 75 题资料完全覆盖、15 题资料不足、10 题全库无资料。前两类共 90 题全部命中目标文档，文档 MRR 为 1.00。无资料的 10 题均通过状态与裁判拒答检查。100 题中没有进入 `choose` 的请求，这个数字不能说明所有歧义都处理正确。

| 题型 | 行为达标 | 未达标 |
|---|---:|---:|
| 口语模糊 | 42/50 | 8 |
| 业务条件 | 27/30 | 3 |
| 多轮追问 | 10/10 | 0 |
| 无答案拒答 | 10/10 | 0 |

本轮裁判模型为 `deepseek-chat`，忠实度均值 99.9%。按评分提示，合理拒答或未编造事实的澄清也可获得满分。该指标不能代替事实正确率。详见[评分口径与复跑方法](../evaluation/equipment/README.md)。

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
- 数字校验允许复述问题中的任意数字。例如原文保修 1 年，用户询问是否保修 5 年，模型误答 5 年也可能通过。程序不检查「通用建议」段的数字，也无法验证单位换算或整句语义；模型答案必须对照原页复核，不能替代现场 SOP。
- 普通问答启用云端生成后，问题、近期对话、设备名片和命中手册摘录会离开本机到 DeepSeek；如资料不允许外发，应清空密钥或使用本地回退。
- 尚未验证真实浏览器退出/重启后 localStorage、真机、多浏览器、并发写入和更大语料。数据库原件未加密，当前没有团队登录、权限审批或多人共享。
