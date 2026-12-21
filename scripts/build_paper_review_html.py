#!/usr/bin/env python3
"""Build a self-contained, pixel-exact PDF interactive paper review, diff, and annotation HTML.

Features:
- Automatic version discovery: detects Latest, Second-Latest (and older) paper versions across
  versioned sibling directories, versioned files, Git commit history, and EN/ZH bilingual pairs.
- 100% pixel-identical compiled PDF page rendering (via pypdfium2 + Pillow WebP) with an
  adaptive margin/gutter line-number-free sub-pixel calibrated transparent text layer.
- Two-step non-intrusive selection UX: native Ctrl+C always works; floating pill lets the
  reviewer explicitly choose Copy vs. Start Annotation.
- Freely draggable Annotation Popover and Word-Level Diff Inspector cards.
- Direct green version-diff bands + outer-margin pills on the PDF pages, paired with exact
  word-level <ins>/<del> diffs from LaTeX (.tex/.bbl) or PDF-to-PDF text fallback.
- Persistent localStorage highlights, EN/ZH/Bilingual switching, zoom, PDF-anchored TOC,
  JSON import/export, and 1-click Markdown export for AI-driven manuscript revision.

Dependencies:
    pip install pypdfium2 Pillow
"""
from __future__ import annotations

import argparse
import base64
import difflib
import html
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import pypdfium2 as pdfium
    from PIL import Image
except ImportError as exc:
    sys.stderr.write(
        f"Missing required Python package ({exc}). Install with:\n"
        "    pip install pypdfium2 Pillow\n"
    )
    sys.exit(1)


# ===========================================================================
# 1. Automatic Version & Language-Pair Discovery Engine
# ===========================================================================

EXCLUDED_DIR_NAMES = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules", "__pycache__",
    "build", "build_supp", "out", "dist", "figures", "figs", "images", "imgs",
    "assets", "scripts", "references", ".agents", ".agent", "_agents", "_agent",
    ".codex", ".codex-work", ".claude", ".gemini", "paper-review-html",
}

EXCLUDED_PDF_PATTERNS = re.compile(
    r"(?:supp(?:lement(?:ary|al)?)?|appendix|补充材料|附录|rebuttal|response|"
    r"(?:^|[_\-])fig(?:ure)?\d*|slide|poster|certificate|copyright)",
    re.IGNORECASE,
)

EXCLUDED_TEX_PATTERNS = re.compile(
    r"(?:supp(?:lement(?:ary|al)?)?|appendix|补充材料|附录|figure_labels|rebuttal|response)",
    re.IGNORECASE,
)

ZH_SUFFIX_RE = re.compile(
    r"(?:[_\-\s]*(?:中文版|中文译本|中文|zh[_\-]?cn|zh|cn|chs))$",
    re.IGNORECASE,
)
EN_SUFFIX_RE = re.compile(
    r"(?:[_\-\s]*(?:英文版|英文|en[_\-]?us|en))$",
    re.IGNORECASE,
)


@dataclass
class LangArtifact:
    lang: str  # "en" | "zh"
    pdf_path: Path
    tex_path: Optional[Path] = None
    bbl_path: Optional[Path] = None
    source_label: str = ""


@dataclass
class PaperVersion:
    ver_id: str
    family: str
    sort_key: Tuple
    mtime: float
    variants: Dict[str, LangArtifact] = field(default_factory=dict)


def natural_version_key(ver_str: str) -> Tuple:
    """Convert version string like '122011', 'v1.10.2', '2026-12-21_r2' into a comparable tuple."""
    parts = re.findall(r"\d+|[A-Za-z]+", ver_str)
    out = []
    for p in parts:
        if p.isdigit():
            out.append((1, int(p), p))
        else:
            out.append((0, 0, p.lower()))
    return tuple(out)


def detect_text_language(text: str) -> str:
    """Heuristic CJK ratio check: returns 'zh' if CJK characters represent significant prose."""
    sample = text[:6000]
    cjk = len(re.findall(r"[\u4e00-\u9fff]", sample))
    latin_words = len(re.findall(r"[A-Za-z]{2,}", sample))
    if cjk >= 40 and cjk > latin_words * 0.25:
        return "zh"
    return "en"


def detect_artifact_language(pdf_path: Path, tex_path: Optional[Path], explicit_hint: Optional[str]) -> str:
    if explicit_hint in ("en", "zh"):
        return explicit_hint
    if tex_path and tex_path.exists():
        try:
            raw = tex_path.read_text(encoding="utf-8", errors="ignore")
            if r"\usepackage" in raw and ("ctex" in raw or "xeCJK" in raw):
                return "zh"
            return detect_text_language(raw)
        except OSError:
            pass
    try:
        doc = pdfium.PdfDocument(str(pdf_path))
        if len(doc) > 0:
            tp = doc[0].get_textpage()
            txt = tp.get_text_range(0, min(2500, tp.count_chars()))
            return detect_text_language(txt)
    except Exception:
        pass
    return "en"


def find_main_pdf_and_tex_in_dir(folder: Path) -> Optional[Tuple[Path, Optional[Path], Optional[Path]]]:
    """Locate the primary compiled manuscript PDF (and matching main .tex/.bbl if available) in a folder."""
    pdfs = [
        f for f in folder.iterdir()
        if f.is_file() and f.suffix.lower() == ".pdf" and not EXCLUDED_PDF_PATTERNS.search(f.stem)
    ]
    if not pdfs:
        return None

    tex_candidates = [
        f for f in folder.iterdir()
        if f.is_file() and f.suffix.lower() == ".tex" and not EXCLUDED_TEX_PATTERNS.search(f.stem)
    ]
    main_tex_files: List[Path] = []
    for tf in tex_candidates:
        try:
            head = tf.read_text(encoding="utf-8", errors="ignore")[:8000]
            if r"\documentclass" in head and r"\begin{document}" in head:
                main_tex_files.append(tf)
        except OSError:
            continue

    # Prefer PDF whose stem matches a main .tex file or the folder name
    folder_norm = folder.name.lower()
    tex_by_stem = {t.stem.lower(): t for t in main_tex_files}

    def pdf_score(pf: Path) -> Tuple[int, int, float]:
        st = pf.stem.lower()
        has_matching_tex = 1 if st in tex_by_stem else 0
        matches_folder = 1 if st == folder_norm else 0
        return (has_matching_tex, matches_folder, pf.stat().st_mtime)

    pdfs.sort(key=pdf_score, reverse=True)
    chosen_pdf = pdfs[0]
    chosen_tex = tex_by_stem.get(chosen_pdf.stem.lower())
    if chosen_tex is None and len(main_tex_files) == 1:
        chosen_tex = main_tex_files[0]

    chosen_bbl: Optional[Path] = None
    for stem_try in [chosen_pdf.stem, chosen_tex.stem if chosen_tex else ""]:
        if stem_try and (folder / f"{stem_try}.bbl").exists():
            chosen_bbl = folder / f"{stem_try}.bbl"
            break
    if chosen_bbl is None:
        bbls = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() == ".bbl"]
        if len(bbls) == 1:
            chosen_bbl = bbls[0]

    return chosen_pdf, chosen_tex, chosen_bbl


def parse_name_into_family_version_lang(raw_name: str) -> Optional[Tuple[str, str, Optional[str]]]:
    """Split a directory or file stem like 'paper1202中文版' or 'paper_v2_en' into (family, ver, lang_hint)."""
    name = raw_name.strip()
    lang_hint: Optional[str] = None

    m_zh = ZH_SUFFIX_RE.search(name)
    if m_zh:
        lang_hint = "zh"
        name = name[: m_zh.start()].strip("_- ")
    else:
        m_en = EN_SUFFIX_RE.search(name)
        if m_en:
            lang_hint = "en"
            name = name[: m_en.start()].strip("_- ")

    # Match prefix + trailing version token: e.g. 'paper1202', 'paper_v1.2', 'ms-20261221', 'v3'
    m = re.match(r"^(.*?)[_\-\s]*([vV]?\d+(?:[._\-]\d+)*[a-zA-Z]?)$", name)
    if not m:
        return None
    family = (m.group(1) or "paper").strip("_- ").lower() or "paper"
    ver_raw = m.group(2)
    ver_clean = re.sub(r"^[vV](?=\d)", "", ver_raw)
    return family, ver_clean, lang_hint


def discover_from_sibling_dirs(workspace: Path, prefix_filter: Optional[str] = None) -> List[PaperVersion]:
    """Strategy 1: Discover versioned sibling directories (e.g. paper_v1/, paper_v2/, paper1202/)."""
    grouped: Dict[Tuple[str, str], PaperVersion] = {}
    for entry in sorted(workspace.iterdir()):
        if not entry.is_dir() or entry.name in EXCLUDED_DIR_NAMES or entry.name.startswith("."):
            continue
        if "skill" in entry.name.lower() and (entry / "SKILL.md").exists():
            continue
        parsed = parse_name_into_family_version_lang(entry.name)
        if not parsed:
            continue
        family, ver_id, lang_hint = parsed
        if prefix_filter and family != prefix_filter.lower():
            continue
        found = find_main_pdf_and_tex_in_dir(entry)
        if not found:
            continue
        pdf_p, tex_p, bbl_p = found
        lang = detect_artifact_language(pdf_p, tex_p, lang_hint)
        mtime = pdf_p.stat().st_mtime
        key = (family, ver_id)
        if key not in grouped:
            grouped[key] = PaperVersion(
                ver_id=ver_id,
                family=family,
                sort_key=natural_version_key(ver_id),
                mtime=mtime,
            )
        pv = grouped[key]
        pv.mtime = max(pv.mtime, mtime)
        pv.variants[lang] = LangArtifact(
            lang=lang,
            pdf_path=pdf_p,
            tex_path=tex_p,
            bbl_path=bbl_p,
            source_label=str(entry.relative_to(workspace)),
        )

    if not grouped:
        return []

    # Group by family and choose the most active/recent family
    by_family: Dict[str, List[PaperVersion]] = {}
    for (fam, _), pv in grouped.items():
        by_family.setdefault(fam, []).append(pv)

    def family_rank(item: Tuple[str, List[PaperVersion]]) -> Tuple[int, float, int]:
        _, pvs = item
        has_multi = 1 if len(pvs) >= 2 else 0
        latest_mtime = max(x.mtime for x in pvs)
        return (has_multi, latest_mtime, len(pvs))

    chosen_family, versions = sorted(by_family.items(), key=family_rank, reverse=True)[0]
    versions.sort(key=lambda x: (x.sort_key, x.mtime), reverse=True)
    return versions


def discover_from_flat_files(workspace: Path, prefix_filter: Optional[str] = None) -> List[PaperVersion]:
    """Strategy 2: Discover versioned PDF/TeX files inside a single directory (e.g. main_v1.pdf, main_v2.pdf)."""
    grouped: Dict[Tuple[str, str], PaperVersion] = {}
    for pdf_p in sorted(workspace.glob("*.pdf")):
        if EXCLUDED_PDF_PATTERNS.search(pdf_p.stem):
            continue
        parsed = parse_name_into_family_version_lang(pdf_p.stem)
        if not parsed:
            continue
        family, ver_id, lang_hint = parsed
        if prefix_filter and family != prefix_filter.lower():
            continue
        tex_p = pdf_p.with_suffix(".tex") if pdf_p.with_suffix(".tex").exists() else None
        bbl_p = pdf_p.with_suffix(".bbl") if pdf_p.with_suffix(".bbl").exists() else None
        lang = detect_artifact_language(pdf_p, tex_p, lang_hint)
        mtime = pdf_p.stat().st_mtime
        key = (family, ver_id)
        if key not in grouped:
            grouped[key] = PaperVersion(
                ver_id=ver_id,
                family=family,
                sort_key=natural_version_key(ver_id),
                mtime=mtime,
            )
        pv = grouped[key]
        pv.mtime = max(pv.mtime, mtime)
        pv.variants[lang] = LangArtifact(
            lang=lang,
            pdf_path=pdf_p,
            tex_path=tex_p,
            bbl_path=bbl_p,
            source_label=pdf_p.name,
        )

    if not grouped:
        return []

    by_family: Dict[str, List[PaperVersion]] = {}
    for (fam, _), pv in grouped.items():
        by_family.setdefault(fam, []).append(pv)
    _, versions = sorted(
        by_family.items(),
        key=lambda kv: (1 if len(kv[1]) >= 2 else 0, max(x.mtime for x in kv[1]), len(kv[1])),
        reverse=True,
    )[0]
    versions.sort(key=lambda x: (x.sort_key, x.mtime), reverse=True)
    return versions


def discover_from_git_history(workspace: Path, max_prev: int, temp_dir: Path) -> List[PaperVersion]:
    """Strategy 3: Single working directory tracked by Git — extract previous .tex/.bbl revisions via git."""
    found = find_main_pdf_and_tex_in_dir(workspace)
    if not found:
        return []
    pdf_p, tex_p, bbl_p = found
    lang = detect_artifact_language(pdf_p, tex_p, None)
    cur = PaperVersion(
        ver_id="HEAD",
        family=pdf_p.stem.lower(),
        sort_key=(1, 999999, "head"),
        mtime=pdf_p.stat().st_mtime,
        variants={
            lang: LangArtifact(lang=lang, pdf_path=pdf_p, tex_path=tex_p, bbl_path=bbl_p, source_label="working-tree")
        },
    )
    versions = [cur]
    if not tex_p or not shutil.which("git"):
        return versions

    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=workspace, text=True, capture_output=True, check=True,
        ).stdout.strip()
        repo_root = Path(top)
        rel_tex = tex_p.resolve().relative_to(repo_root.resolve()).as_posix()
        rel_bbl = bbl_p.resolve().relative_to(repo_root.resolve()).as_posix() if bbl_p else None
        log_out = subprocess.run(
            ["git", "log", "-n", str(max_prev + 1), "--format=%h|%ct", "--", rel_tex],
            cwd=repo_root, text=True, capture_output=True, check=True,
        ).stdout.strip().splitlines()

        cur_tex_content = tex_p.read_text(encoding="utf-8", errors="ignore")
        added = 0
        for idx, line in enumerate(log_out):
            if "|" not in line:
                continue
            sha, ts = line.split("|", 1)
            show_tex = subprocess.run(
                ["git", "show", f"{sha}:{rel_tex}"],
                cwd=repo_root, text=True, capture_output=True,
            )
            if show_tex.returncode != 0:
                continue
            if idx == 0 and show_tex.stdout == cur_tex_content:
                # Working tree matches HEAD; skip HEAD as duplicate and compare against HEAD~1..
                continue
            snap_dir = temp_dir / f"git_{sha}"
            snap_dir.mkdir(parents=True, exist_ok=True)
            snap_tex = snap_dir / tex_p.name
            snap_tex.write_text(show_tex.stdout, encoding="utf-8")
            snap_bbl = None
            if rel_bbl:
                show_bbl = subprocess.run(
                    ["git", "show", f"{sha}:{rel_bbl}"],
                    cwd=repo_root, text=True, capture_output=True,
                )
                if show_bbl.returncode == 0:
                    snap_bbl = snap_dir / bbl_p.name
                    snap_bbl.write_text(show_bbl.stdout, encoding="utf-8")
            versions.append(
                PaperVersion(
                    ver_id=sha,
                    family=cur.family,
                    sort_key=(1, 999990 - added, sha),
                    mtime=float(ts),
                    variants={
                        lang: LangArtifact(
                            lang=lang, pdf_path=pdf_p, tex_path=snap_tex, bbl_path=snap_bbl, source_label=f"git:{sha}"
                        )
                    },
                )
            )
            added += 1
            if added >= max_prev:
                break
    except Exception:
        pass
    return versions


def resolve_explicit_version(workspace: Path, spec: str) -> PaperVersion:
    """Resolve an explicit version ID or folder/PDF path specified via CLI."""
    cand_path = Path(spec)
    if not cand_path.is_absolute():
        cand_path = workspace / spec
    if cand_path.is_file() and cand_path.suffix.lower() == ".pdf":
        tex_p = cand_path.with_suffix(".tex") if cand_path.with_suffix(".tex").exists() else None
        bbl_p = cand_path.with_suffix(".bbl") if cand_path.with_suffix(".bbl").exists() else None
        lang = detect_artifact_language(cand_path, tex_p, None)
        return PaperVersion(
            ver_id=cand_path.stem,
            family=cand_path.stem.lower(),
            sort_key=natural_version_key(cand_path.stem),
            mtime=cand_path.stat().st_mtime,
            variants={lang: LangArtifact(lang=lang, pdf_path=cand_path, tex_path=tex_p, bbl_path=bbl_p, source_label=str(cand_path))},
        )
    if cand_path.is_dir():
        found = find_main_pdf_and_tex_in_dir(cand_path)
        if not found:
            raise FileNotFoundError(f"No manuscript PDF found inside {cand_path}")
        pdf_p, tex_p, bbl_p = found
        lang = detect_artifact_language(pdf_p, tex_p, None)
        pv = PaperVersion(
            ver_id=cand_path.name,
            family=cand_path.name.lower(),
            sort_key=natural_version_key(cand_path.name),
            mtime=pdf_p.stat().st_mtime,
            variants={lang: LangArtifact(lang=lang, pdf_path=pdf_p, tex_path=tex_p, bbl_path=bbl_p, source_label=cand_path.name)},
        )
        # Also auto-pair matching Chinese sibling directory if present (e.g. <dir>中文版 or <dir>_zh)
        for suf in ("中文版", "中文", "_zh", "-zh", "_cn", "-cn"):
            sib = cand_path.parent / f"{cand_path.name}{suf}"
            if sib.is_dir():
                s_found = find_main_pdf_and_tex_in_dir(sib)
                if s_found:
                    pv.variants["zh"] = LangArtifact(
                        lang="zh", pdf_path=s_found[0], tex_path=s_found[1], bbl_path=s_found[2], source_label=sib.name
                    )
                    break
        return pv

    # Match against auto-discovered versions by ver_id
    all_disc = discover_from_sibling_dirs(workspace) or discover_from_flat_files(workspace)
    for v in all_disc:
        if v.ver_id == spec or f"{v.family}{v.ver_id}" == spec.lower():
            return v
    raise FileNotFoundError(f"Could not resolve version specification '{spec}' in {workspace}")


