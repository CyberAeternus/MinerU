# MinerU 表格复核工作台（workbench）

独立的 Web 工作台（默认 `127.0.0.1:7861`，不修改原版 Gradio WebUI / 7860），面向真实制单员复核场景：

- **① 内容块定位（表格单元格 + 非表格内容块）**：原始页图 + 表格框/单元格 bbox + 非表格内容块（text/doc_title/header/page_number/list/image(seal)/table_caption/table_footnote 等）点虚线 bbox 叠加（按复核状态着色）；可切换 全部 / 仅表格单元格 / 仅非表格内容块；点击查看类型、text/html、行列/跨度、block_id、bbox、页码、坐标；整表浏览器（保留 rowspan/colspan）、非表格块列表（按页/类型/状态筛选、复制）与复制。
- **② 提示词结构化 JSON**：提示词 + 目标结构示例 / JSON Schema → LLM（OpenAI 兼容，可选）或离线模板（确定性，无 LLM 兜底）生成自定义结构 JSON；识别语料含非表格内容块（block_id/类型/页/文本），字段来源可指向单元格或内容块 block_id；容错解析、Schema 校验、引用核验、历史重跑、可编辑保存。
- **③ 复核对比与置信度**：跨来源（standard vs basic、PDF 文本层、结构化交叉抽取、规则勾稽）对比 + 字段/单元格/非表格内容块统一三色分级（绿/黄/红 + 图标文字双标识）+ 人工确认/修改/标记闭环 + 最终确认版导出（含每字段来源 block_id/bbox/cell_id/quote）。
- **④ 输出与下载**：markdown / middle_json / structured_content / table_cells / document_blocks / `_structured.json` / `_structured_final.json` / plan / run_log / task.log / review / 叠加图。
- **执行方案与逻辑**：每次解析（开始前展示计划、结束后对照实际与耗时/偏差）、每次提示词生成、每次复核都显式给出「本次执行方案」与可读逻辑，写入任务目录 `plan.json` / `run_log.json`。
- **列表交互**：内容块列表、表格浏览器、字段/单元格/内容块复核列表、对齐明细与任务列表在点选项触发重绘时保持容器 `scrollTop`（`data-scroll-key` 快照 + 重绘后立即/双 rAF/页图 load 恢复）；定位/复核标签页往返按上下文恢复；切换筛选/页码/任务时快照失效并按预期复位。

## 快速启动

```powershell
# 在 worktree 根目录（C:\pro\src\customMineru\.orca\workspaces\customMineru\table-workbench）
$env:PYTHONIOENCODING = 'utf-8'
$env:WORKBENCH_DATA_DIR = ''   # 可选；默认 <repo>/.orca/workbench，本机部署设为 C:\pro\src\customMineru\.orca\workbench
C:\Users\Administrator\miniconda3\envs\mineru\python.exe -m workbench.server --host 127.0.0.1 --port 7861
```

也可以直接 `python -m workbench.server --data-dir <目录>`。解析子进程（`python -m workbench.runner`）由服务自动以工作区根目录为 cwd 启动，优先导入当前 worktree 的 `mineru`，调用仓库现有 `mineru.parser.parse` + `ParseResult.save`，不重写任何识别模型。

