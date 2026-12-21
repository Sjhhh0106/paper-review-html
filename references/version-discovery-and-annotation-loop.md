# Version Discovery Layouts, CLI Reference, and Annotation Loop

## 1. Automatic Version Discovery Strategies

`scripts/build_paper_review_html.py` probes the target `--workspace` in the following priority order:

1. **Versioned Sibling Directories (`versioned-sibling-directories`)**:
   - Matches folders ending in natural version tokens such as `paper1201/`, `paper1202/`, `ms_v1/`, `ms_v2/`, `draft-20261220/`, `draft-20261221/`.
   - Automatically pairs bilingual sibling folders sharing the same prefix and version ID (e.g., `paper1202` + `paper1202中文版`, `paper_v2` + `paper_v2_zh`, `ms_03_en` + `ms_03_cn`).
   - Automatically skips supplementary/figure/build folders and ignores `*supplementary*.pdf`, `*补充材料*.pdf`, `*appendix*.pdf`, and `*fig*.pdf` when selecting the primary manuscript PDF.
   - Sorts discovered versions with natural numeric sorting (`v2` < `v10`, `1209` < `1210`) + PDF modification timestamp tie-breaking:
     - `latest` = highest version (`index 0`)
     - `secondLatest` = second-highest version (`index 1`, default active diff baseline in the UI)
     - `olderVersions` = up to `--max-prev - 1` earlier versions selectable in the UI dropdown.

2. **Versioned Flat Files (`versioned-flat-files`)**:
   - Matches `*.pdf` (and optional matching `*.tex` / `*.bbl`) directly inside `--workspace`, such as `paper_v3.pdf`, `paper_v2.pdf`, `paper_v3_zh.pdf`.

3. **Git Commit History (`git-commit-history`)**:
   - When `--workspace` has a single unversioned working manuscript (e.g., `main.pdf` + `main.tex` in an Overleaf/Git repo), extracts up to `--max-prev` prior commits touching `main.tex` (`git log` / `git show`) into a temporary directory to compute word-level `<ins>` / `<del>` diffs projected onto the current compiled PDF.

4. **PDF-Only Diff Fallback**:
   - Whenever `.tex` sources are unavailable for either the current or previous version, the builder falls back automatically to comparing extracted margin-clean PDF text blocks via `SequenceMatcher`, projecting green highlight bands and red-`<del>` / green-`<ins>` diff cards onto the current PDF pages.

---

## 2. CLI Options Reference

```bash
python scripts/build_paper_review_html.py \
  --workspace <dir> \
  [--inspect] \
  [--prefix <family_prefix>] \
  [--current <ver_or_dir_or_pdf>] \
  [--prev <ver1> <ver2> ...] \
  [--max-prev 3] \
  [--scale 2.0] \
  [--title "ShortTitle"] \
  [--out <output_html_path>]
```

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--workspace` | `.` | Root directory containing versioned folders, versioned PDFs, or a Git-tracked LaTeX project. |
| `--inspect` | `false` | Print JSON report of `latest`, `secondLatest`, `olderVersions`, and resolved PDF/TeX/BBL paths without building HTML. |
| `--prefix` | auto | Filter to a specific family prefix when multiple unrelated papers live in the same workspace. |
| `--current` | auto | Explicit latest version ID, directory path, or PDF file path. |
| `--prev` | auto | Explicit list of previous version IDs, directory paths, or PDF file paths. |
| `--max-prev` | `3` | Maximum number of historical versions to embed in the diff dropdown (`secondLatest` is always first). |
| `--scale` | `2.0` | PDF rasterization DPI scale (`2.0` = sharp 144-DPI retina WebP; use `1.6` for smaller file size or `2.4` for ultra-high zoom). |
| `--title` | auto | Override short paper title displayed in the sticky header and exported Markdown heading. |
| `--out` | auto | Custom output HTML file path (defaults to `<workspace>/<family><latest>_review.html`). |

---

## 3. UI Capabilities Checklist

Every generated `*_review.html` is a **100% offline single file** (zero CDN / zero server required) providing:

- **Pixel-Exact Compiled PDF Layout**: Direct PDFium rasterization preserves exact TeX line breaks, two-column floats, math kerning, `booktabs` tables, and margin line numbers.
- **Line-Number-Free Calibrated Text Layer**: Outer-margin review line numbers (e.g., IEEE/ICME/ACL) and center-gutter line numbers (e.g., CVPR/ICCV/ECCV) are automatically stripped from the selectable layer while each visual text span is horizontally calibrated via `transform: scaleX(...)`.
- **Two-Step Selection (`📋 复制` vs. `✏️ 开始批注`)**: Selecting text never hijacks focus (`Ctrl+C` works natively). A compact floating bar offers one-click clean copy (rejoining hyphenated English wraps and CJK line wraps) or opening the annotation composer.
- **Draggable Floating Cards**: Both `#selPopover` (annotation composer) and `#diffInspector` (word-level red-`<del>` / green-`<ins>` diff viewer) can be dragged freely by their headers and remember their positions.
- **Bilingual Switching & Zoom**: `English` / `中文` / `中英对照` (side-by-side paired PDF pages) when both editions exist; `− / 100% / +` zoom (`70%–140%`).
- **Direct PDF Version-Diff Overlays**: Green `mix-blend-mode: multiply` bands over modified lines on the PDF + outer-margin `± 改 #N` and `−删 N 处` pills + `↑ / ↓` navigation + TOC green dots.
- **Persistent Annotations & AI Markdown Export**: Stored in `localStorage` per `(family, version)`, filterable by 4 color tags (`🟡 待修改`, `🔴 问题`, `🟢 保留`, `🔵 备注`), JSON export/import, and one-click Markdown export (`📋 复制批注给 AI`).
