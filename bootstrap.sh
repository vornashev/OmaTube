#!/bin/bash
set -euo pipefail
# System directories only: a binary planted earlier in the user's PATH must not run as part of setup.
export PATH=/usr/local/bin:/usr/bin

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/omatube"
APP="$APP_ROOT/app"
MARKER="$APP_ROOT/.installed-version"

if [[ -d "$APP_ROOT/.activation-pending" ]]; then "$ROOT/install.sh" --recover; fi

if command -v jq >/dev/null; then
  VERSION="$(jq -er '.version' "$ROOT/manifest.json")"
  if [[ -r "$MARKER" && "$(<"$MARKER")" == "$VERSION" &&
        -x "$APP/.venv/bin/python" && -x "$APP/.venv/bin/deno" && -f "$APP/backend/main.py" && -f "$APP/backend/events.py" &&
        -f "$APP/backend/cache.py" && -f "$APP/catalog/cache.mjs" && -x "$APP/bin/omatube-native-host" &&
        -x "$HOME/.local/bin/omatube" ]]; then
    "$HOME/.local/bin/omatube" start
    printf 'OmaTube backend %s is ready.\n' "$VERSION"
    exit 0
  fi
fi

exec "$ROOT/install.sh" --backend-only
