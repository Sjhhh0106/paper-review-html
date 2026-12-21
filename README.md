# Paper Review HTML (`paper-review-html`)

一个面向学术论文写作与反复改稿闭环的 **AI Agent Skill**（兼容 **Google Antigravity**、**OpenAI Codex**、**Claude Code** 等支持 `SKILL.md` 规范的智能体）。

只需一句指令，Agent 即可**自动识别工作区中的「最新版」与「次新版（及更早版本）」论文**，生成**单文件离线交互式原版 PDF 审阅工作台 HTML**；审阅者在浏览器中划词复制、拖动批注并一键复制为 Markdown 发回给 Agent，即可驱动下一轮精准改稿。

An **AI Agent Skill** (`SKILL.md` open standard for **Google Antigravity**, **OpenAI Codex**, and **Claude Code**) that **automatically detects the latest and second-latest manuscript versions** in a workspace and builds a **single-file, offline, pixel-exact PDF interactive review, version-diff, and annotation HTML workstation**.

---

## 核心特性 / Key Features

| 功能维度 / Capability | 说明 / Details |
| :--- | :--- |
| **自动识别最新与次新版本**<br>*Auto Version Discovery* | 自动扫描多版本兄弟目录（如 `paper1202/` vs `paper1201/`、`ms_v3/` vs `ms_v2/`）、同目录多版本文件或 `git` 历史，自动配对中英文双语版本（如 `*中文版`、`*_zh`、`*_cn`），自动过滤补充材料与单图 PDF。 |
| **100% 原版 PDF 排版还原**<br>*100% Pixel-Exact PDF Fidelity* | 基于 `pypdfium2`（Chrome PDFium 内核）直接渲染编译后的正式 PDF 页面，双栏浮动体、三线表、公式字距与页边行号与原 PDF **逐像素一致**，绝无 CSS 重排失真。 |
| **去行号亚像素透明文字层**<br>*Calibrated Clean Text Layer* | 逐行 `scaleX` 亚像素水平对齐，并自适应剔除双栏外侧页边行号（IEEE/ICME/ACL）与中缝行号（CVPR/ICCV/ECCV），多行划选复制**绝不混入行号**，自动合并英文断词连字符与中文换行。 |
| **划词二选一：复制 / 开始批注**<br>*Non-Intrusive Copy vs. Annotate* | 划选文字**不抢焦点、不强行弹窗**，原生 `Ctrl+C` 随时可用；选区上方轻量浮动条由审阅者主动选择 **`📋 复制`** 或 **`✏️ 开始批注`**。 |
| **自由拖动的批注框与增删详情框**<br>*Freely Draggable Floating Cards* | 批注编辑框与版本增删逐词对比框均支持按住标题栏任意拖动并记忆位置，绝不遮挡正在阅读的论文段落、公式或图表。 |
| **原版 PDF 直接标注版本增删**<br>*On-PDF Version Diff Overlays* | 一键开启 **`± 显示版本增删`**（默认对比次新版，可切换更早版本）：直接在原 PDF 改动行叠加半透明绿色高亮带与页边空白处 **`± 改 #N`** 标签，点击即可查看红删（`<del>`）绿增（`<ins>`）逐词对比及已删文献。 |
| **中英切换 & 一键导出喂给 AI**<br>*Bilingual View & 1-Click AI Export* | 支持 `English` / `中文` / `中英对照`（左右并排原版 PDF）切换、`70%–140%` 缩放、原 PDF 坐标章节导航、浏览器本地自动保存、JSON 导入导出，以及**一键复制结构化 Markdown 批注汇总**直接粘贴给 AI 执行改稿。 |

---

## 安装方式 / Installation

### 1. 安装 Python 依赖 / Python Dependencies

```bash
pip install pypdfium2 Pillow
```

### 2. 安装 Skill 到对应 Agent / Install Skill

- **Google Antigravity**（全局生效 / Global）：
  ```bash
  git clone https://github.com/Sjhhh0106/paper-review-html.git ~/.gemini/config/skills/paper-review-html
  ```
  *(Windows PowerShell)*:
  ```powershell
  git clone https://github.com/Sjhhh0106/paper-review-html.git "$HOME\.gemini\config\skills\paper-review-html"
  ```

