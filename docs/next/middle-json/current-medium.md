# 当前 Middle JSON 事实标准

状态: Accepted

读者: backend、SDK、renderer 与 Doclib 开发者

范围: Middle JSON 2.1、Model JSON 2.0 及公开 Block/InlineSpan 契约

## 标准来源

事实标准由 `docvortex.schema` 中的严格 Pydantic v2 模型定义，`mineru/types.py` 重导出：

- `ModelJson`、`MiddleJson`、`PageInfo`；
- `Block` / `PageBlock` discriminated union；
- `InlineSpan` discriminated union；
- 各具体 `*Block` 与 `*Span` 模型。

模型统一使用 `extra="forbid"`。`doc_analyze()` 与 `aio_doc_analyze()` 固定返回
`tuple[MiddleJson, ModelJson]`，`ParseResult.to_dict()` 输出
`schema_version="2.1"`。

读取必须匹配 `schema` 与 `schema_version`，详见[统一外层协议](envelope.md)。
通用接口拒绝历史文档协议和缺少身份的 JSON；Doclib 通过独立缓存读取器兼容旧 MinerU 数据。

## ModelJson

| 字段 | 类型 | 要求 |
|------|------|------|
| `pages` | `list[list[dict]]` | Analyze 产生的 raw blocks |
| `page_index_map` | `list[int]` | 空列表表示整本；非空时与 pages 等长、唯一且严格递增 |
| `schema` / `schema_version` | 协议标识及版本 | `docvortex.model` 2.0 |
| `metadata` | DocumentMetadata | 必填 file_suffix 与 producer |
| `extensions` | JSON 字典 | 可选产品记录，默认输出空对象 |

文本型 raw block 必须直接携带 InlineSpan 列表。校验失败会报告
`pages[页号][块号]`。PDF 的扁平 `list/index` layout block 在对象化前也可以携带
Span；形成递归容器后，其 `content` 改为子 block 列表。

## MiddleJson 与 PageInfo

| 字段 | 类型 | 要求 |
|------|------|------|
| `pages` | `list[PageInfo]` | `page_idx` 唯一且严格递增 |
| `is_full_document` | `bool` | 必填，不提供默认值 |
| `schema` / `schema_version` | 协议标识及版本 | `docvortex.middle` 2.1 |
| `metadata` | DocumentMetadata | 必填 file_suffix 与 producer |
| `extensions` | JSON 字典 | 可选产品记录，默认输出空对象 |

`PageInfo` 只包含 `page_idx` 与 `blocks`。顶层 block 必须具有唯一且严格递增的
`index`。PDF 与 OFD 属于固定版式输入，其顶层 block 还必须具有有效的 `[0, 1]`
归一化 bbox；其它格式可以省略 bbox。

## InlineSpan

自然语言不再使用 `<eq>/<text>/<hyperlink>` 字符串协议，而使用以下联合：

```json
[
  {"type": "text", "content": "你好呀，OFD Reader&Writer！", "styles": ["bold"]},
  {"type": "equation_inline", "content": "x<y"},
  {"type": "code_inline", "content": "print(x)"},
  {
    "type": "hyperlink",
    "url": "https://example.com",
    "content": [{"type": "text", "content": "链接"}]
  }
]
```

### TextSpan

- `content` 至少一个字符；纯空白和换行合法；
- `styles` 只允许 `bold/italic/underline/emphasis/strikethrough/superscript/subscript`；
- 样式自动去重，并按上述固定顺序规范化；
- `superscript` 与 `subscript` 互斥；
- 相邻同样式 TextSpan 在统一规范化边界合并。

### EquationInlineSpan 与 CodeInlineSpan

- 公式保存不含外层定界符的 LaTeX，禁止空白值；
- 行内代码禁止空字符串；
- 两者不携带字体、bbox、score、图片或块级字段。

### HyperlinkSpan

- `url` 必须通过共享安全策略，危险协议、本地路径、畸形 URL 和控制字符被拒绝；
- `content` 至少有一个 Text/Equation/Code 子 Span；
- 禁止嵌套 HyperlinkSpan；
- 自动链接只扫描 TextSpan，不扫描公式、代码或已有链接。

