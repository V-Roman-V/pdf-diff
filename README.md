# PDF & LaTeX Diff (`pdf-diff`)

Interactive PDF and LaTeX revision diffing skill & plugin for **Google Antigravity**, **Claude Code (VS Code / CLI)**, and standalone terminal use — tailored for LaTeX articles and scientific manuscripts.

## Capabilities

- **Side-by-Side Semantic PDF Diff:** Extracts word coordinates via `pdftotext -bbox-layout` (with line-wrap de-hyphenation, repeating header/footer stripping, and review margin line-number filtering) and highlights removed words in red, added words in green, and modified spans in amber.
- **Compiler-Consistent Git LaTeX Mode:** Compiles both old and new `.tex` revisions in isolated temp directories with the same TeX engine (`pdflatex`, `xelatex`, `lualatex`, or `tectonic`), running `latexmk -f` / `bibtex` / `biber` so citations and cross-references resolve cleanly instead of `?`.
- **LaTeX Redline (`latexdiff`):** Automatically generates a typeset `latexdiff --flatten` redline PDF alongside the side-by-side semantic diff.
- **Paper Zoom, Pan & Blink Comparator:** Zoom (`50%`–`350%`), drag-pan, and flip `A ↔ B` with `Space` to inspect equations, figures, and table alignment.
- **Dual Output Modes:**
  - **Antigravity:** Persistent **PDF Diff** Sidecar panel (`sidecar://pdf-diff/viewer/`) with instant tab switching and preserved zoom/scroll state.
  - **VS Code / Claude Code / CLI:** Self-contained interactive HTML report (`--out`) + redline PDF (`--save-redline-pdf`).

## Prerequisites

- **Python 3.9+**
- **Poppler** (`pdftotext`, `pdftoppm`, `pdfinfo`):
  - macOS: `brew install poppler`
  - Ubuntu/Debian: `sudo apt install poppler-utils`
- **TeX distribution** (only needed for `.tex` / `latexdiff` mode): MacTeX / TeX Live with `latexmk`, `latexdiff`, and `bibtex`/`biber`.

## Installation

### 1. Google Antigravity (Full Plugin + Sidecar UI)

Clone directly into your Antigravity plugins directory:

```bash
git clone git@github.com:V-Roman-V/pdf-diff.git ~/.gemini/config/plugins/pdf-diff
```

*(Or with HTTPS: `git clone https://github.com/V-Roman-V/pdf-diff.git ~/.gemini/config/plugins/pdf-diff`)*

Restart Antigravity (or reload plugins) and use `/pdf-diff` in chat.

### 2. VS Code + Claude Code (Skill)

Clone the repo and symlink (or copy) the `skills/pdf-diff` folder into Claude Code's skills directory:

```bash
git clone https://github.com/V-Roman-V/pdf-diff.git ~/pdf-diff
mkdir -p ~/.claude/skills
ln -s ~/pdf-diff/skills/pdf-diff ~/.claude/skills/pdf-diff
```

Then invoke `/pdf-diff` in Claude Code (in VS Code or terminal). It will generate a standalone interactive HTML diff viewer and open it in your browser, plus save the redline PDF.

### 3. Standalone CLI Usage

You can also run the diff script directly from any terminal:

```bash
# Compare a Git-tracked LaTeX paper against HEAD (or HEAD~1) + generate redline PDF:
python3 skills/pdf-diff/scripts/pdf_diff_tool.py \
  --git-tex /path/to/main.tex \
  --save-redline-pdf /tmp/paper_redline.pdf \
  --out /tmp/paper_diff.html

# Compare two standalone PDFs:
python3 skills/pdf-diff/scripts/pdf_diff_tool.py \
  --old /path/to/v1.pdf \
  --new /path/to/v2.pdf \
  --out /tmp/paper_diff.html

# Compare a Git-tracked PDF directly:
python3 skills/pdf-diff/scripts/pdf_diff_tool.py \
  --git-pdf /path/to/paper.pdf \
  --out /tmp/paper_diff.html
```

## Example Prompts

- `/pdf-diff main.tex` *(compiles Git revision comparison + `latexdiff` redline)*
- `/pdf-diff draft_v1.pdf draft_v2.pdf`
- `/pdf-diff paper.pdf` *(compares against `HEAD` or `HEAD~1` in Git)*
