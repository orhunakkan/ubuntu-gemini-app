#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_BIN="$REPO_DIR/.venv/bin/ubuntu-gemini-app"
BIN_DIR="$HOME/.local/bin"
APPS_DIR="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
SYSTEMD_DIR="$HOME/.config/systemd/user"
APP_ID="io.github.orhunakkan.UbuntuGeminiApp"

echo "==> Syncing Python 3.12 environment via uv..."
uv sync --project "$REPO_DIR" --python 3.12

if [[ ! -x "$VENV_BIN" ]]; then
  echo "Error: expected executable at $VENV_BIN" >&2
  exit 1
fi

echo "==> Installing CLI wrapper at $BIN_DIR/ubuntu-gemini-app..."
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/ubuntu-gemini-app" <<EOF
#!/usr/bin/env bash
exec "$VENV_BIN" "\$@"
EOF
chmod 755 "$BIN_DIR/ubuntu-gemini-app"

echo "==> Installing app icon..."
mkdir -p "$ICON_DIR"
cp "$REPO_DIR/assets/icon.svg" "$ICON_DIR/$APP_ID.svg"
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" >/dev/null 2>&1 || true
fi

echo "==> Installing desktop launcher at $APPS_DIR/$APP_ID.desktop..."
mkdir -p "$APPS_DIR"
cat > "$APPS_DIR/$APP_ID.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Gemini Voice Agent
Comment=Hands-free Gemini Live voice assistant for Ubuntu
Exec=$BIN_DIR/ubuntu-gemini-app launch
Icon=$APP_ID
Terminal=false
Categories=Utility;Audio;Accessibility;
StartupNotify=false
Actions=Trigger;Mute;Stop;Restart;

[Desktop Action Trigger]
Name=Talk Now
Exec=$BIN_DIR/ubuntu-gemini-app trigger

[Desktop Action Mute]
Name=Mute Microphone
Exec=$BIN_DIR/ubuntu-gemini-app mute

[Desktop Action Stop]
Name=Stop Conversation
Exec=$BIN_DIR/ubuntu-gemini-app stop

[Desktop Action Restart]
Name=Restart Background Service
Exec=systemctl --user restart ubuntu-gemini-app.service
EOF
chmod 644 "$APPS_DIR/$APP_ID.desktop"
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
fi

echo "==> Installing systemd --user autostart service..."
mkdir -p "$SYSTEMD_DIR"
cat > "$SYSTEMD_DIR/ubuntu-gemini-app.service" <<EOF
[Unit]
Description=Ubuntu Gemini Hands-Free Voice Agent
PartOf=graphical-session.target
After=graphical-session.target pipewire.service pipewire-pulse.service
Wants=pipewire.service pipewire-pulse.service

[Service]
Type=simple
WorkingDirectory=$REPO_DIR
ExecStart=$BIN_DIR/ubuntu-gemini-app run
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now ubuntu-gemini-app.service

echo ""
echo "Installation complete!"
echo "  CLI:      $BIN_DIR/ubuntu-gemini-app"
echo "  Launcher: $APPS_DIR/$APP_ID.desktop"
echo "  Service:  ubuntu-gemini-app.service (enabled & started at login)"
echo ""
echo "Useful commands:"
echo "  ubuntu-gemini-app status"
echo "  systemctl --user status ubuntu-gemini-app.service"
echo "  journalctl --user -u ubuntu-gemini-app.service -f"
