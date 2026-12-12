#!/usr/bin/env bash
# Installs lockin for the current user. Re-run any time to update (your config is kept).
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/.local/share/lockin"

python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "need Python 3.11+"; exit 1; }
command -v hyprctl >/dev/null || echo "warning: hyprctl not found - app/window blocking won't work"
command -v notify-send >/dev/null || echo "tip: sudo pacman -S libnotify  (for notifications)"

mkdir -p "$DEST" "$HOME/.local/bin" "$HOME/.config/lockin" "$HOME/.config/systemd/user"
rm -rf "$DEST/web" "$DEST/extension"
cp -r "$SRC/lockin.py" "$SRC/web" "$SRC/extension" "$DEST/"
chmod +x "$DEST/lockin.py"
ln -sf "$DEST/lockin.py" "$HOME/.local/bin/lockin"
[ -f "$HOME/.config/lockin/config.toml" ] || cp "$SRC/config.toml" "$HOME/.config/lockin/config.toml"
cp "$SRC/lockin.service" "$HOME/.config/systemd/user/lockin.service"

systemctl --user daemon-reload
systemctl --user enable lockin.service
systemctl --user restart lockin.service

cat <<EOF

lockin installed.
  Dashboard:  http://127.0.0.1:7777
  Settings:   http://127.0.0.1:7777/settings
  Extension:  $DEST/extension   (after an update, press reload on it in your browser)
  Config:     ~/.config/lockin/config.toml
  CLI:        lockin timer 50   (fish: fish_add_path ~/.local/bin if 'lockin' isn't found)
EOF
