#!/usr/bin/env python3
"""
PDF & LaTeX Diff Generator for Google Antigravity (v1.2).

Key capabilities:
  1. Compiler-consistent Git LaTeX diffing (`--git-tex` compiles both revisions with
     the same engine; detects PDF Producer mismatches like XeTeX/Tectonic vs pdfTeX
     and auto-falls back to compiling from `.tex` when available).
  2. Full-document reflow-tolerant semantic word diff (`pdftotext -bbox-layout` across
     concatenated document text, stripping repeating running headers/footers, review
     margin line numbers, de-hyphenating line/column/page wraps, and cancelling
     transposed float/footnote reflow blocks).
  3. High-reflow noise detection comparing PDF word churn against `.tex` source churn,
     automatically surfacing the `latexdiff` Redline view when layout/macro reflow
     inflates PDF word diffs.
"""

from __future__ import annotations

import argparse
import base64
import collections
from concurrent.futures import ThreadPoolExecutor
import difflib
import hashlib
import html
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXTRA_PATHS = ["/opt/homebrew/bin", "/usr/local/bin", "/Library/TeX/texbin"]
os.environ["PATH"] = ":".join(
    EXTRA_PATHS + [p for p in os.environ.get("PATH", "").split(":") if p]
)

LIGATURE_MAP = str.maketrans(
    {
        "\ufb00": "ff",
        "\ufb01": "fi",
        "\ufb02": "fl",
        "\ufb03": "ffi",
        "\ufb04": "ffl",
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
)

INVALID_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
TEX_INPUT_RE = re.compile(r"\\(?:input|include)\s*\{([^}]+)\}")


@dataclass
class WordBox:
    page: int
    x_min: float
    y_min: float
    x_max: float
    y_max: float
    page_w: float
    page_h: float


@dataclass
class WordToken:
    page: int  # 1-indexed primary page
    text: str
    norm: str
    x_min: float
    y_min: float
    x_max: float
    y_max: float
    page_w: float
    page_h: float
    col_x: float = 50.0
    alt_hyphen_norm: str = ""
    sub_boxes: list[WordBox] | None = None
    raw_pair: tuple["WordToken", "WordToken"] | None = None


def run_cmd(
    cmd: list[str],
    cwd: Path | None = None,
    check: bool = True,
    text_mode: bool = False,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        check=check,
        capture_output=True,
        text=text_mode,
    )


def normalize_token(word: str) -> str:
    return word.translate(LIGATURE_MAP).strip()


def get_pdf_producer_info(pdf_path: Path) -> dict[str, str]:
    """Inspect PDF Creator/Producer metadata and classify its TeX engine family."""
    creator = ""
    producer = ""
    if shutil.which("pdfinfo"):
        proc = subprocess.run(
            ["pdfinfo", str(pdf_path)], capture_output=True, text=True
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.startswith("Creator:"):
                    creator = line.split(":", 1)[1].strip()
                elif line.startswith("Producer:"):
                    producer = line.split(":", 1)[1].strip()

    if not producer and not creator:
        raw = pdf_path.read_bytes()[:65536] + pdf_path.read_bytes()[-65536:]
        m_prod = re.search(rb"/Producer\s*\(([^)]{1,120})\)", raw)
        m_crea = re.search(rb"/Creator\s*\(([^)]{1,120})\)", raw)
        if m_prod:
            producer = m_prod.group(1).decode("latin-1", errors="replace").strip()
        if m_crea:
            creator = m_crea.group(1).decode("latin-1", errors="replace").strip()

    combined = f"{creator} | {producer}".lower()
    if "tectonic" in combined:
        family = "tectonic"
    elif "xetex" in combined or "xdvipdfmx" in combined:
        family = "xetex"
    elif "luatex" in combined or "lualatex" in combined:
        family = "luatex"
    elif "pdftex" in combined:
        family = "pdftex"
    elif "dvips" in combined or "ghostscript" in combined:
        family = "dvips"
    elif "quartz" in combined:
        family = "macos-quartz"
    else:
        family = producer.split()[0].lower() if producer else "unknown"

    label = producer or creator or "unknown"
    if creator and producer and creator.lower() not in producer.lower():
        label = f"{creator} / {producer}"
    return {"creator": creator, "producer": producer, "family": family, "label": label}


def infer_latex_engine(tex_path: Path | None, reference_pdf: Path | None, requested: str) -> str:
    """Choose the best available LaTeX engine when `--latex-engine auto` is active."""
    if requested != "auto":
        return requested

    if tex_path and tex_path.exists():
        head_src = tex_path.read_text(encoding="utf-8", errors="replace")[:8000]
        if re.search(r"\\usepackage(\[[^\]]*\])?\{(fontspec|unicode-math|xeCJK)\}", head_src):
            if shutil.which("xelatex"):
                return "xelatex"
            if shutil.which("tectonic"):
                return "tectonic"
        if "luacode" in head_src and shutil.which("lualatex"):
            return "lualatex"

    if reference_pdf and reference_pdf.exists():
        fam = get_pdf_producer_info(reference_pdf)["family"]
        if fam == "tectonic" and shutil.which("tectonic"):
            return "tectonic"
        if fam in ("xetex", "tectonic") and shutil.which("xelatex"):
            return "xelatex"
        if fam == "luatex" and shutil.which("lualatex"):
            return "lualatex"

    return "pdflatex"


def _order_column_lines(
    col_lines: list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]],
) -> list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]]:
    """
    Order lines top-to-bottom while keeping fragments on the same visual line
    (italic/roman font splits, math subscripts/superscripts) ordered left-to-right
    instead of sub-point yMin jitter, without merging distinct vertical rows.
    """
    if len(col_lines) <= 1:
        return list(col_lines)
    by_y = sorted(col_lines, key=lambda r: (r[1], r[0]))
    rows: list[tuple[float, float, list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]]]] = []
    for item in by_y:
        _lx0, ly0, _lx1, ly1, _w = item
        lh = max(1.0, ly1 - ly0)
        placed = False
        for idx_r in range(len(rows) - 1, max(-1, len(rows) - 5), -1):
            ay0, ay1, items = rows[idx_r]
            rh = max(1.0, ay1 - ay0)
            overlap = min(ly1, ay1) - max(ly0, ay0)
            if overlap >= 0.55 * min(lh, rh) and abs(ly0 - ay0) <= 0.45 * max(lh, rh):
                items.append(item)
                placed = True
                break
        if not placed:
            rows.append((ly0, ly1, [item]))

    out: list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]] = []
    for _ay0, _ay1, items in rows:
        if len(items) == 1:
            out.append(items[0])
        else:
            out.extend(sorted(items, key=lambda r: (r[0], r[1])))
    return out


def _sort_page_lines_reading_order(
    lines_data: list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]],
    pw: float,
) -> list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]]:
    """
    Ensure strict 2-column reading order (full-width spanning blocks -> full left column
    top-to-bottom -> full right column top-to-bottom), fixing Poppler XY-cut jumps
    around indented abstracts and floating tables.
    """
    if not lines_data:
        return lines_data

    # 1. Split any line where Poppler merged left-column and right-column words across the center gutter
    split_lines: list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]] = []
    for _lx0, _ly0, _lx1, _ly1, w_list in sorted(lines_data, key=lambda r: (r[1], r[0])):
        ws = sorted(w_list, key=lambda w: w[1])
        cur_group = [ws[0]]
        for w in ws[1:]:
            prev = cur_group[-1]
            crosses_gutter = (
                prev[3] <= 0.515 * pw
                and w[1] >= 0.485 * pw
                and (w[1] - prev[3]) >= 10.0
            )
            if crosses_gutter:
                gx0 = min(x[1] for x in cur_group)
                gy0 = min(x[2] for x in cur_group)
                gx1 = max(x[3] for x in cur_group)
                gy1 = max(x[4] for x in cur_group)
                split_lines.append((gx0, gy0, gx1, gy1, cur_group))
                cur_group = [w]
            else:
                cur_group.append(w)
        gx0 = min(x[1] for x in cur_group)
        gy0 = min(x[2] for x in cur_group)
        gx1 = max(x[3] for x in cur_group)
        gy1 = max(x[4] for x in cur_group)
        split_lines.append((gx0, gy0, gx1, gy1, cur_group))

    left_cnt = sum(1 for lx0, _ly0, lx1, _ly1, _w in split_lines if lx1 <= 0.515 * pw and lx0 < 0.42 * pw)
    right_cnt = sum(1 for lx0, _ly0, lx1, _ly1, _w in split_lines if lx0 >= 0.485 * pw and lx1 > 0.58 * pw)
    if left_cnt < 3 or right_cnt < 3:
        # Single-column page
        return _order_column_lines(split_lines)

    # Two-column page: segment vertically by center-spanning blocks (\maketitle, figure*, table*)
    ordered: list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]] = []
    col_left: list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]] = []
    col_right: list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]] = []

    def _flush_cols() -> None:
        if col_left:
            ordered.extend(_order_column_lines(col_left))
            col_left.clear()
        if col_right:
            ordered.extend(_order_column_lines(col_right))
            col_right.clear()

    for item in sorted(split_lines, key=lambda r: (r[1], r[0])):
        lx0, ly0, lx1, ly1, _w = item
        if lx1 <= 0.515 * pw:
            col_left.append(item)
        elif lx0 >= 0.485 * pw:
            col_right.append(item)
        else:
            # Center-spanning title, author block, or full-width figure*/table*:
            # keep any right-side fragments on the same visual row so they stay
            # to the right of this center-spanning item instead of jumping before it.
            lh = max(1.0, ly1 - ly0)
            same_row_right = []
            above_right = []
            for r in col_right:
                rh = max(1.0, r[3] - r[1])
                overlap = min(r[3], ly1) - max(r[1], ly0)
                if overlap >= 0.5 * min(lh, rh):
                    same_row_right.append(r)
                else:
                    above_right.append(r)
            col_right[:] = above_right
            _flush_cols()
            ordered.append(item)
            col_right.extend(same_row_right)

    _flush_cols()
    return ordered


