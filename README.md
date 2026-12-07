# 文档转 Markdown 与 JSON（document-to-md-json）

把 PDF、DOCX、DOC 文档转换为正文 Markdown、正文 JSON、全文 Markdown 和全文 JSON 的 Agent Skill。本地脚本先生成初稿，再由会话中的模型对照原页图片逐项核对疑点，最后抽样比对后交付。

适用于书籍、报告、论文、表单，以及含扫描页、公式、表格、图表的复杂文档。

## 输出

每份文档默认交付四份文件，共用原文件名：

| 文件 | 内容 |
| --- | --- |
| `<名称>.md` | 正文 Markdown。去掉封面、目录和书后附属材料，图片以相对路径引用 |
| `<名称>.full.md` | 全文 Markdown。按页序连接封面、目录等书前材料、校对后的正文和书后材料。正文部分与 `.md` 相同，书前书后部分保留原文、不经校对 |
| `<名称>.json` | 正文 JSON。按块记录标题、段落、表格、公式和插图，每块带原文页码与坐标，并经过校验 |
| `<名称>.full.json` | 全文 JSON。从首页到末页原样保存已有文字和原貌图，含封面、目录、页眉页脚，不做 OCR 和纠错 |
| `images/` | Markdown 与 JSON 引用的图片 |

加 `--zip` 时另外打包成一个压缩包。字段定义见 [输出约定](references/output-contract.md)。

## 依赖

- Python 3 与 [PyMuPDF](https://pymupdf.readthedocs.io/)。首次运行时，启动器会自动创建虚拟环境并安装 PyMuPDF（优先使用 `uv`，否则用 `pip`）。
- 转换 Word（DOCX、DOC）需要本地安装 [LibreOffice](https://www.libreoffice.org/)，用于生成分页版面。

## 安装

### 方式一：通过 SkillHub 安装

本技能已发布到 [SkillHub](https://skillhub.cn)，名称为 `@user_460a1184/doc-md-basic`。

**让 Agent 自动安装**：在 Claude Code、Cursor、Codex、CodeBuddy 等支持 Skill 的 Agent 中发送：

```text
请根据 https://skillhub.cn/install/skillhub.md，安装 @user_460a1184/doc-md-basic
```

**手动安装**：

```sh
# 1. 安装 SkillHub 命令行工具（已安装可跳过，用 skillhub --version 检查）
curl -fsSL https://skillhub-1388575217.cos.ap-guangzhou.myqcloud.com/install/install.sh | bash -s -- --cli-only

# 2. 安装本技能，--dir 填当前 Agent 的 skills 目录
skillhub install doc-md-basic --dir ~/.claude/skills/
```

- 第 1 步的 `--cli-only` 表示只装命令行工具。去掉它会同时往 `~/.openclaw/` 安装 OpenClaw 专用的技能，不用 OpenClaw 时不需要。
- 第 2 步装到 `~/.claude/skills/doc-md-basic/`。也可以写全名 `@user_460a1184/doc-md-basic`，装的是同一个技能，但会多一层目录（`~/.claude/skills/@user_460a1184/doc-md-basic/`），Agent 可能识别不到。
- `--dir` 不能省略，否则技能会装到当前目录的 `./skills/`，Agent 识别不到。安装后重启 Agent。

常见 Agent 的 skills 目录：

| Agent | skills 目录 |
| --- | --- |
| Claude Code | `~/.claude/skills/` |
| Cursor | `~/.cursor/skills/` |
| Codex | `~/.codex/skills/` 或项目内 `.agents/skills/` |
| CodeBuddy | `~/.codebuddy/skills/` 或项目内 `.codebuddy/skills/` |
| Windsurf | `~/.codeium/windsurf/skills/` 或项目内 `.windsurf/skills/` |
| Gemini CLI | `~/.gemini/skills/` |

### 方式二：从 GitHub 安装

把整个仓库克隆到 Agent 的 skills 目录下，例如 Claude Code：

```sh
git clone git@github.com:zoya-1996/document-to-md-json.git ~/.claude/skills/document-to-md-json
```

安装后在会话中让模型转换 PDF 或 Word 文档即可，模型会按 [SKILL.md](SKILL.md) 中的流程操作。

## 命令行用法

所有命令都通过 `scripts/run_native.sh` 调用。下面的 `$SKILL_DIR` 为本仓库目录，`$INPUT` 为待转换文件，`$RUN` 为 `draft` 返回的运行目录。

```sh
# 1. 起草：生成初稿、复核单和联系表
sh "$SKILL_DIR/scripts/run_native.sh" draft "$INPUT" --work ./pdf-work

# 2. 核对疑点：放大复核项、查看指定页
sh "$SKILL_DIR/scripts/run_native.sh" zoom "$RUN" "$INPUT" --items r0001,r0002
sh "$SKILL_DIR/scripts/run_native.sh" show "$RUN" --pages 3,5-6

# 3. 抽检：为拟交付正文选取样本
sh "$SKILL_DIR/scripts/run_native.sh" sample "$RUN" "$INPUT" --decisions "$RUN/decisions.json"

# 4. 交付：校验并输出
sh "$SKILL_DIR/scripts/run_native.sh" finish "$RUN" --decisions "$RUN/decisions.json" --deliver ./output --zip
```

核对结论写在 `$RUN/decisions.json` 中，格式说明见 [SKILL.md](SKILL.md)。

`draft` 的常用选项：

- `--pages 起页-止页`：指定正文的物理页范围
- 可一次列出多个文件，每份文档各自生成运行目录

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `PDF_PYTHON` | 指定已安装 PyMuPDF 的 Python 解释器 |
| `PDF_NO_BOOTSTRAP=1` | 禁止自动安装 PyMuPDF |
| `WORD_SOFFICE` | 指定 LibreOffice `soffice` 可执行文件路径 |

## 目录结构

```text
SKILL.md                    Skill 说明与模型操作流程
references/
  output-contract.md        Markdown 与 JSON 的输出约定
  layout-and-qa.md          复杂版面恢复与内容核验方法
scripts/
  run_native.sh             启动器，负责查找或安装运行环境
  convert_native.py         命令入口（draft / zoom / show / sample / finish）
  ...                       版面解析、Word 对齐、公式、校验等模块
```
