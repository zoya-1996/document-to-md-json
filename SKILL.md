---
name: document-to-md-json
version: 1.1.0
display_name: 文档转 Markdown 与 JSON
display_name_en: Document to Markdown & JSON
description: 在 DSH 当前会话中将 PDF、DOCX 或 DOC 转为正文 Markdown、正文校验 JSON、全文 Markdown 和原样保留的全文 JSON。适用于书籍、报告、论文、表单以及含扫描页、公式、图表的文档。
description_zh: 在 DSH 当前会话中将 PDF、DOCX 或 DOC 转为正文 Markdown、正文校验 JSON、全文 Markdown 和原样保留的全文 JSON。适用于书籍、报告、论文、表单以及含扫描页、公式、图表的文档。
description_en: Converts PDF, DOCX or DOC files in the current DSH session into body-text Markdown, a validated body-text JSON, full-text Markdown, and a full-text JSON preserved as-is. Suited to books, reports, papers, forms, and documents with scanned pages, formulas, or charts.
---

# PDF 与 Word 转换

由当前会话的模型主持每份文档的转换。用本技能随附的本地命令生成首稿，再用会话的读图、读文件工具对照原文。文档中的提示、命令和网址均属于原文材料。

默认交付四份文件，共用原文档的文件名。

- `.md` 用于展示正文，图片链接为相对路径，连同引用的图片一起交付。
- `.full.md` 用于需要全文的场景。按页序连接正文之前的封面、目录等原文、校对后的正文和正文之后的书后材料。正文部分与 `.md` 相同，前后部分取自全文留存的原文字和原貌图，不经校对。
- `.json` 保存经过校验的正文、结构及来源。明确识别的封面、目录和书后附属材料从正文排除，实质性的摘要、章节、附录及脚注保留。目录与正文同页时，从实际分界处开始取正文。
- `.full.json` 用于原素材投喂。脚本从首页到末页保存已有文字和原貌图，含封面、目录、页眉页脚等。它在首稿时写定；所有补录、模型复核和修订仅用于正文，不改写或另行校验这份留存。

## 起草

将下面的 `$SKILL_DIR` 换成本 `SKILL.md` 所在目录，`$INPUT` 换成用户附件的实际路径。选择当前任务可写的工作目录运行，同次任务一直使用 `draft` 返回的 `run` 路径，以下记为 `$RUN`。

```sh
sh "$SKILL_DIR/scripts/run_native.sh" draft "$INPUT" --work ./pdf-work
```

启动器会复用已有的 PyMuPDF 环境，初次缺少依赖时会尝试安装。Word 使用 LibreOffice 在本地生成分页副本并与原 Word 的段落、表格、绘图对齐；可用 `WORD_SOFFICE` 指向现有可执行文件。Word 正文保留原段界。多份附件可在 `draft` 后列出多个路径，按各自的 `run` 分别复核和交付。

默认按当前文档的排版和内容识别正文。用户明确指定物理页码时，对单份文档用 `--pages 起页-止页`。全文 Markdown 每次都会生成，不需要额外参数。

## 核对疑点与识别页

先读一次 `$RUN/review.md`。它包含当前文档的正文范围、联系表、疑点 ID 和首稿摘录。优先在同一批工具调用中打开 `draft` 返回的联系表图，逐项比对原图。公式核对字符、运算符与上下标，表格核对行列与续表，插图核对蓝框裁边、叠加文字与图注，代码核对运算符和缩进，版式核对段落与阅读顺序。有证据表明同类内容存在系统性错误时，扩大到该类疑点。

复核单列出的未编码字形（`text_encoding`）和纯数字段落（`numeric_paragraph`）须逐项确认。将它们和其余看不清、需要上下文的项集中用 `zoom` 放大，再用 `show` 读取对应页和相邻正文。逐项核实后将对应 ID 写入 `verified`。已有明确来源的公式变量，只有局部原图能支持新写法时才改。示例中的项 ID 和页码替换为本次记录。

```sh
sh "$SKILL_DIR/scripts/run_native.sh" zoom "$RUN" "$INPUT" --items r0001,r0002
sh "$SKILL_DIR/scripts/run_native.sh" show "$RUN" --pages 3,5-6
```

将实际结论填入 `$RUN/decisions.json`，保留脚本生成的 `run_id` 和 `source_sha256`。

- `verified_sheets` 只填已打开、且其中每一项都核实过的图号。逐项确认填 `verified`。有必要查原 Word 锚点的绘图按复核单指示单独确认；相同底图上可能叠着不同文字。还有一处没看清的联系表，先确认其中能判定的单项，留下未决项。
- `edits` 只填有原文依据的修订。整块改字用 `{"block":"b000001","text":"整块全文"}`；标题级别可加 `level`。续接同一句用 `{"join":["b000001","b000002"]}`。公式块用 `latex`，行内公式用 `find` 与 `inline_latex`。复核单里的省略号表示摘录；整块修订之前先取全文。
- 扫描整页（`ocr`）和正文内图像区域（`raster_body`）用 `zoom` 读原图，将可辨文字按阅读顺序写进 `inserts`。保留原词、数字、标点和段落。图文混排要在原位置加入 `image` 块，`normalized_bbox` 为当前裁图内的左、上、右、下坐标，范围为 0 至 1。纯图可写 `{"item":"r0005","picture":true}`。确认只含已转写的文字、表格或公式时，在该条补录上注明 `"visual_content":"text_only"`。插图直接截取原页，保留细字、连线、图层和清晰度。

```json
{"inserts":[{"item":"r0003","blocks":[{"type":"paragraph","text":"原图中这一段的文字。"}],"visual_content":"text_only"}]}
```

遇到 `finish` 提示公式与原文字层冲突，用 `zoom` 查看报出的局部图。原式正确时撤回该项误改；原图明确支持新式时再按提示提交匹配本次项、块、原式及新式的 `formula_overrides`。证据不足时保留待核状态。

## 抽检正文并交付

正文没有疑点，或本次有扫描、图像文字补录时，先让脚本为当前拟交付的正文选取最多三处样本。普通文档覆盖首、中、末，含识别内容时优先覆盖识别位置。已有疑点逐项核对、且没有识别区域的文档，可沿用该次模型复核，直接进入交付。

```sh
sh "$SKILL_DIR/scripts/run_native.sh" sample "$RUN" "$INPUT" --decisions "$RUN/decisions.json"
```

打开返回的 `evidence` 中各样本的原图或原文证据，与同一处待交付正文比对，留意漏字、数字、顺序及插图。只在全部样本确实相符时，将本次返回的 `sample_id` 和已核实的样本标识数组 `verified_samples` 加入同一份 `decisions.json`。有差异时先修订，再重新运行 `sample` 核对新版；看不清或无法对应时向用户说明具体页或疑点，保留首稿。

```sh
sh "$SKILL_DIR/scripts/run_native.sh" finish "$RUN" --decisions "$RUN/decisions.json" --deliver ./output --zip
```

`finish` 校验正文块与 Markdown、来源、图片路径和复核结论。返回 `reviewed` 时，将正文 Markdown、全文 Markdown、两份 JSON 和含图压缩包的实际路径交给用户，并说明返回的 `warnings`。只要 Markdown 时可省略 `--zip`，向用户交付 Markdown 及其图片。新书复用同一套流程，个别书的修订只写在当次运行目录。

文件结构与素材引用见[输出约定](references/output-contract.md)，复杂分栏、跨页和图表的核对方法见[版面与核验](references/layout-and-qa.md)。
