#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
export PATH="/opt/homebrew/bin:/Library/TeX/texbin:$PATH"

echo "LocalOverleaf Lite environment check"
echo "App: $APP_DIR"

ENGINE=""
for candidate in latexmk tectonic pdflatex xelatex lualatex; do
  if command -v "$candidate" >/dev/null 2>&1; then
    ENGINE="$candidate"
    break
  fi
done

if [[ -n "$ENGINE" ]]; then
  echo "LaTeX engine detected: $ENGINE ($(command -v "$ENGINE"))"
  if command -v bibtex >/dev/null 2>&1; then
    echo "BibTeX detected: $(command -v bibtex)"
  fi
  echo "Environment is ready. Start the server with:"
  echo "  $APP_DIR/run.sh"
  exit 0
fi

cat <<'EOF'

No LaTeX engine was found.

This project can use BasicTeX (small) or MacTeX (full). The easiest local
setup on macOS is BasicTeX plus the extra LaTeX packages used by IEEE/JBHI:

  ./setup.sh --install

The install command uses Homebrew and may take several minutes. After it
finishes, close and reopen the terminal, then run ./setup.sh again.
EOF

if [[ "${1:-}" != "--install" ]]; then
  echo
  echo "Homebrew status:"
  if command -v brew >/dev/null 2>&1; then
    echo "  $(brew --prefix)"
    echo "Run ./setup.sh --install when you are ready."
  else
    echo "  Homebrew was not found. Install it from https://brew.sh or install MacTeX manually."
  fi
  exit 2
fi

if ! command -v brew >/dev/null 2>&1; then
  echo "Homebrew is required for the automatic install." >&2
  exit 1
fi

if ! brew list --cask basictex >/dev/null 2>&1; then
  brew install --cask basictex
fi

export PATH="/Library/TeX/texbin:$PATH"
if command -v tlmgr >/dev/null 2>&1; then
  tlmgr install latexmk collection-latexextra
fi

echo
echo "BasicTeX installation finished. Verify it with:"
echo "  $APP_DIR/setup.sh"
