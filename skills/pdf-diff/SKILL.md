---
name: pdf-diff
description: >-
  Compare two PDF files, a Git-tracked PDF, or LaTeX (.tex) article revisions,
  generating an interactive side-by-side semantic diff viewer (Sidecar panel in
  Antigravity, or standalone HTML + redline PDF in VS Code / Claude Code)
  showing added, modified, and removed content. Activate whenever the user runs
  /pdf-diff or asks to compare PDF versions, see PDF differences, or generate a
  redline diff for a LaTeX paper.
---

# PDF & LaTeX Diff (`/pdf-diff`)

Generates an interactive side-by-side PDF diff and optional `latexdiff` redline PDF using [pdf_diff_tool.py](./scripts/pdf_diff_tool.py).

- **In Antigravity:** publishes a binary JPEG + manifest bundle to `<ArtifactDir>/.pdf_diff/` and opens the persistent **[PDF Diff](sidecar://pdf-diff/viewer/)** Sidecar UI panel in the auxiliary pane.
- **In VS Code / Claude Code / other agents:** exports a self-contained interactive HTML report (`--out`) and optional redline PDF (`--save-redline-pdf`) that can be opened directly in the browser or VS Code.

## Supported Modes

1. **Git / Two-File LaTeX Mode (`--git-tex <main.tex>` or `--old-tex <a.tex> --new-tex <b.tex>`) — Preferred for LaTeX Repos**
   - Pass **`--git-tex` alone** (never combine with `--git-pdf`). Compiles both `old` and `new` revisions in isolated temp directories using the **exact same LaTeX engine** (`auto` detects `pdflatex`, `xelatex`, `lualatex`, or `tectonic`), plus a `latexdiff --flatten` redlined PDF.
2. **Direct Two-PDF Comparison (`--old <v1.pdf> --new <v2.pdf>`)**
   - Compares any two standalone `.pdf` files when `.tex` sources are not available.
3. **Git-Tracked PDF Only (`--git-pdf <paper.pdf> [--old-rev REV] [--new-rev REV]`)**
   - Use **only** when `.tex` sources are unavailable or cannot be compiled locally.

## Execution Procedure

### 1. Resolve Target Files
- **LaTeX repository (`.tex` tracked in Git):** Pass **`--git-tex <main.tex>` alone** (without `--git-pdf`) plus `--save-redline-pdf "<out_dir>/<slug>_redline.pdf"`.
- **Two standalone `.pdf` files:** Pass `--old <v1.pdf> --new <v2.pdf>`.
- **Git-tracked `.pdf` with no `.tex` source:** Pass `--git-pdf <file.pdf>`.

### 2. Run `pdf_diff_tool.py`
Resolve `<skill_dir>` relative to this `SKILL.md`:

#### Option A — Antigravity (Sidecar UI)
Pass `--artifact-dir "<ArtifactDir>"`:

```bash
# Preferred when .tex is in Git (never pass --git-pdf alongside --git-tex):
python3 "<skill_dir>/scripts/pdf_diff_tool.py" \
  --git-tex "/abs/path/main.tex" \
  --save-redline-pdf "<ArtifactDir>/<slug>_redline.pdf" \
  --artifact-dir "<ArtifactDir>"
```

Other modes:
- **Two PDFs**: `--old "/abs/path/v1.pdf" --new "/abs/path/v2.pdf" --artifact-dir "<ArtifactDir>"`
- **Git PDF only**: `--git-pdf "/abs/path/paper.pdf" --artifact-dir "<ArtifactDir>"`
- *(Optional offline HTML export)*: add `--out "<ArtifactDir>/<slug>_pdf_diff.html"` only if the user explicitly asks for a standalone `.html` file.

#### Option B — VS Code / Claude Code / Generic CLI (Standalone HTML)
Pass `--out` (e.g. into `/tmp/pdf-diff/<slug>_pdf_diff.html` or a workspace output directory):

```bash
python3 "<skill_dir>/scripts/pdf_diff_tool.py" \
  --git-tex "/abs/path/main.tex" \
  --save-redline-pdf "/tmp/pdf-diff/<slug>_redline.pdf" \
  --out "/tmp/pdf-diff/<slug>_pdf_diff.html"
```

Then open the generated HTML viewer for the user (`open "/tmp/pdf-diff/<slug>_pdf_diff.html"` on macOS, `xdg-open` on Linux, or `start` on Windows).

### 3. Present the Result
1. Confirm the script exited `0` and check its JSON summary (`added_words`, `removed_words`, `hunk_count`, `high_reflow_noise`, `warnings`).
2. **In Antigravity:** emit the clickable Sidecar pill **`[PDF Diff](sidecar://pdf-diff/viewer/)`** in your reply (and link `[<slug>_redline.pdf](file:///<ArtifactDir>/<slug>_redline.pdf)` if generated).
3. **In VS Code / Claude Code:** provide the paths to the generated HTML diff viewer and redline PDF.
4. Briefly summarize the main changes from `sample_hunks`.