def _identify_isolated_header_footer_indices(
    lines_data: list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]],
    ph: float,
) -> tuple[set[int], set[int]]:
    """
    Return `(header_line_indices, footer_line_indices)` for isolated running
    header/footer bands (supporting left+right split headers on the same baseline)
    separated by >=8pt vertical whitespace from body/float content.
    """
    if len(lines_data) < 2:
        return set(), set()

    by_y = sorted(enumerate(lines_data), key=lambda item: item[1][1])
    top_y0 = by_y[0][1][1]
    top_band = [item for item in by_y if abs(item[1][1] - top_y0) <= 4.5]
    rest_after_top = [item for item in by_y if abs(item[1][1] - top_y0) > 4.5]

    hdr_set: set[int] = set()
    if rest_after_top:
        top_y1 = max(item[1][3] for item in top_band)
        next_y0 = rest_after_top[0][1][1]
        first_words = [
            normalize_token(item[1][4][0][0]).lower()
            for item in top_band
            if item[1][4]
        ]
        blocked = {"figure", "fig.", "table", "algorithm", "theorem", "lemma", "section"}
        if top_y1 < 0.125 * ph and (next_y0 - top_y1) >= 8.0 and not (set(first_words) & blocked):
            hdr_set = {item[0] for item in top_band}

    bot_y0 = by_y[-1][1][1]
    bot_band = [item for item in by_y if abs(item[1][1] - bot_y0) <= 4.5]
    rest_before_bot = [item for item in by_y if abs(item[1][1] - bot_y0) > 4.5]

    ftr_set: set[int] = set()
    if rest_before_bot:
        bot_min_y0 = min(item[1][1] for item in bot_band)
        prev_y1 = max(item[1][3] for item in rest_before_bot)
        if bot_min_y0 > 0.80 * ph and (bot_min_y0 - prev_y1) >= 8.0:
            ftr_set = {item[0] for item in bot_band}

    return hdr_set, ftr_set


def _line_header_signature(words: list[tuple[str, float, float, float, float]]) -> str:
    joined = " ".join(normalize_token(w[0]).lower() for w in words)
    # Normalize digits so page numbers ("Page 2", "ICLR 2026 ... 3") collapse to one template
    sig = re.sub(r"\d+", "#", joined)
    return re.sub(r"\s+", " ", sig).strip()


def _detect_margin_line_number_words(
    page_lines: list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]],
    pw: float,
) -> set[tuple[int, int]]:
    """
    Detect anonymous-review margin line numbers (e.g. NeurIPS/ICLR/CVPR/ACL `lineno`
    columns of >=5 sequential integers) so adding 2 lines on Page 1 doesn't flag 300
    shifted line numbers across Pages 1-6.
    Returns set of `(line_idx, word_idx)` to skip on this page.
    """
    candidates: list[tuple[int, int, int, float, float]] = []  # (l_idx, w_idx, val, x0, y0)
    for l_idx, (_lx0, _ly0, _lx1, _ly1, lwords) in enumerate(page_lines):
        for w_idx, (txt, x0, y0, x1, _y1) in enumerate(lwords):
            if txt.isdigit() and 1 <= len(txt) <= 4 and (x1 - x0) < 0.06 * pw:
                # Typically at outer left margin, center gutter, or outer right margin
                if w_idx == 0 or w_idx == len(lwords) - 1 or len(lwords) == 1:
                    candidates.append((l_idx, w_idx, int(txt), round(x0 / pw, 2), y0))

    # Group by approximate horizontal column (`x_bucket`)
    by_col: dict[float, list[tuple[int, int, int, float]]] = collections.defaultdict(list)
    for l_idx, w_idx, val, x_b, y0 in candidates:
        by_col[x_b].append((y0, val, l_idx, w_idx))

    skip: set[tuple[int, int]] = set()
    for items in by_col.values():
        if len(items) < 5:
            continue
        items.sort(key=lambda t: t[0])
        seq_steps = sum(
            1 for k in range(1, len(items)) if 1 <= (items[k][1] - items[k - 1][1]) <= 2
        )
        if seq_steps >= max(4, int(0.6 * (len(items) - 1))):
            for _y0, _val, l_idx, w_idx in items:
                skip.add((l_idx, w_idx))
    return skip


def extract_pdf_words(pdf_path: Path, ignore_margin_furniture: bool = True) -> tuple[int, list[WordToken]]:
    """
    Extract full-document word stream via `pdftotext -bbox-layout`, preserving each
    token's `(page, bbox)` while stripping repeating running headers/footers, margin
    page numbers, vertical arXiv stamps, and review line numbers.
    """
    proc = run_cmd(["pdftotext", "-bbox-layout", str(pdf_path), "-"], check=True)
    raw_xml = proc.stdout.decode("utf-8", errors="replace")
    safe_xml = INVALID_XML_RE.sub("", raw_xml)
    safe_xml = re.sub(r'\sxmlns="[^"]+"', "", safe_xml, count=1)

    root = ET.fromstring(safe_xml)
    pages_el = root.findall(".//page")
    num_pages = len(pages_el)

    parsed_pages: list[
        tuple[
            float,
            float,
            list[tuple[float, float, float, float, list[tuple[str, float, float, float, float]]]],
            set[int],
            set[int],
        ]
    ] = []
    margin_sig_counts: collections.Counter[tuple[str, str]] = collections.Counter()

    for page_el in pages_el:
        pw = float(page_el.attrib.get("width", "612") or 612.0)
        ph = float(page_el.attrib.get("height", "792") or 792.0)
        lines_data = []
        line_els = page_el.findall(".//line")
        # Fallback if a build of pdftotext ever omits <line> tags
        if not line_els:
            w_list = []
            for w_el in page_el.findall(".//word"):
                txt = (w_el.text or "").strip()
                if txt:
                    w_list.append(
                        (
                            txt,
                            float(w_el.attrib.get("xMin", "0")),
                            float(w_el.attrib.get("yMin", "0")),
                            float(w_el.attrib.get("xMax", "0")),
                            float(w_el.attrib.get("yMax", "0")),
                        )
                    )
            if w_list:
                lines_data.append((0.0, 0.0, pw, ph, w_list))
        else:
            for l_el in line_els:
                lx0 = float(l_el.attrib.get("xMin", "0"))
                ly0 = float(l_el.attrib.get("yMin", "0"))
                lx1 = float(l_el.attrib.get("xMax", "0"))
                ly1 = float(l_el.attrib.get("yMax", "0"))
                w_list = []
                for w_el in l_el.findall(".//word"):
                    txt = (w_el.text or "").strip()
                    if not txt:
                        continue
                    x0 = float(w_el.attrib.get("xMin", "0"))
                    y0 = float(w_el.attrib.get("yMin", "0"))
                    x1 = float(w_el.attrib.get("xMax", "0"))
                    y1 = float(w_el.attrib.get("yMax", "0"))
                    # Skip vertical arXiv/watermark stamps in extreme outer left margin
                    if ignore_margin_furniture and x1 < 0.065 * pw and (y1 - y0) > 2.4 * max(1.0, x1 - x0):
                        continue
                    w_list.append((txt, x0, y0, x1, y1))
                if w_list:
                    lines_data.append((lx0, ly0, lx1, ly1, w_list))

        lines_data = _sort_page_lines_reading_order(lines_data, pw)
        hdr_set, ftr_set = (
            _identify_isolated_header_footer_indices(lines_data, ph)
            if ignore_margin_furniture
            else (set(), set())
        )

        if ignore_margin_furniture and num_pages >= 2:
            for hi in hdr_set:
                margin_sig_counts[("top", _line_header_signature(lines_data[hi][4]))] += 1
            for fi in ftr_set:
                margin_sig_counts[("bot", _line_header_signature(lines_data[fi][4]))] += 1

        parsed_pages.append((pw, ph, lines_data, hdr_set, ftr_set))

    tokens: list[WordToken] = []
    for p_idx, (pw, ph, lines_data, hdr_set, ftr_set) in enumerate(parsed_pages, start=1):
        lineno_skip = (
            _detect_margin_line_number_words(lines_data, pw) if ignore_margin_furniture else set()
        )
        # Compute stable column horizontal centers for this page so intra-column word
        # wraps never cause horizontal jumps during synchronized zoom/pan.
        left_lines = [r for i, r in enumerate(lines_data) if i not in hdr_set and i not in ftr_set and r[2] <= 0.515 * pw and r[0] < 0.42 * pw]
        right_lines = [r for i, r in enumerate(lines_data) if i not in hdr_set and i not in ftr_set and r[0] >= 0.485 * pw and r[2] > 0.58 * pw]
        is_two_col = len(left_lines) >= 3 and len(right_lines) >= 3
        if is_two_col:
            l_center = round(((min(r[0] for r in left_lines) + max(r[2] for r in left_lines)) * 0.5 / pw) * 100.0, 1)
            r_center = round(((min(r[0] for r in right_lines) + max(r[2] for r in right_lines)) * 0.5 / pw) * 100.0, 1)
        else:
            l_center = 50.0
            r_center = 50.0

        for l_idx, (lx0, ly0, lx1, _ly1, w_list) in enumerate(lines_data):
            if ignore_margin_furniture and (l_idx in hdr_set or l_idx in ftr_set):
                sig = _line_header_signature(w_list)
                if l_idx in hdr_set and num_pages >= 2 and margin_sig_counts[("top", sig)] >= 2:
                    continue
                if l_idx in ftr_set:
                    if num_pages >= 2 and margin_sig_counts[("bot", sig)] >= 2:
                        continue
                    if ly0 > 0.885 * ph and sig in ("#", "page #", "page # of #", "- # -", "# / #", "# of #"):
                        continue

            if is_two_col:
                line_col_x = l_center if lx1 <= 0.515 * pw else (r_center if lx0 >= 0.485 * pw else 50.0)
            else:
                line_col_x = 50.0

            for w_idx, (txt, x0, y0, x1, y1) in enumerate(w_list):
                if (l_idx, w_idx) in lineno_skip:
                    continue
                norm = normalize_token(txt)
                if not norm:
                    continue
                tokens.append(
                    WordToken(
                        page=p_idx,
                        text=txt,
                        norm=norm,
                        x_min=x0,
                        y_min=y0,
                        x_max=x1,
                        y_max=y1,
                        page_w=pw,
                        page_h=ph,
                        col_x=line_col_x,
                    )
                )

    # Stitch end-of-line hyphen/en-dash wraps across lines, columns, AND page breaks
    # (covers both soft-hyphenated words like "con-" + "straints" and hard-hyphen/en-dash
    # ranges/compounds like "[10–" + "12,", "20%–" + "66%", "3-" + "D", "LiDAR-" + "Inertial")
    stitched: list[WordToken] = []
    idx = 0
    while idx < len(tokens):
        cur = tokens[idx]
        if idx + 1 < len(tokens) and len(cur.norm) >= 2 and cur.norm.endswith("-"):
            nxt = tokens[idx + 1]
            cur_h = max(1.0, cur.y_max - cur.y_min)
            # Wrapped to next line in same column, top of next column on same page, or next page
            same_line = nxt.page == cur.page and abs(nxt.y_min - cur.y_min) <= 0.45 * cur_h
            wrapped = not same_line and (nxt.page in (cur.page, cur.page + 1))
            if wrapped and nxt.norm:
                nxt_core = re.sub(r"[.,;:!?)\]]+$", "", nxt.norm)
                is_soft_word = (
                    cur.norm[:-1].replace("-", "").isalpha()
                    and bool(nxt_core)
                    and nxt_core[0].islower()
                    and nxt_core.isalpha()
                )
                is_hard_dash_wrap = (
                    (cur.norm[-2].isalnum() or cur.norm[-2] == "%")
                    and nxt.norm[0].isalnum()
                )
                if is_soft_word or is_hard_dash_wrap:
                    if is_soft_word:
                        joined_text = cur.text[:-1] + nxt.text
                        primary_norm = cur.norm[:-1] + nxt.norm
                        alt_norm = cur.norm + nxt.norm
                    else:
                        joined_text = cur.text + nxt.text
                        primary_norm = cur.norm + nxt.norm
                        alt_norm = cur.norm[:-1] + nxt.norm
                    stitched.append(
                        WordToken(
                            page=cur.page,
                            text=joined_text,
                            norm=primary_norm,
                            x_min=cur.x_min,
                            y_min=cur.y_min,
                            x_max=cur.x_max,
                            y_max=cur.y_max,
                            page_w=cur.page_w,
                            page_h=cur.page_h,
                            col_x=cur.col_x,
                            alt_hyphen_norm=alt_norm,
                            sub_boxes=[
                                WordBox(cur.page, cur.x_min, cur.y_min, cur.x_max, cur.y_max, cur.page_w, cur.page_h),
                                WordBox(nxt.page, nxt.x_min, nxt.y_min, nxt.x_max, nxt.y_max, nxt.page_w, nxt.page_h),
                            ],
                            raw_pair=(cur, nxt),
                        )
                    )
                    idx += 2
                    continue
        stitched.append(cur)
        idx += 1

    return num_pages, stitched