def discover_workspace_versions(
    workspace: Path,
    prefix: Optional[str],
    cur_override: Optional[str],
    prev_overrides: Optional[List[str]],
    max_prev: int,
    temp_dir: Path,
) -> Tuple[PaperVersion, List[PaperVersion], str]:
    """Return (current_version, previous_versions, discovery_strategy_name)."""
    if cur_override:
        cur_v = resolve_explicit_version(workspace, cur_override)
        if prev_overrides:
            prev_vs = [resolve_explicit_version(workspace, p) for p in prev_overrides]
        else:
            auto = discover_from_sibling_dirs(workspace, prefix) or discover_from_flat_files(workspace, prefix)
            prev_vs = [v for v in auto if v.ver_id != cur_v.ver_id][:max_prev]
        return cur_v, prev_vs, "explicit-override"

    sib = discover_from_sibling_dirs(workspace, prefix)
    if sib:
        return sib[0], sib[1 : 1 + max_prev], "versioned-sibling-directories"

    flat = discover_from_flat_files(workspace, prefix)
    if flat:
        return flat[0], flat[1 : 1 + max_prev], "versioned-flat-files"

    git_vs = discover_from_git_history(workspace, max_prev, temp_dir)
    if git_vs:
        return git_vs[0], git_vs[1 : 1 + max_prev], "git-commit-history"

    raise RuntimeError(
        f"No compiled manuscript PDF versions discovered in {workspace}. "
        "Pass --current <path-to-pdf-or-dir> explicitly."
    )


# ===========================================================================
# 2. Generalized LaTeX / BibTeX Parser & Dynamic Cross-Reference Resolver
# ===========================================================================

CAL_MAP = {
    "A": "𝒜", "B": "ℬ", "C": "𝒞", "D": "𝒟", "E": "ℰ", "F": "ℱ",
    "G": "𝒢", "H": "ℋ", "I": "ℐ", "L": "ℒ", "M": "ℳ", "N": "𝒩",
    "O": "𝒪", "P": "𝒫", "R": "ℛ", "S": "𝒮", "T": "𝒯", "V": "𝒱",
}
BB_MAP = {"R": "ℝ", "N": "ℕ", "Z": "ℤ", "E": "𝔼"}


def _extract_braced(s: str, pos: int) -> Tuple[str, int]:
    assert s[pos] == "{"
    depth = 0
    i = pos
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return s[pos + 1 : i], i + 1
        i += 1
    return s[pos + 1 :], n


def _replace_cmd_with_arg(s: str, cmd: str, fn) -> str:
    token = "\\" + cmd
    out = []
    i = 0
    n = len(s)
    while i < n:
        idx = s.find(token, i)
        if idx == -1:
            out.append(s[i:])
            break
        after = idx + len(token)
        if after < n and s[after].isalpha():
            out.append(s[i:after])
            i = after
            continue
        out.append(s[i:idx])
        j = after
        while j < n and s[j].isspace():
            j += 1
        if j < n and s[j] == "{":
            inner, nxt = _extract_braced(s, j)
            out.append(fn(inner))
            i = nxt
        elif cmd in ("mathcal", "mathbb", "mathbf", "mathrm", "hat") and j < n:
            out.append(fn(s[j]))
            i = j + 1
        else:
            out.append(token)
            i = after
    return "".join(out)


