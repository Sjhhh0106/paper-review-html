---
name: paper-review-html
description: >-
  Generate a self-contained, pixel-exact PDF interactive paper review, version-diff, and
  text-annotation HTML workstation, and apply exported Markdown annotations back to a fresh
  manuscript version. Use when the user asks to create or refresh an HTML paper reviewer,
  compare latest vs. previous paper versions visually on the compiled PDF, switch between
  English and Chinese paper editions, highlight/copy/annotate paper text, or revise a LaTeX
  manuscript from exported HTML review annotations.
---

# Paper Review HTML Workstation

Build an offline, single-file HTML workstation that embeds the **exact compiled PDF pages** (100% layout and typography fidelity) with a sub-pixel calibrated, line-number-free transparent text layer, bilingual (`English` / `中文` / `中英对照`) toggle, direct PDF version-diff overlays (`最新` vs. `次新` and older), two-step selection (`📋 复制` vs. `✏️ 开始批注`), freely draggable annotation and diff cards, and one-click Markdown feedback export for AI-driven revision.

---

## Workflow A: Auto-Discover Versions & Build Review HTML

### 1. Inspect Auto-Discovered Versions First

Run [build_paper_review_html.py](./scripts/build_paper_review_html.py) with `--inspect` on the user's paper workspace to automatically detect the **latest** (`latest`), **second-latest** (`secondLatest`), and older (`olderVersions`) compiled paper versions, along with any paired English/Chinese editions:

```bash
python "<skill-dir>/scripts/build_paper_review_html.py" --workspace "<paper-workspace>" --inspect
```

- If `pypdfium2` or `Pillow` is missing in the active Python interpreter, install them (`pip install pypdfium2 Pillow`) or invoke a Python environment on the machine that already has them.
- Verify in the JSON output that:
  - `latest.version` is the newest compiled manuscript version (not a supplementary PDF or figure PDF).
  - `secondLatest.version` is the immediately preceding manuscript version (used as the default `± 显示版本增删` baseline).
  - Both `en` and `zh` appear under `languages` whenever the project maintains paired English and Chinese editions.
- Only pass `--prefix`, `--current`, or `--prev` if multiple unrelated papers share the same directory or the user explicitly asks to compare specific non-adjacent versions. See [version-discovery-and-annotation-loop.md](./references/version-discovery-and-annotation-loop.md) for all supported layouts and override flags.

### 2. Generate the Self-Contained Review HTML

Run the builder without `--inspect`:

```bash
python "<skill-dir>/scripts/build_paper_review_html.py" --workspace "<paper-workspace>"
```

By default this writes `<workspace>/<family><latest>_review.html`.

### 3. Verify Build Output

Check the script's terminal report before replying to the user:
1. **Version pair**: Confirm `Latest version` and `Second-latest` match the expected versions.
2. **Embedded PDF pages**: Confirm page counts match the compiled PDFs (e.g., `EN=6, ZH=7`).
3. **Diff overlay counts**: Confirm non-zero diff counts when changes exist between `latest` and `secondLatest`, and `0` leftover raw LaTeX commands (`Leftover raw LaTeX : 0 []`).

Return a clickable link to the generated `*_review.html` file.

---

## Workflow B: Apply Exported Markdown Annotations Back to the Manuscript

When the user pastes or attaches Markdown exported via **`📋 复制批注给 AI`** (formatted as `# <Title> v<Ver> 论文批注汇总（共 N 条）` with entries `## k. [LANG · P<page> · <section>] <tag>`, `> <quote>`, `- **批注**：<instruction>`):

1. **Create a Fresh Incremented Version**:
   - Inspect existing version folders/files first so you never overwrite an existing version unless the user explicitly asks for in-place edits.
   - Clone `<latest>` to the next incremented version identifier (and its paired Chinese edition if bilingual), updating internal filenames and `\bibliography` / figure references cleanly.
2. **Apply Every Annotation Item Accurately**:
   - Locate each quoted span `> <quote>` in the main `.tex` source (noting that `LANG` indicates whether the quote was selected on the `EN` or `ZH` PDF).
   - If the project maintains paired `EN` and `ZH` manuscripts, apply each content edit **symmetrically** to both editions so they stay 1:1 aligned.
   - If the user asks to move deleted parenthetical details or secondary statistics into Supplementary Material, merge them cleanly into the corresponding supplementary `.tex` without duplicating existing tables or text.
3. **Compile & Audit PDFs**:
   - Compile main (and supplementary, if modified) PDFs, clean temporary build directories, and verify page count, zero `[?]` unresolved citations/references, and zero `Overfull \hbox` regressions.
4. **Regenerate the New Review HTML**:
   - Re-run [build_paper_review_html.py](./scripts/build_paper_review_html.py) on `<paper-workspace>`. The newly compiled version automatically becomes `latest` and the prior version becomes `secondLatest`, letting the user immediately verify every applied change via **`± 显示版本增删`**.