def _tok_anchor_pt(t: WordToken) -> tuple[int, float, float]:
    cy = round((t.y_min + t.y_max) * 0.5 / max(1.0, t.page_h) * 100.0, 1)
    return t.page, t.col_x, cy


def _has_non_prose_symbol(norms: list[str]) -> bool:
    return any(not re.fullmatch(r"[A-Za-z]{2,}[.,;:!?]?", n) for n in norms)


def cancel_reflow_transpositions(
    opcodes: list[tuple[str, int, int, int, int]],
    old_tokens: list[WordToken],
    new_tokens: list[WordToken],
    old_norms: list[str],
    new_norms: list[str],
) -> tuple[set[int], set[int], list[list[float | int]]]:
    """
    Cancel verbatim unchanged passages that shifted across floating figures,
    tables, equations, or columns between deleted and inserted spans so pure layout
    reflow produces zero false-positive hunks. Runs multi-pass matching to handle
    crossing/swapped floats, plus a tightly anchored micro-transposition pass for
    2-3 word figure/table labels and same-page math symbol swaps.
    Also returns sync anchors for transposed blocks.
    """
    del_indices: list[int] = []
    ins_indices: list[int] = []
    tiny_eq_old: set[int] = set()
    tiny_eq_new: set[int] = set()
    equal_anchors: list[tuple[int, int]] = []

    for idx_op, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if tag == "equal":
            span = i2 - i1
            if span <= 2 and idx_op > 0 and idx_op + 1 < len(opcodes):
                # Include tiny 1-2 word equal islands flanked by changes so spurious single-digit
                # or stopword collisions don't fragment transposed blocks.
                tiny_eq_old.update(range(i1, i2))
                tiny_eq_new.update(range(j1, j2))
                del_indices.extend(range(i1, i2))
                ins_indices.extend(range(j1, j2))
            else:
                for off in range(0, span, 8):
                    equal_anchors.append((i1 + off, j1 + off))
                if span > 1:
                    equal_anchors.append((i2 - 1, j2 - 1))
        else:
            del_indices.extend(range(i1, i2))
            ins_indices.extend(range(j1, j2))

    if not del_indices or not ins_indices:
        return set(), set(), []

    old_pages_total = old_tokens[-1].page if old_tokens else 1
    new_pages_total = new_tokens[-1].page if new_tokens else 1
    long_page_budget = min(8, max(3, abs(new_pages_total - old_pages_total) + 2))

    cancelled_old: set[int] = set()
    cancelled_new: set[int] = set()
    transposed_anchors: list[list[float | int]] = []
    transposed_idx_pairs: list[tuple[int, int]] = []

    # Pass 0: cancel identical tokens at the exact same (page, bbox) — unmoved diagram/table
    # labels whose reading order shifted only because an adjacent label resized.
    ins_by_page_norm: dict[tuple[int, str], list[int]] = collections.defaultdict(list)
    for j in ins_indices:
        if j not in tiny_eq_new:
            nt = new_tokens[j]
            ins_by_page_norm[(nt.page, new_norms[j])].append(j)
    for i in del_indices:
        if i in tiny_eq_old or i in cancelled_old:
            continue
        ot = old_tokens[i]
        cands = ins_by_page_norm.get((ot.page, old_norms[i]))
        if not cands:
            continue
        for j in cands:
            if j in cancelled_new:
                continue
            nt = new_tokens[j]
            if (
                abs(ot.x_min - nt.x_min) <= 3.0
                and abs(ot.y_min - nt.y_min) <= 3.0
                and abs(ot.x_max - nt.x_max) <= 3.0
            ):
                cancelled_old.add(i)
                cancelled_new.add(j)
                break

    # Pass 1..16: iteratively cancel >=4-word & >=15-char transposed passages
    for _pass in range(16):
        rem_del = [i for i in del_indices if i not in cancelled_old]
        rem_ins = [j for j in ins_indices if j not in cancelled_new]
        if len(rem_del) < 4 or len(rem_ins) < 4:
            break
        del_seq = [old_norms[i] for i in rem_del]
        ins_seq = [new_norms[j] for j in rem_ins]
        sm = difflib.SequenceMatcher(None, del_seq, ins_seq, autojunk=False)
        found_any = False
        for block in sm.get_matching_blocks():
            if block.size < 4:
                continue
            o_span = rem_del[block.a : block.a + block.size]
            n_span = rem_ins[block.b : block.b + block.size]
            if sum(len(old_norms[i]) for i in o_span) < 15:
                continue
            run_start = 0
            for k in range(1, len(o_span) + 1):
                is_break = (
                    k == len(o_span)
                    or o_span[k] != o_span[k - 1] + 1
                    or n_span[k] != n_span[k - 1] + 1
                )
                if is_break:
                    sub_o = o_span[run_start:k]
                    sub_n = n_span[run_start:k]
                    sub_chars = sum(len(old_norms[i]) for i in sub_o)
                    p_diff = abs(old_tokens[sub_o[0]].page - new_tokens[sub_n[0]].page)
                    max_p = long_page_budget if (len(sub_o) >= 6 and sub_chars >= 28) else 2
                    if len(sub_o) >= 4 and sub_chars >= 15 and p_diff <= max_p:
                        cancelled_old.update(sub_o)
                        cancelled_new.update(sub_n)
                        found_any = True
                        for step in range(0, len(sub_o), 8):
                            transposed_idx_pairs.append((sub_o[step], sub_n[step]))
                            op, ox, oy = _tok_anchor_pt(old_tokens[sub_o[step]])
                            np, nx, ny = _tok_anchor_pt(new_tokens[sub_n[step]])
                            transposed_anchors.append([op, ox, oy, np, nx, ny])
                        if len(sub_o) > 1:
                            transposed_idx_pairs.append((sub_o[-1], sub_n[-1]))
                    run_start = k
        if not found_any:
            break

    # Final pass: cancel 2-3 word micro-transpositions anchored within +-70 tokens of a
    # confirmed transposed block, non-prose math/symbol fragments within +-25 tokens of a
    # same-page equal anchor, or 1-token symbol swaps within +-5 tokens on the same page.
    for _pass in range(4):
        rem_del = [i for i in del_indices if i not in cancelled_old and i not in tiny_eq_old]
        rem_ins = [j for j in ins_indices if j not in cancelled_new and j not in tiny_eq_new]
        if not rem_del or not rem_ins:
            break
        del_seq = [old_norms[i] for i in rem_del]
        ins_seq = [new_norms[j] for j in rem_ins]
        sm = difflib.SequenceMatcher(None, del_seq, ins_seq, autojunk=False)
        found_micro = False
        for block in sm.get_matching_blocks():
            if block.size < 1:
                continue
            o_span = rem_del[block.a : block.a + block.size]
            n_span = rem_ins[block.b : block.b + block.size]
            run_start = 0
            for k in range(1, len(o_span) + 1):
                is_break = (
                    k == len(o_span)
                    or o_span[k] != o_span[k - 1] + 1
                    or n_span[k] != n_span[k - 1] + 1
                )
                if is_break:
                    sub_o = o_span[run_start:k]
                    sub_n = n_span[run_start:k]
                    o0, n0 = sub_o[0], sub_n[0]
                    if abs(old_tokens[o0].page - new_tokens[n0].page) <= long_page_budget:
                        if len(sub_o) >= 2:
                            near_trans = any(
                                abs(o0 - oa) <= 70 and abs(n0 - na) <= 70
                                for oa, na in transposed_idx_pairs
                            )
                            same_page_math = (
                                old_tokens[o0].page == new_tokens[n0].page
                                and _has_non_prose_symbol([old_norms[x] for x in sub_o])
                                and any(
                                    abs(o0 - oa) <= 25 and abs(n0 - na) <= 25
                                    for oa, na in equal_anchors
                                )
                            )
                            if near_trans or same_page_math:
                                cancelled_old.update(sub_o)
                                cancelled_new.update(sub_n)
                                transposed_idx_pairs.append((o0, n0))
                                found_micro = True
                        elif len(sub_o) == 1:
                            tok_norm = old_norms[o0]
                            is_math_sym = not re.fullmatch(r"[A-Za-z]{2,}[.,;:!?]?", tok_norm)
                            if (
                                is_math_sym
                                and old_tokens[o0].page == new_tokens[n0].page
                                and any(
                                    abs(o0 - oa) <= 5 and abs(n0 - na) <= 5
                                    for oa, na in equal_anchors
                                )
                            ):
                                cancelled_old.update(sub_o)
                                cancelled_new.update(sub_n)
                                found_micro = True
                    run_start = k
        if not found_micro:
            break

    return cancelled_old, cancelled_new, transposed_anchors


