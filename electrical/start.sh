#!/usr/bin/env bash
# Set up OpenTakeoff from source on the first run, then start it (macOS / Linux / Git Bash).
#   ./electrical/start.sh            set up if needed, then start
#   ./electrical/start.sh --update   reinstall packages and rebuild, then start
# Needs Python 3.12, Node 20+ and Git.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
WS="${SPLINE_WORKSPACE:-$HOME/OpenTakeoff}"

if [ -x backend/.venv/bin/python ]; then PY=backend/.venv/bin/python; PIP=backend/.venv/bin/pip
elif [ -x backend/.venv/Scripts/python.exe ]; then PY=backend/.venv/Scripts/python.exe; PIP=backend/.venv/Scripts/pip.exe
else PY=""; fi

if [ -z "$PY" ] || [ "${1:-}" = "--update" ] || [ ! -d frontend/node_modules ] || [ ! -d mcp/node_modules ]; then
  if [ -z "$PY" ]; then
    BASE=""
    # No arrays here: macOS ships bash 3.2, where an empty array under `set -u` is an error.
    for c in python3.12 /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 \
             /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12 python3 python "py -3.12"; do
      exe="${c%% *}"; opt=""; [ "$exe" != "$c" ] && opt="${c#* }"
      command -v "$exe" >/dev/null 2>&1 || continue
      if $exe $opt -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)' 2>/dev/null; then
        BASE="$c"; break
      fi
    done
    [ -n "$BASE" ] || { echo "Python 3.12 is required (3.13+ is not supported yet). On a Mac: brew install python@3.12, or the 3.12 installer from python.org. Then run this again."; exit 1; }
    command -v node >/dev/null 2>&1 || { echo "Node 20 or later is required. Install it, then run this again."; exit 1; }
    echo "Creating backend/.venv with $BASE"
    $BASE -m venv backend/.venv
    if [ -x backend/.venv/bin/python ]; then PY=backend/.venv/bin/python; PIP=backend/.venv/bin/pip
    else PY=backend/.venv/Scripts/python.exe; PIP=backend/.venv/Scripts/pip.exe; fi
  fi
  echo "Installing Python packages"
  "$PIP" install -q -r backend/requirements.txt
  echo "Building the app"
  (cd frontend && npm ci --no-audit --no-fund && npm run build)
  (cd mcp && npm ci --no-audit --no-fund)
fi

# Secrets made once on this computer and kept in the workspace folder, so a restart keeps you signed in.
mkdir -p "$WS"
SECRETS="$WS/.local-secrets.env"
if [ ! -f "$SECRETS" ]; then
  umask 077
  "$PY" -c 'import secrets; print("SPLINE_SESSION_SECRET=" + secrets.token_urlsafe(48)); print("OTP_SECRET_KEY=" + secrets.token_urlsafe(24))' > "$SECRETS"
fi
set -a; . "$SECRETS"; set +a
export OTP_LOCAL=1 SPLINE_WORKSPACE="$WS"

echo
echo "Connect Claude Code to this copy (once):"
echo "  claude mcp add --scope user opentakeoff -- node \"$ROOT/mcp/index.js\""
echo "Then in the app: Settings > Account & AI > Connect your own AI agent."
echo "No account is needed. This window opens the app in your browser once it starts; keep this window open."
echo

# local_server.py prints a one-use address that signs this browser in to the app on this computer (it only listens on
# 127.0.0.1). Open it for the person, so the app opens straight in.
opened=""
cd backend
PYTHONUNBUFFERED=1 "$ROOT/$PY" local_server.py 2>&1 | while IFS= read -r line; do
  printf '%s\n' "$line"
  if [ -z "$opened" ]; then
    case "$line" in
      *"http://127.0.0.1:"*"/api/local/session?code="*)
        url="http${line#*http}"; url="${url%% *}"; opened=1
        if command -v open >/dev/null 2>&1; then open "$url"
        elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$url" >/dev/null 2>&1 &
        elif command -v cmd.exe >/dev/null 2>&1; then cmd.exe /c start "" "$url"
        fi ;;
    esac
  fi
done
