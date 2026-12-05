#!/bin/bash
set -euo pipefail
# System directories only: a binary planted earlier in the user's PATH must not run as part of setup.
export PATH=/usr/local/bin:/usr/bin

PLUGIN_ID="vornashev.omatube"
APP_ROOT="$HOME/.local/share/omatube"
LEGACY_UNIT_DIR="$HOME/.config/systemd/user"

if (( $# > 1 )) || [[ $# == 1 && ${1:-} != "--purge" ]]; then
  echo "Usage: $0 [--purge]" >&2
  exit 2
fi
data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
if [[ "$data_home" != /* || "$config_home" != /* ]]; then
  echo "XDG_DATA_HOME and XDG_CONFIG_HOME must be absolute paths." >&2
  exit 2
fi

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID}"
exec 9>>"$XDG_RUNTIME_DIR/omatube-install.lock"
flock -x 9
if [[ -d "$data_home/omatube/.activation-pending" ]]; then
  OMATUBE_LOCK_FD=9 "$(dirname "${BASH_SOURCE[0]}")/install.sh" --recover
fi

if command -v omarchy >/dev/null; then omarchy plugin disable "$PLUGIN_ID" 9>&- >/dev/null 2>&1 || true; fi
if [[ -x "$HOME/.local/bin/omatube" ]]; then OMATUBE_LOCK_FD=9 OMATUBE_INSTALLER=1 "$HOME/.local/bin/omatube" stop; fi
if [[ -x "$HOME/.local/bin/omatube" ]]; then "$HOME/.local/bin/omatube" browser-setup --remove >/dev/null 2>&1 || true; fi
rm -f "$LEGACY_UNIT_DIR/omatube.service" "$LEGACY_UNIT_DIR/default.target.wants/omatube.service" "$HOME/.local/bin/omatube"
# Also remove program files installed at the fixed path used through 0.3.0.
for root in "$APP_ROOT" "$data_home/omatube"; do
  rm -rf -- "$root/backend-releases" "$root/app" "$root/browser-extension" "$root/browser-extension-firefox" "$root/omatube-firefox.xpi" "$root/.installed-version"
done
rm -rf -- "$HOME/.config/omarchy/plugins/$PLUGIN_ID"
if [[ "${1:-}" == "--purge" ]]; then
  rm -rf -- "$APP_ROOT" "$HOME/.config/omatube" "$data_home/omatube" "$config_home/omatube"
  echo "OmaTube, library and configuration removed."
else
  echo "OmaTube removed; collection and preferences kept. Use --purge to delete them."
fi