def _split_opcodes_around_cancelled(
    opcodes: list[tuple[str, int, int, int, int]],
    cancelled_old: set[int],
    cancelled_new: set[int],
) -> list[tuple[str, int, int, int, int]]:
    """Strip cancelled tokens from non-equal opcodes before coalescing so edits across cancelled floats never merge."""
    effective_ops: list[tuple[str, int, int, int, int]] = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            effective_ops.append((tag, i1, i2, j1, j2))
            continue

        o_runs: list[tuple[int, int]] = []
        cur_start: int | None = None
        for k in range(i1, i2):
            if k not in cancelled_old:
                if cur_start is None:
                    cur_start = k
            elif cur_start is not None:
                o_runs.append((cur_start, k))
                cur_start = None
        if cur_start is not None:
            o_runs.append((cur_start, i2))

        n_runs: list[tuple[int, int]] = []
        cur_start = None
        for k in range(j1, j2):
            if k not in cancelled_new:
                if cur_start is None:
                    cur_start = k
            elif cur_start is not None:
                n_runs.append((cur_start, k))
                cur_start = None
        if cur_start is not None:
            n_runs.append((cur_start, j2))

        if not o_runs and not n_runs:
            effective_ops.append(("equal", i1, i1, j1, j1))
        elif len(o_runs) <= 1 and len(n_runs) <= 1:
            oi1, oi2 = o_runs[0] if o_runs else (i1, i1)
            nj1, nj2 = n_runs[0] if n_runs else (j1, j1)
            sub_tag = "replace" if (oi1 < oi2 and nj1 < nj2) else ("delete" if oi1 < oi2 else "insert")
            effective_ops.append((sub_tag, oi1, oi2, nj1, nj2))
        else:
            m = max(len(o_runs), len(n_runs))
            for idx_r in range(m):
                oi1, oi2 = o_runs[idx_r] if idx_r < len(o_runs) else (i2, i2)
                nj1, nj2 = n_runs[idx_r] if idx_r < len(n_runs) else (j2, j2)
                sub_tag = "replace" if (oi1 < oi2 and nj1 < nj2) else ("delete" if oi1 < oi2 else "insert")
                effective_ops.append((sub_tag, oi1, oi2, nj1, nj2))
                if idx_r + 1 < m:
                    effective_ops.append(("equal", oi2, oi2, nj2, nj2))
    return effective_ops


def coalesce_opcodes(
    opcodes: list[tuple[str, int, int, int, int]],
    old_tokens: list[WordToken],
    new_tokens: list[WordToken],
) -> list[tuple[str, int, int, int, int]]:
    """Merge change opcodes separated only by genuine 1-2 word equal bridges on the same page."""
    merged: list[tuple[str, int, int, int, int]] = []
    i = 0
    n = len(opcodes)
    while i < n:
        tag, i1, i2, j1, j2 = opcodes[i]
        if tag == "equal":
            if i1 < i2 or j1 < j2:
                merged.append((tag, i1, i2, j1, j2))
            i += 1
            continue

        cur_i1, cur_i2, cur_j1, cur_j2 = i1, i2, j1, j2
        while i + 2 < n:
            mid_tag, mi1, mi2, mj1, mj2 = opcodes[i + 1]
            nxt_tag, ni1, ni2, nj1, nj2 = opcodes[i + 2]
            if mid_tag != "equal" or nxt_tag == "equal" or (mi1 == mi2 and mj1 == mj2):
                break
            bridge_len = mi2 - mi1
            bridge_chars = sum(len(old_tokens[k].norm) for k in range(mi1, mi2))
            same_old_page = (
                cur_i1 < cur_i2
                and ni1 < ni2
                and old_tokens[cur_i1].page == old_tokens[ni2 - 1].page
            )
            same_new_page = (
                cur_j1 < cur_j2
                and nj1 < nj2
                and new_tokens[cur_j1].page == new_tokens[nj2 - 1].page
            )
            if bridge_len <= 2 and bridge_chars <= 8 and (same_old_page or same_new_page):
                cur_i2, cur_j2 = ni2, nj2
                i += 2
            else:
                break

        final_tag = "replace"
        if cur_i1 == cur_i2:
            final_tag = "insert"
        elif cur_j1 == cur_j2:
            final_tag = "delete"
        merged.append((final_tag, cur_i1, cur_i2, cur_j1, cur_j2))
        i += 1
    return merged


def merge_word_boxes_on_lines(
    words: list[WordToken], kind: str, hunk_id: int, tooltip: str
) -> dict[int, list[dict[str, Any]]]:
    """Group adjacent word tokens on the same PDF line into clean percentage rectangles."""
    by_page: dict[int, list[dict[str, Any]]] = {}
    if not words:
        return by_page

    flat_boxes: list[WordBox] = []
    for w in words:
        if w.sub_boxes:
            flat_boxes.extend(w.sub_boxes)
        else:
            flat_boxes.append(WordBox(w.page, w.x_min, w.y_min, w.x_max, w.y_max, w.page_w, w.page_h))

    spans: list[list[WordBox]] = [[flat_boxes[0]]]
    for b in flat_boxes[1:]:
        prev = spans[-1][-1]
        prev_h = max(1.0, prev.y_max - prev.y_min)
        same_page = b.page == prev.page
        same_line = abs(b.y_min - prev.y_min) <= 0.55 * prev_h
        close_x = -3.0 <= (b.x_min - prev.x_max) <= 2.5 * prev_h
        if same_page and same_line and close_x:
            spans[-1].append(b)
        else:
            spans.append([b])

    for sp in spans:
        p = sp[0].page
        pw, ph = sp[0].page_w, sp[0].page_h
        x0 = min(t.x_min for t in sp)
        y0 = min(t.y_min for t in sp)
        x1 = max(t.x_max for t in sp)
        y1 = max(t.y_max for t in sp)

        pad_x = 0.002 * pw
        pad_y = 0.0012 * ph
        bx = max(0.0, (x0 - pad_x) / pw * 100.0)
        by = max(0.0, (y0 - pad_y) / ph * 100.0)
        bw = min(100.0 - bx, (x1 - x0 + 2 * pad_x) / pw * 100.0)
        bh = min(100.0 - by, (y1 - y0 + 2 * pad_y) / ph * 100.0)

        by_page.setdefault(p, []).append(
            {
                "x": round(bx, 3),
                "y": round(by, 3),
                "w": round(bw, 3),
                "h": round(bh, 3),
                "kind": kind,
                "hunk_id": hunk_id,
                "tooltip": tooltip[:220],
            }
        )
    return by_page


