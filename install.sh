#!/bin/bash
set -euo pipefail
# System directories only: a binary planted earlier in the user's PATH must not run as part of setup.
export PATH=/usr/local/bin:/usr/bin

PLUGIN_ID="vornashev.omatube"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$HOME/.config/omarchy/plugins/$PLUGIN_ID"
APP_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/omatube"
LIVE_APP="$APP_ROOT/app"
CLI="$HOME/.local/bin/omatube"
# Before 0.3 the backend ran as a systemd user unit; this install removes it.
LEGACY_UNIT_DIR="$HOME/.config/systemd/user"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/omatube"
RUNTIME_DIR="${XDG_RUNTIME_DIR:?XDG_RUNTIME_DIR is required}/omatube"
BACKEND_ONLY=0

PENDING="$APP_ROOT/.activation-pending"
case "${1:-}" in
"") ;;
--backend-only) BACKEND_ONLY=1 ;;
--recover) ;;
*) echo "Usage: $0 [--backend-only | --recover]" >&2; exit 2 ;;
esac
if [[ "$APP_ROOT" != /* || "$CONFIG_DIR" != /* ]]; then
  echo "XDG_DATA_HOME and XDG_CONFIG_HOME must be absolute paths." >&2
  exit 2
fi
lock_file="$XDG_RUNTIME_DIR/omatube-install.lock"
# Recovery can run inside a CLI start or an uninstall that already owns this lock.
if [[ ${OMATUBE_LOCK_FD:-} =~ ^[0-9]+$ && /proc/self/fd/$OMATUBE_LOCK_FD -ef "$lock_file" ]]; then
  exec 9>&"$OMATUBE_LOCK_FD"
else
  exec 9>>"$lock_file"
fi
flock -x 9

# A pending record is published before stopping the old backend. Its selector either
# points at the candidate (before the exchange) or holds the old app (after it).
recover() {
  local build candidate
  [[ -d "$PENDING" ]] || return 0
  build="$(<"$PENDING/build")"
  [[ "$build" =~ ^build\.[a-zA-Z0-9]{8}$ ]] || { echo "Invalid activation record" >&2; return 1; }
  candidate="$APP_ROOT/backend-releases/$build"
  if [[ "$(readlink "$LIVE_APP" || true)" == "$candidate" ]]; then
    OMATUBE_LOCK_FD=9 OMATUBE_INSTALLER=1 "$CLI" stop
    if [[ -e "$PENDING/selector" || -L "$PENDING/selector" ]]; then
      mv -T --exchange --no-copy -- "$PENDING/selector" "$LIVE_APP"
    else
      mv -T -- "$LIVE_APP" "$PENDING/selector"
    fi
  fi
  if [[ -f "$PENDING/was-running" ]]; then OMATUBE_LOCK_FD=9 OMATUBE_INSTALLER=1 "$CLI" start; fi
  sync -f "$APP_ROOT"
  # Move the record away atomically. Recovery itself can be interrupted and retried.
  mv -T -- "$PENDING" "$candidate/recovered"
  sync -f "$APP_ROOT"
  rm -rf -- "$candidate"
}
recover
if [[ "${1:-}" == "--recover" ]]; then exit 0; fi

# All of these ship with Omarchy. Deno and the Python packages come from pinned wheels in requirements.lock.
for command in python mpv ffmpeg ffprobe jq curl flock; do
  if ! command -v "$command" >/dev/null; then
    echo "Missing dependency: $command. It ships with Omarchy; restore the package that provides it." >&2
    exit 1
  fi
done
VERSION="$(jq -er '.version' "$ROOT/manifest.json")"
EXTENSION_VERSION="$(jq -er '.version' "$ROOT/browser-extension/src/manifest.json")"
if [[ "$EXTENSION_VERSION" != "$VERSION" ]]; then
  echo "browser-extension/src/manifest.json version $EXTENSION_VERSION does not match plugin version $VERSION" >&2
  exit 1
fi


mkdir -p "$APP_ROOT/backend-releases" "$CONFIG_DIR" "$RUNTIME_DIR" "$HOME/.local/bin"
chmod 700 "$APP_ROOT" "$CONFIG_DIR" "$RUNTIME_DIR"
mkdir -p "$HOME/Videos/OmaTube"

# Build the venv at its permanent path: installed entry points may embed that path.
# The running installation continues to serve requests throughout preparation.
APP_DIR="$(mktemp -d "$APP_ROOT/backend-releases/build.XXXXXXXX")"
stage=""
cli_stage=""
committed=0
old_release="$(readlink "$LIVE_APP" || true)"

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if (( ! committed )); then
    recover
    # If interrupted immediately after committing, the live selector is authoritative.
    if [[ "$(readlink "$LIVE_APP" || true)" != "$APP_DIR" ]]; then rm -rf -- "$APP_DIR"; fi
  fi
  if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
  if [[ -n "$cli_stage" ]]; then rm -rf -- "$cli_stage"; fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
stage="$APP_DIR/.setup"
mkdir "$stage"
cli_stage="$(mktemp -d "$HOME/.local/bin/.omatube.XXXXXXXX")"

# Migrate one legacy public path to an indirection with identical old contents.
# Once installed, the link serves all subsequent releases without further exchanges.
link_asset() {
  local public="$1" tmp="$3" target="$LIVE_APP/$2"
  if [[ "$(readlink "$public" || true)" == "$target" ]]; then return; fi
  ln -s -- "$target" "$tmp"
  if [[ -e "$public" || -L "$public" ]]; then
    if [[ -d "$LIVE_APP" ]]; then
      # Reuse a completed copy if a previous migration stopped before linking it.
      if [[ ! -e "$target" ]]; then
        cp -a -- "$public" "$stage/legacy"
        mv -T -- "$stage/legacy" "$target"
      fi
      sync -f "$APP_ROOT"
    fi
    mv -T --exchange --no-copy -- "$tmp" "$public"
  else
    mv -T -- "$tmp" "$public"
  fi
}

mkdir -p "$APP_DIR"/{backend,catalog,scripts,bin}

for file in "$ROOT"/backend/*.py "$ROOT"/backend/*.lua; do install -m 644 "$file" "$APP_DIR/backend/$(basename "$file")"; done
install -m 755 "$ROOT/catalog/worker.mjs" "$APP_DIR/catalog/worker.mjs"
install -m 644 "$ROOT/catalog/cache.mjs" "$APP_DIR/catalog/cache.mjs"
install -m 755 "$ROOT/scripts/patch-youtubei.mjs" "$APP_DIR/scripts/patch-youtubei.mjs"
install -m 644 "$ROOT/requirements.lock" "$ROOT/package.json" "$ROOT/deno.lock" "$APP_DIR/"
install -m 755 "$ROOT/bin/omatube" "$APP_DIR/bin/omatube"
install -m 755 "$ROOT/bin/omatube-native-host" "$APP_DIR/bin/omatube-native-host"
# Stable path for "Load unpacked" in Chromium; rebuilt so removed files do not linger.
cp -R "$ROOT/browser-extension/src" "$APP_DIR/browser-extension"
find "$APP_DIR/browser-extension" -name '*.test.mjs' -delete
# Firefox flavour: an unpacked folder for about:debugging and an .xpi for "Install Add-on From File".
"$ROOT/scripts/build-firefox-extension.sh" "$ROOT/browser-extension/src" "$APP_DIR/browser-extension-firefox" "$APP_DIR/omatube-firefox.xpi"
python -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/python" -m pip install --disable-pip-version-check --no-input --quiet --require-hashes --only-binary=:all: --no-deps -r "$APP_DIR/requirements.lock"
(cd "$APP_DIR" && DENO_DIR="$APP_DIR/.deno" DENO_NO_UPDATE_CHECK=1 "$APP_DIR/.venv/bin/deno" install --frozen --quiet)
DENO_DIR="$APP_DIR/.deno" "$APP_DIR/.venv/bin/deno" run --quiet --no-prompt --allow-read="$APP_DIR/node_modules" \
  --allow-write="$APP_DIR/node_modules" "$APP_DIR/scripts/patch-youtubei.mjs"
printf '%s\n' "$VERSION" > "$APP_DIR/.installed-version"

if [[ "$(realpath "$ROOT")" != "$(realpath -m "$PLUGIN_DIR")" ]]; then
  mkdir -p "$PLUGIN_DIR"/{backend,catalog,scripts,bin}
  for file in manifest.json bootstrap.sh install.sh uninstall.sh requirements.lock package.json deno.lock PATCHES LICENSE; do
    install -C -m 644 "$ROOT/$file" "$PLUGIN_DIR/$file"
  done
  chmod 755 "$PLUGIN_DIR/bootstrap.sh" "$PLUGIN_DIR/install.sh" "$PLUGIN_DIR/uninstall.sh"
  # The UI lives in ui/; drop the pre-0.2 layout (QML, i18n.js and icons at the plugin root).
  rm -rf "$PLUGIN_DIR"/*.qml "$PLUGIN_DIR/i18n.js" "$PLUGIN_DIR/icons" "$PLUGIN_DIR/ui"
  cp -R "$ROOT/ui" "$PLUGIN_DIR/ui"
  for file in "$ROOT"/backend/*.py "$ROOT"/backend/*.lua; do install -m 644 "$file" "$PLUGIN_DIR/backend/$(basename "$file")"; done
  install -m 755 "$ROOT/catalog/worker.mjs" "$PLUGIN_DIR/catalog/worker.mjs"
  install -m 644 "$ROOT/catalog/cache.mjs" "$PLUGIN_DIR/catalog/cache.mjs"
  install -m 755 "$ROOT/scripts/patch-youtubei.mjs" "$PLUGIN_DIR/scripts/patch-youtubei.mjs"
  install -m 755 "$ROOT/scripts/build-firefox-extension.sh" "$PLUGIN_DIR/scripts/build-firefox-extension.sh"
  install -m 755 "$ROOT/bin/omatube" "$PLUGIN_DIR/bin/omatube"
  install -m 755 "$ROOT/bin/omatube-native-host" "$PLUGIN_DIR/bin/omatube-native-host"
  rm -rf "$PLUGIN_DIR/browser-extension"
  cp -R "$ROOT/browser-extension" "$PLUGIN_DIR/browser-extension"
  rm -rf "$PLUGIN_DIR/systemd" "$PLUGIN_DIR/package-lock.json"
fi

# A proxy set through a drop-in for that unit moves to ~/.config/omatube/proxy, which the backend reads itself.
if [[ ! -e "$CONFIG_DIR/proxy" && -d "$LEGACY_UNIT_DIR/omatube.service.d" ]]; then
  legacy_proxy="$(sed -nE 's/^[[:space:]]*Environment=["]?OMATUBE_PROXY=([^"[:space:]]+).*/\1/p' "$LEGACY_UNIT_DIR"/omatube.service.d/*.conf 2>/dev/null | tail -n 1 || true)"
  if [[ -n "$legacy_proxy" ]]; then
    printf '%s\n' "$legacy_proxy" > "$CONFIG_DIR/proxy"
    chmod 600 "$CONFIG_DIR/proxy"
    echo "Moved OMATUBE_PROXY from $LEGACY_UNIT_DIR/omatube.service.d to $CONFIG_DIR/proxy" >&2
  fi
fi

link_asset "$CLI" bin/omatube "$cli_stage/launcher"
sync -f "$cli_stage"
rm -rf -- "$cli_stage"
cli_stage=""
for asset in browser-extension browser-extension-firefox omatube-firefox.xpi .installed-version; do
  link_asset "$APP_ROOT/$asset" "$asset" "$stage/$asset"
done

mkdir "$stage/activation"
printf '%s\n' "${APP_DIR##*/}" > "$stage/activation/build"
ln -s -- "$APP_DIR" "$stage/activation/selector"
if [[ -x "$CLI" && -S "$RUNTIME_DIR/backend.sock" ]]; then touch "$stage/activation/was-running"; fi
sync -f "$APP_ROOT"
mv -T -- "$stage/activation" "$PENDING"
sync -f "$APP_ROOT"
if [[ -f "$PENDING/was-running" ]]; then OMATUBE_LOCK_FD=9 OMATUBE_INSTALLER=1 "$CLI" stop; fi

# Backend, launcher, browser assets and installed version switch with one rename.
if [[ -e "$LIVE_APP" || -L "$LIVE_APP" ]]; then
  mv -T --exchange --no-copy -- "$PENDING/selector" "$LIVE_APP"
else
  mv -T -- "$PENDING/selector" "$LIVE_APP"
fi
OMATUBE_LOCK_FD=9 OMATUBE_INSTALLER=1 "$CLI" start
"$CLI" status >/dev/null
sync -f "$APP_ROOT"
mv -T -- "$PENDING" "$stage/committed"
sync -f "$APP_ROOT"
committed=1

# Only retire a previous generation created by this installer.
if [[ "${old_release%/*}" == "$APP_ROOT/backend-releases" && "${old_release##*/}" == build.* ]]; then
  rm -rf -- "$old_release"
fi
"$CLI" browser-setup >/dev/null || echo "Browser bridge was not installed; run: omatube browser-setup" >&2
# Retire the legacy service only after the replacement is serving requests.
rm -f "$LEGACY_UNIT_DIR/omatube.service" "$LEGACY_UNIT_DIR/default.target.wants/omatube.service"
if ((BACKEND_ONLY)); then
  printf 'OmaTube backend %s installed.\n' "$VERSION"
  exit 0
fi

if command -v omarchy-shell >/dev/null && omarchy-shell shell ping 9>&- >/dev/null 2>&1; then
  omarchy-shell shell rescanPlugins 9>&- >/dev/null
  omarchy plugin enable "$PLUGIN_ID" --after omarchy.clock 9>&-
else
  echo "Omarchy Shell is not running. Enable after login: omarchy plugin enable $PLUGIN_ID --after omarchy.clock"
fi
printf 'OmaTube installed.\n'
