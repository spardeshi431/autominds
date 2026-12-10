#!/bin/bash
# Rebuild the AutoMinds Product Guide: concatenate the parts into the HTML, then render the PDF
# with headless Chrome (two passes so the contents page numbers are right).
# Run from anywhere:  bash docs/product/src/build.sh
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
OUT="$(cd "$SRC/.." && pwd)"
REPO="$(cd "$OUT/../.." && pwd)"
cat "$SRC"/parts/*.html > "$OUT/AutoMinds-Product-Guide.html"
cd "$REPO"
uv run python "$SRC/render.py" "$OUT/AutoMinds-Product-Guide.html" "$OUT/AutoMinds-Product-Guide.pdf" --toc
pdfinfo "$OUT/AutoMinds-Product-Guide.pdf" | grep -E "^Pages"