def _expand_unmatched_stitches(
    tokens: list[WordToken], other_vocab: set[str]
) -> list[WordToken]:
    """Un-stitch tentative hyphen merges if neither joined nor hyphenated form exists in the other doc."""
    out: list[WordToken] = []
    for t in tokens:
        if t.raw_pair and t.norm not in other_vocab and t.alt_hyphen_norm not in other_vocab:
            out.extend(t.raw_pair)
        else:
            out.append(t)
    return out


def compute_semantic_diff(
    old_tokens: list[WordToken], new_tokens: list[WordToken]
) -> tuple[
    dict[int, list[dict[str, Any]]],
    dict[int, list[dict[str, Any]]],
    list[dict[str, Any]],
    dict[str, int],
    list[list[float | int]],
]:
    """Run global concatenated document word diff and filter float/column transpositions."""
    base_old_vocab = {t.norm for t in old_tokens} | {t.alt_hyphen_norm for t in old_tokens if t.alt_hyphen_norm}
    base_new_vocab = {t.norm for t in new_tokens} | {t.alt_hyphen_norm for t in new_tokens if t.alt_hyphen_norm}
    for t in old_tokens:
        if t.raw_pair:
            base_old_vocab.update((t.raw_pair[0].norm, t.raw_pair[1].norm))
    for t in new_tokens:
        if t.raw_pair:
            base_new_vocab.update((t.raw_pair[0].norm, t.raw_pair[1].norm))

    old_tokens = _expand_unmatched_stitches(old_tokens, base_new_vocab)
    new_tokens = _expand_unmatched_stitches(new_tokens, base_old_vocab)

    old_vocab = {t.norm for t in old_tokens}
    new_vocab = {t.norm for t in new_tokens}

    old_norms = [
        (t.alt_hyphen_norm if t.alt_hyphen_norm and t.alt_hyphen_norm in new_vocab else t.norm)
        for t in old_tokens
    ]
    new_norms = [
        (t.alt_hyphen_norm if t.alt_hyphen_norm and t.alt_hyphen_norm in old_vocab else t.norm)
        for t in new_tokens
    ]

    matcher = difflib.SequenceMatcher(None, old_norms, new_norms, autojunk=False)
    raw_opcodes = matcher.get_opcodes()
    cancelled_old, cancelled_new, sync_anchors = cancel_reflow_transpositions(
        raw_opcodes, old_tokens, new_tokens, old_norms, new_norms
    )

    # Sample semantic sync anchors across equal blocks (~every 8 words) so zooming/panning
    # on a column or paragraph in one PDF aligns the other PDF to the exact same passage.
    for tag, i1, i2, j1, j2 in raw_opcodes:
        if tag == "equal":
            span = i2 - i1
            offsets = list(range(0, span, 8))
            if span >= 4 and (span - 1) not in offsets:
                offsets.append(span - 1)
            for off in offsets:
                op, ox, oy = _tok_anchor_pt(old_tokens[i1 + off])
                np, nx, ny = _tok_anchor_pt(new_tokens[j1 + off])
                sync_anchors.append([op, ox, oy, np, nx, ny])

    effective_opcodes = _split_opcodes_around_cancelled(raw_opcodes, cancelled_old, cancelled_new)
    opcodes = coalesce_opcodes(effective_opcodes, old_tokens, new_tokens)

    old_boxes_by_page: dict[int, list[dict[str, Any]]] = {}
    new_boxes_by_page: dict[int, list[dict[str, Any]]] = {}
    hunks: list[dict[str, Any]] = []

    added_words = 0
    removed_words = 0

    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue

        o_slice = [old_tokens[k] for k in range(i1, i2) if k not in cancelled_old]
        n_slice = [new_tokens[k] for k in range(j1, j2) if k not in cancelled_new]
        if not o_slice and not n_slice:
            continue

        # Ignore pure line-wrap hyphen/en-dash splits (e.g. ["constraints."] vs ["con-", "straints."]
        # or ["[10-12,"] vs ["[10-", "12,"])
        if o_slice and n_slice:
            o_dehyph = "".join(t.norm[:-1] if t.norm.endswith("-") else t.norm for t in o_slice)
            n_dehyph = "".join(t.norm[:-1] if t.norm.endswith("-") else t.norm for t in n_slice)
            o_joined = "".join(t.norm for t in o_slice)
            n_joined = "".join(t.norm for t in n_slice)
            if o_dehyph == n_dehyph or o_joined == n_joined:
                continue

        old_str = " ".join(t.text for t in o_slice)
        new_str = " ".join(t.text for t in n_slice)

        if not o_slice:
            kind = "added"
            added_words += len(n_slice)
            tip = f"Added: {new_str}"
        elif not n_slice:
            kind = "removed"
            removed_words += len(o_slice)
            tip = f"Removed: {old_str}"
        else:
            kind = "modified"
            removed_words += len(o_slice)
            added_words += len(n_slice)
            tip = f"{old_str} → {new_str}"

        hunk_id = len(hunks)
        old_page = o_slice[0].page if o_slice else None
        new_page = n_slice[0].page if n_slice else None
        old_pt = list(_tok_anchor_pt(o_slice[0])) if o_slice else None
        new_pt = list(_tok_anchor_pt(n_slice[0])) if n_slice else None
        if old_pt and new_pt:
            sync_anchors.append([old_pt[0], old_pt[1], old_pt[2], new_pt[0], new_pt[1], new_pt[2]])

        hunks.append(
            {
                "id": hunk_id,
                "kind": kind,
                "old_page": old_page,
                "new_page": new_page,
                "old_pt": old_pt,
                "new_pt": new_pt,
                "old_text": old_str[:320] + ("…" if len(old_str) > 320 else ""),
                "new_text": new_str[:320] + ("…" if len(new_str) > 320 else ""),
            }
        )

        if o_slice:
            ob = merge_word_boxes_on_lines(o_slice, kind, hunk_id, tip)
            for pg, lst in ob.items():
                old_boxes_by_page.setdefault(pg, []).extend(lst)
        if n_slice:
            nb = merge_word_boxes_on_lines(n_slice, kind, hunk_id, tip)
            for pg, lst in nb.items():
                new_boxes_by_page.setdefault(pg, []).extend(lst)

    stats = {
        "added_words": added_words,
        "removed_words": removed_words,
        "hunk_count": len(hunks),
    }
    return old_boxes_by_page, new_boxes_by_page, hunks, stats, sync_anchors


def flatten_tex_source(tex_path: Path, _seen: set[Path] | None = None) -> str:
    """Read `.tex` source recursively expanding `\\input{}` / `\\include{}` and stripping `%` comments."""
    if _seen is None:
        _seen = set()
    resolved = tex_path.resolve()
    if resolved in _seen or not resolved.exists():
        return ""
    _seen.add(resolved)
    base_dir = resolved.parent

    out_lines: list[str] = []
    for line in resolved.read_text(encoding="utf-8", errors="replace").splitlines():
        # Strip unescaped % comments
        cleaned = re.sub(r"(?<!\\)%.*$", "", line)
        if not cleaned.strip():
            continue

        def _expand(match: re.Match[str]) -> str:
            rel = match.group(1).strip()
            cand = base_dir / (rel if rel.endswith(".tex") else f"{rel}.tex")
            return flatten_tex_source(cand, _seen)

        expanded = TEX_INPUT_RE.sub(_expand, cleaned)
        out_lines.append(expanded)
    return "\n".join(out_lines)


def estimate_tex_word_churn(old_tex: Path, new_tex: Path) -> int:
    """Count added + removed tokens directly in flattened `.tex` source."""
    old_src = flatten_tex_source(old_tex)
    new_src = flatten_tex_source(new_tex)
    old_toks = re.findall(r"\\[A-Za-z@]+|\w+|[^\s\w\\]", old_src)
    new_toks = re.findall(r"\\[A-Za-z@]+|\w+|[^\s\w\\]", new_src)
    sm = difflib.SequenceMatcher(None, old_toks, new_toks, autojunk=False)
    changed = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            changed += (i2 - i1) + (j2 - j1)
    return changed


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """Read intrinsic `(width, height)` from JPEG SOF marker bytes for zero-CLS instant layout."""
    n = len(data)
    i = 2
    while i + 9 < n and data[0:2] == b"\xff\xd8":
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            break
        seg_len = struct.unpack(">H", data[i : i + 2])[0]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 7 <= n:
                h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                return w, h
        i += seg_len
    return 1275, 1650


def _jpeg_dimensions_from_file(jpg_path: Path) -> tuple[int, int]:
    """Read JPEG dimensions without loading the entire file when SOF is in the header."""
    with jpg_path.open("rb") as fh:
        head = fh.read(65536)
    dims = _jpeg_dimensions(head)
    if dims != (1275, 1650) or len(head) < 65536:
        return dims
    return _jpeg_dimensions(jpg_path.read_bytes())


