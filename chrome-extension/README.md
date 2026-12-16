# Ubuntu Gemini Browser Bridge (Chrome Manifest V3 Extension)

This local Manifest V3 Chrome extension lets `ubuntu-gemini-app` interact directly with your **existing Google Chrome tabs and `web-to-app` windows** (YouTube Music, Gmail, Calendar, Drive, Keep, Flights, etc.) without launching a separate Chrome profile or exposing any TCP port.

## How It Works
- Connects exclusively to the local Chrome Native Messaging host (`io.github.orhunakkan.ubuntu_gemini_bridge`).
- Chrome authenticates the extension ID against `~/.config/google-chrome/NativeMessagingHosts/io.github.orhunakkan.ubuntu_gemini_bridge.json`.
- The lightweight Python native host shim forwards messages over a user-only `0600` Unix domain socket (`$XDG_RUNTIME_DIR/ubuntu-gemini-chrome-bridge.sock`) to `ubuntu-gemini-app.service`.

## Deterministic Extension ID Note
`manifest.json` includes a standard MV3 `"key"` field containing **only a public RSA-2048 key** (the throwaway private key was discarded at generation time and is not stored anywhere). This ensures Chrome assigns the stable unpacked extension ID `kdafaigknfjaflocfmlmebifjgggmmbk` across installs so Native Messaging works immediately after loading unpacked.

## Setup (3 Steps)
1. Run `./scripts/install.sh` (or `uv run ubuntu-gemini-app install-chrome-bridge`) to register the Native Messaging host.
2. Open `chrome://extensions` in Google Chrome and enable **Developer mode**.
3. Click **Load unpacked** and select this `chrome-extension/` directory.