`&`、`<`、`>`、实体外观、Unicode 与完整 `<eq>`/`<script>` 字面量在
TextSpan 中保持原文。renderer 在目标格式边界执行转义，不反向解析这些字符串。

### PDF 段内小图的页内引用

当 MinerU 能从文字片段的位置确认段内小图的插入点时，可复制的正文中会出现
`[IMG-1]` 这样的 HyperlinkSpan。小图仍是独立的 `image` 块，编号放在
`image_body` 前的 `image_caption` 中。已有图注或无法可靠定位时保留原结构。

每个输出页从 `[IMG-1]` 开始，同页内按阅读顺序连续编号。链接与图注通过
`url` 和 `anchor` 对应，不能仅凭显示编号跨页匹配。例如 `page_idx=4` 的首图使用
`#mineru-inline-p5-img-1` 链接到同页的 `mineru-inline-p5-img-1`。
对同一 PDF 使用 `page_range` 分批解析时保留映射后的页号。Doclib 将批内页号
映射回源文档时同步更新引用。自行切成独立文件且未提供原页映射的输入各自编号。

## 使用 InlineSpan 的 block

以下叶子 block 的 `content` 为 `list[InlineSpan]`：

- `text/ref_text/doc_title/paragraph_title`；
- `header/footer/page_number/aside_text/page_footnote`；
- list/index 的文本或标题叶子；
- `image/table/chart/code` 的 caption 与 footnote；
- `algorithm_body`。

`continues_prev` 只属于顶层 `text/ref_text/list/table`。

顶层 `text.continues_prev=True` 还可表示前序 `sub_type="text"` 列表最后一个直属 `text` 成员的续文。
续文保留原页、bbox、索引和顶层归属；列表子项不携带该字段。参考文献列表或嵌套末项不参与此类续接。

标题仍使用全局层级：`doc_title.level=1`，`paragraph_title.level=2..6`。

## 保持专用字符串的 block

| block | 字符串语义 |
|------|------------|
| `equation` | 行间 LaTeX |
| `code_body` | 普通代码正文 |
| `table_body` | 安全 HTML 或空间投影文本 |
| `image_body` | OCR/描述、Mermaid 等视觉专用内容 |
| `chart_body` | Chart HTML/文本 |

表格和 Chart HTML 中的公式继续使用受限安全 DOM 节点处理，不进入 InlineSpan
流水线。表格内文字样式使用 `strong/em/u/s/sup/sub` 标准 HTML 标签，不使用
`<text style="...">` 私有协议。图片 sidecar、bbox、score 和字体信息也不属于
InlineSpan。

## 容器约束 {#block-containers}

公开 discriminator 共 29 个，其中新增 `algorithm_body`。视觉父块必须且只能有
一个 body：

| 父块 | body | annotation |
|------|------|------------|
| `image` | `image_body` | `image_caption/image_footnote` |
| `table` | `table_body` | `table_caption/table_footnote` |
| `chart` | `chart_body` | `chart_caption/chart_footnote` |
| `code(sub_type=code)` | `code_body` | `code_caption/code_footnote` |
| `code(sub_type=algorithm)` | `algorithm_body` | `code_caption/code_footnote` |

普通代码必须有非空 `guess_lang`，算法禁止 `guess_lang`。父块与唯一 body 共用 `index`。
说明可能在主体之前。按类型查找主体，Python 可直接读取 `block.body`。

PDF/OFD 视觉主体必须有合法 `bbox`。父框严格等于同一物理页上该主体与所有带框说明的最小外接矩形。
无框说明保留内容、顺序与锚点，不参与求框。没有带框说明时父框等于主体框。
独立的 `page_footnote` 和相邻实体不参与计算。跨页续表各自保留页内框。
例如表题比表体宽时，定位整表用 `table.bbox`，裁图、续表宽度和印章相交判断用 `table.body.bbox`。

`ListBlock.content` 递归允许 `TextBlock | RefTextBlock | ListBlock`；
`IndexBlock.content` 递归允许 `TextBlock | DocTitleBlock | ParagraphTitleBlock |
IndexBlock`。