def render_pdf_pages_jpeg(
    pdf_path: Path,
    out_dir: Path,
    prefix: str,
    dpi: int,
    quality: int = 80,
    encode_data_uri: bool = True,
) -> list[tuple[Path, str, int, int]]:
    """Render all PDF pages directly to optimized JPEGs in one fast `pdftoppm` pass."""
    out_dir.mkdir(parents=True, exist_ok=True)
    run_cmd(
        [
            "pdftoppm",
            "-jpeg",
            "-jpegopt",
            f"quality={quality},optimize=y",
            "-r",
            str(dpi),
            str(pdf_path),
            str(out_dir / prefix),
        ],
        check=True,
    )
    jpg_files = sorted(out_dir.glob(f"{prefix}-*.jpg"))
    out: list[tuple[Path, str, int, int]] = []
    for p in jpg_files:
        if encode_data_uri:
            raw = p.read_bytes()
            w, h = _jpeg_dimensions(raw)
            uri = "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
        else:
            w, h = _jpeg_dimensions_from_file(p)
            uri = ""
        out.append((p, uri, w, h))
    return out


def build_stage_html(
    pages_img: list[tuple[Path, str, int, int]],
    boxes_by_page: dict[int, list[dict[str, Any]]] | None,
    side: str,
    prefix: str,
) -> str:
    """Pre-render static HTML `<div class='page-col'>` cards so JS parses zero base64 strings."""
    cards: list[str] = []
    esc_prefix = html.escape(prefix, quote=True)
    for idx, (_path, uri, w, h) in enumerate(pages_img, start=1):
        boxes = (boxes_by_page or {}).get(idx, [])
        count_html = f'<span class="mono muted">{len(boxes)}</span>' if boxes else ""
        box_divs: list[str] = []
        for b in boxes:
            kind = b["kind"]
            if kind == "removed":
                cls = "hl-del"
            elif kind == "added":
                cls = "hl-ins"
            else:
                cls = "hl-mod-old" if side == "old" else "hl-mod-new"
            tip = html.escape(b.get("tooltip", ""), quote=True)
            box_divs.append(
                f'<div class="hl-box {cls}" data-hunk="{b["hunk_id"]}" title="{tip}" '
                f'style="left:{b["x"]}%;top:{b["y"]}%;width:{b["w"]}%;height:{b["h"]}%;"></div>'
            )
        lazy_attr = ' loading="lazy"' if idx > 2 else ""
        cards.append(
            f'<div class="page-col" id="page-{side}-{idx}">'
            f'<div class="page-hdr"><span class="page-hdr-title">{esc_prefix} · p.{idx}</span>{count_html}</div>'
            f'<div class="page-frame" data-page="{idx}" data-side="{side}">'
            f'<img src="{uri}" width="{w}" height="{h}" alt="{esc_prefix} Page {idx}" decoding="async"{lazy_attr} />'
            f'{"".join(box_divs)}'
            f"</div></div>"
        )
    return "\n".join(cards)


def compile_latex_file(tex_path: Path, engine: str = "pdflatex") -> Path:
    """Compile a `.tex` file in-place using tectonic, latexmk, or multi-pass engine + bibtex/biber."""
    tex_dir = tex_path.parent
    tex_name = tex_path.name
    tex_stem = tex_path.stem
    pdf_out = tex_path.with_suffix(".pdf")
    if pdf_out.exists():
        pdf_out.unlink()

    if engine == "tectonic" and shutil.which("tectonic"):
        subprocess.run(
            ["tectonic", "-X", "compile", tex_name],
            cwd=str(tex_dir),
            capture_output=True,
        )
        if pdf_out.exists():
            return pdf_out

    if shutil.which("latexmk"):
        flag_map = {"xelatex": "-xelatex", "lualatex": "-lualatex", "pdflatex": "-pdf"}
        flag = flag_map.get(engine, "-pdf")
        # Use -f so latexmk continues through bibtex/biber and subsequent passes even
        # if a pass exits non-zero (common with latexdiff markup).
        subprocess.run(
            ["latexmk", flag, "-f", "-interaction=nonstopmode", tex_name],
            cwd=str(tex_dir),
            capture_output=True,
        )
        if pdf_out.exists():
            return pdf_out

    compiler = engine if shutil.which(engine) else "pdflatex"
    subprocess.run(
        [compiler, "-interaction=nonstopmode", tex_name],
        cwd=str(tex_dir),
        capture_output=True,
    )
    bcf_file = tex_dir / f"{tex_stem}.bcf"
    aux_file = tex_dir / f"{tex_stem}.aux"
    if bcf_file.exists() and shutil.which("biber"):
        subprocess.run(["biber", tex_stem], cwd=str(tex_dir), capture_output=True)
    elif aux_file.exists() and shutil.which("bibtex"):
        aux_text = aux_file.read_text(encoding="utf-8", errors="replace")
        if "\\bibdata{" in aux_text or "\\citation{" in aux_text:
            subprocess.run(["bibtex", tex_stem], cwd=str(tex_dir), capture_output=True)
    for _ in range(2):
        subprocess.run(
            [compiler, "-interaction=nonstopmode", tex_name],
            cwd=str(tex_dir),
            capture_output=True,
        )
    if not pdf_out.exists():
        raise RuntimeError(f"Failed to compile LaTeX file ({engine}): {tex_path}")
    return pdf_out


def build_latexdiff_pdf(
    old_tex: Path,
    new_tex: Path,
    work_dir: Path,
    save_pdf_to: Path | None = None,
    engine: str = "pdflatex",
) -> Path | None:
    """Run `latexdiff --flatten` with progressive math-markup fallbacks and compile."""
    if not shutil.which("latexdiff"):
        return None

    build_dir = work_dir / "latexdiff_build"
    if build_dir.exists():
        shutil.rmtree(build_dir)
    shutil.copytree(
        new_tex.parent,
        build_dir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.aux", "*.fdb_latexmk", "*.fls"),
    )

    diff_tex = build_dir / "__agy_latexdiff__.tex"
    for math_mode in ("whole", "coarse", "off"):
        proc = subprocess.run(
            [
                "latexdiff",
                "--flatten",
                "--allow-spaces",
                f"--math-markup={math_mode}",
                str(old_tex.resolve()),
                str(new_tex.resolve()),
            ],
            capture_output=True,
        )
        if proc.returncode != 0 or not proc.stdout:
            continue
        diff_tex.write_bytes(proc.stdout)
        try:
            compiled_pdf = compile_latex_file(diff_tex, engine=engine)
            if compiled_pdf.exists():
                if save_pdf_to:
                    save_pdf_to.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(compiled_pdf, save_pdf_to)
                    return save_pdf_to
                return compiled_pdf
        except RuntimeError:
            continue
    return None


def git_repo_info(target_path: Path) -> tuple[Path, str]:
    parent = target_path.parent if target_path.parent.exists() else Path.cwd()
    proc = run_cmd(
        ["git", "-C", str(parent), "rev-parse", "--show-toplevel"],
        check=True,
        text_mode=True,
    )
    repo_root = Path(proc.stdout.strip()).resolve()
    rel = str(target_path.resolve().relative_to(repo_root))
    return repo_root, rel


def git_rev_exists(repo_root: Path, rev_spec: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "-e", rev_spec],
        capture_output=True,
    )
    return proc.returncode == 0