环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `WORKBENCH_DATA_DIR` | `<repo>/.orca/workbench` | 任务目录根；每个任务 `input/ output/ prompts/ overlays/ pages/ exports/ task.json plan.json run_log.json task.log review.json` |
| `WORKBENCH_PARSE_CONCURRENCY` | `1` | 同时解析任务数（GPU 模型建议 1） |
| `WORKBENCH_TASK_TIMEOUT` | `1800` | 单任务解析超时（秒），超时终止子进程 |
| `WORKBENCH_MAX_UPLOAD_MB` | `150` | 上传大小上限 |
| `WORKBENCH_PORT` / `WORKBENCH_HOST` | `7861` / `127.0.0.1` | 监听地址 |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` | — | LLM 配置；工作台专属覆盖 `WORKBENCH_LLM_BASE_URL` / `WORKBENCH_LLM_API_KEY` / `WORKBENCH_LLM_MODEL` / `WORKBENCH_LLM_TIMEOUT` |

## 代码结构

```
workbench/
  server.py            FastAPI 服务：静态页面 + 任务/单元格/提示词/复核/下载/LLM API
  tasks.py             任务管理：上传校验、排队、子进程解析、取消/超时、产物索引、视图缓存
  runner.py            解析子进程：调用 mineru.parser.parse + ParseResult.save，写 runner_meta.json
  plan.py              解析执行方案与逻辑说明（plan.json）、计划 vs 实际偏差
  core/
    util.py            原子写、文本归一化、JSON 容错提取、金额/日期/中文大写/bbox 工具
    validator.py       JSON Schema 子集校验 + 示例推断（宽松结构校验）
    cells.py           表格 HTML/纯文本栅格化、单元格记录归一化、附加 *table_cells*.json 容错读取
    blocks.py          非表格内容块提取（text/doc_title/header/footer/page_number/list/image(seal)/equation/table_caption/table_footnote）→ document_blocks.json、类型标签与统计
    pages.py           pypdfium2 页图渲染（DocVortex 共享锁）、原文逆变换投影、状态叠加图 PNG（单元格实线 + 内容块点虚线）
    corpus.py          识别结果语料（单元格/表格 HTML/非表格内容块/Markdown/PDF 文本层）与值接地（带 cell_id / block_id / bbox）
    rules.py           可配置规则集：字段格式、金额勾稽、明细合计、大写金额等
    review.py          跨来源对比（表格/单元格/内容块）、字段/单元格/内容块三色分级、人工确认状态、structured_final 来源导出
    offline.py         离线模板表达式（{{label}} / {{regex}} / {{block:p0-b1}} / {{table_rows}} / {{field}}，支持 source:block / types:…）与内置同义标签
    llm.py             OpenAI 兼容调用、本机探测（Ollama/LM Studio 等）、错误映射、密钥脱敏
    prompt_mode.py     上下文裁剪、提示词消息、LLM 抽取重试、运行记录、run_log
  config/rules.json    默认规则档案（generic / invoice / waybill）与阈值
  static/              单页前端（index.html / styles.css / app.js，无外部依赖）
  tests/test_workbench.py  41 个核心逻辑与 API 冒烟 + 前端交互接线测试
