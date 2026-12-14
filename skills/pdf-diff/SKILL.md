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

Run [pdf_diff_tool.py](./scripts/pdf_diff_tool.py) (resolve `<skill_dir>` relative to this file) to generate a side-by-side semantic PDF diff and optional `latexdiff` redline PDF.

## Input Flags (pick one mode)

- **Git LaTeX (preferred for `.tex` repos):** `--git-tex "/abs/path/main.tex"` *(never combine with `--git-pdf`; optional `--old-rev REV`, `--new-rev REV`, `--save-redline-pdf "<path>"`)*
- **Two `.tex` files:** `--old-tex "/abs/path/a.tex" --new-tex "/abs/path/b.tex"`
- **Two `.pdf` files:** `--old "/abs/path/v1.pdf" --new "/abs/path/v2.pdf"`
- **Git PDF only (when `.tex` is unavailable):** `--git-pdf "/abs/path/paper.pdf"`

## Output Flags

- **Antigravity (Sidecar UI):** pass `--artifact-dir "<ArtifactDir>"` (writes `<ArtifactDir>/.pdf_diff/`). Add `--out` only if the user asks for a standalone HTML file.
- **VS Code / Claude Code / CLI:** pass `--out "/tmp/pdf-diff/<slug>_pdf_diff.html"` (and `--save-redline-pdf` for `.tex`), then open the HTML file (`open` / `xdg-open` / `start`).

```bash
python3 "<skill_dir>/scripts/pdf_diff_tool.py" \
  --git-tex "/abs/path/main.tex" \
  --artifact-dir "<ArtifactDir>"
```

## Presenting Results

1. Verify exit code `0` and read the compact JSON summary (`added_words`, `removed_words`, `hunk_count`, `sample_hunks`, `warnings`).
2. **In Antigravity:** link **[PDF Diff](sidecar://pdf-diff/viewer/)** (and `[<slug>_redline.pdf](file:///<path>)` if generated).
3. **In VS Code / Claude Code:** provide paths to the HTML viewer and redline PDF.
4. Briefly summarize the key changes from `sample_hunks`.
