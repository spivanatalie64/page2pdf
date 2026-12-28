#!/usr/bin/env bash
# Symlink page2pdf onto PATH for the current user.
# Why a symlink and not pip: the script has no local package to build and this
# way edits in the repo take effect immediately. Override the target with
# PREFIX=/some/bin ./install.sh
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
dest="${PREFIX:-$HOME/.local/bin}"

mkdir -p "$dest"
ln -sfn "$here/page2pdf.py" "$dest/page2pdf"
chmod +x "$here/page2pdf.py"

case ":$PATH:" in
    *":$dest:"*) ;;
    *) echo "note: $dest is not on PATH" >&2 ;;
esac

echo "installed: $dest/page2pdf -> $here/page2pdf.py"

# Fail loudly here rather than at first run if the Python deps are missing.
python3 - <<'EOF'
import sys

missing = []
for mod in ("requests", "bs4", "reportlab"):
    try:
        __import__(mod)
    except ImportError:
        missing.append(mod)
if missing:
    print("missing Python packages: " + " ".join(missing), file=sys.stderr)
    print("  pacman -S python-requests python-beautifulsoup4 python-reportlab", file=sys.stderr)
    raise SystemExit(1)
EOF
