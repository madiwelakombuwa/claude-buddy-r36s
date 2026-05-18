# Claude Buddy on R36S

A port of [Anthropic's Claude Desktop Buddy](https://www.cnx-software.com/2026/05/16/anthropics-open-source-claude-desktop-buddy-turns-esp32-s3-devices-into-interactive-ai-desk-companions/)
from the M5StickC Plus to the **R36S Linux handheld gamepad**, plus a Tailscale
relay so the buddy works from anywhere — not just your desk.

The buddy renders a sci-fi HUD on the R36S's 640x480 LCD with a blocky pixel
creature whose eyes track the state of Claude desktop on your Mac. When Claude
asks for your approval, the buddy beeps and the creature snaps to attention.
A press of the **A** button approves; **B** denies. Press **Y** to open the
Quick Reply menu and pick from a list of canned answers ("continue", "yes",
"explain more", "let me think", etc.) — your reply is typed into Claude
desktop over Tailscale.

The whole UI is painted in Anthropic's brand palette (Slate Dark / Book Cloth
coral / Manilla / Cloud / Focus blue / Ivory) so it looks like a piece of
official kit instead of a generic gamer toy.

## Architecture

```
   ┌───────────────┐    BLE NUS     ┌──────────────┐  USB-Ethernet  ┌──────────────┐
   │ Claude desktop│───────────────▶│ ESP32-S3     │───────────────▶│  Mac         │
   │ (Mac)         │                │ dongle       │  192.168.0.x   │ buddy_relay  │
   └───────────────┘                │ (Claude_R)   │                │ + mac_typer  │
                                    └──────────────┘                └──────┬───────┘
                                                                           │
                                                            Tailscale TCP  │ (8867/8868)
                                                                           ▼
                                                                    ┌──────────────┐
                                                                    │  R36S        │
                                                                    │  Claude Buddy│
                                                                    │  (this port) │
                                                                    └──────────────┘
```

- **Mac → ESP32-S3** over Bluetooth LE Nordic UART Service. The Mac side of this
  comes from Anthropic's original Claude Buddy firmware — see
  [their repo](https://github.com/anthropics/claude-desktop-buddy) for the S3
  build instructions. This repo handles everything *after* the S3.
- **ESP32-S3 → Mac** over USB-Ethernet (CDC-ECM), exposing itself at
  `192.168.0.1:8767`. The S3 dongle is wired up using ESP-IDF's
  `esp-iot-bridge/wireless_nic` example with NimBLE peripheral+central concurrent
  roles.
- **Mac → R36S** via Tailscale:
  - `buddy_relay.py` listens on `:8867` and proxies bytes to the S3 at `192.168.0.1:8767`.
  - `mac_typer.py` listens on `:8868` and types received text into Claude desktop
    via `osascript` System Events.
- **R36S → Mac**: the buddy connects outbound through Tailscale to `:8867` for
  snapshots and `:8868` for sending Quick Reply text.

## Repo layout

```
.
├── mac/
│   ├── buddy_relay.py         # TCP proxy: Tailscale :8867 <-> S3 192.168.0.1:8767
│   ├── mac_typer.py           # Keystroke daemon: types into Claude desktop
│   └── launchagents/          # launchd templates (edit before installing)
│       ├── com.example.buddyrelay.plist
│       └── com.example.mactyper.plist
├── r36s/
│   ├── Claude Buddy Pixel.sh  # EmulationStation port wrapper (local S3)
│   ├── Claude Buddy Remote.sh # EmulationStation port wrapper (Tailscale)
│   └── ports/
│       ├── claude_buddy_pixel.py
│       └── quick_replies.txt
└── docs/
    ├── SETUP.md               # Step-by-step install
    └── architecture.png       # Diagram (if included)
```

## Quick start (TL;DR)

1. **Build & flash the S3 dongle** following Anthropic's original firmware.
   Plug it into your Mac via USB-C; `ifconfig` should show a `192.168.0.x`
   address on a new interface within 5 seconds.
2. **Mac side**:
   ```bash
   git clone https://github.com/<you>/claude-buddy-r36s.git
   cd claude-buddy-r36s
   # Edit mac/launchagents/*.plist -> replace <YOUR_HOME_DIR>
   cp mac/launchagents/*.plist ~/Library/LaunchAgents/
   launchctl load ~/Library/LaunchAgents/com.example.buddyrelay.plist
   launchctl load ~/Library/LaunchAgents/com.example.mactyper.plist
   ```
   Then grant `/usr/bin/python3` and `/usr/bin/osascript` Accessibility
   permission (System Settings → Privacy & Security → Accessibility).
3. **R36S side**:
   ```bash
   # SSH into the R36S and copy:
   scp r36s/Claude\ Buddy*.sh        ark@<r36s-ip>:/roms/ports/
   scp -r r36s/ports/                ark@<r36s-ip>:/roms/ports/Claude\ Buddy/
   ```
   Then edit `r36s/Claude Buddy Remote.sh` to point at your Mac's Tailscale IP.
4. **Launch from EmulationStation**: Ports → Claude Buddy Pixel (or Remote).

See [`docs/SETUP.md`](docs/SETUP.md) for the long-form walk-through, including
the Accessibility-permission gotcha, the BLE pairing dance, and how to verify
each leg with a one-line `nc` test.

## Controls

| Button | Main view | Reply view |
|---|---|---|
| **A** | Approve pending prompt | Send the highlighted reply |
| **B** | Deny pending prompt | Cancel back to main view |
| **Y** | Open Quick Reply menu | — |
| **X** | Exit port | — |
| **D-pad ↑↓** | — | Move reply selection |

The Quick Reply text comes from `r36s/ports/quick_replies.txt` — one phrase per
line. Edit it to taste.

## Hardware

- **R36S** — RG353-class Linux handheld. ~$40. Rockchip RK3326, 640x480 IPS,
  4 buttons + D-pad. Runs ArkOS / JELOS / similar.
- **ESP32-S3-DevKit** or any S3 with USB-OTG and BLE. The dongle ends up
  enumerating as both BLE peripheral (to the Mac's Claude desktop app) and
  USB-Ethernet (to whatever host you plug it into).
- **Tailscale** account (free tier is fine — you just need a tailnet shared
  between your Mac and your R36S).

## License

MIT. See [LICENSE](LICENSE).

## Acknowledgements

- [Anthropic](https://www.anthropic.com/) for open-sourcing the Claude Desktop
  Buddy reference implementation.
- The [CNX-Software writeup](https://www.cnx-software.com/2026/05/16/anthropics-open-source-claude-desktop-buddy-turns-esp32-s3-devices-into-interactive-ai-desk-companions/)
  that inspired this port.
- The R36S retro-handheld community for keeping `fb0` accessible and the kernel
  hackable.