```

## 提示词模式

两种模式都会把结果写入任务目录 `structured.json`（下载名 `_structured.json`）并在 `prompts/<run_id>.json` 保留完整运行记录（提示词、目标结构、上下文统计、尝试、原始响应、证据核验、方案与步骤）。

### LLM 模式（OpenAI 兼容）

- 配置：页面 ② 填写 base_url / model / api_key（**api_key 只在本次请求内存中使用，不落盘、不写日志、不回显**）；或环境变量。
- 本机探测：启动时及 `/api/llm/status` 并行探测 Ollama(11434)、LM Studio(1234)、本地 OpenAI 兼容服务(8000/8080) 和已配置环境变量；页面顶部状态胶囊与左下卡片明确提示是否可用及如何配置。
- 流程：识别结果按字符预算裁剪（默认 12000 字符 ≈ 5~6k token；顺序：文档信息+页图尺寸 → **非表格内容块**（block_id/类型/页/bbox/文本）→ 单元格行列文本 → 表格 HTML → Markdown，超出从后往前截断）→ 系统提示词要求只输出 `{"data":..., "evidence":[{"path","quote","page","block_id"?}], "uncertain":[...]}`（非表格块字段须填 `block_id`）→ 调用 `/chat/completions`（`response_format=json_object`，服务不支持时自动去掉重试）→ 容错解析 JSON（去围栏/提取平衡括号/修尾逗号）→ 按 Schema 校验；解析或校验失败时带错误信息重试（默认 2 次）→ 逐条核验 `evidence.quote` 是否真实存在于识别结果，且若给出 `block_id` 必须真实存在于非表格内容块中（`block_exists`）。
- 错误处理：未配置、连接失败（约 2 秒内快速失败）、超时、401/403、404、429、5xx 均给出中文可读错误，不挂死；错误消息已脱敏。
- 无 LLM 时页面明确告知并提供“离线模板映射”兜底。

### 离线模板模式（无 LLM）

模板是 JSON，字符串值为表达式：

| 表达式 | 说明 |
|---|---|
| `{{field:invoice_number}}` | 展开为内置规范字段的同义标签表达式（invoice_number / invoice_date / buyer / seller / amount / tax / total / total_in_words / line_items / waybill_number / container_number / consignor / consignee / dispatch_station / destination_station / dispatch_date / total_amount） |
| `{{label:标签1;;标签2\|value:正则}}` | 按标签找值：同单元格标签后文本，或标签单元格的下方/右侧相邻单元格；`value:` 用正则（必须紧跟标签/匹配整个相邻单元格，避免抓到远处数字）；不写 `value:` 时取标签后文本（`\|max:N` 截断） |
| `{{regex:正则\|group:1\|flags:i}}` | 在识别结果中正则搜索 |
| `{{table_rows\|table:9\|header:0}}` | 把表格转为“表头→值”的对象数组；`header:none` 输出行数组 |
| `\|source:block`（选项） | 限定 `label` / `regex` 只查**非表格内容块**（`source:cell` 只查表格单元格/表格 HTML，`both` 两者，`markdown` / `text_layer` 同理） |
| `\|types:text,doc_title,seal`（选项） | 只保留指定类型/sub_type 的非表格内容块（`types` 隐含仅内容块） |
| `{{block:p0-b1}}` / `{{block:p0-b1\|value:正则\|group:1}}` | 直接引用指定 block_id 的整个文本，或在其文本内按正则提取；evidence 记录该 block_id/block_type/bbox |
| `{{none}}` | 显式 null |
| 混合文本 `"单号：{{regex:...}}"` | 字符串插值 |

留空模板时按目标结构示例的键自动生成；未匹配的表达式输出 `null` 并列入 `unresolved`。离线结果每个值都带来源单元格 provenance，复核阶段再独立接地。

**与 LLM 模式的区别**：离线模式不做语义理解与推理，只做版式化抽取（标签/正则/内容块/表格），结果确定可复现；LLM 模式能处理自由版式与归纳，但不确定、需要模型服务，结果必须经程序接地与交叉印证后才可能标绿。

离线 evidence 与 `structured_final.json` 的来源：
- evidence 项包含 `origin`（cell / table_html / block / markdown / pdf_text_layer）、`block_id`、`block_type`、`sub_type`、`bbox`（叠加坐标）、`layout_bbox`、`cell_id`、`quote`、`match`。
- `_structured_final.json` 为 `{schema:"workbench.structured_final", version:1, task_id, generated_at, data, sources, human}`：`data` 是合并人工修改后的最终数据；`sources[字段路径]` 是该字段的接地来源列表（`origin/block_id/block_type/cell_id/bbox/source_bbox/layout_bbox/quote/match`，人工修改字段为 `origin:"human"` 且保留原值）；`human` 记录复核人、确认/修改/标记与 `applied_paths`。

## 复核与可信度（说明、依据与误判边界）

三色状态（图标 + 文字双标识，色盲友好）：

| 状态 | 图标 | 含义 |
|---|---|---|
| 确定 | ✓ 绿 | 已人工确认，或：主结果接地 + 至少 1 个独立来源印证 + 无规则失败/冲突 |
| 待复核 | ! 黄 | 单一来源、接地失败、LLM 引用未核验、不可接地类型，或证据不足 |
| 冲突/无效 | ✕ 红 | 字段缺失/为空、规则校验失败、与其它来源冲突、人工标记存疑 |
| 空/无需复核 | · 灰 | 空单元格且无异常（不计入绿黄红） |

### 证据类别与判定规则

1. **接地（grounding）**：字段值必须能在本次识别结果中回查（单元格 → 表格 HTML → 文本块 → Markdown → PDF 文本层；字符串精确/宽松匹配，数值按数值+千分位/货币符号，日期按日期语义）。接地失败或弱匹配（如数值 0、过短字符串）不得标绿。
2. **交叉一致（独立来源）**：
   - 另一档位任务（同源文件 SHA-256 校验；档位或解析模式不同才算独立模型，如 standard VLM vs basic OCR；同档位复跑不算独立）；
   - PDF 文本层（仅 OCR/VLM 解析模式下才是独立来源；文本型解析本身就读文本层，不算独立）；
   - 结构化交叉抽取（参考任务的 `structured.json` 同字段路径取值比较：数值按数值、日期按日期、其余宽松文本；两侧均非空且不一致 → 红冲突；一侧为空只说明参考没抽到，不构成冲突）；
   - 规则勾稽（见下，仅作为“目标字段”的印证，且参与字段全部接地成功时生效）。
3. **规则校验（可配置，`workbench/config/rules.json`，复核页可编辑后仅用于当前复核）**：
   - 字段：必填、正则（发票号码、运单号）、日期格式、金额格式、中文大写金额格式、箱号 ISO 6346 样式；
   - 勾稽：`金额 + 税额 = 价税合计`、`明细行合计 = 金额`、`大写金额 = 小写价税合计`、`字段相等`；容差可配；参与字段缺失则跳过并说明。
   - 档案自动选择：按识别文本关键词命中 `invoice` / `waybill` / `generic`，也可手动指定。
4. **模型自身信号只作弱证据**：当前 MinerU 输出没有字段级置信度/logprob（页面对此如实说明）；LLM 自报 `uncertain` 只记录展示，不参与绿/黄/红判定（阈值 `uncertain_requires_review` 可显式开启）。若单元格附加文件带 `confidence`，只作为弱信号展示，不参与绿色判定。
5. **人工确认闭环**：每个字段/单元格可「确认（绿）/ 修改（绿，记录修改前后值）/ 标记存疑（红）/ 重置」；记录复核人、备注、时间到任务目录 `review.json`。`_structured_final.json` 合并人工修改，自动判定不被覆盖。

### 为什么不是“模型自报置信度”

模型自报分数（VLM/OCR 置信度、LLM 自称确定）不可校准、无法独立验证，且可能对“看起来合理但原文没有”的幻觉给出高分。本工作台只相信可程序核验的证据：值能不能在原文找到、另一个独立模型是否也认出来、规则是否自洽；最终由人拍板。

### 阈值（`thresholds`，可配）

- `min_independent_sources_for_green`（默认 1）：判绿所需独立来源数；
- `require_primary_grounding`（默认 true）：判绿必须主结果接地；
- `allow_rule_derived_corroboration`（默认 true）：勾稽规则通过且参与字段接地可作为独立印证；
- `allow_human_confirm_green`（默认 true）：人工确认/修改直接判绿；
- `cell_agree_similarity`（0.8）/ `cell_conflict_similarity`（0.45）：单元格跨来源文本相似度阈值。

### 单元格对比规则

- 主任务有单元格时按 bbox 与参考单元格匹配（IoU/包含度），文本相似度 ≥ 0.8 为一致，非空且不一致为冲突；
- 参考任务只有整表 HTML（如 standard VLM）时：与配对表（bbox 重叠 ≥ 0.3）的栅格文本比相似度，或按文本兜底（同页内容找到相同文本算一致，位置可能不同）；空单元格不标异常；
- 表格对比：同页按 bbox 配对；网格行列一致时按 `(row,col,span)` 逐格比较，行列不一致（如 VLM 28×13 vs TSR 37×10）时只做文本包含比较，避免把不同网格误报为冲突；
- 同源一致性：单元格块文本 vs 同位置表格 HTML 文本（同一次解析，不算独立来源，不一致标红）。

### 非表格内容块复核规则

- `document_blocks.json` 中的每个非表格块与单元格同一套三色口径：绿=与参考任务同页内容块按位置重叠（IoU/包含度，阈值 `block_match_iou` 默认 0.35）配对且文本一致（或位置不重合但文本兜底找到相同内容，或 PDF 文本层独立找到）→ 构成独立印证；或人工确认/修改。
- 黄=单一来源、参考任务未找到同位置/相同文本、或缺少 bbox（无法定位/按位置对齐）；红=与参考内容块文本不一致（位置对齐但文本不同，如提运单表题 standard 俄文 vs basic `)`）、或人工标记存疑；灰=图像/印章块无文本或空块。
- 跨来源 diff 的 `blocks` 部分按页列出配对与不一致明细（主/参考 block_id、类型、相似度、IoU、理由）；内容块人工操作（确认/修改/标记/重置）写入 `review.json` 的 `blocks` 桶，键为 `<task_id>:<block_id>`。
- 内容块接地同样进入字段级复核：字段值在内容块中找到时，理由显示“内容块 p0-b5（text·p0）中找到”，定位标签可点击跳到页图高亮该 block_id；规则校验对来自内容块的字段值同样适用。

### 已知误判/局限

1. 扫描件且只有单一来源（无另一档位、无 PDF 文本层）时只能全标黄，需人工确认或补一个参考任务；
2. 参考任务与主任务文本差异较大（如 basic OCR 对俄文识别差）时单元格标红属于“需人工核对”，不一定代表主任务错误；
3. 勾稽规则通过只说明数值自洽，不证明取值语义正确（例如把“净额”当成“价税合计”）；
4. 数值/日期重新格式化后采用规范化匹配；数值 0 或极短值的接地偏弱，会降级为待复核；
5. 页面编辑 `structured.json` 后，LLM 证据引用会按新值重新接地，旧 quote 可能不再适用；
6. 离线模板是版式化启发式（标签/相邻单元格/正则），对非固定版式可能取不到或取错字段，结果需复核确认；
7. 非表格内容块只覆盖 `middle_json` 中实际存在的块：若某页整页被识别为表格（如提运单），非表格块只有表题/表注/印章（3 块），其余内容在单元格/表格 HTML 中；无 bbox 的块只能列表浏览、判黄；图像/印章块的文本来自 OCR，可能是噪声（如 `ab P00 7`），需两档一致或人工确认；内容块文本与表格内文本未做去重。
8. standard/advanced 的 VLM 表格没有 middle_json 扩展坐标，坐标来自附加 `table_cells.json`（`756d591b` 已合入本分支；`ParseResult.save` 自动写出，bbox 由本机表结构模型拟合/对齐，`localized=false` 时无 bbox）。工作台优先读 `extensions.mineru_table_cells`，否则扫描输出目录中含 `table_cells` 的 JSON 并容错解析；`localized=false`/`bbox=null` 的记录跳过并说明；`signals`（`ocr_match_mean_score`、`vlm_block_score`、`bbox_source`、`text_anchored`）仅作弱证据展示，不参与绿/黄/红判定。合并后用真实 standard 任务验证：发票 55 格、提运单 131 格，叠加/复核/交叉对比正常。

## API 摘要

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` `/api/llm/status` `/api/rules/default` `/api/plan/logic` | 健康检查、LLM 探测、默认规则、逻辑说明 |
| POST | `/api/llm/test` | 测试 LLM 连接 |
| POST | `/api/tasks` | multipart 上传（file, tier, page_range, ocr_mode, auto_start）；返回任务与执行方案 |
| GET | `/api/tasks` `/api/tasks/{id}` | 列表 / 详情 |
| POST | `/api/tasks/{id}/start` `/cancel`；DELETE `/api/tasks/{id}` | 确认开始 / 取消 / 删除 |
| GET | `/api/tasks/{id}/log` `/plan` `/cells` `/blocks` `/artifacts` | 日志、执行方案与 run_log、单元格视图、非表格内容块视图（读取/生成 output/document_blocks.json）、产物列表 |
| GET | `/api/tasks/{id}/pages/{page}/image` `/overlay/{page}.png?table=&statuses=&mode=&save=` | 页图、叠加图（`mode=all\|cells\|blocks`，可带单元格+内容块复核状态着色并留档） |
| GET | `/api/tasks/{id}/structured`；PUT 同路径 | 读取 / 保存编辑结构化 JSON |
| POST | `/api/tasks/{id}/prompt` | 提示词模式（llm / offline） |
| POST | `/api/offline/template` | 按示例生成离线模板 |
| POST | `/api/tasks/{id}/review` | 运行复核（reference_task_id、profile、rules_config_text） |
| POST | `/api/tasks/{id}/review/decision` | 人工 确认/修改/标记/重置（target=field / cell / block） |
| GET | `/api/tasks/{id}/review/last` `/runs` `/runs/{run_id}` | 最近复核、运行历史 |
| GET | `/api/tasks/{id}/files/{key}` | 下载：markdown / middle_json / structured_content / images.zip / table_cells / document_blocks / structured / structured_final（含 sources）/ plan / run_log / task_log / review / review_last |
| GET | `/api/tasks/{id}/preview/markdown` `/preview/structured_content` `/output/{path}` | 预览与素材 |

