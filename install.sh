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
MARKER="$APP_ROOT/.installed-version"
BACKEND_ONLY=0

case "${1:-}" in
"") ;;
--backend-only) BACKEND_ONLY=1 ;;
*)
  echo "Usage: $0 [--backend-only]" >&2
  exit 2
  ;;
esac


# All of these ship with Omarchy. Deno and the Python packages come from pinned wheels in requirements.lock.
for command in python mpv ffmpeg ffprobe jq flock sha256sum; do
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


if [[ "$APP_ROOT" != /* || "$CONFIG_DIR" != /* ]]; then
  echo "XDG_DATA_HOME and XDG_CONFIG_HOME must be absolute paths." >&2
  exit 2
fi
exec 9>"${XDG_RUNTIME_DIR}/omatube-install.lock"
flock 9
mkdir -p "$APP_ROOT/backend-releases" "$CONFIG_DIR" "$RUNTIME_DIR" "$HOME/.local/bin"
chmod 700 "$APP_ROOT" "$CONFIG_DIR" "$RUNTIME_DIR"
mkdir -p "$HOME/Videos/OmaTube"

# Build the venv at its permanent path: installed entry points may embed that path.
# The running installation continues to serve requests throughout preparation.
APP_DIR="$(mktemp -d "$APP_ROOT/backend-releases/build.XXXXXXXX")"
stage=""
cli_stage=""
activated=()
destinations=()
committed=0
was_running=0
starting=0
old_release="$(readlink "$LIVE_APP" || true)"

cleanup() {
  local status=$? i src dst
  trap - EXIT INT TERM
  if (( ! committed )); then
    if (( starting )); then "$CLI" stop || true; fi
    for ((i=${#activated[@]}-1; i>=0; i--)); do
      src="${activated[i]}"; dst="${destinations[i]}"
      if [[ -e "$src" || -L "$src" ]]; then
        mv -T --exchange --no-copy -- "$src" "$dst"
      else
        mv -T -- "$dst" "$src"
      fi
    done
    if (( was_running )); then OMATUBE_INSTALLER=1 "$CLI" start; fi
    rm -rf -- "$APP_DIR"
  fi
  if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
  if [[ -n "$cli_stage" ]]; then rm -rf -- "$cli_stage"; fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
stage="$(mktemp -d "$APP_ROOT/.install.XXXXXXXX")"
cli_stage="$(mktemp -d "$HOME/.local/bin/.omatube.XXXXXXXX")"

# Existing destinations stay available across each rename, including a legacy app directory.
activate() {
  local src="$1" dst="$2" interrupted=0
  # Record the inverse rename before handling a signal that arrives during activation.
  trap 'interrupted=1' INT TERM
  if [[ -e "$dst" || -L "$dst" ]]; then
    mv -T --exchange --no-copy -- "$src" "$dst"
  else
    mv -T -- "$src" "$dst"
  fi
  activated+=("$src")
  destinations+=("$dst")
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if (( interrupted )); then exit 130; fi
}

mkdir -p "$APP_DIR"/{backend,catalog,scripts,bin}

for file in "$ROOT"/backend/*.py "$ROOT"/backend/*.lua; do install -m 644 "$file" "$APP_DIR/backend/$(basename "$file")"; done
install -m 755 "$ROOT/catalog/worker.mjs" "$APP_DIR/catalog/worker.mjs"
install -m 644 "$ROOT/catalog/cache.mjs" "$APP_DIR/catalog/cache.mjs"
install -m 755 "$ROOT/scripts/patch-youtubei.mjs" "$APP_DIR/scripts/patch-youtubei.mjs"
install -m 644 "$ROOT/requirements.lock" "$ROOT/package.json" "$ROOT/deno.lock" "$APP_DIR/"
install -m 755 "$ROOT/bin/omatube" "$cli_stage/omatube"
install -m 755 "$ROOT/bin/omatube-native-host" "$APP_DIR/bin/omatube-native-host"
# Stable path for "Load unpacked" in Chromium; rebuilt so removed files do not linger.
cp -R "$ROOT/browser-extension/src" "$stage/browser-extension"
find "$stage/browser-extension" -name '*.test.mjs' -delete
# Firefox flavour: an unpacked folder for about:debugging and an .xpi for "Install Add-on From File".
"$ROOT/scripts/build-firefox-extension.sh" "$ROOT/browser-extension/src" "$stage/browser-extension-firefox" "$stage/omatube-firefox.xpi"
python -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/python" -m pip install --disable-pip-version-check --no-input --quiet --require-hashes --only-binary=:all: --no-deps -r "$APP_DIR/requirements.lock"
(cd "$APP_DIR" && DENO_DIR="$APP_DIR/.deno" DENO_NO_UPDATE_CHECK=1 "$APP_DIR/.venv/bin/deno" install --frozen --quiet)
DENO_DIR="$APP_DIR/.deno" "$APP_DIR/.venv/bin/deno" run --quiet --no-prompt --allow-read="$APP_DIR/node_modules" \
  --allow-write="$APP_DIR/node_modules" "$APP_DIR/scripts/patch-youtubei.mjs"
ln -s -- "$APP_DIR" "$stage/app"
printf '%s\n' "$VERSION" > "$stage/version"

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

if [[ -x "$CLI" && -S "$RUNTIME_DIR/backend.sock" ]]; then
  was_running=1
  "$CLI" stop
fi
activate "$stage/app" "$LIVE_APP"
activate "$cli_stage/omatube" "$CLI"
for asset in browser-extension browser-extension-firefox omatube-firefox.xpi; do
  activate "$stage/$asset" "$APP_ROOT/$asset"
done
starting=1
OMATUBE_INSTALLER=1 "$CLI" start
"$CLI" status >/dev/null
activate "$stage/version" "$MARKER"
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

if command -v omarchy-shell >/dev/null && omarchy-shell shell ping >/dev/null 2>&1; then
  omarchy-shell shell rescanPlugins >/dev/null
  omarchy plugin enable "$PLUGIN_ID" --after omarchy.clock
else
  echo "Omarchy Shell is not running. Enable after login: omarchy plugin enable $PLUGIN_ID --after omarchy.clock"
fi
printf 'OmaTube installed.\n'
