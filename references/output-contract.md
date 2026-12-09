# JSON 与 Markdown 交付约定

目录：[目录与版本](#目录与版本) · [最小结构](#最小结构) · [内容块](#内容块) · [图片资源](#图片资源) · [公式](#公式) · [表格与跨页表](#表格与跨页表) · [可选索引与核验信息](#可选索引与核验信息)

## 目录与版本

```text
output/
  document.md
  document.json
  document.full.md
  document.full.json
  images/
    p001_fig_001.png
```

工作目录使用上述文件名，交付时用原文件名替换 `document`。默认 `.md` 和 `.json` 只含正文，逐块内容和顺序一致。`.full.json` 从首页到末页保留可见的文档内容，包括封面、扉页、版权页、目录、正文及书后材料。全文 JSON 逐页保存已有文字与扫描或图形页面的原貌图，包括正文页上的页眉、页脚和原有错字。所有页面均跳过 OCR、模型处理、纠错和内容校验。正文 JSON 独立恢复段落、标题、图表和公式。两份 JSON 用源文件标识、物理页和坐标对应原文，全文块 ID 以 `s` 开头，正文块 ID 以 `b` 开头。

`.full.md` 是全文 Markdown，按页序连接三部分：正文之前的原文（封面、版权页、目录等）、校对后的正文、正文之后的原文（后记、索引等）。中间部分与 `.md` 的正文逐块相同；前后部分取自全文留存的原文字与原貌图，与 `.full.json` 一样不做 OCR、纠错和内容校验。目录与正文同页时，裁点以上的原文也放在正文之前。

两份 JSON 的 `document.page_count` 都为原 PDF 或 Word 本次渲染的总页数。`document.content_scope` 分别记录正文与全文的范围。正文 JSON 在 `pages` 中以 `excluded: true` 标注整页排除的页面，这些页的块只进入全文 JSON。目录与正文同页时，裁点以未旋转 PDF 坐标记录，正文 JSON 从正文首块开始收录。`--pages` 只指定正文物理页范围，范围外的页作为原文进入 `.full.md`，全文 JSON 保持完整。旧版的 `--scope full` 仍可使用，它让 `.md` 与 `.full.md` 内容相同。

四份文件在同一目录，图片链接都相对此目录解析。每份 JSON 的 `assets` 只列其自身引用的图片。`.full.md` 引用正文图片和全文 JSON 的原貌图；正文首页裁点以上区域的原貌图（`images/pNNNN_prefix.png`）只供 `.full.md` 使用，路径列在正文 JSON 的 `markdown_assets`。ZIP 含四份文件及其引用的全部图片，共用图片只打包一份。

Word 输入使用原 DOCX 或 DOC 的 `source_filename` 和 `source_sha256`。当 `pagination` 为 `rendered_word` 时，页数、来源页码及坐标对应本次本地渲染的 PDF，`render_sha256` 标识这份版面。Word 中所用的字体和排版软件可能影响分页。渲染副本留在工作目录，交付包只含请求的输出。

Word 正文块的可选字段 `word_paragraph` 指向 Word 主文档中的顶层段落序号，从 1 开始。存在该字段时，首稿已将原生段落文字与渲染位置对齐。`processing.word_paragraphs` 记录首稿的对齐数量。复杂表格、字段、绘图及尚未对齐的文字按渲染结果处理，复核项使用物理页坐标或 Word 对象位置。

使用 UTF-8 JSON，建议 `ensure_ascii=False`。当前结构版本为 `1.0.0`。不要把 JSON 字符串再序列化成一整个字符串。

## 最小结构

以下是正文 JSON 的虚构示例。页数、文字、坐标和公式按本次文件填写。正文的公式转换、表格恢复和内容核验约定仅适用于正文输出。

```json
{
  "schema_version": "1.0.0",
  "document": {
    "title": "文档标题",
    "source_filename": "input.pdf",
    "page_count": 1,
    "language": "zh-CN",
    "coordinate_system": "PDF points, top-left origin, bbox=[x0,y0,x1,y1]"
  },
  "processing": {
    "method": "填写实际解析方式",
    "headers_removed": true,
    "footers_removed": true,
    "footnotes_preserved": true,
    "unresolved_items": []
  },
  "blocks": [
    {
      "id": "b00001",
      "type": "heading",
      "level": 1,
      "text": "文档标题",
      "markdown": "# 文档标题",
      "page_start": 1,
      "page_end": 1,
      "source": [{"page": 1, "bbox": [60, 80, 400, 105]}]
    },
    {
      "id": "b00002",
      "type": "paragraph",
      "text": "示例正文。",
      "markdown": "示例正文。",
      "page_start": 1,
      "page_end": 1,
      "source": [{"page": 1, "bbox": [60, 120, 400, 150]}]
    },
    {
      "id": "b00003",
      "type": "formula",
      "text": "s = v₀t",
      "latex": "s = v_{0}t",
      "display": "block",
      "markdown": "$$\ns = v_{0}t\n$$",
      "page_start": 1,
      "page_end": 1,
      "source": [{"page": 1, "bbox": [160, 170, 350, 200]}]
    }
  ],
  "assets": []
}
```

## 内容块

每个块保留 `id`、`type`、`text`、`markdown`、`page_start`、`page_end` 和 `source`。

- `id`：文档内唯一且稳定。修改内容时尽量保持 ID 不变。
- `type`：可使用 `heading`、`paragraph`、`minor_heading`、`list_item`、`toc_entry`、`image`、`table`、`formula`、`footnote`、`reference`、`caption`、`code` 等明确类型。
- `text`：可检索原文；图块可以为空或包含图内文字，表格可按可检索顺序保留文字。不得凭图猜写未识别内容。
- `markdown`：该块的 Markdown 表示，包括属于该块的图题或表题。按顺序用空行连接正文 JSON 的这些字段，即得到默认交付的 MD。
- `source`：一个或多个 `{page,bbox}`。跨页段落和跨页表分别记录对应页；坐标未获取时可省略 bbox，不能编造。
- `page_start/page_end`：对应 source 中最小/最大 PDF 物理页码，包含首尾。
- `level`：标题使用 1–6；超深层级用加粗小标题或结构字段，不生成无效 Markdown 标题。

可增加 `caption`、`caption_source`、`notes`、`confidence`、`ocr_method`、`inline_math` 等有依据的字段；不得伪造置信度。OCR 引擎没给置信度时可记录核对状态，不臆造百分比。

## 图片资源

图块记录 `asset_id` 和 `path`；`assets` 中使用相同 `asset_id`、`path`。插图文件是 PNG 或 JPEG，以 `path` 的扩展名为准（整幅是 JPEG 照片的插图交付 `.jpg`）。例如：

```json
{
  "asset_id": "asset_001",
  "path": "images/p001_fig_001.png",
  "kind": "figure",
  "page": 1,
  "bbox": [60, 220, 450, 410],
  "width_px": 1170,
  "height_px": 570
}
```

可附 MIME、SHA-256、分辨率、原始图题等。只列实际交付且被引用的资源。避免 `..`、绝对路径、平台内部链接、临时签名地址及符号链接逃逸。公式 LaTeX 块不登记成图片资产。

## 公式

公式块必须有非空 `latex`，以及 `display: "block"` 或 `"inline"`。独立公式的 `markdown` 为 `$$` 独占两行，中间为原始 LaTeX；行内公式为单美元定界。

公式块不包含 `path`、`asset_id` 或作为主显示方式的截图。核对截图放到工作目录，不混入交付资产。

可在段落的 `markdown` 中直接写行内公式，并在可选 `inline_math` 数组中记录原文区间和 LaTeX；不要把一句话拆散为多个不连续段落。

修订行内公式时，正文块的 `text` 与 `markdown` 同步保留修正后的符号和区间。若复杂公式没有无歧义的纯文本写法，`text` 可保留带定界符的 LaTeX。扫描图文页的正文可同时包含转写块和带来源坐标的图片块。

JSON 文件中 `\\` 是 JSON 转义表示，解析为字符串后应只有一个反斜杠。不要对已解析的 LaTeX 再做一次 JSON 转义。

## 表格与跨页表

表格块保存 `rows`，例如 `[["项目","数值"],["A","1"]]`。复杂表格增加以下字段：

```json
{
  "logical_table_id": "table_01",
  "table_fragment_id": "table_01_part01",
  "header_row_count": 2,
  "rows": [["合并表头", null], ["项目", "数值"], ["A", "1"]],
  "cells": [
    {"row": 0, "column": 0, "rowspan": 1, "colspan": 2, "text": "合并表头"},
    {"row": 1, "column": 0, "rowspan": 1, "colspan": 1, "text": "项目"},
    {"row": 1, "column": 1, "rowspan": 1, "colspan": 1, "text": "数值"},
    {"row": 2, "column": 0, "rowspan": 1, "colspan": 1, "text": "A"},
    {"row": 2, "column": 1, "rowspan": 1, "colspan": 1, "text": "1"}
  ],
  "html": "<table>填写与rows一致、保留合并关系的HTML</table>"
}
```

行列下标从 0 开始。`null` 表示合并覆盖位置，`""` 表示原表空白单元格；不通过复制合并格内容填满数据。将不同引擎的单元格结构明确映射为本约定。

复杂表可带原图的 `asset_id/path`。在 `markdown` 中使用图片及折叠的可复制 HTML，或直接使用 HTML；避免丢失合并单元格。无原始表题时 `caption` 留空；自己添加的索引说明使用 `descriptive_title`，不能冒充原文表题。

跨页表用同一个 `logical_table_id`，以 `continued_from/continues_on` 标记片段关系；顶层可增加 `tables`，存逻辑表合并后的 rows、源页及片段块 ID。只删除已确认重复的表头，保留续页新增数据行。

## 可选索引与核验信息

可增加 `pages`（每页尺寸、旋转、空白状态、块 ID）、`outline`（标题层级）、`tables`（跨页表聚合）、`statistics`（实际计数）和 `processing`（解析方式、清理规则、例外、经核对的修复及未完成项）。

全文 JSON 的 `processing.status` 为 `preserved`，`processing.review_scope` 为 `none`。首稿生成后直接留存，整个复核和交付过程沿用其原始字节。正文 JSON 的 `processing.review_scope` 为 `body`，复核完成后 `processing.status` 为 `reviewed`。

数量从结果计算。只有完成实际覆盖检查时才记录“零遗漏”；不要把校验脚本通过包装成 OCR 准确率或全书内容无误。