## 后处理与 renderer

DocVortex 的 `postprocess.inline` 公共模块 只提供结构操作：规范化、可见文本提取、相邻合并、
段落连接、裁剪与文字映射。不存在字符串标签 parser 或对应正则。

Markdown、HTML、DOCX 与 Structured Content renderer 按 Span discriminator 直接
分派。HTML versioned wire 使用明确 DOM metadata 往返恢复类型、样式、公式和
链接，不从渲染后的标签字符串猜测语义。

## 表格单元格扩展

MinerU 在表格结构模型（UNet/LynxTSR，当前为 `basic` 档）提供单元格几何时，会在文档级
`extensions.mineru_table_cells` 追加与原表格块并存的独立单元格块，不修改 `table`/`table_body`
及九种渲染结果。该扩展不是 DocVortex 的公开 Block 类型，读取方需自行确认键存在。

每个单元格块字段：`type` 固定为 `table_cell`；`page_idx` 为该页 `PageInfo.page_idx`；
`table_index` 为同页父 `table` 块 `index`；`row`/`col` 为渲染后 HTML 表格的零基逻辑行列；
`row_span`/`col_span` 为合并跨度；`bbox` 为与 Middle JSON 其它块一致的 `[0, 1]` 归一化页内框
（页面经矫正时位于矫正后坐标系，原文定位需随其他块应用 `extensions.mineru_source_transforms`）；
`text` 为可读文本（行内公式写作 `$...$`），`html` 为对应 `<td>` 原始内容片段。
VLM/Flash 或原生表格路径没有单元格几何时不写入该扩展，行为保持原样。

### VLM/Flash 附加单元格文件

`standard`/`advanced`（VLM）、`flash` 与原生 TXT 表格路径只产出整表 HTML/文本。MinerU 会复用
本地表格结构模型为该类表格额外定位单元格，写入独立文件 `table_cells.json`（不写入 Middle JSON、
不改变既有块与渲染结果；Python API 可读 `ParseResult.table_cells`，CLI `middle_json` 输出在同目录
写 `<stem>_table_cells.json`，ZIP 任务包内为 `table_cells.json`）。文件结构：

```json
{"schema": "mineru.table_cells", "version": 1, "cells": [
  {"type": "table_cell", "page_idx": 0, "table_index": 9, "row": 0, "col": 0, "row_span": 1, "col_span": 1,
   "bbox": [0.1326, 0.5186, 0.3081, 0.5472], "text": "Marks & Numbers", "html": "Marks &amp; Numbers",
   "localized": true, "bbox_source": "fitted_grid", "text_anchored": true, "cell_source": "vlm_html",
   "signals": {"text_source": "vlm_table_html", "vlm_block_score": null,
               "ocr_match_count": 1, "ocr_match_mean_score": 0.9872}}
]}
```

- `bbox_source`：`structure_grid`（表格 HTML 与物理网格维度一致，直接取物理网格）、`fitted_grid`
  （以 OCR 文本为锚点拟合行列边界）、`unavailable`（结构模型不可用）；拟合边界退化时 `bbox` 为
  `null`、`localized=false` 但保留 `bbox_source` 说明来源。
- `cell_source`：`vlm_html`（行列与文本来自表格 HTML）或 `structure_model`（无 HTML 结构时直接取
  结构模型单元格，如 Flash 纯文本表）。
- `text_anchored`：该格边界是否有匹配 OCR token 支撑。`signals` 只原样携带可得原始识别信号
  （OCR rec 分数均值与数量、VLM 块级 score；缺失为 `null`），不是校准后的置信度，不作为概率使用。
- 跨页续表按页各自输出，不做跨页单元格合并。

## 缓存与协议

通用接口只接受当前完整文档协议。Doclib 兼容转换 3.4.5、1.0 和两种 2.0 缓存，转换成功可命中和参与压缩；未知或损坏结果仍要求重新解析。
压缩不得合并不同来源、扩展或整本标识的数据。Block/Span 类型和内部语义保持不变。