## 安全与健壮性

- 上传扩展名必须属于仓库 `PARSEABLE_EXTENSIONS`，大小有限制，空文件拒绝；页码表达式显式拒绝越界页；文件名清洗（去路径、Windows 保留名）；
- 任务 ID 严格正则，所有文件访问限定在任务目录内；下载走白名单 key；静态资源不含用户输入；
- 解析在独立子进程运行：崩溃不影响服务；取消/超时用 `taskkill /T /F` 终止进程树；服务重启时未结束任务标记为失败并说明；
- 解析并发默认 1（可在环境变量调整），LLM 调用有超时与最大尝试次数；密钥不落盘、不写日志、不回显（错误 body 也会脱敏）。

## 测试

```powershell
C:\Users\Administrator\miniconda3\envs\mineru\python.exe -m pytest workbench/tests -q
# 34 passed
```

覆盖（41 个测试）：JSON 容错、Schema 校验/推断、单元格记录归一化与 sidecar 容错、**非表格内容块提取（类型/嵌套 content/公式/列表/印章/表题表注/旋转页逆变换/无 bbox）**、规则（勾稽/日期/大写/箱号）、离线模板（标签/邻格/正则/表格/未解析 + `source:block` / `types:` / `{{block:..}}` 与 block evidence）、字段/单元格/**内容块**分级（绿/黄/红/人工覆盖/LLM 引用弱信号/交叉抽取空值语义/块文本对齐与冲突）、**structured_final sources（block_id/bbox/human）**、上下文裁剪（含内容块节）、**LLM 引用 block_id 核验**、mock OpenAI 服务（重试、response_format 回退、401 与密钥脱敏、未配置/不可达）、执行方案偏差、API 冒烟（含 `/blocks`、document_blocks 下载、target=block 决策）、**列表滚动位置保持接线（滚动键/快照恢复/标签页往返/筛选复位，附 `node --check`）**。

## 与上游 / 其他 worker 的边界

- 未修改 `mineru/`、`webui/` 与原版 7860 服务，未修改 `.orca/demo` 产出；全部新代码在 `workbench/` 目录。
- 复用仓库 `mineru.parser.parse`、`mineru.filetypes`、`mineru.parser.page_range`、`mineru.integrations.source_geometry` 与 DocVortex PDFium 共享锁；未复制识别模型。
- 与 VLM 档「附加单元格产出」的集成：本分支已合入 `756d591b`，standard/flash 解析直接产出 `output/table_cells.json`（schema `mineru.table_cells`）；工作台读取该文件或任意 `*table_cells*.json`，`signals` 仅作弱证据。