- **OpenAI Codex**：
  ```bash
  git clone https://github.com/Sjhhh0106/paper-review-html.git ~/.codex/skills/paper-review-html
  ```

- **Claude Code**：
  ```bash
  git clone https://github.com/Sjhhh0106/paper-review-html.git ~/.claude/skills/paper-review-html
  ```

- **项目级共享 / Project-Scoped (checked into VCS)**：
  ```bash
  git clone https://github.com/Sjhhh0106/paper-review-html.git .agents/skills/paper-review-html
  ```

---

## 快速使用 / Quickstart

### 方式一：直接让 Agent 调用（推荐）
在论文工作区中直接对 Agent 说：
- *“用 `paper-review-html` 自动识别最新和次新版本论文，生成交互式审阅 HTML。”*
- *“按下面导出的批注汇总修改论文生成新版本，并重新生成审阅 HTML。”*

### 方式二：命令行直接运行 / Direct CLI

```bash
# 1. 预检自动识别到的最新版 (latest) 与次新版 (secondLatest)
python scripts/build_paper_review_html.py --workspace /path/to/paper-workspace --inspect

# 2. 一键生成离线交互式审阅 HTML（默认输出到 <workspace>/<family><latest>_review.html）
python scripts/build_paper_review_html.py --workspace /path/to/paper-workspace
```

---

## 支持的论文目录结构 / Supported Workspace Layouts

1. **多版本兄弟目录（支持中英双语自动配对）**：
   ```text
   workspace/
   ├── mypaper_01/
   │   ├── mypaper_01.tex
   │   ├── mypaper_01.bbl
   │   └── mypaper_01.pdf
   ├── mypaper_01中文版/          # 可选：_zh / -zh / _cn / 中文版 自动配对
   │   ├── mypaper_01中文版.tex
   │   └── mypaper_01中文版.pdf
   ├── mypaper_02/                # <-- 自动识别为「最新版 (latest)」
   │   └── ...                    #     mypaper_01 自动识别为「次新版 (secondLatest)」
   └── mypaper_02中文版/
   ```
2. **同目录多版本文件**：`paper_v1.pdf` (+ `.tex`)、`paper_v2.pdf` (+ `.tex`)。
3. **Git 追踪单目录项目（如 Overleaf Git 同步）**：当前工作目录 `main.pdf` + `main.tex` 自动与 `git` 历史提交对比。
4. **纯 PDF 模式**：即使没有 `.tex` 源码、仅有多个版本的 `.pdf`，也会自动回退为 PDF 段落级逐词增删对比并在新版 PDF 上高亮定位。

---

## 人机协同改稿闭环 / Human–AI Paper Revision Loop

```text
[编译论文 PDF] ──► [生成 *_review.html] ──► [浏览器原版 PDF 审阅：划词复制 / 拖动批注 / 核对上轮增删]
       ▲                                                               │
       └──── [Agent 自动递增新版本、同步改稿并重编译] ◄── [一键复制 Markdown 批注粘贴给 Agent]
```

导出的 Markdown 批注格式清晰包含语言、页码、所属章节、原文引用与修改指令，方便 Agent 零歧义定位修改：

```markdown
# MyPaper v02 论文批注汇总（共 2 条）

## 1. [ZH · P4 · 4.2. 与基线方法的比较] 🟡 待修改
> 在相同控制条件下，该方法在全部测试样本上降低了核心误差
- **批注**：精简措辞，删除括号内的次要置信区间并移入补充材料

## 2. [EN · P6 · 5. Conclusion] 🔴 问题
> without any domain drop across clinical cohorts
- **批注**：收窄主张范围，与第 4.4 节实验证据边界保持一致
```

---

## 目录结构 / Repository Structure

```text
paper-review-html/
├── SKILL.md                                             # Agent Skill 核心指令与闭环工作流
├── README.md                                            # GitHub 中英双语说明文档
├── LICENSE                                              # MIT License
├── .gitignore
├── agents/
│   └── openai.yaml                                      # Skill 界面元数据
├── scripts/
│   └── build_paper_review_html.py                       # 零硬编码通用版本发现与原版 PDF 审阅生成器
└── references/
    └── version-discovery-and-annotation-loop.md         # 目录布局规范、CLI 参数与批注闭环细则
```

## License

[MIT](./LICENSE)
