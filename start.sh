#!/bin/sh
# Chaddinox one-command launcher. Re-running it keeps the database and .env.
set -eu
cd "$(dirname "$0")"

echo "== Chaddinox launcher =="
OS="$(uname -s 2>/dev/null || echo unknown)"
ARCH="$(uname -m 2>/dev/null || echo unknown)"
echo "System: $OS / $ARCH"

if [ -f /etc/alpine-release ]; then
  echo "Alpine Linux detected."
  if ! command -v python3 >/dev/null 2>&1; then
    echo "Python 3 is missing. Run: apk add python3 py3-pip python3-dev build-base"
    exit 1
  fi
fi

PY=""
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1; then
    if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      PY="$candidate"
      break
    fi
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.10 or newer is required."
  echo "  Debian/Ubuntu: sudo apt install python3 python3-venv python3-pip"
  echo "  macOS:         brew install python"
  echo "  Alpine:        apk add python3 py3-pip python3-dev build-base"
  exit 1
fi
echo "Python: $($PY --version 2>&1)"

if [ ! -d .venv ]; then
  echo "Creating virtual environment..."
  if ! "$PY" -m venv .venv; then
    echo "Could not create .venv. On Alpine run: apk add py3-virtualenv"
    exit 1
  fi
fi
. .venv/bin/activate

echo "Installing dependencies..."
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -r requirements.txt

if [ ! -f .env ]; then
  echo "Creating .env from .env.example..."
  cp .env.example .env
fi
python - <<'PY'
import pathlib, secrets
path = pathlib.Path(".env")
text = path.read_text(encoding="utf-8")
placeholder = "SECRET_KEY=change-me-to-a-long-random-string"
if placeholder in text:
    text = text.replace(placeholder, "SECRET_KEY=" + secrets.token_hex(32))
    path.write_text(text, encoding="utf-8")
    print("Generated a SECRET_KEY in .env")
PY

mkdir -p static/uploads/posters
if [ -n "${DATABASE_PATH:-}" ]; then
  mkdir -p "$(dirname "$DATABASE_PATH")"
fi

echo "Initializing database..."
python -c "from app import create_app; create_app()"

PORT="${PORT:-5000}"
echo ""
echo "Chaddinox is ready."
echo "  Local:   http://127.0.0.1:${PORT}"
echo "  Network: http://<this-machine-ip>:${PORT}"
echo "Press Ctrl+C to stop."
echo ""
exec python app.py