def clean_bbl_latex(s: str) -> str:
    s = s.replace("\r\n", "\n")
    s = re.sub(r"\\newblock\s*", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    for acc, rep in [(r'{\"o}', "ö"), (r'\"o', "ö"), (r'{\"u}', "ü"), (r'\"u', "ü"), (r'{\"a}', "ä"), (r'\"a', "ä")]:
        s = s.replace(acc, rep)
    s = s.replace("~", " ").replace("``", "“").replace("''", "”").replace("--", "–")
    s = re.sub(r"\{\\em\s+([^{}]+)\}", r"<em>\1</em>", s)
    for _ in range(3):
        s = re.sub(r"\{([^{}]+)\}", r"\1", s)
    s = s.replace(r"\&", "&").replace(r"\_", "_")
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(
        r"(doi:\s*)(10\.\S+?)([.,]?)(?=\s|$)",
        lambda m: f'{m.group(1)}<a class="doi-link" href="https://doi.org/{m.group(2)}" target="_blank" rel="noopener">{m.group(2)}</a>{m.group(3)}',
        s,
    )
    return s


def parse_bbl(bbl_path: Optional[Path]) -> Tuple[List[Dict], Dict[str, int], Dict[str, str]]:
    if not bbl_path or not bbl_path.exists():
        return [], {}, {}
    text = bbl_path.read_text(encoding="utf-8", errors="ignore")
    pattern = re.compile(r"\\bibitem(?:\[[^\]]*\])?\{([^}]+)\}(.*?)(?=\\bibitem|\Z|\\end\{thebibliography\})", re.S)
    refs: List[Dict] = []
    key_to_num: Dict[str, int] = {}
    key_to_plain: Dict[str, str] = {}
    for idx, m in enumerate(pattern.finditer(text), 1):
        key = m.group(1).strip()
        rendered = clean_bbl_latex(m.group(2).strip())
        plain = re.sub(r"<[^>]+>", "", rendered)
        refs.append({"num": idx, "key": key, "html": rendered, "plain": plain})
        key_to_num[key] = idx
        key_to_plain[key] = plain
    return refs, key_to_num, key_to_plain


def convert_math_inner(expr: str) -> str:
    s = expr.strip()
    s = re.sub(r"\\(?:big|Big|bigg|Bigg|left|right)\s*", "", s)
    s = s.replace(r"\{", "{").replace(r"\}", "}").replace(r"\|", "‖").replace(r"\%", "%")
    s = s.replace(r"^{\circ}", "°").replace(r"^\circ", "°")

    s = _replace_cmd_with_arg(s, "operatorname", lambda a: f'<i class="m-rm">{a}</i>')
    s = _replace_cmd_with_arg(s, "text", lambda a: f'<i class="m-rm">{a}</i>')
    s = _replace_cmd_with_arg(s, "mathrm", lambda a: f'<i class="m-rm">{a}</i>')
    s = _replace_cmd_with_arg(s, "mathbf", lambda a: f"<b>{a}</b>")
    s = _replace_cmd_with_arg(s, "mathcal", lambda a: "".join(CAL_MAP.get(c, c) for c in a.strip()))
    s = _replace_cmd_with_arg(s, "mathbb", lambda a: "".join(BB_MAP.get(c, c) for c in a.strip()))
    s = _replace_cmd_with_arg(s, "hat", lambda a: f"{a.strip()}&#x0302;")
    s = _replace_cmd_with_arg(s, "tilde", lambda a: f"{a.strip()}&#x0303;")
    s = _replace_cmd_with_arg(s, "bar", lambda a: f"{a.strip()}&#x0304;")
    s = s.replace("{,}", ",")

    sym_repls = [
        (r"\varnothing", "∅"), (r"\emptyset", "∅"), (r"\setminus", " \\ "),
        (r"\notin", " ∉ "), (r"\in", " ∈ "), (r"\neq", " ≠ "),
        (r"\leq", " ≤ "), (r"\le", " ≤ "), (r"\geq", " ≥ "), (r"\ge", " ≥ "),
        (r"\cup", " ∪ "), (r"\cap", " ∩ "), (r"\odot", " ⊙ "), (r"\otimes", " ⊗ "),
        (r"\times", "×"), (r"\cdot", "·"), (r"\circ", "°"),
        (r"\pm", "±"), (r"\mp", "∓"), (r"\to", " → "), (r"\rightarrow", " → "),
        (r"\leftarrow", " ← "), (r"\sim", "~"), (r"\approx", "≈"), (r"\equiv", "≡"),
        (r"\sum", "∑"), (r"\prod", "∏"), (r"\max", '<i class="m-rm">max</i>'),
        (r"\min", '<i class="m-rm">min</i>'), (r"\arg", '<i class="m-rm">arg</i>'),
        (r"\Phi", "Φ"), (r"\Psi", "Ψ"), (r"\Omega", "Ω"), (r"\Delta", "Δ"),
        (r"\Sigma", "Σ"), (r"\Gamma", "Γ"), (r"\Lambda", "Λ"),
        (r"\alpha", "α"), (r"\beta", "β"), (r"\gamma", "γ"), (r"\delta", "δ"),
        (r"\theta", "θ"), (r"\phi", "φ"), (r"\varphi", "φ"), (r"\lambda", "λ"),
        (r"\mu", "μ"), (r"\sigma", "σ"), (r"\tau", "τ"), (r"\omega", "ω"),
        (r"\epsilon", "ε"), (r"\varepsilon", "ε"), (r"\rho", "ρ"), (r"\kappa", "κ"),
        (r"\eta", "η"), (r"\ell", "ℓ"), (r"\downarrow", "↓"), (r"\uparrow", "↑"),
        (r"\,", "&#8201;"), (r"\;", " "), (r"\:", " "), (r"\!", ""),
    ]
    for k, v in sym_repls:
        s = re.sub(re.escape(k) + (r"(?![A-Za-z])" if k[1:].isalpha() else ""), v, s)

    s = s.replace("'", "′").replace("--", "–")

    def replace_scripts(txt: str) -> str:
        out = []
        i, n = 0, len(txt)
        while i < n:
            ch = txt[i]
            if ch in ("_", "^") and i + 1 < n:
                tag = "sub" if ch == "_" else "sup"
                if txt[i + 1] == "{":
                    inner, nxt = _extract_braced(txt, i + 1)
                    out.append(f"<{tag}>{replace_scripts(inner)}</{tag}>")
                    i = nxt
                    continue
                if txt[i + 1] != " ":
                    out.append(f"<{tag}>{txt[i + 1]}</{tag}>")
                    i += 2
                    continue
            out.append(ch)
            i += 1
        return "".join(out)

    s = replace_scripts(s)
    s = re.sub(r"\{([^{}]*)\}", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def format_citations(keys_csv: str, cite_map: Dict[str, int], fallback_map: Dict[str, int]) -> str:
    keys = [k.strip() for k in keys_csv.split(",") if k.strip()]
    items = []
    for k in keys:
        num = cite_map.get(k) or fallback_map.get(k)
        items.append((num if num is not None else 9999, k, num))
    if not items:
        return ""
    if all(it[2] is not None for it in items):
        items.sort(key=lambda x: x[0])
        runs: List[List[Tuple[int, str, Optional[int]]]] = []
        for it in items:
            if runs and it[0] == runs[-1][-1][0] + 1:
                runs[-1].append(it)
            else:
                runs.append([it])
        parts = []
        for r in runs:
            if len(r) >= 3:
                parts.append(f"[{r[0][0]}]–[{r[-1][0]}]")
            elif len(r) == 2:
                parts.append(f"[{r[0][0]}], [{r[1][0]}]")
            else:
                parts.append(f"[{r[0][0]}]")
        return ", ".join(parts)
    return ", ".join(f"[{it[2] if it[2] is not None else it[1]}]" for it in items)


def latex_to_html(
    src: str,
    cite_map: Dict[str, int],
    own_num_map: Dict[str, int],
    ref_map: Dict[str, str],
) -> str:
    s = src.replace("\r\n", "\n")
    lines = []
    for line in s.split("\n"):
        cleaned = re.sub(r"(?<!\\)%.*$", "", line)
        lines.append(cleaned)
    s = "\n".join(lines)

    math_slots: List[str] = []

    def _stash_math(m: re.Match) -> str:
        idx = len(math_slots)
        math_slots.append(f'<span class="math">{convert_math_inner(m.group(1))}</span>')
        return f"\x00MATH{idx}\x00"

    s = re.sub(r"\$([^$]+)\$", _stash_math, s)

    cite_slots: List[str] = []

    def _stash_cite(m: re.Match) -> str:
        idx = len(cite_slots)
        cite_slots.append(f'<span class="cite">{format_citations(m.group(1), cite_map, own_num_map)}</span>')
        return f"\x00CITE{idx}\x00"

    s = re.sub(r"~?\\cite(?:\[[^\]]*\])?\{([^}]+)\}", lambda m: " " + _stash_cite(m), s)
    s = re.sub(r"~?\\eqref\{([^}]+)\}", lambda m: f' ({ref_map.get(m.group(1).strip(), "?")})', s)
    s = re.sub(r"~?\\ref\{([^}]+)\}", lambda m: f' {ref_map.get(m.group(1).strip(), "?")}', s)

    html_slots: List[str] = []

    def _stash_tag(tag_open: str, inner_txt: str, tag_close: str) -> str:
        open_i = len(html_slots)
        html_slots.append(tag_open)
        close_i = len(html_slots)
        html_slots.append(tag_close)
        return f"\x00TAG{open_i}\x00{inner_txt}\x00TAG{close_i}\x00"

    for _ in range(2):
        s = _replace_cmd_with_arg(s, "textbf", lambda a: _stash_tag("<strong>", a, "</strong>"))
        s = _replace_cmd_with_arg(s, "emph", lambda a: _stash_tag("<em>", a, "</em>"))
        s = _replace_cmd_with_arg(s, "textit", lambda a: _stash_tag("<em>", a, "</em>"))
        s = _replace_cmd_with_arg(s, "texttt", lambda a: _stash_tag("<code>", a, "</code>"))
        s = _replace_cmd_with_arg(
            s, "shortstack",
            lambda a: " ".join(p.strip() for p in a.split(r"\\") if p.strip()),
        )

    for k, v in [
        (r"\textemdash", "—"), (r"\textendash", "–"), (r"\%", "%"), (r"\&", "&"),
        (r"\_", "_"), (r"\#", "#"), (r"\$", "$"), (r"\,", "\u2009"), (r"\ ", " "),
        (r"\@", ""), ("~", "\u00a0"), ("---", "—"), ("--", "–"), ("``", "“"), ("''", "”"),
    ]:
        s = s.replace(k, v)

    s = re.sub(r"\\(?:footnotesize|scriptsize|small|normalsize|large|Large|LARGE|noindent|centering|par)\b\s*", "", s)
    s = re.sub(r"\\vspace\*?\{[^}]*\}", "", s)
    s = re.sub(r"\\hspace\*?\{[^}]*\}", " ", s)
    s = re.sub(r"\{([^{}]*)\}", r"\1", s)

    s = html.escape(s, quote=False)
    for idx, val in enumerate(html_slots):
        s = s.replace(f"\x00TAG{idx}\x00", val)
    for idx, val in enumerate(math_slots):
        s = s.replace(f"\x00MATH{idx}\x00", val)
    for idx, val in enumerate(cite_slots):
        s = s.replace(f"\x00CITE{idx}\x00", val)

    return re.sub(r"[ \t\n]+", " ", s).strip()


def expand_tex_inputs(raw_tex: str, base_dir: Path, depth: int = 0) -> str:
    """Safely expand \\input{...} and \\include{...} inside the document body."""
    if depth > 4:
        return raw_tex

    def _repl(m: re.Match) -> str:
        rel = m.group(1).strip()
        if EXCLUDED_TEX_PATTERNS.search(rel):
            return ""
        cand = base_dir / (rel if rel.endswith(".tex") else f"{rel}.tex")
        if not cand.exists():
            return m.group(0)
        try:
            sub = cand.read_text(encoding="utf-8", errors="ignore")
            return expand_tex_inputs(sub, cand.parent, depth + 1)
        except OSError:
            return m.group(0)

    return re.sub(r"\\(?:input|include)\{([^}]+)\}", _repl, raw_tex)


def build_dynamic_ref_map(body: str) -> Dict[str, str]:
    """Scan a LaTeX body in source order and compute exact section, figure, table, and equation numbers."""
    ref_map: Dict[str, str] = {}

    # 1. Sections / subsections / subsubsections
    s1 = s2 = s3 = 0
    for m in re.finditer(r"\\(section|subsection|subsubsection)\*?\{([^}]*)\}(?:\s*\\label\{([^}]+)\})?", body):
        lvl, _, lbl = m.group(1), m.group(2), m.group(3)
        if m.group(0).startswith("\\" + lvl + "*"):
            continue
        if lvl == "section":
            s1 += 1; s2 = 0; s3 = 0; num = f"{s1}"
        elif lvl == "subsection":
            s2 += 1; s3 = 0; num = f"{s1}.{s2}"
        else:
            s3 += 1; num = f"{s1}.{s2}.{s3}"
        if lbl:
            ref_map[lbl.strip()] = num

    # 2. Figures (respecting \addtocounter{figure}{N})
    fig_counter = 0
    token_re = re.compile(
        r"\\addtocounter\{figure\}\{(-?\d+)\}|\\begin\{figure\*?\}(.*?)\\end\{figure\*?\}",
        re.S,
    )
    for m in token_re.finditer(body):
        if m.group(1) is not None:
            fig_counter += int(m.group(1))
        else:
            fig_counter += 1
            lm = re.search(r"\\label\{([^}]+)\}", m.group(2))
            if lm:
                ref_map[lm.group(1).strip()] = str(fig_counter)

    # 3. Tables
    tab_counter = 0
    for m in re.finditer(r"\\begin\{table\*?\}(.*?)\\end\{table\*?\}", body, re.S):
        tab_counter += 1
        lm = re.search(r"\\label\{([^}]+)\}", m.group(1))
        if lm:
            ref_map[lm.group(1).strip()] = str(tab_counter)

    # 4. Numbered equation environments
    eq_counter = 0
    for m in re.finditer(r"\\begin\{(equation|align|gather)\}(.*?)\\end\{\1\}", body, re.S):
        eq_counter += 1
        for lm in re.finditer(r"\\label\{([^}]+)\}", m.group(2)):
            ref_map[lm.group(1).strip()] = str(eq_counter)

    return ref_map


def parse_manuscript(
    tex_path: Optional[Path],
    bbl_path: Optional[Path],
    canonical_cite_map: Optional[Dict[str, int]] = None,
) -> Optional[Dict]:
    if not tex_path or not tex_path.exists():
        return None
    raw = tex_path.read_text(encoding="utf-8", errors="ignore").replace("\r\n", "\n")
    raw = expand_tex_inputs(raw, tex_path.parent)
    refs, own_num_map, _ = parse_bbl(bbl_path)
    cite_map = canonical_cite_map if canonical_cite_map is not None else own_num_map

    # Strip comments before structural extraction
    clean_lines = [re.sub(r"(?<!\\)%.*$", "", ln) for ln in raw.split("\n")]
    raw_nc = "\n".join(clean_lines)

    doc_start = raw_nc.find(r"\begin{document}")
    doc_end = raw_nc.find(r"\end{document}")
    doc_body = raw_nc[doc_start + len(r"\begin{document}") : doc_end if doc_end != -1 else len(raw_nc)] if doc_start != -1 else raw_nc

    ref_map = build_dynamic_ref_map(doc_body)

    title_m = re.search(r"\\title(?:\[[^\]]*\])?\{", raw_nc)
    title_raw = _extract_braced(raw_nc, title_m.end() - 1)[0] if title_m else tex_path.stem
    title_html = latex_to_html(title_raw, cite_map, own_num_map, ref_map)

    abs_m = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", doc_body, re.S)
    abstract_html = latex_to_html(abs_m.group(1), cite_map, own_num_map, ref_map) if abs_m else ""

    kw_m = re.search(r"\\begin\{(?:IEEEkeywords|keywords)\}(.*?)\\end\{(?:IEEEkeywords|keywords)\}", doc_body, re.S)
    keywords_html = latex_to_html(kw_m.group(1), cite_map, own_num_map, ref_map) if kw_m else ""

    sec_first = re.search(r"\\section\*?\{", doc_body)
    body_start = kw_m.end() if kw_m else (abs_m.end() if abs_m else (sec_first.start() if sec_first else 0))
    bib_pos = doc_body.find(r"\bibliographystyle")
    if bib_pos == -1:
        bib_pos = doc_body.find(r"\bibliography{")
    if bib_pos == -1:
        bib_pos = doc_body.find(r"\begin{thebibliography}")
    body = doc_body[body_start : bib_pos if bib_pos != -1 else len(doc_body)]

    # Extract figures (caption) and tables (caption + footnote)
    figures: Dict[str, Dict] = {}

    def _extract_fig(m: re.Match) -> str:
        blk = m.group(0)
        cm = re.search(r"\\caption(?:\[[^\]]*\])?\{", blk)
        cap_raw = _extract_braced(blk, cm.end() - 1)[0] if cm else ""
        lm = re.search(r"\\label\{([^}]+)\}", blk)
        lbl = lm.group(1).strip() if lm else f"fig_{len(figures) + 1}"
        figures[lbl] = {
            "label": lbl,
            "num": ref_map.get(lbl, str(len(figures) + 1)),
            "caption": latex_to_html(cap_raw, cite_map, own_num_map, ref_map),
        }
        return ""

    body = re.sub(r"\\addtocounter\{figure\}\{[^}]+\}%?\s*", "", body)
    body = re.sub(r"\\begin\{figure\*?\}.*?\\end\{figure\*?\}", _extract_fig, body, flags=re.S)

    tables: Dict[str, Dict] = {}

    def _extract_tab(m: re.Match) -> str:
        blk = m.group(0)
        cm = re.search(r"\\caption(?:\[[^\]]*\])?\{", blk)
        cap_raw = _extract_braced(blk, cm.end() - 1)[0] if cm else ""
        lm = re.search(r"\\label\{([^}]+)\}", blk)
        lbl = lm.group(1).strip() if lm else f"tab_{len(tables) + 1}"
        mp_m = re.search(r"\\begin\{minipage\}\{[^}]+\}(.*?)\\end\{minipage\}", blk, re.S)
        fn_html = latex_to_html(mp_m.group(1), cite_map, own_num_map, ref_map) if mp_m else ""
        # Also extract compact cell text for row-change detection
        tab_envs = re.findall(r"\\begin\{tabular\*?\}(.*?)\\end\{tabular\*?\}", blk, re.S)
        rows_text = latex_to_html(" ".join(tab_envs), cite_map, own_num_map, ref_map) if tab_envs else ""
        tables[lbl] = {
            "label": lbl,
            "num": ref_map.get(lbl, str(len(tables) + 1)),
            "caption": latex_to_html(cap_raw, cite_map, own_num_map, ref_map),
            "footnote": fn_html,
            "rowsText": rows_text,
        }
        return ""

    body = re.sub(r"\\begin\{table\*?\}.*?\\end\{table\*?\}", _extract_tab, body, flags=re.S)
    body = re.sub(r"\\FloatBarrier\s*", "", body)

    # Split sections & subsections
    sec_re = re.compile(r"\\(section|subsection|subsubsection)\*?\{([^}]+)\}\s*(?:\\label\{([^}]+)\})?")
    matches = list(sec_re.finditer(body))
    sections: Dict[str, Dict] = {}
    s1 = s2 = s3 = 0

    for idx, m in enumerate(matches):
        lvl = m.group(1)
        heading_raw = m.group(2)
        if lvl == "section":
            s1 += 1; s2 = 0; s3 = 0; auto_num = f"{s1}"
        elif lvl == "subsection":
            s2 += 1; s3 = 0; auto_num = f"{s1}.{s2}"
        else:
            s3 += 1; auto_num = f"{s1}.{s2}.{s3}"
        lbl = (m.group(3) or f"sec_{auto_num}").strip()
        c_start = m.end()
        c_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        chunk = body[c_start:c_end].strip()

        # Remove display equations when splitting prose paragraphs
        chunk_no_eq = re.sub(r"\\begin\{(?:equation|align|gather)\*?\}.*?\\end\{(?:equation|align|gather)\*?\}", "\n\n", chunk, flags=re.S)
        paras: List[Dict] = []
        for p_raw in re.split(r"\n\s*\n+", chunk_no_eq):
            p_clean = p_raw.strip()
            if not p_clean:
                continue
            p_html = latex_to_html(p_clean, cite_map, own_num_map, ref_map)
            if p_html:
                paras.append({"id": f"{lbl}__p{len(paras) + 1}", "html": p_html})

        sections[lbl] = {
            "label": lbl,
            "level": lvl,
            "num": ref_map.get(lbl, auto_num),
            "heading": latex_to_html(heading_raw, cite_map, own_num_map, ref_map),
            "paras": paras,
        }

    return {
        "title": title_html,
        "abstract": abstract_html,
        "keywords": keywords_html,
        "sections": sections,
        "figures": figures,
        "tables": tables,
        "refs": refs,
        "cite_num_map": own_num_map,
    }


# ===========================================================================
# 3. Inline Word / Character Diff Engine
# ===========================================================================

TOKEN_SPLIT_EN = re.compile(r"(<[^>]+>|\s+|[A-Za-z0-9]+(?:[’'-][A-Za-z0-9]+)*|[^\s<])")
TOKEN_SPLIT_ZH = re.compile(r"(<[^>]+>|\s+|[\u4e00-\u9fff]|[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*|[^\s<])")


def tokenize_html(h: str, is_zh: bool) -> List[str]:
    pat = TOKEN_SPLIT_ZH if is_zh else TOKEN_SPLIT_EN
    return [t for t in pat.findall(h) if t != ""]


def merge_adjacent_tags(h: str) -> str:
    h = re.sub(r"</ins>(\s*)<ins class=\"diff-ins\">", r"\1", h)
    h = re.sub(r"</del>(\s*)<del class=\"diff-del\">", r"\1", h)
    return h


def compute_inline_diff(old_html: str, new_html: str, is_zh: bool) -> Tuple[str, bool]:
    if old_html == new_html:
        return new_html, False
    if not old_html:
        return f'<ins class="diff-ins">{new_html}</ins>', True
    if not new_html:
        return f'<del class="diff-del">{old_html}</del>', True

    a = tokenize_html(old_html, is_zh)
    b = tokenize_html(new_html, is_zh)
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    out: List[str] = []
    changed = False
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            out.append("".join(b[j1:j2]))
        elif tag == "insert":
            seg = "".join(b[j1:j2])
            if seg.strip():
                changed = True
                out.append(f'<ins class="diff-ins">{seg}</ins>')
            else:
                out.append(seg)
        elif tag == "delete":
            seg = "".join(a[i1:i2])
            if re.sub(r"<[^>]+>", "", seg).strip():
                changed = True
                out.append(f'<del class="diff-del">{seg}</del>')
        elif tag == "replace":
            old_seg = "".join(a[i1:i2])
            new_seg = "".join(b[j1:j2])
            if re.sub(r"<[^>]+>", "", old_seg).strip() or re.sub(r"<[^>]+>", "", new_seg).strip():
                changed = True
            if re.sub(r"<[^>]+>", "", old_seg).strip():
                out.append(f'<del class="diff-del">{old_seg}</del>')
            if new_seg.strip():
                out.append(f'<ins class="diff-ins">{new_seg}</ins>')
            else:
                out.append(new_seg)
    return merge_adjacent_tags("".join(out)), changed


# ===========================================================================
# 4. Pixel-Exact PDF Page Renderer, Adaptive Line-Number-Free Text Layer & Diffs
# ===========================================================================

def _norm_pdf_match(s: str) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    s = s.replace("\ufffe", "").replace("\u2009", "").replace("\u00a0", "")
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", s).lower()


HEADING_DETECT_EN = re.compile(
    r"^(?:abstract|references|acknowledgm?ents?|(?:[ivx]+|\d+)(?:\.\d+)*\.?\s+[A-Z].{2,80})$",
    re.IGNORECASE,
)
HEADING_DETECT_ZH = re.compile(
    r"^(?:摘\s*要|参考文献|致\s*谢|(?:[ivx]+|\d+)(?:\.\d+)*\.?\s*\S.{1,50})$",
    re.IGNORECASE,
)


def extract_pdf_document(
    pdf_path: Path,
    is_zh: bool,
    tex_toc: Optional[List[Dict]] = None,
    scale: float = 2.0,
) -> Dict:
    """Render every PDF page as crisp WebP + extract adaptive line-number-free visual spans & TOC anchors."""
    doc = pdfium.PdfDocument(str(pdf_path))
    pages_out: List[Dict] = []

    toc_targets = []
    if tex_toc:
        for t in tex_toc:
            bare_title = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", t["title"]).strip()
            toc_targets.append({
                "id": t["id"],
                "title": t["title"],
                "bare_title": bare_title,
                "level": t["level"],
                "norm": _norm_pdf_match(t["title"]),
                "norm_bare": _norm_pdf_match(bare_title),
                "page": None,
                "y": None,
            })

    sec_names: List[str] = ["标题" if is_zh else "Title"]
    sec_index_map: Dict[str, int] = {sec_names[0]: 0}

    def get_sec_idx(name: str) -> int:
        if name not in sec_index_map:
            sec_index_map[name] = len(sec_names)
            sec_names.append(name)
        return sec_index_map[name]

    cur_sec = sec_names[0]
    next_toc_i = 0
    auto_toc: List[Dict] = []

    for pi in range(len(doc)):
        page = doc[pi]
        pw, ph = page.get_size()

        img = page.render(scale=scale).to_pil()
        if img.mode != "RGB":
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=86, method=4)
        img_uri = "data:image/webp;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        tp = page.get_textpage()
        n = tp.count_chars()

        # Adaptive outer-margin thresholds (7.4% of page width, e.g. 45.3pt on 612pt US-Letter)
        left_margin_x = pw * 0.074
        right_margin_x = pw * 0.925

        items = []
        for ci in range(n):
            ch = tp.get_text_range(ci, 1)
            if not ch:
                continue
            if ch in ("\r", "\n"):
                items.append(("BR", None))
                continue
            box = tp.get_charbox(ci)
            # Strip outer-margin review line numbers
            if (box[2] > 0 and box[2] < left_margin_x) or (box[0] > right_margin_x):
                if ch.isdigit() or ch.isspace():
                    continue
            items.append((ch, box))

        raw_lines: List[Dict] = []
        cur_chars: List[str] = []
        cur_boxes: List[Tuple[float, float, float, float]] = []
        env_b: Optional[float] = None
        env_t: Optional[float] = None

        def flush():
            nonlocal cur_chars, cur_boxes, env_b, env_t
            txt = "".join(cur_chars).strip()
            if txt and cur_boxes:
                txt = txt.replace("\ufffe", "-")
                l = min(b[0] for b in cur_boxes)
                b0 = min(b[1] for b in cur_boxes)
                r = max(b[2] for b in cur_boxes)
                t = max(b[3] for b in cur_boxes)
                # Strip isolated center-gutter review line numbers (e.g., CVPR/ICCV templates)
                cx = (l + r) / 2.0
                if txt.isdigit() and len(txt) <= 4 and (t - b0) < 8.5 and (pw * 0.482 <= cx <= pw * 0.518):
                    cur_chars, cur_boxes = [], []
                    env_b = env_t = None
                    return
                if r > l and t > b0:
                    raw_lines.append({"l": l, "b": b0, "r": r, "t": t, "text": txt})
            cur_chars, cur_boxes = [], []
            env_b = env_t = None

        for ch, box in items:
            if ch == "BR":
                flush()
                continue
            has_box = box is not None and (box[2] > box[0] or box[3] > box[1])
            if has_box and cur_boxes:
                pb = cur_boxes[-1]
                cy = (box[1] + box[3]) / 2.0
                x_gap = box[0] - pb[2]
                same_ligature = abs(box[0] - pb[0]) < 1.0 and abs(box[2] - pb[2]) < 1.0
                same_line_y = (env_b - 3.5) <= cy <= (env_t + 3.5)
                if (not same_line_y) or ((not same_ligature) and (x_gap < -6.0 or x_gap > 20.0)):
                    flush()
            if has_box:
                cur_boxes.append(box)
                cur_chars.append(ch)
                if env_b is None:
                    env_b, env_t = box[1], box[3]
                else:
                    env_b = min(env_b, box[1])
                    env_t = max(env_t, box[3])
            elif ch == " " and cur_chars and cur_chars[-1] != " ":
                cur_chars.append(" ")
        flush()

        # Merge consecutive same-line fragments split across math scripts
        merged_lines: List[Dict] = []
        mid_x = pw * 0.5
        for ln in raw_lines:
            if merged_lines:
                prev = merged_lines[-1]
                cy_p = (prev["b"] + prev["t"]) / 2.0
                cy_c = (ln["b"] + ln["t"]) / 2.0
                x_gap = ln["l"] - prev["r"]
                crosses_gutter = (
                    prev["r"] < mid_x - 3.0 and ln["l"] > mid_x + 3.0
                    and not (prev["l"] < pw * 0.25 and ln["r"] > pw * 0.75)
                )
                if abs(cy_p - cy_c) <= 4.6 and -4.0 <= x_gap <= 14.0 and not crosses_gutter:
                    nxt_t = ln["text"]
                    need_space = (
                        x_gap > 1.8
                        and nxt_t[:1] not in ",.;:)]}%"
                        and prev["text"][-1:] not in "([{"
                        and not (is_zh and ("\u4e00" <= nxt_t[0] <= "\u9fff" or "\u4e00" <= prev["text"][-1] <= "\u9fff"))
                    )
                    prev["text"] = prev["text"] + (" " if need_space else "") + nxt_t
                    prev["l"] = min(prev["l"], ln["l"])
                    prev["b"] = min(prev["b"], ln["b"])
                    prev["r"] = max(prev["r"], ln["r"])
                    prev["t"] = max(prev["t"], ln["t"])
                    continue
            merged_lines.append(ln)

        compact_lines = []
        heading_pat = HEADING_DETECT_ZH if is_zh else HEADING_DETECT_EN
        for ln in merged_lines:
            norm_ln = _norm_pdf_match(ln["text"])
            y_pct_val = round((ph - ln["t"]) / ph * 100, 3)

            if toc_targets:
                for ti in range(next_toc_i, min(len(toc_targets), next_toc_i + 3)):
                    tgt = toc_targets[ti]
                    tn = tgt["norm"]
                    tn_bare = tgt["norm_bare"]
                    matched_bare = False
                    matched = False
                    def _match_heading(target_norm: str) -> bool:
                        if not target_norm:
                            return False
                        if norm_ln == target_norm:
                            return True
                        # Wrapped multi-line heading: first visual line is a strict prefix of target_norm
                        if len(norm_ln) >= min(len(target_norm), 14) and target_norm.startswith(norm_ln):
                            return True
                        # Single-line heading with minor trailing punctuation/number
                        if len(target_norm) >= 6 and norm_ln.startswith(target_norm) and len(norm_ln) <= len(target_norm) + 8:
                            return True
                        return False

                    if _match_heading(tn):
                        matched = True
                    elif _match_heading(tn_bare):
                        matched = True
                        matched_bare = True
                    elif tgt["id"] == "sec_hdr__references" and norm_ln in ("references", "参考文献"):
                        matched = True
                    if matched:
                        if matched_bare and tgt["bare_title"]:
                            tgt["title"] = tgt["bare_title"]
                        tgt["page"] = pi + 1
                        tgt["y"] = round(y_pct_val, 2)
                        cur_sec = tgt["title"]
                        next_toc_i = ti + 1
                        break
            else:
                # PDF-only heading auto-detection
                t_strip = ln["text"].strip()
                if len(t_strip) <= 72 and heading_pat.match(t_strip):
                    lvl = 2 if re.match(r"^\d+\.\d+", t_strip) else 1
                    cur_sec = t_strip
                    auto_toc.append({
                        "id": f"auto_sec_{len(auto_toc) + 1}",
                        "title": t_strip,
                        "level": lvl,
                        "page": pi + 1,
                        "y": round(y_pct_val, 2),
                    })

            col = 0 if (ln["l"] < pw * 0.42 and ln["r"] > pw * 0.58) else (1 if (ln["l"] + ln["r"]) / 2 < mid_x else 2)
            x_pct = round(ln["l"] / pw * 100, 3)
            w_pct = round((ln["r"] - ln["l"]) / pw * 100, 3)
            h_pct = round((ln["t"] - ln["b"]) / ph * 100, 3)
            compact_lines.append([x_pct, y_pct_val, w_pct, h_pct, ln["text"], get_sec_idx(cur_sec), col])

        pages_out.append({
            "page": pi + 1,
            "w": round(pw, 2),
            "h": round(ph, 2),
            "img": img_uri,
            "lines": compact_lines,
        })

    final_toc = (
        [
            {"id": t["id"], "title": t["title"], "level": t["level"], "page": t["page"] or 1, "y": t["y"] if t["y"] is not None else 0}
            for t in toc_targets
        ]
        if toc_targets
        else auto_toc
    )

    return {"pages": pages_out, "sections": sec_names, "tocAnchors": final_toc}


def locate_lines_on_pdf(flat_lines: List[Dict], big_norm: str, html_snippet: str) -> List[Dict]:
    """Map an HTML paragraph/caption/footnote onto exact visual PDF line dicts, skipping mid-paragraph floats."""
    tn = _norm_pdf_match(html_snippet)
    if len(tn) < 8:
        return []
    anchor = tn[: min(34, len(tn))]
    idx = big_norm.find(anchor)
    if idx == -1 and len(tn) > 22:
        idx = big_norm.find(tn[8 : 8 + min(26, len(tn) - 8)])
        if idx != -1:
            idx = max(0, idx - 8)
    if idx == -1:
        return []

    start_li = 0
    for fi, f in enumerate(flat_lines):
        if f["end"] > idx:
            start_li = fi
            break

    matched: List[Dict] = []
    cursor = 0
    for f in flat_lines[start_li : min(len(flat_lines), start_li + 150)]:
        ns = f["norm"]
        if not ns:
            continue
        probe = ns[: min(14, len(ns))]
        hit_pos = tn.find(probe, max(0, cursor - 12), min(len(tn), cursor + 170))
        if hit_pos != -1:
            matched.append(f)
            cursor = max(cursor, hit_pos + len(ns))
            if cursor >= len(tn) - 1:
                break
    return matched


def build_tex_diff_overlays_for_lang(
    pdf_doc: Dict,
    cur_ms: Dict,
    prev_ms: Dict,
    is_zh: bool,
) -> List[Dict]:
    """Compare two parsed LaTeX manuscripts and project every changed block onto exact PDF line boxes."""
    flat = []
    concat = []
    pos = 0
    for pg in pdf_doc["pages"]:
        for li, ln in enumerate(pg["lines"]):
            ns = _norm_pdf_match(ln[4])
            flat.append({
                "page": pg["page"], "li": li,
                "x": ln[0], "y": ln[1], "w": ln[2], "h": ln[3], "col": ln[6],
                "norm": ns, "start": pos, "end": pos + len(ns),
            })
            concat.append(ns)
            pos += len(ns)
    big = "".join(concat)

    items_out: List[Dict] = []

    def add_item(item_id: str, sec_name: str, old_h: str, new_h: str, locate_h: Optional[str] = None, prefix_label: str = ""):
        dh, ch = compute_inline_diff(old_h, new_h, is_zh)
        if not ch:
            return
        matched = locate_lines_on_pdf(flat, big, locate_h or new_h)
        rects = [{"page": f["page"], "x": f["x"], "y": f["y"], "w": f["w"], "h": f["h"]} for f in matched]
        first = matched[0] if matched else None
        items_out.append({
            "id": item_id,
            "section": sec_name,
            "page": first["page"] if first else 1,
            "anchorY": first["y"] if first else 10,
            "col": first["col"] if first else 1,
            "rects": rects,
            "diffHtml": (f"<strong>{prefix_label}</strong>" + dh) if prefix_label else dh,
        })

    # 1. Title, Abstract, Keywords
    add_item("doc__title", "标题" if is_zh else "Title", prev_ms["title"], cur_ms["title"])
    add_item("doc__abstract", "摘要" if is_zh else "Abstract", prev_ms["abstract"], cur_ms["abstract"])
    add_item("doc__keywords", "关键词" if is_zh else "Keywords", prev_ms["keywords"], cur_ms["keywords"])

    # 2. Section paragraphs (matching by section label + unchanged-paragraph guard)
    prev_sec_keys = list(prev_ms["sections"].keys())
    for sk, sec in cur_ms["sections"].items():
        sec_title = f'{sec["num"]}. {sec["heading"]}' if sec["num"] else sec["heading"]
        old_paras: List[str] = []
        if sk in prev_ms["sections"]:
            p_sec = prev_ms["sections"][sk]
            old_paras = [p["html"] for p in p_sec["paras"]]
            if not old_paras and p_sec["level"] == "section":
                start_i = prev_sec_keys.index(sk)
                for k2 in prev_sec_keys[start_i + 1 :]:
                    if prev_ms["sections"][k2]["level"] == "section":
                        break
                    old_paras.extend(p["html"] for p in prev_ms["sections"][k2]["paras"])

        old_set = set(old_paras)
        for pi, para in enumerate(sec["paras"]):
            new_h = para["html"]
            if new_h in old_set:
                continue
            old_h = old_paras[pi] if pi < len(old_paras) and old_paras[pi] not in {p["html"] for p in sec["paras"]} else (
                old_paras[pi] if pi < len(old_paras) else ""
            )
            add_item(para["id"], sec_title, old_h, new_h)

    # 3. Figure captions
    for flbl, fig in cur_ms["figures"].items():
        old_cap = prev_ms["figures"].get(flbl, {}).get("caption", "")
        lbl_prefix = f"图 {fig['num']} 图注：" if is_zh else f"Fig. {fig['num']} caption: "
        add_item(flbl, f"图 {fig['num']}" if is_zh else f"Fig. {fig['num']}", old_cap, fig["caption"], prefix_label=lbl_prefix)

    # 4. Table captions, footnotes, and data rows
    for tlbl, tab in cur_ms["tables"].items():
        old_tab = prev_ms["tables"].get(tlbl, {})
        t_name = f"表 {tab['num']}" if is_zh else f"Table {tab['num']}"
        if old_tab.get("caption", "") != tab["caption"]:
            add_item(f"{tlbl}__cap", t_name, old_tab.get("caption", ""), tab["caption"], prefix_label=f"{t_name} 标题：" if is_zh else f"{t_name} caption: ")
        if old_tab.get("footnote", "") != tab["footnote"] and (tab["footnote"] or old_tab.get("footnote")):
            add_item(f"{tlbl}__fn", t_name, old_tab.get("footnote", ""), tab["footnote"], prefix_label=f"{t_name} 表注：" if is_zh else f"{t_name} footnote: ")
        elif old_tab.get("rowsText", "") != tab["rowsText"]:
            add_item(f"{tlbl}__rows", t_name, old_tab.get("rowsText", ""), tab["rowsText"], locate_h=tab["caption"], prefix_label=f"{t_name} 数据：" if is_zh else f"{t_name} rows: ")

    # 5. Added / modified / deleted references
    old_ref_map = {r["key"]: r for r in prev_ms["refs"]}
    cur_ref_keys = {r["key"] for r in cur_ms["refs"]}
    ref_sec_name = "参考文献" if is_zh else "References"
    for r in cur_ms["refs"]:
        if r["key"] not in old_ref_map:
            matched = locate_lines_on_pdf(flat, big, r["plain"])
            rects = [{"page": f["page"], "x": f["x"], "y": f["y"], "w": f["w"], "h": f["h"]} for f in matched]
            first = matched[0] if matched else None
            items_out.append({
                "id": f"ref_add__{r['key']}",
                "section": ref_sec_name,
                "page": first["page"] if first else len(pdf_doc["pages"]),
                "anchorY": first["y"] if first else 10,
                "col": first["col"] if first else 2,
                "rects": rects,
                "diffHtml": f'<span class="diff-badge-add">+新增 [{r["num"]}]</span> <ins class="diff-ins">{r["html"]}</ins>',
            })
        elif old_ref_map[r["key"]]["html"] != r["html"]:
            add_item(f"ref_mod__{r['key']}", ref_sec_name, old_ref_map[r["key"]]["html"], r["html"], locate_h=r["plain"])

    deleted = [r for r in prev_ms["refs"] if r["key"] not in cur_ref_keys]
    if deleted:
        ref_anchor = next(
            (t for t in pdf_doc["tocAnchors"] if "ref" in t["id"].lower() or t["title"] in ("References", "参考文献")),
            {"page": len(pdf_doc["pages"]), "y": 8},
        )
        dref_html = "<br>".join(
            f'<span class="diff-badge-del">-删除 [{r["num"]}]</span> <del class="diff-del">{r["html"]}</del>'
            for r in deleted
        )
        items_out.append({
            "id": "refs__deleted",
            "section": ref_sec_name,
            "page": ref_anchor["page"],
            "anchorY": ref_anchor["y"],
            "col": 2,
            "rects": [],
            "diffHtml": dref_html,
            "isDeletedRefs": True,
            "deletedCount": len(deleted),
        })

    return items_out


def build_pdf_only_diff_overlays(cur_pdf_doc: Dict, prev_pdf_path: Path, is_zh: bool) -> List[Dict]:
    """Fallback diff engine when .tex sources are unavailable: compares extracted PDF text lines directly."""
    prev_doc = extract_pdf_document(prev_pdf_path, is_zh=is_zh, tex_toc=None, scale=0.5)

    def group_into_blocks(pdoc: Dict) -> List[Dict]:
        blocks: List[Dict] = []
        cur_lines: List[Dict] = []
        cur_sec = ""
        for pg in pdoc["pages"]:
            sec_list = pdoc["sections"]
            for ln in pg["lines"]:
                x, y, w, h, txt, sec_i, col = ln
                sec_name = sec_list[sec_i] if sec_i < len(sec_list) else ""
                entry = {"page": pg["page"], "x": x, "y": y, "w": w, "h": h, "text": txt, "sec": sec_name, "col": col}
                if cur_lines:
                    prev_e = cur_lines[-1]
                    y_jump = abs(y - (prev_e["y"] + prev_e["h"]))
                    if pg["page"] != prev_e["page"] or col != prev_e["col"] or y_jump > 1.1 or sec_name != cur_sec:
                        blocks.append({
                            "sec": cur_sec,
                            "text": ("" if is_zh else " ").join(e["text"] for e in cur_lines),
                            "lines": cur_lines,
                        })
                        cur_lines = []
                cur_lines.append(entry)
                cur_sec = sec_name
        if cur_lines:
            blocks.append({
                "sec": cur_sec,
                "text": ("" if is_zh else " ").join(e["text"] for e in cur_lines),
                "lines": cur_lines,
            })
        return blocks

    old_blocks = group_into_blocks(prev_doc)
    new_blocks = group_into_blocks(cur_pdf_doc)
    old_norms = [_norm_pdf_match(b["text"]) for b in old_blocks]
    new_norms = [_norm_pdf_match(b["text"]) for b in new_blocks]

    sm = difflib.SequenceMatcher(a=old_norms, b=new_norms, autojunk=False)
    items_out: List[Dict] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag in ("replace", "insert"):
            for offset, nb in enumerate(new_blocks[j1:j2]):
                ob_txt = old_blocks[i1 + offset]["text"] if (tag == "replace" and i1 + offset < i2) else ""
                dh, ch = compute_inline_diff(html.escape(ob_txt), html.escape(nb["text"]), is_zh)
                if not ch:
                    continue
                first = nb["lines"][0]
                items_out.append({
                    "id": f"pdf_blk_{j1 + offset}",
                    "section": nb["sec"] or f"Page {first['page']}",
                    "page": first["page"],
                    "anchorY": first["y"],
                    "col": first["col"] or 1,
                    "rects": [{"page": e["page"], "x": e["x"], "y": e["y"], "w": e["w"], "h": e["h"]} for e in nb["lines"]],
                    "diffHtml": dh,
                })
        elif tag == "delete":
            del_txt = " / ".join(html.escape(ob["text"]) for ob in old_blocks[i1:i2])
            anchor_blk = new_blocks[min(j1, len(new_blocks) - 1)] if new_blocks else None
            first = anchor_blk["lines"][0] if anchor_blk else {"page": 1, "y": 10, "col": 1}
            items_out.append({
                "id": f"pdf_del_{i1}",
                "section": (anchor_blk["sec"] if anchor_blk else "Deleted"),
                "page": first["page"],
                "anchorY": first["y"],
                "col": first.get("col", 1) or 1,
                "rects": [],
                "diffHtml": f'<span class="diff-badge-del">-删除段落</span> <del class="diff-del">{del_txt}</del>',
                "isDeletedRefs": True,
                "deletedCount": i2 - i1,
            })
    return items_out


# ===========================================================================
# 5. Assemble Complete Multi-Version Payload
# ===========================================================================

def extract_short_paper_title(cur_ver: PaperVersion, parsed_ms: Dict[str, Optional[Dict]], explicit_title: Optional[str]) -> str:
    if explicit_title:
        return explicit_title
    for lang in ("en", "zh"):
        ms = parsed_ms.get(lang)
        if ms and ms.get("title"):
            plain = html.unescape(re.sub(r"<[^>]+>", "", ms["title"])).strip()
            if ":" in plain:
                prefix = plain.split(":", 1)[0].strip()
                if 2 <= len(prefix) <= 28:
                    return prefix
            if "：" in plain:
                prefix = plain.split("：", 1)[0].strip()
                if 2 <= len(prefix) <= 28:
                    return prefix
            return plain[:32] + ("…" if len(plain) > 32 else "")
    return cur_ver.family.upper()


def build_review_payload(
    cur_ver: PaperVersion,
    prev_vers: List[PaperVersion],
    scale: float = 2.0,
    explicit_title: Optional[str] = None,
) -> Tuple[Dict, List[Tuple[str, str, str]]]:
    avail_langs = [l for l in ("en", "zh") if l in cur_ver.variants]
    if not avail_langs:
        raise RuntimeError(f"Current version {cur_ver.ver_id} has no PDF variants.")

    cur_parsed: Dict[str, Optional[Dict]] = {}
    pdf_docs: Dict[str, Dict] = {}
    leftovers: List[Tuple[str, str, str]] = []

    for lang in avail_langs:
        art = cur_ver.variants[lang]
        ms = parse_manuscript(art.tex_path, art.bbl_path)
        cur_parsed[lang] = ms
        tex_toc = None
        if ms:
            tex_toc = [{"id": "doc__abstract", "title": "摘要" if lang == "zh" else "Abstract", "level": 1}]
            for sk, sec in ms["sections"].items():
                t_str = f'{sec["num"]}. {sec["heading"]}' if sec["num"] else sec["heading"]
                tex_toc.append({"id": f"sec_hdr__{sk}", "title": html.unescape(re.sub(r"<[^>]+>", "", t_str)), "level": 1 if sec["level"] == "section" else 2})
            if ms["refs"]:
                tex_toc.append({"id": "sec_hdr__references", "title": "参考文献" if lang == "zh" else "References", "level": 1})

            # Audit leftover raw LaTeX commands
            for sk, sec in ms["sections"].items():
                for p in sec["paras"]:
                    plain_p = re.sub(r"<[^>]+>", " ", p["html"])
                    for m in re.finditer(r"\\[A-Za-z]+", plain_p):
                        leftovers.append((p["id"], lang, m.group(0)))

        pdf_docs[lang] = extract_pdf_document(art.pdf_path, is_zh=(lang == "zh"), tex_toc=tex_toc, scale=scale)

    prev_ids = [pv.ver_id for pv in prev_vers]
    pdf_diffs: Dict[str, Dict[str, List[Dict]]] = {lang: {} for lang in avail_langs}

    for pv in prev_vers:
        for lang in avail_langs:
            is_zh = lang == "zh"
            prev_art = pv.variants.get(lang)
            if not prev_art:
                pdf_diffs[lang][pv.ver_id] = []
                continue
            cur_ms = cur_parsed.get(lang)
            prev_ms = parse_manuscript(
                prev_art.tex_path,
                prev_art.bbl_path,
                canonical_cite_map=cur_ms["cite_num_map"] if cur_ms else None,
            ) if cur_ms else None

            if cur_ms and prev_ms:
                pdf_diffs[lang][pv.ver_id] = build_tex_diff_overlays_for_lang(pdf_docs[lang], cur_ms, prev_ms, is_zh=is_zh)
            else:
                pdf_diffs[lang][pv.ver_id] = build_pdf_only_diff_overlays(pdf_docs[lang], prev_art.pdf_path, is_zh=is_zh)

    summary_counts = {
        pv_id: {lang: len(pdf_diffs[lang].get(pv_id, [])) for lang in avail_langs}
        for pv_id in prev_ids
    }

    short_title = extract_short_paper_title(cur_ver, cur_parsed, explicit_title)
    default_lang = "zh" if "zh" in avail_langs else avail_langs[0]

    payload = {
        "paperTitle": short_title,
        "family": cur_ver.family,
        "currentVersion": cur_ver.ver_id,
        "prevVersions": prev_ids,
        "availableLangs": avail_langs,
        "defaultLang": default_lang,
        "summaryCounts": summary_counts,
        "pdf": pdf_docs,
        "pdfDiffs": pdf_diffs,
    }
    return payload, leftovers


# ===========================================================================
# 6. Self-Contained Pixel-Exact PDF Interactive Review HTML Template
# ===========================================================================

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__PAPER_TITLE__ v__CUR_VER__ — 原版 PDF 交互式审阅 · 版本增删对比 · 划词复制与批注</title>
<style>
:root {
  --bg: #d4dce6;
  --surface: #ffffff;
  --border: #d0d8e4;
  --border-strong: #bac5d4;
  --text: #0f172a;
  --text-muted: #64748b;
  --accent: #2563eb;
  --ins-bg: #dcfce7;
  --ins-text: #14532d;
  --ins-border: #86efac;
  --del-bg: #fee2e2;
  --del-text: #991b1b;
  --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.08);
  --shadow-md: 0 12px 32px rgba(15, 23, 42, 0.22);
  --shadow-page: 0 4px 18px rgba(15, 23, 42, 0.18), 0 0 0 1px rgba(15, 23, 42, 0.08);
  --font-ui: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  --font-serif: "Times New Roman", Times, "Songti SC", "SimSun", serif;
}

* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--font-ui);
  font-size: 14px;
  line-height: 1.5;
}

.topbar {
  position: sticky;
  top: 0;
  z-index: 200;
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border);
  padding: 8px 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.topbar-group { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.brand { font-weight: 700; font-size: 14px; display: flex; align-items: center; gap: 6px; color: #0f172a; }
.ver-pill { background: #0f172a; color: #fff; font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; }
.seg-control { display: inline-flex; background: #eef2f7; padding: 2.5px; border-radius: 8px; border: 1px solid var(--border); }
.seg-btn {
  border: none; background: transparent; color: #475569; font-size: 12.5px; font-weight: 600;
  padding: 4.5px 10px; border-radius: 6px; cursor: pointer; white-space: nowrap; transition: all 0.14s;
}
.seg-btn.active { background: #fff; color: var(--accent); box-shadow: var(--shadow-sm); }
.zoom-group { display: inline-flex; align-items: center; background: #fff; border: 1px solid var(--border-strong); border-radius: 8px; overflow: hidden; }
.zoom-btn { border: none; background: transparent; color: #1e293b; font-size: 13px; font-weight: 700; padding: 4.5px 8px; cursor: pointer; }
.zoom-btn:hover { background: #f1f5f9; }
.zoom-label {
  font-size: 12px; font-weight: 600; color: #334155; min-width: 44px; text-align: center;
  border-left: 1px solid var(--border); border-right: 1px solid var(--border); padding: 4px; cursor: pointer; user-select: none;
}
.btn {
  border: 1px solid var(--border-strong); background: #fff; color: #1e293b; font-size: 12.5px; font-weight: 600;
  padding: 5.5px 10px; border-radius: 8px; cursor: pointer; display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; transition: all 0.14s;
}
.btn:hover { background: #f8fafc; border-color: #94a3b8; }
.btn-primary { background: var(--accent); color: #fff; border-color: var(--accent); }
.btn-primary:hover { background: #1d4ed8; border-color: #1d4ed8; }
.btn-diff.active { background: #ecfdf5; color: #065f46; border-color: #34d399; box-shadow: 0 0 0 2px rgba(52, 211, 153, 0.22); }
.select-prev { border: 1px solid var(--border-strong); background: #fff; color: #1e293b; font-size: 12px; font-weight: 600; padding: 5px 8px; border-radius: 8px; cursor: pointer; }
.count-badge {
  background: var(--accent); color: #fff; font-size: 11px; font-weight: 700; min-width: 18px; height: 18px;
  padding: 0 5px; border-radius: 999px; display: inline-flex; align-items: center; justify-content: center;
}
.diff-nav {
  display: none; align-items: center; gap: 4px; background: #f0fdf4; border: 1px solid #86efac;
  padding: 2px 6px; border-radius: 8px; font-size: 12px; color: #166534; font-weight: 600;
}
.diff-nav.visible { display: inline-flex; }
.diff-nav button { border: none; background: transparent; color: #166534; font-weight: 700; cursor: pointer; padding: 2px 6px; border-radius: 4px; }
.diff-nav button:hover { background: #dcfce7; }

.workspace { display: grid; grid-template-columns: 215px minmax(0, 1fr) 330px; min-height: calc(100vh - 52px); }
.workspace.hide-toc { grid-template-columns: 0px minmax(0, 1fr) 330px; }
.workspace.hide-ann { grid-template-columns: 215px minmax(0, 1fr) 0px; }
.workspace.hide-toc.hide-ann { grid-template-columns: 0px minmax(0, 1fr) 0px; }

.toc-panel {
  position: sticky; top: 52px; height: calc(100vh - 52px); overflow-y: auto;
  background: #f8fafc; border-right: 1px solid var(--border); padding: 14px 10px;
}
.workspace.hide-toc .toc-panel { display: none; }
.panel-title { font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em; color: var(--text-muted); margin: 0 0 8px 8px; }
.toc-link {
  display: flex; align-items: center; justify-content: space-between; gap: 6px; text-decoration: none;
  color: #334155; font-size: 12.5px; padding: 5px 8px; border-radius: 6px; line-height: 1.35; margin-bottom: 2px; cursor: pointer;
}
.toc-link:hover { background: #e2e8f0; color: #0f172a; }
.toc-link.lvl-2 { padding-left: 18px; font-size: 12px; color: #475569; }
.toc-page-num { font-size: 10.5px; color: #94a3b8; flex-shrink: 0; }
.toc-dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: #16a34a; margin-left: 5px; vertical-align: middle; }

.pdf-viewport { padding: 20px 24px 90px; overflow-x: auto; }
.pdf-pages-stack { display: flex; flex-direction: column; align-items: center; gap: 22px; }
.pdf-bi-row { display: flex; align-items: flex-start; justify-content: center; gap: 18px; }

.pdf-page-wrap { position: relative; display: flex; flex-direction: column; align-items: center; }
.pdf-page-meta {
  width: 100%; display: flex; justify-content: space-between; align-items: center;
  font-size: 11px; font-weight: 600; color: #475569; margin-bottom: 5px; padding: 0 4px; user-select: none;
}
.pdf-page-frame { position: relative; background: #ffffff; box-shadow: var(--shadow-page); overflow: visible; }
.pdf-page-img { position: absolute; inset: 0; width: 100%; height: 100%; display: block; user-select: none; -webkit-user-drag: none; pointer-events: none; }

.pdf-diff-layer { position: absolute; inset: 0; pointer-events: none; z-index: 2; }
.pdf-diff-rect {
  position: absolute; background: rgba(34, 197, 94, 0.22); border-bottom: 1.5px solid rgba(22, 163, 74, 0.65);
  mix-blend-mode: multiply; border-radius: 1.5px; pointer-events: none;
}
.pdf-diff-rect.flash { background: rgba(34, 197, 94, 0.42); box-shadow: 0 0 0 2px #16a34a; }
.pdf-diff-tag {
  position: absolute; z-index: 6; pointer-events: auto; border: 1px solid #16a34a; background: #dcfce7; color: #14532d;
  font-family: var(--font-ui); font-size: 10.5px; font-weight: 700; padding: 2px 6px; border-radius: 999px;
  cursor: pointer; white-space: nowrap; box-shadow: 0 2px 6px rgba(15, 23, 42, 0.16); user-select: none;
}
.pdf-diff-tag:hover { background: #16a34a; color: #fff; }
.pdf-diff-tag.is-del-ref { background: #fee2e2; border-color: #dc2626; color: #991b1b; }
.pdf-diff-tag.is-del-ref:hover { background: #dc2626; color: #fff; }
.pdf-diff-tag.col-left { left: -12px; transform: translateX(-100%); }
.pdf-diff-tag.col-right { right: -12px; transform: translateX(100%); }

.pdf-ann-layer { position: absolute; inset: 0; pointer-events: none; z-index: 3; }
.pdf-hl-rect { position: absolute; mix-blend-mode: multiply; border-radius: 1.5px; pointer-events: none; transition: box-shadow 0.2s; }
.pdf-hl-yellow { background: rgba(254, 240, 138, 0.78); border-bottom: 1.5px solid #eab308; }
.pdf-hl-red    { background: rgba(254, 202, 202, 0.80); border-bottom: 1.5px solid #ef4444; }
.pdf-hl-green  { background: rgba(187, 247, 208, 0.80); border-bottom: 1.5px solid #22c55e; }
.pdf-hl-blue   { background: rgba(191, 219, 254, 0.80); border-bottom: 1.5px solid #3b82f6; }
.pdf-hl-rect.flash { box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.75); }
.pdf-ann-pin {
  position: absolute; z-index: 5; pointer-events: auto; width: 14px; height: 14px; border-radius: 50%;
  border: 2px solid #fff; box-shadow: 0 1px 4px rgba(15, 23, 42, 0.35); cursor: pointer; transform: translate(-50%, -10%);
}
.pdf-ann-pin.pin-yellow { background: #eab308; }
.pdf-ann-pin.pin-red    { background: #ef4444; }
.pdf-ann-pin.pin-green  { background: #22c55e; }
.pdf-ann-pin.pin-blue   { background: #3b82f6; }

.pdf-text-layer {
  position: absolute; inset: 0; z-index: 4; font-size: 0; line-height: 0;
  user-select: text; -webkit-user-select: text; overflow: hidden;
}
.pdf-tl {
  position: absolute; white-space: pre; color: transparent; transform-origin: 0 0;
  cursor: text; line-height: 1; font-family: var(--font-serif);
}
.pdf-tl::selection { background: rgba(37, 99, 235, 0.28); color: transparent; }

.ann-panel {
  position: sticky; top: 52px; height: calc(100vh - 52px); display: flex; flex-direction: column;
  background: #f8fafc; border-left: 1px solid var(--border);
}
.workspace.hide-ann .ann-panel { display: none; }
.ann-header { padding: 12px 12px 9px; border-bottom: 1px solid var(--border); background: #fff; }
.ann-header-row { display: flex; align-items: center; justify-content: space-between; margin-bottom: 7px; }
.ann-filters { display: flex; gap: 4px; flex-wrap: wrap; }
.filter-chip { border: 1px solid var(--border); background: #fff; color: #475569; font-size: 11px; font-weight: 600; padding: 2.5px 7.5px; border-radius: 999px; cursor: pointer; }
.filter-chip.active { background: #0f172a; color: #fff; border-color: #0f172a; }
.ann-list { flex: 1; overflow-y: auto; padding: 10px; display: flex; flex-direction: column; gap: 9px; }
.ann-empty { text-align: center; color: var(--text-muted); font-size: 12.5px; padding: 32px 14px; line-height: 1.7; }
.ann-card { background: #fff; border: 1px solid var(--border); border-left: 4px solid #eab308; border-radius: 8px; padding: 9px 11px; box-shadow: var(--shadow-sm); cursor: pointer; }
.ann-card:hover { box-shadow: 0 4px 12px rgba(15, 23, 42, 0.08); }
.ann-card.c-yellow { border-left-color: #eab308; }
.ann-card.c-red    { border-left-color: #ef4444; }
.ann-card.c-green  { border-left-color: #22c55e; }
.ann-card.c-blue   { border-left-color: #3b82f6; }
.ann-card.active   { outline: 2px solid var(--accent); }
.ann-card-top { display: flex; align-items: center; justify-content: space-between; gap: 5px; font-size: 11px; color: var(--text-muted); margin-bottom: 5px; }
.ann-tag { font-weight: 700; padding: 1px 6px; border-radius: 4px; font-size: 10.5px; }
.tag-yellow { background: #fef9c3; color: #854d0e; }
.tag-red    { background: #fee2e2; color: #991b1b; }
.tag-green  { background: #dcfce7; color: #166534; }
.tag-blue   { background: #dbeafe; color: #1e40af; }
.ann-quote { font-size: 12px; color: #334155; background: #f8fafc; border-radius: 5px; padding: 5px 7px; margin-bottom: 6px; border-left: 2px solid #cbd5e1; max-height: 76px; overflow-y: auto; line-height: 1.45; }
.ann-note-edit { width: 100%; border: 1px solid #e2e8f0; border-radius: 6px; padding: 5px 7px; font-family: var(--font-ui); font-size: 12.5px; line-height: 1.48; color: #0f172a; resize: vertical; min-height: 44px; }
.ann-note-edit:focus { outline: none; border-color: var(--accent); }
.ann-card-actions { display: flex; justify-content: space-between; align-items: center; margin-top: 5px; }
.color-dots { display: flex; gap: 5px; }
.color-dot { width: 14px; height: 14px; border-radius: 50%; border: 2px solid #fff; box-shadow: 0 0 0 1px #cbd5e1; cursor: pointer; }
.color-dot.selected { box-shadow: 0 0 0 2px #0f172a; }
.dot-yellow { background: #facc15; }
.dot-red    { background: #f87171; }
.dot-green  { background: #4ade80; }
.dot-blue   { background: #60a5fa; }
.btn-del-ann { border: none; background: transparent; color: #94a3b8; font-size: 11.5px; cursor: pointer; padding: 2px 6px; border-radius: 4px; }
.btn-del-ann:hover { background: #fee2e2; color: #dc2626; }
.ann-footer { padding: 9px 11px; border-top: 1px solid var(--border); background: #fff; display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
.ann-footer .btn-full { grid-column: 1 / -1; justify-content: center; }

.sel-action-bar {
  position: fixed; z-index: 990; display: none; align-items: center; gap: 2px;
  background: #0f172a; color: #f8fafc; padding: 4px 5px; border-radius: 9px;
  box-shadow: 0 8px 24px rgba(15, 23, 42, 0.32); user-select: none;
}
.sel-action-bar.visible { display: inline-flex; }
.sel-act-btn {
  border: none; background: transparent; color: #f8fafc; font-family: var(--font-ui);
  font-size: 12.5px; font-weight: 600; padding: 5px 10px; border-radius: 6px;
  cursor: pointer; display: inline-flex; align-items: center; gap: 5px; white-space: nowrap;
}
.sel-act-btn:hover { background: rgba(255, 255, 255, 0.14); }
.sel-act-btn.sel-act-primary { background: #2563eb; color: #fff; }
.sel-act-btn.sel-act-primary:hover { background: #1d4ed8; }
.sel-act-sep { width: 1px; height: 16px; background: rgba(255, 255, 255, 0.2); margin: 0 2px; }

.floating-card {
  position: fixed; z-index: 1000; display: none; background: #fff;
  border: 1px solid #cbd5e1; border-radius: 12px; box-shadow: var(--shadow-md); overflow: hidden;
}
.floating-card.visible { display: flex; flex-direction: column; }
.floating-card.dragging { box-shadow: 0 20px 46px rgba(15, 23, 42, 0.30); opacity: 0.96; }
.drag-header {
  display: flex; align-items: center; justify-content: space-between; padding: 8px 11px;
  background: #f1f5f9; border-bottom: 1px solid #e2e8f0; cursor: grab; user-select: none; touch-action: none;
}
.floating-card.dragging .drag-header { cursor: grabbing; }
.drag-title { font-size: 12.5px; font-weight: 700; color: #1e293b; display: inline-flex; align-items: center; gap: 6px; }
.drag-hint { font-weight: 500; font-size: 11px; color: #64748b; }
.close-x { border: none; background: transparent; color: #64748b; font-size: 14px; width: 24px; height: 24px; border-radius: 6px; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; }
.close-x:hover { background: #e2e8f0; color: #0f172a; }

#selPopover { width: 350px; }
.pop-body { padding: 10px 12px 11px; }
.pop-quote-preview { font-size: 11.8px; color: #334155; background: #f8fafc; border-left: 2.5px solid var(--accent); border-radius: 4px; padding: 5px 8px; margin-bottom: 8px; max-height: 58px; overflow-y: auto; line-height: 1.42; }
.pop-colors { display: flex; align-items: center; justify-content: space-between; gap: 4px; margin-bottom: 8px; }
.pop-color-btn { border: 1px solid var(--border); background: #f8fafc; font-size: 11.5px; font-weight: 600; padding: 4px 7px; border-radius: 7px; cursor: pointer; }
.pop-color-btn.active { border-color: #0f172a; background: #eff6ff; }
.pop-textarea { width: 100%; border: 1px solid var(--border-strong); border-radius: 8px; padding: 7px 9px; font-family: var(--font-ui); font-size: 13px; min-height: 70px; resize: vertical; margin-bottom: 8px; }
.pop-textarea:focus { outline: none; border-color: var(--accent); }
.pop-actions { display: flex; justify-content: space-between; align-items: center; gap: 6px; }
.pop-actions-right { display: flex; gap: 6px; }

#diffInspector { width: 480px; max-width: calc(100vw - 24px); max-height: 72vh; z-index: 995; }
.diff-inspector-body { padding: 10px 12px; overflow-y: auto; display: flex; flex-direction: column; gap: 10px; }
.diff-entry { border: 1px solid #e2e8f0; border-left: 3.5px solid #16a34a; border-radius: 8px; padding: 8px 10px; background: #fafdff; }
.diff-entry.active { outline: 2px solid #16a34a; background: #f0fdf4; }
.diff-entry.is-del { border-left-color: #dc2626; background: #fff8f8; }
.diff-entry-head { display: flex; align-items: center; justify-content: space-between; font-size: 11.5px; font-weight: 700; color: #334155; margin-bottom: 5px; }
.diff-entry-jump { border: 1px solid #cbd5e1; background: #fff; color: #0f172a; font-size: 11px; font-weight: 600; padding: 2px 7px; border-radius: 5px; cursor: pointer; }
.diff-entry-jump:hover { background: #eff6ff; border-color: var(--accent); color: var(--accent); }
.diff-entry-content { font-family: var(--font-serif); font-size: 13px; line-height: 1.56; color: #111; text-align: justify; }
ins.diff-ins { background: var(--ins-bg); color: var(--ins-text); text-decoration: none; border-bottom: 1.5px solid var(--ins-border); padding: 0 2px; border-radius: 2px; }
del.diff-del { background: var(--del-bg); color: var(--del-text); text-decoration: line-through; padding: 0 2px; border-radius: 2px; margin-right: 2px; }
.diff-badge-add, .diff-badge-del { display: inline-block; font-family: var(--font-ui); font-size: 10px; font-weight: 700; padding: 1px 5px; border-radius: 3px; vertical-align: middle; }
.diff-badge-add { background: #16a34a; color: #fff; }
.diff-badge-del { background: #dc2626; color: #fff; }
.m-rm { font-style: normal; }
.cite { color: #1d4ed8; text-decoration: none; }

.toast {
  position: fixed; bottom: 22px; left: 50%; transform: translateX(-50%) translateY(20px);
  background: #0f172a; color: #fff; padding: 9px 16px; border-radius: 10px;
  font-size: 13px; font-weight: 600; opacity: 0; pointer-events: none; transition: all 0.2s ease; z-index: 1300;
}
.toast.visible { opacity: 1; transform: translateX(-50%) translateY(0); }

@media (max-width: 1220px) { .workspace { grid-template-columns: 0px minmax(0, 1fr) 305px; } .toc-panel { display: none; } }
@media (max-width: 860px)  { .workspace { grid-template-columns: 0px minmax(0, 1fr) 0px; } .ann-panel { display: none; } }
</style>
</head>
<body>

<header class="topbar">
  <div class="topbar-group">
    <button class="btn" id="btnToggleToc" title="显示/隐藏目录">☰ 目录</button>
    <div class="brand">
      <span id="brandTitle">__PAPER_TITLE__ 审阅台</span>
      <span class="ver-pill">v__CUR_VER__</span>
    </div>
  </div>

  <div class="topbar-group">
    <div class="seg-control" id="langSwitcher" role="tablist" aria-label="语言切换"></div>

    <div class="zoom-group" title="缩放原版 PDF 页面">
      <button class="zoom-btn" id="btnZoomOut" title="缩小">−</button>
      <span class="zoom-label" id="zoomLabel" title="点击重置 100%">100%</span>
      <button class="zoom-btn" id="btnZoomIn" title="放大">+</button>
    </div>

    <button class="btn btn-diff" id="btnToggleDiff" title="在 PDF 页面上标出与对比版本相比增删的位置，并可查看逐词增删详情">
      <span>± 显示版本增删</span>
      <span class="count-badge" id="diffCountBadge" style="background:#16a34a;">0</span>
    </button>
    <select class="select-prev" id="selectPrevVer" title="选择对比的历史版本"></select>
    <div class="diff-nav" id="diffNav">
      <span id="diffPosLabel">0 / 0</span>
      <button id="btnPrevDiff" title="上一处修改">↑</button>
      <button id="btnNextDiff" title="下一处修改">↓</button>
      <button id="btnOpenDiffList" title="打开可拖动逐词增删详情框">📑 详情</button>
    </div>
  </div>

  <div class="topbar-group">
    <button class="btn" id="btnCopyMd" title="将全部批注复制为 Markdown，直接粘贴回对话让 AI 修改论文">📋 复制批注给 AI</button>
    <button class="btn" id="btnToggleAnn">
      <span>💬 批注</span>
      <span class="count-badge" id="annCountBadge">0</span>
    </button>
  </div>
</header>

<div class="workspace" id="workspace">
  <aside class="toc-panel" id="tocPanel">
    <div class="panel-title">章节导航（原 PDF 定位）</div>
    <nav id="tocList"></nav>
  </aside>

  <main class="pdf-viewport" id="pdfViewport">
    <div class="pdf-pages-stack" id="pdfStack"></div>
  </main>

  <aside class="ann-panel" id="annPanel">
    <div class="ann-header">
      <div class="ann-header-row">
        <strong style="font-size:13.5px;">PDF 划词批注列表</strong>
        <span style="font-size:11px;color:#64748b;">选字后可选复制或批注</span>
      </div>
      <div class="ann-filters" id="annFilters">
        <button class="filter-chip active" data-filter="all">全部</button>
        <button class="filter-chip" data-filter="yellow">🟡 待修改</button>
        <button class="filter-chip" data-filter="red">🔴 问题</button>
        <button class="filter-chip" data-filter="green">🟢 保留</button>
        <button class="filter-chip" data-filter="blue">🔵 备注</button>
      </div>
    </div>
    <div class="ann-list" id="annList"></div>
    <div class="ann-footer">
      <button class="btn btn-primary btn-full" id="btnCopyMdSide">📋 一键复制全部批注 (Markdown)</button>
      <button class="btn" id="btnExportJson">⬇ 导出 JSON</button>
      <button class="btn" id="btnImportJson">⬆ 导入 JSON</button>
      <input type="file" id="importFileInput" accept=".json" style="display:none">
    </div>
  </aside>
</div>

<div class="sel-action-bar" id="selActionBar" role="toolbar">
  <button class="sel-act-btn" id="btnSelCopy" type="button" title="复制所选文本（直接按 Ctrl+C 同样生效）">📋 复制</button>
  <span class="sel-act-sep"></span>
  <button class="sel-act-btn sel-act-primary" id="btnSelAnnotate" type="button" title="打开可拖动批注框">✏️ 开始批注</button>
</div>

<div class="floating-card" id="selPopover">
  <div class="drag-header" id="popDragHandle" title="按住此处自由拖动批注框">
    <span class="drag-title">⋮⋮ 添加批注 <span class="drag-hint">按住可拖动</span></span>
    <button class="close-x" id="btnPopClose" type="button" title="关闭 (Esc)">✕</button>
  </div>
  <div class="pop-body">
    <div class="pop-quote-preview" id="popQuotePreview"></div>
    <div class="pop-colors">
      <button class="pop-color-btn active" data-pop-color="yellow">🟡 待修改</button>
      <button class="pop-color-btn" data-pop-color="red">🔴 问题</button>
      <button class="pop-color-btn" data-pop-color="green">🟢 保留</button>
      <button class="pop-color-btn" data-pop-color="blue">🔵 备注</button>
    </div>
    <textarea class="pop-textarea" id="popNote" placeholder="输入批注内容（Ctrl+Enter 快速保存；也可留空仅高亮）..."></textarea>
    <div class="pop-actions">
      <button class="btn" id="btnPopCopyQuote" type="button">📋 复制原文</button>
      <div class="pop-actions-right">
        <button class="btn" id="btnPopCancel" type="button">取消</button>
        <button class="btn btn-primary" id="btnPopSave" type="button">保存标注</button>
      </div>
    </div>
  </div>
</div>

<div class="floating-card" id="diffInspector">
  <div class="drag-header" id="diffDragHandle" title="按住此处自由拖动增删详情框">
    <span class="drag-title" id="diffInspectorTitle">⋮⋮ 版本增删详情 <span class="drag-hint">按住可拖动</span></span>
    <button class="close-x" id="btnDiffClose" type="button" title="关闭">✕</button>
  </div>
  <div class="diff-inspector-body" id="diffInspectorBody"></div>
</div>

<div class="toast" id="toast"></div>

<script>
const PAPER_DATA = __PAPER_DATA_JSON__;

const COLOR_LABELS = {
  yellow: { name: "待修改", icon: "🟡" },
  red:    { name: "问题",   icon: "🔴" },
  green:  { name: "保留",   icon: "🟢" },
  blue:   { name: "备注",   icon: "🔵" },
};

const STORAGE_KEY = `paper_pdf_review_annotations_${PAPER_DATA.family}_v${PAPER_DATA.currentVersion}`;

const state = {
  langMode: PAPER_DATA.defaultLang || "en",
  zoom: 1.0,
  showDiff: false,
  prevVer: PAPER_DATA.prevVersions[0] || "",
  filterColor: "all",
  annotations: [],
  activeAnnId: null,
  diffCursor: -1,
  pendingCopyText: "",
  pendingAnnCandidate: null,
  pendingSelection: null,
  pendingAnchorRect: null,
  popColor: "yellow",
  dragState: {},
};

function loadAnnotations() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw) state.annotations = JSON.parse(raw);
  } catch (e) {}
}

function saveAnnotations() {
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(state.annotations)); } catch (e) {}
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("visible");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.remove("visible"), 2200);
}

async function copyTextSafe(text, msg) {
  if (!text) return;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      if (msg) showToast(msg);
      return;
    }
  } catch (e) {}
  const sx = window.scrollX, sy = window.scrollY;
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.cssText = "position:fixed;top:-9999px;left:-9999px;opacity:0;";
  document.body.appendChild(ta);
  ta.focus({ preventScroll: true });
  ta.select();
  try {
    document.execCommand("copy");
    if (msg) showToast(msg);
  } catch (err) {
    showToast("复制失败，请直接使用 Ctrl+C");
  }
  document.body.removeChild(ta);
  window.scrollTo(sx, sy);
}

function escapeHtml(s) {
  return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
}

function cleanSelectedPdfText(raw, lang) {
  if (!raw) return "";
  let s = raw.replace(/\r/g, "");
  s = s.replace(/([A-Za-z])-\s*\n\s*([a-z])/g, "$1$2");
  if (lang === "zh") {
    s = s.replace(/([\u4e00-\u9fff，。；：！？、“”（）])\s*\n\s*([\u4e00-\u9fff（“])/g, "$1$2");
    s = s.replace(/\s*\n\s*/g, " ");
  } else {
    s = s.replace(/\s*\n\s*/g, " ");
  }
  return s.replace(/[ \t]{2,}/g, " ").trim();
}

function getActivePrimaryLang() {
  if (state.langMode === "bi") return PAPER_DATA.availableLangs.includes("zh") ? "zh" : PAPER_DATA.availableLangs[0];
  return state.langMode;
}

function getPageWidthPx() {
  const base = state.langMode === "bi" ? 560 : 816;
  return Math.round(base * state.zoom);
}

function buildSinglePageHtml(lang, pageObj) {
  const totalPages = PAPER_DATA.pdf[lang].pages.length;
  const secList = PAPER_DATA.pdf[lang].sections;
  const widthPx = getPageWidthPx();
  const spans = pageObj.lines.map(ln => {
    const [x, y, w, h, text, secIdx] = ln;
    return `<span class="pdf-tl" data-x="${x}" data-y="${y}" data-w="${w}" data-h="${h}" data-sec="${escapeHtml(secList[secIdx] || "")}" style="left:${x}%;top:${y}%;height:${h}%;">${escapeHtml(text)}</span>`;
  }).join("\n");

  const label = lang === "en"
    ? `English · Page ${pageObj.page} / ${totalPages}`
    : `中文版 · 第 ${pageObj.page} / ${totalPages} 页`;

  return `<div class="pdf-page-wrap" data-lang="${lang}" data-page="${pageObj.page}">
    <div class="pdf-page-meta"><span>${label}</span><span>Original Compiled PDF</span></div>
    <div class="pdf-page-frame" data-lang="${lang}" data-page="${pageObj.page}" style="width:${widthPx}px;aspect-ratio:${pageObj.w} / ${pageObj.h};">
      <img class="pdf-page-img" src="${pageObj.img}" alt="${label}" draggable="false">
      <div class="pdf-diff-layer"></div>
      <div class="pdf-ann-layer"></div>
      <div class="pdf-text-layer">${spans}</div>
    </div>
  </div>`;
}

function calibrateAllTextLayers() {
  document.querySelectorAll(".pdf-page-frame").forEach(frame => {
    const pw = frame.clientWidth;
    const ph = frame.clientHeight;
    if (!pw || !ph) return;
    frame.querySelectorAll(".pdf-tl").forEach(sp => {
      const wPct = parseFloat(sp.dataset.w);
      const hPct = parseFloat(sp.dataset.h);
      const targetW = (wPct / 100) * pw;
      const targetH = (hPct / 100) * ph;
      sp.style.transform = "";
      sp.style.fontSize = `${Math.max(4.5, targetH * 0.96).toFixed(2)}px`;
      const natW = sp.getBoundingClientRect().width;
      if (natW > 0.5 && targetW > 0.5) {
        sp.style.transform = `scaleX(${(targetW / natW).toFixed(4)})`;
      }
    });
  });
}

function renderPages() {
  const stack = document.getElementById("pdfStack");
  const parts = [];
  if (state.langMode === "bi" && PAPER_DATA.pdf.en && PAPER_DATA.pdf.zh) {
    const enPages = PAPER_DATA.pdf.en.pages;
    const zhPages = PAPER_DATA.pdf.zh.pages;
    const maxN = Math.max(enPages.length, zhPages.length);
    for (let i = 0; i < maxN; i++) {
      parts.push('<div class="pdf-bi-row">');
      if (i < enPages.length) parts.push(buildSinglePageHtml("en", enPages[i]));
      if (i < zhPages.length) parts.push(buildSinglePageHtml("zh", zhPages[i]));
      parts.push('</div>');
    }
  } else {
    const lang = PAPER_DATA.pdf[state.langMode] ? state.langMode : PAPER_DATA.availableLangs[0];
    for (const pg of PAPER_DATA.pdf[lang].pages) {
      parts.push(buildSinglePageHtml(lang, pg));
    }
  }
  stack.innerHTML = parts.join("");
  document.getElementById("zoomLabel").textContent = `${Math.round(state.zoom * 100)}%`;

  requestAnimationFrame(() => {
    calibrateAllTextLayers();
    renderAnnotationOverlays();
    renderDiffOverlays();
  });
  renderToc();
  renderAnnotationSidebar();
  updateDiffControls();
}

function renderToc() {
  const nav = document.getElementById("tocList");
  const lang = getActivePrimaryLang();
  const anchors = PAPER_DATA.pdf[lang]?.tocAnchors || [];
  const diffSecs = new Set();
  if (state.showDiff && state.prevVer) {
    (PAPER_DATA.pdfDiffs[lang]?.[state.prevVer] || []).forEach(d => diffSecs.add(d.section));
  }
  nav.innerHTML = anchors.map(a => {
    const hasD = diffSecs.has(a.title);
    return `<a class="toc-link lvl-${a.level}" data-toc-lang="${lang}" data-toc-page="${a.page}" data-toc-y="${a.y}">
      <span>${escapeHtml(a.title)}${hasD ? '<span class="toc-dot" title="此章节含版本增删"></span>' : ""}</span>
      <span class="toc-page-num">P${a.page}</span>
    </a>`;
  }).join("");
}

function scrollToPdfPosition(lang, page, yPct) {
  let frame = document.querySelector(`.pdf-page-frame[data-lang="${lang}"][data-page="${page}"]`);
  if (!frame && state.langMode !== "bi" && PAPER_DATA.pdf[lang]) {
    state.langMode = lang;
    document.querySelectorAll("[data-lang-mode]").forEach(b => b.classList.toggle("active", b.dataset.langMode === lang));
    renderPages();
    frame = document.querySelector(`.pdf-page-frame[data-lang="${lang}"][data-page="${page}"]`);
  }
  if (!frame) return;
  const rect = frame.getBoundingClientRect();
  const targetY = window.scrollY + rect.top + (yPct / 100) * rect.height - 90;
  window.scrollTo({ top: Math.max(0, targetY), behavior: "smooth" });
}

function updateDiffControls() {
  const hasPrev = PAPER_DATA.prevVersions.length > 0;
  const diffBtn = document.getElementById("btnToggleDiff");
  const selPrev = document.getElementById("selectPrevVer");
  diffBtn.style.display = hasPrev ? "" : "none";
  selPrev.style.display = hasPrev ? "" : "none";
  if (!hasPrev) return;

  const lang = getActivePrimaryLang();
  const list = PAPER_DATA.pdfDiffs[lang]?.[state.prevVer] || [];
  document.getElementById("diffCountBadge").textContent = list.length;
  diffBtn.classList.toggle("active", state.showDiff);

  const nav = document.getElementById("diffNav");
  if (!state.showDiff) {
    nav.classList.remove("visible");
    state.diffCursor = -1;
    document.getElementById("diffInspector").classList.remove("visible");
    return;
  }
  nav.classList.add("visible");
  document.getElementById("diffPosLabel").textContent = list.length ? `共 ${list.length} 处` : "无差异";
}

function renderDiffOverlays() {
  document.querySelectorAll(".pdf-diff-layer").forEach(el => { el.innerHTML = ""; });
  if (!state.showDiff || !state.prevVer) return;

  const langs = state.langMode === "bi" ? PAPER_DATA.availableLangs : [getActivePrimaryLang()];
  for (const lang of langs) {
    const items = PAPER_DATA.pdfDiffs[lang]?.[state.prevVer] || [];
    items.forEach((item, idx) => {
      for (const r of item.rects) {
        const layer = document.querySelector(`.pdf-page-frame[data-lang="${lang}"][data-page="${r.page}"] .pdf-diff-layer`);
        if (!layer) continue;
        const div = document.createElement("div");
        div.className = "pdf-diff-rect";
        div.dataset.diffIdx = String(idx);
        div.dataset.diffLang = lang;
        div.style.left = `${r.x - 0.3}%`;
        div.style.top = `${r.y - 0.12}%`;
        div.style.width = `${r.w + 0.6}%`;
        div.style.height = `${r.h + 0.28}%`;
        layer.appendChild(div);
      }
      const anchorLayer = document.querySelector(`.pdf-page-frame[data-lang="${lang}"][data-page="${item.page}"] .pdf-diff-layer`);
      if (anchorLayer) {
        const tag = document.createElement("button");
        tag.type = "button";
        const isDel = !!item.isDeletedRefs;
        tag.className = `pdf-diff-tag ${item.col === 2 ? "col-right" : "col-left"}${isDel ? " is-del-ref" : ""}`;
        tag.style.top = `${Math.max(2, item.anchorY)}%`;
        tag.textContent = isDel ? `−删 ${item.deletedCount} 处` : `± 改 #${idx + 1}`;
        tag.title = "点击查看逐词增删对比（红删绿增）";
        tag.addEventListener("click", ev => {
          ev.stopPropagation();
          openDiffInspector(lang, idx);
        });
        anchorLayer.appendChild(tag);
      }
    });
  }
}

function openDiffInspector(lang, focusIdx = -1) {
  const useLang = lang || getActivePrimaryLang();
  const items = PAPER_DATA.pdfDiffs[useLang]?.[state.prevVer] || [];
  const card = document.getElementById("diffInspector");
  document.getElementById("diffInspectorTitle").innerHTML =
    `⋮⋮ 版本增删详情（vs v${escapeHtml(state.prevVer)} · ${useLang.toUpperCase()} · 共 ${items.length} 处） <span class="drag-hint">按住可拖动</span>`;

  const body = document.getElementById("diffInspectorBody");
  if (!items.length) {
    body.innerHTML = `<div style="padding:18px;text-align:center;color:#64748b;">当前版本与 v${escapeHtml(state.prevVer)} 无内容差异。</div>`;
  } else {
    body.innerHTML = items.map((it, idx) => `
      <div class="diff-entry${idx === focusIdx ? " active" : ""}${it.isDeletedRefs ? " is-del" : ""}" data-de-idx="${idx}">
        <div class="diff-entry-head">
          <span>#${idx + 1} · ${escapeHtml(it.section)} (P${it.page})</span>
          <button class="diff-entry-jump" type="button" data-jump-lang="${useLang}" data-jump-idx="${idx}">定位到 PDF</button>
        </div>
        <div class="diff-entry-content">${it.diffHtml}</div>
      </div>
    `).join("");
  }

  if (!card.classList.contains("visible")) {
    card.classList.add("visible");
    const saved = state.dragState.diffInspector;
    const cl = saved ? clampCard(card, saved.left, saved.top) : clampCard(card, Math.max(16, window.innerWidth - 840), 70);
    card.style.left = `${cl.left}px`;
    card.style.top = `${cl.top}px`;
  }
  if (focusIdx >= 0) {
    body.querySelector(`[data-de-idx="${focusIdx}"]`)?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

function jumpToDiff(delta) {
  const lang = getActivePrimaryLang();
  const items = PAPER_DATA.pdfDiffs[lang]?.[state.prevVer] || [];
  if (!items.length) return;
  if (state.diffCursor < 0) state.diffCursor = 0;
  else state.diffCursor = (state.diffCursor + delta + items.length) % items.length;
  const item = items[state.diffCursor];
  document.getElementById("diffPosLabel").textContent = `${state.diffCursor + 1} / ${items.length}`;
  scrollToPdfPosition(lang, item.page, item.anchorY);
  document.querySelectorAll(".pdf-diff-rect.flash").forEach(el => el.classList.remove("flash"));
  document.querySelectorAll(`.pdf-diff-rect[data-diff-lang="${lang}"][data-diff-idx="${state.diffCursor}"]`).forEach(el => {
    el.classList.add("flash");
    setTimeout(() => el.classList.remove("flash"), 1600);
  });
  openDiffInspector(lang, state.diffCursor);
}

function renderAnnotationOverlays() {
  document.querySelectorAll(".pdf-ann-layer").forEach(el => { el.innerHTML = ""; });
  for (const ann of state.annotations) {
    const layer = document.querySelector(`.pdf-page-frame[data-lang="${ann.lang}"][data-page="${ann.page}"] .pdf-ann-layer`);
    if (!layer || !ann.rects || !ann.rects.length) continue;
    ann.rects.forEach((r, ri) => {
      const box = document.createElement("div");
      box.className = `pdf-hl-rect pdf-hl-${ann.color}`;
      box.dataset.annId = ann.id;
      box.style.left = `${r.x}%`;
      box.style.top = `${r.y}%`;
      box.style.width = `${r.w}%`;
      box.style.height = `${r.h}%`;
      layer.appendChild(box);
      if (ri === 0) {
        const pin = document.createElement("div");
        pin.className = `pdf-ann-pin pin-${ann.color}`;
        pin.style.left = `${Math.max(1.2, r.x - 0.6)}%`;
        pin.style.top = `${r.y}%`;
        pin.title = ann.note ? `[${COLOR_LABELS[ann.color].name}] ${ann.note}` : `[${COLOR_LABELS[ann.color].name}] 点击查看批注`;
        pin.addEventListener("click", ev => {
          ev.stopPropagation();
          state.activeAnnId = ann.id;
          document.getElementById("workspace").classList.remove("hide-ann");
          renderAnnotationSidebar();
          document.querySelector(`.ann-card[data-card-id="${CSS.escape(ann.id)}"]`)?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
        layer.appendChild(pin);
      }
    });
  }
}

function renderAnnotationSidebar() {
  document.getElementById("annCountBadge").textContent = state.annotations.length;
  const listEl = document.getElementById("annList");
  const filtered = state.filterColor === "all"
    ? state.annotations
    : state.annotations.filter(a => a.color === state.filterColor);

  if (!filtered.length) {
    listEl.innerHTML = `<div class="ann-empty">暂无批注。<br>直接在原版 PDF 任意文字上<strong>拖选文本</strong>，从浮动条选择<strong>「复制」</strong>（或直接 <code>Ctrl+C</code>）或<strong>「开始批注」</strong>。<br><br>批注框与增删详情框均支持按住标题栏自由拖动。</div>`;
    return;
  }

  listEl.innerHTML = filtered.map(ann => {
    const ci = COLOR_LABELS[ann.color] || COLOR_LABELS.yellow;
    const isAct = ann.id === state.activeAnnId;
    return `<div class="ann-card c-${ann.color}${isAct ? " active" : ""}" data-card-id="${ann.id}">
      <div class="ann-card-top">
        <div>
          <span class="ann-tag tag-${ann.color}">${ci.icon} ${ci.name}</span>
          <span style="margin-left:4px;font-weight:600;color:#475569;">${ann.lang.toUpperCase()} · P${ann.page}</span>
        </div>
        <span title="${escapeHtml(ann.section)}" style="max-width:135px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(ann.section)}</span>
      </div>
      <div class="ann-quote">“${escapeHtml(ann.quote)}”</div>
      <textarea class="ann-note-edit" data-edit-note="${ann.id}" placeholder="添加批注说明...">${escapeHtml(ann.note || "")}</textarea>
      <div class="ann-card-actions">
        <div class="color-dots">
          ${["yellow","red","green","blue"].map(c =>
            `<span class="color-dot dot-${c}${ann.color===c?" selected":""}" data-recolor="${ann.id}" data-color="${c}" title="${COLOR_LABELS[c].name}"></span>`
          ).join("")}
        </div>
        <button class="btn-del-ann" data-del-ann="${ann.id}">🗑 删除</button>
      </div>
    </div>`;
  }).join("");
}

function focusAnnotation(annId) {
  const ann = state.annotations.find(a => a.id === annId);
  if (!ann) return;
  state.activeAnnId = annId;
  renderAnnotationSidebar();
  scrollToPdfPosition(ann.lang, ann.page, ann.rects?.[0]?.y ?? 10);
  setTimeout(() => {
    document.querySelectorAll(`.pdf-hl-rect[data-ann-id="${CSS.escape(annId)}"]`).forEach(el => {
      el.classList.add("flash");
      setTimeout(() => el.classList.remove("flash"), 1400);
    });
  }, 260);
}

function hideActionBar() { document.getElementById("selActionBar").classList.remove("visible"); }
function hidePopover() { document.getElementById("selPopover").classList.remove("visible"); state.pendingSelection = null; }

function clampCard(card, left, top) {
  const w = card.offsetWidth || 350;
  return {
    left: Math.max(8, Math.min(Math.max(8, window.innerWidth - w - 8), left)),
    top: Math.max(58, Math.min(Math.max(58, window.innerHeight - 90), top)),
  };
}

function makeDraggable(cardId, handleId) {
  const card = document.getElementById(cardId);
  const handle = document.getElementById(handleId);
  let dragging = false, sx = 0, sy = 0, ol = 0, ot = 0;

  handle.addEventListener("pointerdown", ev => {
    if (ev.target.closest("button")) return;
    ev.preventDefault();
    dragging = true;
    const rect = card.getBoundingClientRect();
    sx = ev.clientX; sy = ev.clientY; ol = rect.left; ot = rect.top;
    card.classList.add("dragging");
    try { handle.setPointerCapture(ev.pointerId); } catch (e) {}
  });
  window.addEventListener("pointermove", ev => {
    if (!dragging) return;
    const pos = clampCard(card, ol + (ev.clientX - sx), ot + (ev.clientY - sy));
    card.style.left = `${pos.left}px`;
    card.style.top = `${pos.top}px`;
    state.dragState[cardId] = pos;
  });
  window.addEventListener("pointerup", ev => {
    if (!dragging) return;
    dragging = false;
    card.classList.remove("dragging");
    try { handle.releasePointerCapture(ev.pointerId); } catch (e) {}
  });
  window.addEventListener("resize", () => {
    if (!card.classList.contains("visible")) return;
    const r = card.getBoundingClientRect();
    const pos = clampCard(card, r.left, r.top);
    card.style.left = `${pos.left}px`;
    card.style.top = `${pos.top}px`;
    if (state.dragState[cardId]) state.dragState[cardId] = pos;
  });
}

function extractSelectionRectsPct(range, pageFrame) {
  const pr = pageFrame.getBoundingClientRect();
  if (!pr.width || !pr.height) return [];
  const raw = [];
  for (const r of Array.from(range.getClientRects())) {
    if (r.width < 2 || r.height < 2) continue;
    const left = Math.max(pr.left, r.left);
    const right = Math.min(pr.right, r.right);
    const top = Math.max(pr.top, r.top);
    const bottom = Math.min(pr.bottom, r.bottom);
    if (right - left < 2 || bottom - top < 2) continue;
    raw.push({
      x: +(((left - pr.left) / pr.width) * 100).toFixed(3),
      y: +(((top - pr.top) / pr.height) * 100).toFixed(3),
      w: +(((right - left) / pr.width) * 100).toFixed(3),
      h: +(((bottom - top) / pr.height) * 100).toFixed(3),
    });
  }
  raw.sort((a, b) => (Math.abs(a.y - b.y) < 0.45 ? a.x - b.x : a.y - b.y));
  const merged = [];
  for (const r of raw) {
    const last = merged[merged.length - 1];
    if (last && Math.abs(last.y - r.y) < 0.5 && r.x <= last.x + last.w + 1.2) {
      const rRight = Math.max(last.x + last.w, r.x + r.w);
      const rBot = Math.max(last.y + last.h, r.y + r.h);
      last.x = Math.min(last.x, r.x);
      last.y = Math.min(last.y, r.y);
      last.w = +(rRight - last.x).toFixed(3);
      last.h = +(rBot - last.y).toFixed(3);
    } else {
      merged.push({ ...r });
    }
  }
  return merged;
}

function handlePdfSelection(ev) {
  const bar = document.getElementById("selActionBar");
  const pop = document.getElementById("selPopover");
  const diffC = document.getElementById("diffInspector");
  if (bar.contains(ev.target) || pop.contains(ev.target) || diffC.contains(ev.target)) return;

  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || !sel.rangeCount) { hideActionBar(); return; }
  const range = sel.getRangeAt(0);
  const startFrame = (range.startContainer.nodeType === 1 ? range.startContainer : range.startContainer.parentElement)?.closest?.(".pdf-page-frame");
  if (!startFrame) { hideActionBar(); return; }

  const lang = startFrame.dataset.lang;
  const page = parseInt(startFrame.dataset.page, 10);
  const cleanText = cleanSelectedPdfText(sel.toString(), lang);
  if (!cleanText) { hideActionBar(); return; }

  state.pendingCopyText = cleanText;
  const startSpan = (range.startContainer.nodeType === 1 ? range.startContainer : range.startContainer.parentElement)?.closest?.(".pdf-tl");
  const section = startSpan?.dataset?.sec || `Page ${page}`;
  const rects = extractSelectionRectsPct(range, startFrame);

  state.pendingAnnCandidate = rects.length ? { lang, page, section, quote: cleanText, rects } : null;

  const clientRects = Array.from(range.getClientRects()).filter(r => r.width > 1 && r.height > 1);
  const anchor = clientRects.length
    ? clientRects.reduce((best, r) => (r.top < best.top ? r : best), clientRects[0])
    : range.getBoundingClientRect();
  state.pendingAnchorRect = { left: anchor.left, right: anchor.right, top: anchor.top, bottom: anchor.bottom, width: anchor.width };

  bar.style.visibility = "hidden";
  bar.classList.add("visible");
  const bw = bar.offsetWidth || 170;
  const bh = bar.offsetHeight || 36;
  let left = Math.max(10, Math.min(window.innerWidth - bw - 10, anchor.left + anchor.width / 2 - bw / 2));
  let top = anchor.top - bh - 8;
  if (top < 58) top = anchor.bottom + 8;
  bar.style.left = `${left}px`;
  bar.style.top = `${top}px`;
  bar.style.visibility = "visible";
}

function openAnnotationPopover() {
  if (!state.pendingAnnCandidate) { showToast("未能定位选区坐标，请重新划选文本"); return; }
  state.pendingSelection = { ...state.pendingAnnCandidate };
  hideActionBar();

  const pop = document.getElementById("selPopover");
  const q = state.pendingSelection.quote;
  document.getElementById("popQuotePreview").textContent = `“${q.length > 130 ? q.slice(0, 130) + "…" : q}”`;
  document.getElementById("popNote").value = "";

  pop.style.visibility = "hidden";
  pop.classList.add("visible");

  let left, top;
  if (state.dragState.selPopover) {
    left = state.dragState.selPopover.left;
    top = state.dragState.selPopover.top;
  } else {
    const r = state.pendingAnchorRect || { left: window.innerWidth / 2, top: 180, bottom: 200, width: 0 };
    const pw = pop.offsetWidth || 350;
    const ph = pop.offsetHeight || 255;
    left = r.left + r.width / 2 - pw / 2;
    top = r.bottom + 16;
    if (top + ph > window.innerHeight - 16) top = r.top - ph - 14;
  }
  const cl = clampCard(pop, left, top);
  pop.style.left = `${cl.left}px`;
  pop.style.top = `${cl.top}px`;
  pop.style.visibility = "visible";
  setTimeout(() => document.getElementById("popNote").focus(), 20);
}

function commitPendingAnnotation() {
  if (!state.pendingSelection) return;
  const note = document.getElementById("popNote").value.trim();
  const ann = {
    id: "ann_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7),
    ...state.pendingSelection,
    color: state.popColor,
    note,
    createdAt: new Date().toISOString(),
  };
  state.annotations.push(ann);
  state.activeAnnId = ann.id;
  saveAnnotations();
  window.getSelection()?.removeAllRanges();
  hidePopover();
  renderAnnotationOverlays();
  renderAnnotationSidebar();
  document.getElementById("workspace").classList.remove("hide-ann");
  showToast("已保存批注");
}

function buildMarkdownFeedback() {
  if (!state.annotations.length) return "";
  const lines = [`# ${PAPER_DATA.paperTitle} v${PAPER_DATA.currentVersion} 论文批注汇总（共 ${state.annotations.length} 条）`, ""];
  state.annotations.forEach((a, idx) => {
    const ci = COLOR_LABELS[a.color] || COLOR_LABELS.yellow;
    lines.push(`## ${idx + 1}. [${a.lang.toUpperCase()} · P${a.page} · ${a.section}] ${ci.icon} ${ci.name}`);
    lines.push(`> ${a.quote.replace(/\n/g, " ")}`);
    if (a.note) lines.push(`- **批注**：${a.note}`);
    lines.push("");
  });
  return lines.join("\n");
}

function init() {
  loadAnnotations();

  // Build dynamic language switcher buttons based on availableLangs
  const langSw = document.getElementById("langSwitcher");
  const langs = PAPER_DATA.availableLangs;
  const btns = [];
  if (langs.includes("en")) btns.push({ mode: "en", label: "English" });
  if (langs.includes("zh")) btns.push({ mode: "zh", label: "中文" });
  if (langs.includes("en") && langs.includes("zh")) btns.push({ mode: "bi", label: "中英对照" });
  if (btns.length <= 1) {
    langSw.style.display = "none";
  } else {
    langSw.innerHTML = btns.map(b => `<button class="seg-btn${b.mode === state.langMode ? " active" : ""}" data-lang-mode="${b.mode}">${b.label}</button>`).join("");
  }

  const qs = new URLSearchParams(window.location.search);
  if (qs.get("lang") && (langs.includes(qs.get("lang")) || (qs.get("lang") === "bi" && langs.length === 2))) {
    state.langMode = qs.get("lang");
    document.querySelectorAll("[data-lang-mode]").forEach(b => b.classList.toggle("active", b.dataset.langMode === state.langMode));
  }
  if (qs.get("prev") && PAPER_DATA.prevVersions.includes(qs.get("prev"))) state.prevVer = qs.get("prev");
  if (qs.get("diff") === "1") state.showDiff = true;
  const z = parseFloat(qs.get("zoom"));
  if (!isNaN(z) && z >= 0.7 && z <= 1.4) state.zoom = z;

  const selPrev = document.getElementById("selectPrevVer");
  selPrev.innerHTML = PAPER_DATA.prevVersions.map((v, i) =>
    `<option value="${escapeHtml(v)}">vs v${escapeHtml(v)}${i === 0 ? "（次新版）" : ""}</option>`
  ).join("");
  selPrev.value = state.prevVer;
  selPrev.addEventListener("change", () => {
    state.prevVer = selPrev.value;
    if (!state.showDiff) state.showDiff = true;
    state.diffCursor = -1;
    renderDiffOverlays();
    renderToc();
    updateDiffControls();
    if (document.getElementById("diffInspector").classList.contains("visible")) openDiffInspector();
  });

  document.querySelectorAll("[data-lang-mode]").forEach(btn => {
    btn.addEventListener("click", () => {
      state.langMode = btn.dataset.langMode;
      document.querySelectorAll("[data-lang-mode]").forEach(b => b.classList.toggle("active", b === btn));
      hideActionBar();
      renderPages();
    });
  });

  function setZoom(val) {
    state.zoom = Math.max(0.7, Math.min(1.4, Math.round(val * 20) / 20));
    document.getElementById("zoomLabel").textContent = `${Math.round(state.zoom * 100)}%`;
    const wPx = getPageWidthPx();
    document.querySelectorAll(".pdf-page-frame").forEach(f => { f.style.width = `${wPx}px`; });
    requestAnimationFrame(calibrateAllTextLayers);
  }
  document.getElementById("btnZoomOut").addEventListener("click", () => setZoom(state.zoom - 0.1));
  document.getElementById("btnZoomIn").addEventListener("click", () => setZoom(state.zoom + 0.1));
  document.getElementById("zoomLabel").addEventListener("click", () => setZoom(1.0));

  document.getElementById("btnToggleDiff").addEventListener("click", () => {
    state.showDiff = !state.showDiff;
    state.diffCursor = -1;
    renderDiffOverlays();
    renderToc();
    updateDiffControls();
    if (state.showDiff) {
      const n = (PAPER_DATA.pdfDiffs[getActivePrimaryLang()]?.[state.prevVer] || []).length;
      showToast(`已标出相对 v${state.prevVer} 的 ${n} 处增删，点击页边「± 改」或「📑 详情」查看逐词对比`);
    }
  });
  document.getElementById("btnPrevDiff").addEventListener("click", () => jumpToDiff(-1));
  document.getElementById("btnNextDiff").addEventListener("click", () => jumpToDiff(1));
  document.getElementById("btnOpenDiffList").addEventListener("click", () => openDiffInspector());
  document.getElementById("btnDiffClose").addEventListener("click", () => document.getElementById("diffInspector").classList.remove("visible"));
  document.getElementById("diffInspectorBody").addEventListener("click", ev => {
    const jb = ev.target.closest("[data-jump-idx]");
    if (!jb) return;
    const lang = jb.dataset.jumpLang;
    const idx = parseInt(jb.dataset.jumpIdx, 10);
    const items = PAPER_DATA.pdfDiffs[lang]?.[state.prevVer] || [];
    if (!items[idx]) return;
    state.diffCursor = idx;
    document.getElementById("diffPosLabel").textContent = `${idx + 1} / ${items.length}`;
    scrollToPdfPosition(lang, items[idx].page, items[idx].anchorY);
    document.querySelectorAll(".pdf-diff-rect.flash").forEach(el => el.classList.remove("flash"));
    document.querySelectorAll(`.pdf-diff-rect[data-diff-lang="${lang}"][data-diff-idx="${idx}"]`).forEach(el => {
      el.classList.add("flash");
      setTimeout(() => el.classList.remove("flash"), 1600);
    });
  });

  document.getElementById("btnToggleToc").addEventListener("click", () => document.getElementById("workspace").classList.toggle("hide-toc"));
  document.getElementById("btnToggleAnn").addEventListener("click", () => document.getElementById("workspace").classList.toggle("hide-ann"));
  document.getElementById("tocList").addEventListener("click", ev => {
    const a = ev.target.closest("[data-toc-page]");
    if (!a) return;
    ev.preventDefault();
    scrollToPdfPosition(a.dataset.tocLang, parseInt(a.dataset.tocPage, 10), parseFloat(a.dataset.tocY));
  });

  document.getElementById("pdfStack").addEventListener("mouseup", ev => setTimeout(() => handlePdfSelection(ev), 15));
  document.getElementById("selActionBar").addEventListener("mousedown", ev => ev.preventDefault());
  document.getElementById("btnSelCopy").addEventListener("click", async () => {
    await copyTextSafe(state.pendingCopyText, "已复制选中文字");
    hideActionBar();
  });
  document.getElementById("btnSelAnnotate").addEventListener("click", () => openAnnotationPopover());

  document.addEventListener("mousedown", ev => {
    const bar = document.getElementById("selActionBar");
    if (bar.classList.contains("visible") && !bar.contains(ev.target)) hideActionBar();
  });
  document.addEventListener("selectionchange", () => {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed) hideActionBar();
  });
  document.addEventListener("keydown", ev => {
    if (ev.key === "Escape") {
      hideActionBar();
      hidePopover();
      document.getElementById("diffInspector").classList.remove("visible");
    }
  });
  window.addEventListener("scroll", () => {
    if (document.getElementById("selActionBar").classList.contains("visible")) hideActionBar();
  }, { passive: true });

  makeDraggable("selPopover", "popDragHandle");
  makeDraggable("diffInspector", "diffDragHandle");

  document.querySelectorAll(".pop-color-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      state.popColor = btn.dataset.popColor;
      document.querySelectorAll(".pop-color-btn").forEach(b => b.classList.toggle("active", b === btn));
    });
  });
  document.getElementById("btnPopClose").addEventListener("click", hidePopover);
  document.getElementById("btnPopCancel").addEventListener("click", hidePopover);
  document.getElementById("btnPopSave").addEventListener("click", commitPendingAnnotation);
  document.getElementById("btnPopCopyQuote").addEventListener("click", () => {
    if (state.pendingSelection?.quote) copyTextSafe(state.pendingSelection.quote, "已复制所选原文");
  });
  document.getElementById("popNote").addEventListener("keydown", ev => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") { ev.preventDefault(); commitPendingAnnotation(); }
    else if (ev.key === "Escape") hidePopover();
  });

  document.getElementById("annFilters").addEventListener("click", ev => {
    const chip = ev.target.closest(".filter-chip");
    if (!chip) return;
    state.filterColor = chip.dataset.filter;
    document.querySelectorAll(".filter-chip").forEach(c => c.classList.toggle("active", c === chip));
    renderAnnotationSidebar();
  });
  document.getElementById("annList").addEventListener("click", ev => {
    const delBtn = ev.target.closest("[data-del-ann]");
    if (delBtn) {
      ev.stopPropagation();
      const id = delBtn.dataset.delAnn;
      state.annotations = state.annotations.filter(a => a.id !== id);
      if (state.activeAnnId === id) state.activeAnnId = null;
      saveAnnotations();
      renderAnnotationOverlays();
      renderAnnotationSidebar();
      showToast("已删除批注");
      return;
    }
    const dot = ev.target.closest("[data-recolor]");
    if (dot) {
      ev.stopPropagation();
      const ann = state.annotations.find(a => a.id === dot.dataset.recolor);
      if (ann) { ann.color = dot.dataset.color; saveAnnotations(); renderAnnotationOverlays(); renderAnnotationSidebar(); }
      return;
    }
    if (ev.target.closest("textarea")) return;
    const card = ev.target.closest(".ann-card");
    if (card) focusAnnotation(card.dataset.cardId);
  });
  document.getElementById("annList").addEventListener("input", ev => {
    const ta = ev.target.closest("[data-edit-note]");
    if (!ta) return;
    const ann = state.annotations.find(a => a.id === ta.dataset.editNote);
    if (ann) { ann.note = ta.value; saveAnnotations(); renderAnnotationOverlays(); }
  });

  async function handleCopyMd() {
    if (!state.annotations.length) { showToast("还没有批注，请先在 PDF 中划选文字并点击「开始批注」"); return; }
    await copyTextSafe(buildMarkdownFeedback(), `已复制 ${state.annotations.length} 条批注（Markdown 格式）`);
  }
  document.getElementById("btnCopyMd").addEventListener("click", handleCopyMd);
  document.getElementById("btnCopyMdSide").addEventListener("click", handleCopyMd);
  document.getElementById("btnExportJson").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify({ version: PAPER_DATA.currentVersion, annotations: state.annotations }, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${PAPER_DATA.family}_${PAPER_DATA.currentVersion}_annotations.json`;
    a.click();
    URL.revokeObjectURL(a.href);
    showToast("已导出批注 JSON");
  });
  document.getElementById("btnImportJson").addEventListener("click", () => document.getElementById("importFileInput").click());
  document.getElementById("importFileInput").addEventListener("change", ev => {
    const file = ev.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const parsed = JSON.parse(reader.result);
        const list = Array.isArray(parsed) ? parsed : parsed.annotations;
        if (!Array.isArray(list)) throw new Error("invalid");
        state.annotations = list;
        saveAnnotations();
        renderAnnotationOverlays();
        renderAnnotationSidebar();
        showToast(`已导入 ${list.length} 条批注`);
      } catch (e) { showToast("导入失败：JSON 格式不正确"); }
    };
    reader.readAsText(file);
    ev.target.value = "";
  });

  renderPages();
  if (qs.get("diff") === "1" && qs.get("panel") === "1") setTimeout(() => openDiffInspector(), 120);
}

init();
</script>
</body>
</html>
"""


# ===========================================================================
# 7. CLI Entry Point
# ===========================================================================

def serialize_version_info(v: PaperVersion) -> Dict:
    return {
        "version": v.ver_id,
        "family": v.family,
        "languages": {
            lang: {
                "pdf": str(art.pdf_path),
                "tex": str(art.tex_path) if art.tex_path else None,
                "bbl": str(art.bbl_path) if art.bbl_path else None,
                "source": art.source_label,
            }
            for lang, art in v.variants.items()
        },
    }


def main():
    parser = argparse.ArgumentParser(
        description="Auto-discover latest & second-latest paper versions and build an interactive PDF review HTML."
    )
    parser.add_argument("--workspace", default=".", help="Workspace directory containing paper versions (default: current dir).")
    parser.add_argument("--prefix", default=None, help="Optional paper family prefix filter when multiple papers share a workspace.")
    parser.add_argument("--current", default=None, help="Explicit latest version ID, directory, or PDF path (overrides auto-discovery).")
    parser.add_argument("--prev", nargs="*", default=None, help="Explicit previous version IDs, directories, or PDF paths.")
    parser.add_argument("--max-prev", type=int, default=3, help="Max historical versions to include in diff selector (default: 3).")
    parser.add_argument("--scale", type=float, default=2.0, help="PDF rasterization DPI multiplier (default: 2.0).")
    parser.add_argument("--title", default=None, help="Optional short paper title for the UI header.")
    parser.add_argument("--out", default=None, help="Output HTML path (default: <workspace>/<family><latest>_review.html).")
    parser.add_argument("--inspect", action="store_true", help="Dry-run: print auto-discovered latest & second-latest JSON and exit.")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    if not workspace.exists():
        sys.stderr.write(f"Workspace directory does not exist: {workspace}\n")
        sys.exit(1)

    with tempfile.TemporaryDirectory(prefix="paper_review_git_") as tmp:
        cur_ver, prev_vers, strategy = discover_workspace_versions(
            workspace=workspace,
            prefix=args.prefix,
            cur_override=args.current,
            prev_overrides=args.prev,
            max_prev=args.max_prev,
            temp_dir=Path(tmp),
        )

        report = {
            "strategy": strategy,
            "workspace": str(workspace),
            "latest": serialize_version_info(cur_ver),
            "secondLatest": serialize_version_info(prev_vers[0]) if prev_vers else None,
            "olderVersions": [serialize_version_info(pv) for pv in prev_vers[1:]],
        }
        if args.inspect:
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return

        payload, leftovers = build_review_payload(
            cur_ver=cur_ver,
            prev_vers=prev_vers,
            scale=args.scale,
            explicit_title=args.title,
        )

    default_name = f"{cur_ver.family}{cur_ver.ver_id}_review.html" if cur_ver.ver_id != "HEAD" else f"{cur_ver.family}_review.html"
    out_path = Path(args.out).resolve() if args.out else (workspace / default_name)

    json_blob = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
    final_html = (
        HTML_TEMPLATE
        .replace("__PAPER_TITLE__", html.escape(payload["paperTitle"]))
        .replace("__CUR_VER__", html.escape(str(payload["currentVersion"])))
        .replace("__PAPER_DATA_JSON__", json_blob)
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(final_html, encoding="utf-8")

    page_summary = ", ".join(f"{l.upper()}={len(payload['pdf'][l]['pages'])}" for l in payload["availableLangs"])
    second_str = prev_vers[0].ver_id if prev_vers else "None"
    print(f"Discovery strategy : {strategy}")
    print(f"Latest version     : {cur_ver.ver_id} (Second-latest: {second_str}; All prev: {[v.ver_id for v in prev_vers]})")
    print(f"Generated HTML     : {out_path} ({out_path.stat().st_size / 1024:.1f} KB)")
    print(f"Embedded PDF pages : {page_summary}")
    print(f"Diff overlay counts: {json.dumps(payload['summaryCounts'], ensure_ascii=False)}")
    print(f"Leftover raw LaTeX : {len(leftovers)}", leftovers[:10])


if __name__ == "__main__":
    main()