def extract_git_blob(repo_root: Path, rev: str, rel_path: str, dest: Path) -> None:
    proc = run_cmd(["git", "-C", str(repo_root), "show", f"{rev}:{rel_path}"], check=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(proc.stdout)


def extract_git_tree(repo_root: Path, rev: str, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    archive = run_cmd(["git", "-C", str(repo_root), "archive", "--format=tar", rev], check=True)
    subprocess.run(["tar", "-x", "-C", str(dest_dir)], input=archive.stdout, check=True)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def resolve_inputs(args: argparse.Namespace, tmp_dir: Path) -> dict[str, Any]:
    """
    Resolve CLI options into concrete old_pdf, new_pdf, labels, engine, and warnings.
    Automatically detects PDF Producer mismatches (e.g. XeTeX/Tectonic vs pdfTeX) when
    both PDFs and `.tex` sources are supplied, recompiling both from `.tex` with the
    same engine to eliminate compiler font-metric false positives.
    """
    old_pdf: Path | None = Path(args.old).resolve() if args.old else None
    new_pdf: Path | None = Path(args.new).resolve() if args.new else None
    old_tex: Path | None = Path(args.old_tex).resolve() if args.old_tex else None
    new_tex: Path | None = Path(args.new_tex).resolve() if args.new_tex else None
    old_label = args.old_label or ""
    new_label = args.new_label or ""
    warnings: list[str] = []
    compiler_mismatch_recompiled = False
    compiler_mismatch_unrecompiled = False

    if args.git_pdf:
        gpdf = Path(args.git_pdf).resolve()
        repo_root, rel_pdf = git_repo_info(gpdf)
        old_rev = args.old_rev
        new_rev = args.new_rev

        if not old_rev:
            old_rev = "HEAD"
            if not new_rev and gpdf.exists() and git_rev_exists(repo_root, f"HEAD:{rel_pdf}"):
                head_bytes = run_cmd(["git", "-C", str(repo_root), "show", f"HEAD:{rel_pdf}"]).stdout
                if sha256_bytes(head_bytes) == sha256_bytes(gpdf.read_bytes()):
                    if git_rev_exists(repo_root, f"HEAD~1:{rel_pdf}"):
                        old_rev = "HEAD~1"

        old_pdf = tmp_dir / "git_old.pdf"
        extract_git_blob(repo_root, old_rev, rel_pdf, old_pdf)
        old_label = old_label or f"{Path(rel_pdf).name} ({old_rev})"

        if new_rev:
            new_pdf = tmp_dir / "git_new.pdf"
            extract_git_blob(repo_root, new_rev, rel_pdf, new_pdf)
            new_label = new_label or f"{Path(rel_pdf).name} ({new_rev})"
        else:
            new_pdf = gpdf
            new_label = new_label or f"{Path(rel_pdf).name} (working tree)"

    if args.git_tex:
        gtex = Path(args.git_tex).resolve()
        repo_root, rel_tex = git_repo_info(gtex)
        old_rev = args.old_rev
        new_rev = args.new_rev

        if not old_rev:
            old_rev = "HEAD"
            if not new_rev:
                diff_check = subprocess.run(
                    ["git", "-C", str(repo_root), "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                )
                if not diff_check.stdout.strip() and git_rev_exists(repo_root, f"HEAD~1:{rel_tex}"):
                    old_rev = "HEAD~1"

        old_tree = tmp_dir / "tex_old_tree"
        extract_git_tree(repo_root, old_rev, old_tree)
        old_tex = old_tree / rel_tex

        new_tree = tmp_dir / "tex_new_tree"
        if new_rev:
            extract_git_tree(repo_root, new_rev, new_tree)
            new_tex_label = f"{Path(rel_tex).name} ({new_rev})"
        else:
            shutil.copytree(
                repo_root,
                new_tree,
                ignore=shutil.ignore_patterns(
                    ".git",
                    "__pycache__",
                    "*.aux",
                    "*.log",
                    "*.out",
                    "*.bbl",
                    "*.blg",
                    "*.fls",
                    "*.fdb_latexmk",
                    "*.synctex.gz",
                    "*.toc",
                    "*.lof",
                    "*.lot",
                    ".DS_Store",
                ),
            )
            new_tex_label = f"{Path(rel_tex).name} (working tree)"
        new_tex = new_tree / rel_tex
        old_tex_label = f"{Path(rel_tex).name} ({old_rev})"
    else:
        old_tex_label = old_tex.name if old_tex else ""
        new_tex_label = new_tex.name if new_tex else ""

    chosen_engine = infer_latex_engine(new_tex or old_tex, new_pdf or old_pdf, args.latex_engine)

    # Check PDF Producer consistency if pre-built PDFs were passed
    if old_pdf and new_pdf and old_pdf.exists() and new_pdf.exists():
        old_info = get_pdf_producer_info(old_pdf)
        new_info = get_pdf_producer_info(new_pdf)
        producers_differ = (
            old_info["family"] != new_info["family"]
            or (
                old_info["producer"]
                and new_info["producer"]
                and old_info["producer"] != new_info["producer"]
            )
        )
        if producers_differ:
            if old_tex and new_tex and old_tex.exists() and new_tex.exists():
                msg = (
                    f"PDF Producer mismatch detected ({old_info['label']} vs. {new_info['label']}); "
                    f"recompiled both revisions from .tex with {chosen_engine} for an apples-to-apples diff."
                )
                print(f"[pdf-diff] Warning: {msg}", file=sys.stderr)
                warnings.append(msg)
                old_pdf = None
                new_pdf = None
                old_label = args.old_label or old_tex_label
                new_label = args.new_label or new_tex_label
                compiler_mismatch_recompiled = True
            else:
                msg = (
                    f"Different PDF compilers detected ({old_info['label']} vs. {new_info['label']}) "
                    "— font/glyph metric differences may inflate word highlights."
                )
                print(f"[pdf-diff] Warning: {msg}", file=sys.stderr)
                warnings.append(msg)
                compiler_mismatch_unrecompiled = True

    if old_tex and new_tex:
        need_old = not old_pdf
        need_new = not new_pdf
        if need_old and need_new:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_old = pool.submit(compile_latex_file, old_tex, chosen_engine)
                f_new = pool.submit(compile_latex_file, new_tex, chosen_engine)
                old_pdf = f_old.result()
                new_pdf = f_new.result()
        else:
            if need_old:
                old_pdf = compile_latex_file(old_tex, engine=chosen_engine)
            if need_new:
                new_pdf = compile_latex_file(new_tex, engine=chosen_engine)
        if need_old:
            old_label = old_label or old_tex_label or old_tex.name
        if need_new:
            new_label = new_label or new_tex_label or new_tex.name

    if not old_pdf or not new_pdf:
        raise ValueError("Provide either (--old and --new), --git-pdf, (--old-tex and --new-tex), or --git-tex.")
    if not old_pdf.exists():
        raise FileNotFoundError(f"Old PDF not found: {old_pdf}")
    if not new_pdf.exists():
        raise FileNotFoundError(f"New PDF not found: {new_pdf}")

    old_prod = get_pdf_producer_info(old_pdf)
    new_prod = get_pdf_producer_info(new_pdf)

    return {
        "old_pdf": old_pdf,
        "new_pdf": new_pdf,
        "old_tex": old_tex,
        "new_tex": new_tex,
        "old_label": old_label or old_pdf.name,
        "new_label": new_label or new_pdf.name,
        "latex_engine": chosen_engine,
        "old_producer": old_prod["label"],
        "new_producer": new_prod["label"],
        "warnings": warnings,
        "compiler_mismatch_recompiled": compiler_mismatch_recompiled,
        "compiler_mismatch_unrecompiled": compiler_mismatch_unrecompiled,
    }


def write_sidecar_bundle(
    artifact_dir: Path,
    doc_id: str,
    payload: dict[str, Any],
    old_imgs: list[tuple[Path, str, int, int]],
    new_imgs: list[tuple[Path, str, int, int]],
    redline_imgs: list[tuple[Path, str, int, int]],
    old_boxes: dict[int, list[dict[str, Any]]],
    new_boxes: dict[int, list[dict[str, Any]]],
) -> Path:
    """Write raw JPEG pages + compact manifest.json for the persistent `pdf-diff/viewer` Sidecar."""
    root = artifact_dir.resolve() / ".pdf_diff"
    bundle_dir = root / doc_id
    bundle_dir.mkdir(parents=True, exist_ok=True)

    def _copy_pages(
        imgs: list[tuple[Path, str, int, int]],
        prefix: str,
        boxes_map: dict[int, list[dict[str, Any]]] | None = None,
    ) -> list[dict[str, Any]]:
        entries = []
        for idx, (src_jpg, _uri, w, h) in enumerate(imgs, start=1):
            fname = f"{prefix}-{idx:03d}.jpg"
            shutil.copy2(src_jpg, bundle_dir / fname)
            entry: dict[str, Any] = {"page": idx, "file": fname, "w": w, "h": h}
            if boxes_map is not None:
                entry["boxes"] = boxes_map.get(idx, [])
            entries.append(entry)
        return entries

    now_ts = int(time.time())
    manifest = {
        "doc_id": doc_id,
        "updated_at": now_ts,
        **payload,
        "pages": {
            "old": _copy_pages(old_imgs, "old", old_boxes),
            "new": _copy_pages(new_imgs, "new", new_boxes),
            "redline": _copy_pages(redline_imgs, "redline", None),
        },
    }
    (bundle_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )

    idx_path = root / "index.json"
    existing_docs: list[dict[str, Any]] = []
    if idx_path.exists():
        try:
            existing_docs = json.loads(idx_path.read_text(encoding="utf-8")).get("docs", [])
        except Exception:
            existing_docs = []

    title = f"{payload['meta']['old_label']} → {payload['meta']['new_label']}"
    filtered = [d for d in existing_docs if d.get("doc_id") != doc_id]
    filtered.insert(
        0,
        {
            "doc_id": doc_id,
            "title": title,
            "updated_at": now_ts,
            "added_words": payload["stats"]["added_words"],
            "removed_words": payload["stats"]["removed_words"],
            "hunk_count": payload["stats"]["hunk_count"],
        },
    )
    kept_docs = filtered[:20]
    idx_data = {"latest_doc_id": doc_id, "updated_at": now_ts, "docs": kept_docs}
    idx_path.write_text(json.dumps(idx_data, ensure_ascii=False, indent=2), encoding="utf-8")

    # Prune stale bundle directories no longer referenced by index.json
    kept_ids = {d.get("doc_id") for d in kept_docs if d.get("doc_id")}
    for child in root.iterdir():
        if child.is_dir() and re.fullmatch(r"[0-9a-f]{8,24}", child.name) and child.name not in kept_ids:
            shutil.rmtree(child, ignore_errors=True)
    return bundle_dir


def _infer_brain_conv_dir(path_val: Path | None) -> Path | None:
    if not path_val:
        return None
    parts = path_val.resolve().parts
    for i, seg in enumerate(parts):
        if seg == "brain" and i + 1 < len(parts):
            return Path(*parts[: i + 2])
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate an interactive PDF & LaTeX diff viewer.")
    parser.add_argument("--old", help="Path to older PDF file")
    parser.add_argument("--new", help="Path to newer PDF file")
    parser.add_argument("--git-pdf", help="Path to a Git-tracked PDF file (use only when .tex is unavailable)")
    parser.add_argument("--old-tex", help="Older .tex file for compiler-consistent PDF + latexdiff compilation")
    parser.add_argument("--new-tex", help="Newer .tex file for compiler-consistent PDF + latexdiff compilation")
    parser.add_argument("--git-tex", help="Git-tracked main .tex file (compiles both PDFs + latexdiff redline)")
    parser.add_argument("--old-rev", help="Git revision for older version (default: HEAD, or HEAD~1 if clean)")
    parser.add_argument("--new-rev", help="Git revision for newer version (default: working tree)")
    parser.add_argument("--old-label", help="Custom display title for Old document")
    parser.add_argument("--new-label", help="Custom display title for New document")
    parser.add_argument(
        "--artifact-dir",
        help="Conversation artifact directory (<appData>/brain/<convId>) to publish instant Sidecar bundle",
    )
    parser.add_argument("--out", help="Optional standalone HTML export path")
    parser.add_argument("--save-redline-pdf", help="Optional path to also save compiled latexdiff PDF")
    parser.add_argument("--dpi", type=int, default=150, help="Render resolution in DPI (default: 150)")
    parser.add_argument("--quality", type=int, default=80, help="JPEG quality 1-100 (default: 80)")
    parser.add_argument(
        "--latex-engine",
        choices=["auto", "pdflatex", "xelatex", "lualatex", "tectonic"],
        default="auto",
        help="LaTeX compiler engine (default: auto-detected from .tex/PDF)",
    )
    parser.add_argument("--keep-page-numbers", action="store_true", help="Include headers/footers/page numbers in diff")
    args = parser.parse_args()

    if not args.artifact_dir and not args.out:
        raise ValueError("Provide --artifact-dir <ArtifactDir> (for Sidecar UI) and/or --out <file.html>.")

    script_dir = Path(__file__).resolve().parent
    shell_path = script_dir.parent / "resources" / "viewer_shell.html"

    with tempfile.TemporaryDirectory(prefix="agy_pdf_diff_") as tmp_s:
        tmp_dir = Path(tmp_s)
        resolved = resolve_inputs(args, tmp_dir)
        old_pdf: Path = resolved["old_pdf"]
        new_pdf: Path = resolved["new_pdf"]
        old_tex: Path | None = resolved["old_tex"]
        new_tex: Path | None = resolved["new_tex"]
        chosen_engine: str = resolved["latex_engine"]

        # 1. Full-document semantic extraction & reflow-filtered diff (parallelized)
        ignore_furniture = not args.keep_page_numbers
        need_data_uri = bool(args.out)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_old_toks = pool.submit(extract_pdf_words, old_pdf, ignore_furniture)
            f_new_toks = pool.submit(extract_pdf_words, new_pdf, ignore_furniture)
            old_page_count, old_tokens = f_old_toks.result()
            new_page_count, new_tokens = f_new_toks.result()
        old_boxes, new_boxes, hunks, diff_stats, sync_anchors = compute_semantic_diff(
            old_tokens, new_tokens
        )

        # 2. Render Old & New PDF pages directly to optimized JPEGs (parallelized)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_old_imgs = pool.submit(
                render_pdf_pages_jpeg, old_pdf, tmp_dir / "old_pages", "old", args.dpi, args.quality, need_data_uri
            )
            f_new_imgs = pool.submit(
                render_pdf_pages_jpeg, new_pdf, tmp_dir / "new_pages", "new", args.dpi, args.quality, need_data_uri
            )
            old_imgs = f_old_imgs.result()
            new_imgs = f_new_imgs.result()

        # 3. Optional LaTeX redline PDF via latexdiff + source churn comparison
        redline_imgs: list[tuple[Path, str, int, int]] = []
        redline_stage_html = ""
        saved_redline_str = ""
        tex_changed_tokens: int | None = None
        if old_tex and new_tex and old_tex.exists() and new_tex.exists():
            tex_changed_tokens = estimate_tex_word_churn(old_tex, new_tex)
            redline_dest = Path(args.save_redline_pdf).resolve() if args.save_redline_pdf else None
            redline_pdf = build_latexdiff_pdf(
                old_tex,
                new_tex,
                tmp_dir,
                save_pdf_to=redline_dest,
                engine=chosen_engine,
            )
            if redline_pdf and redline_pdf.exists():
                if redline_dest:
                    saved_redline_str = str(redline_dest)
                redline_imgs = render_pdf_pages_jpeg(
                    redline_pdf,
                    tmp_dir / "redline_pages",
                    "redline",
                    args.dpi,
                    args.quality,
                    encode_data_uri=need_data_uri,
                )
                if args.out:
                    redline_stage_html = build_stage_html(
                        redline_imgs, None, "redline", "LaTeX Redline"
                    )

        # 4. Detect high layout/macro/compiler reflow noise vs .tex edits
        pdf_churn = diff_stats["added_words"] + diff_stats["removed_words"]
        redline_compiled = bool(redline_imgs)
        high_reflow_noise = False
        default_mode = "side"
        reflow_banner = ""

        if resolved["compiler_mismatch_unrecompiled"]:
            high_reflow_noise = True
            reflow_banner = resolved["warnings"][-1]
        elif (
            tex_changed_tokens is not None
            and pdf_churn > max(40, int(2.8 * max(1, tex_changed_tokens)))
        ):
            high_reflow_noise = True
            if redline_compiled:
                default_mode = "redline"
                reflow_banner = (
                    "Layout/compiler reflow detected — switched to LaTeX Redline for exact text edits."
                )
            else:
                reflow_banner = (
                    f"High PDF layout/macro churn detected ({pdf_churn} PDF words vs. ~{tex_changed_tokens} .tex tokens)."
                )

        doc_id = hashlib.sha1(
            f"{resolved['old_label']}:{resolved['new_label']}:{len(old_imgs)}:{len(new_imgs)}:{diff_stats['hunk_count']}".encode("utf-8")
        ).hexdigest()[:12]

        payload = {
            "meta": {
                "doc_id": doc_id,
                "old_label": resolved["old_label"],
                "new_label": resolved["new_label"],
                "old_path": str(old_pdf),
                "new_path": str(new_pdf),
                "old_producer": resolved["old_producer"],
                "new_producer": resolved["new_producer"],
                "redline_pdf_path": saved_redline_str,
                "has_redline": redline_compiled,
                "default_mode": default_mode,
                "high_reflow_noise": high_reflow_noise,
                "reflow_banner": reflow_banner,
                "warnings": resolved["warnings"],
            },
            "stats": {
                **diff_stats,
                "old_pages": len(old_imgs) or old_page_count,
                "new_pages": len(new_imgs) or new_page_count,
                "redline_pages": len(redline_imgs),
                "tex_changed_tokens": tex_changed_tokens,
            },
            "hunks": hunks,
            "anchors": sync_anchors,
        }

        artifact_dir_path: Path | None = (
            Path(args.artifact_dir).resolve()
            if args.artifact_dir
            else _infer_brain_conv_dir(Path(args.out) if args.out else None)
        )
        sidecar_bundle_str: str | None = None
        if artifact_dir_path:
            b_dir = write_sidecar_bundle(
                artifact_dir_path,
                doc_id,
                payload,
                old_imgs,
                new_imgs,
                redline_imgs,
                old_boxes,
                new_boxes,
            )
            sidecar_bundle_str = str(b_dir)

        out_html_str: str | None = None
        if args.out:
            if not shell_path.exists():
                raise FileNotFoundError(f"Missing HTML template at {shell_path}")
            old_stage_html = build_stage_html(old_imgs, old_boxes, "old", "Old")
            new_stage_html = build_stage_html(new_imgs, new_boxes, "new", "New")
            safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
            shell_html = shell_path.read_text(encoding="utf-8")
            final_html = (
                shell_html.replace("/*__PDF_DIFF_DATA__*/ null", safe_json, 1)
                .replace("<!--__OLD_STAGE_HTML__-->", old_stage_html, 1)
                .replace("<!--__NEW_STAGE_HTML__-->", new_stage_html, 1)
                .replace("<!--__REDLINE_STAGE_HTML__-->", redline_stage_html, 1)
            )
            out_path = Path(args.out).resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(final_html, encoding="utf-8")
            out_html_str = str(out_path)

        def _compact_hunk(h: dict[str, Any]) -> dict[str, Any]:
            item: dict[str, Any] = {
                "kind": h["kind"],
                "pages": f"{h['old_page'] or '-'}->{h['new_page'] or '-'}",
            }
            if h["old_text"]:
                ot = h["old_text"]
                item["old"] = ot[:120] + ("…" if len(ot) > 120 else "")
            if h["new_text"]:
                nt = h["new_text"]
                item["new"] = nt[:120] + ("…" if len(nt) > 120 else "")
            return item

        summary: dict[str, Any] = {
            "doc_id": doc_id,
            "old_label": resolved["old_label"],
            "new_label": resolved["new_label"],
            "old_pages": payload["stats"]["old_pages"],
            "new_pages": payload["stats"]["new_pages"],
            "added_words": diff_stats["added_words"],
            "removed_words": diff_stats["removed_words"],
            "hunk_count": diff_stats["hunk_count"],
            "default_mode": default_mode,
        }
        if sidecar_bundle_str:
            summary["sidecar_link"] = "sidecar://pdf-diff/viewer/"
            summary["sidecar_bundle"] = sidecar_bundle_str
        if out_html_str:
            summary["output_html"] = out_html_str
        if saved_redline_str:
            summary["redline_pdf"] = saved_redline_str
        if tex_changed_tokens is not None:
            summary["tex_changed_tokens"] = tex_changed_tokens
        if high_reflow_noise:
            summary["high_reflow_noise"] = True
        if resolved["compiler_mismatch_recompiled"]:
            summary["compiler_mismatch_recompiled"] = True
        if resolved["warnings"]:
            summary["warnings"] = resolved["warnings"]
        summary["sample_hunks"] = [_compact_hunk(h) for h in hunks[:8]]
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
