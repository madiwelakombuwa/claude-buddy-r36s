# SETUP — Claude Buddy on R36S

End-to-end walk-through. Plan for **45–60 minutes** the first time, mostly
waiting on Tailscale and BLE pairing.

## Prerequisites

- A Mac running Claude desktop (any recent version with the Claude Buddy
  hooks — i.e. it talks to BLE NUS service `6e400001-b5a3-f393-e0a9-e50e24dcca9e`).
- An ESP32-S3 board flashed with the Claude Buddy firmware (see Anthropic's
  upstream repo). The board needs USB-OTG capability so it can act as both
  BLE peripheral and USB-Ethernet device.
- An R36S running ArkOS or JELOS with SSH enabled and Python 3 available.
- Both Mac and R36S signed into the same Tailscale tailnet.

## 1. Bring up the S3 dongle

1. Plug the S3 into your Mac via USB-C.
2. Within ~5 seconds, `ifconfig` on the Mac should show a new interface
   (e.g. `en7`) with `inet 192.168.0.2 netmask 0xffffff00`. That's the USB-CDC-ECM
   side of the dongle.
3. `ping -c 2 192.168.0.1` should succeed in ~1ms.
4. `nc -z 192.168.0.1 8767 && echo open` should print `open`.
5. Pair the Mac with the S3 over BLE: System Settings → Bluetooth → wait for
   `Claude_R` to appear → Connect. Pairing should complete silently — there's
   no PIN prompt. (If pairing hangs, forget the device, reboot the S3, and
   re-pair. A full Mac reboot fixes the cache occasionally.)

> ⚠️ **First-time gotcha:** macOS Sequoia and later can hold the BLE cache stale
> for hours. If the snapshot pipeline doesn't come up after a successful TCP
> handshake, the symptom is the buddy showing "sleep" indefinitely. A `pkill -9
> bluetoothd` + 10s wait + re-pair usually unsticks it.

## 2. Install Mac-side services

Two launchd agents: one proxies the S3's TCP over Tailscale, one types
keystrokes into Claude desktop.

```bash
cd ~/claude-buddy-r36s

# Edit the plist templates to replace <YOUR_HOME_DIR> with your real $HOME path.
# launchd does NOT expand $HOME or ~. Use absolute paths.
sed -i '' "s|<YOUR_HOME_DIR>|$HOME|g" mac/launchagents/*.plist

# Install and start.
cp mac/launchagents/*.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.example.buddyrelay.plist
launchctl load ~/Library/LaunchAgents/com.example.mactyper.plist

# Verify they're running.
launchctl list | grep example
ps aux | grep -E "buddy_relay|mac_typer" | grep -v grep
```

You should see both agents listed (PID > 0, status 0) and both Python
processes running.

### Grant Accessibility permission

This is the **#1 source of "ERR keystroke failed (1002)"** errors.

1. Open **System Settings → Privacy & Security → Accessibility**.
2. Click **+** and add:
   - `/usr/bin/python3`
   - `/usr/bin/osascript`
3. Toggle both ON.

Granting Terminal alone is not enough — launchd spawns Python in its own
context which doesn't inherit Terminal's grant.

Test:
```bash
echo '{"text":"hello","newline":false}' | nc -q1 localhost 8868
# Should print {"ok":true,"err":""}
# AND "hello" should appear in your active Claude desktop chat box.
```

## 3. Confirm the relay

```bash
tail -f /tmp/buddy_relay.log
```

When the R36S buddy connects you'll see:
```
[hh:mm:ss] accept from 100.x.y.z:port
[hh:mm:ss] session: ... opening link to S3 192.168.0.1:8767
[hh:mm:ss] session: S3 link up
```

If you see `session: failed to connect S3: timed out`, the S3 isn't reachable
over USB-Ethernet. Check `ifconfig` for the `192.168.0.x` interface.

## 4. Install R36S side

SSH into the R36S (`ssh ark@<r36s-ip>`):

```bash
# On your Mac:
scp r36s/Claude\ Buddy*.sh           ark@<r36s-ip>:/roms/ports/
ssh ark@<r36s-ip> 'mkdir -p "/roms/ports/Claude Buddy"'
scp r36s/ports/*                     ark@<r36s-ip>:/roms/ports/Claude\ Buddy/
ssh ark@<r36s-ip> 'chmod +x /roms/ports/Claude\ Buddy*.sh'
```

Edit `Claude Buddy Remote.sh` directly on the R36S (or on your Mac before
copying) and set:

```bash
export BUDDY_S3_HOST=100.x.y.z         # Your Mac's Tailscale IP
export BUDDY_TYPER_HOST=100.x.y.z      # Same Mac
```

Find your Mac's Tailscale IP with `tailscale ip -4`.

Refresh EmulationStation gamelist (usually Start → Quit → Restart ES, or
just reboot the R36S). The two new ports appear in the Ports menu:

- **Claude Buddy Pixel** — uses S3 plugged directly into the R36S
- **Claude Buddy Remote** — connects via Tailscale to the Mac relay

## 5. First launch

1. Make sure Claude desktop is running on the Mac.
2. On the R36S, open Ports → Claude Buddy Remote.
3. The screen blanks for ~2s while ES detaches, then the sci-fi HUD appears.
4. Within 5 seconds the creature should appear in coral against a Slate Dark
   background. If it says "sleep" indefinitely, see Troubleshooting.
5. Ask Claude something on the Mac that requires approval — or just call
   anything that pops the "waiting for your input" UI. The buddy should
   beep and the creature should snap to attention.
6. Press **A** to approve. The pending prompt should clear; the creature
   relaxes.

Press **Y** to enter Quick Reply mode. D-pad up/down to select, A to send.

## Troubleshooting

### Buddy shows "sleep" forever

The buddy enters sleep when no snapshot has arrived for 30 seconds. Check, in
order:

1. **Tailscale up on both ends?** `tailscale status` on both — they should see
   each other.
2. **Relay reachable?** From the R36S: `nc -z <mac-tailscale-ip> 8867 && echo open`
3. **S3 reachable from Mac?** `ifconfig | grep 192.168.0`. If no result, the S3
   isn't enumerating as USB-Ethernet. Unplug, wait 5s, replug. Different USB
   port if needed.
4. **Relay forwarding?** Tail `/tmp/buddy_relay.log` on the Mac while the
   buddy tries to connect. You should see `S3 link up`. If you see
   `failed to connect S3: timed out`, step 3 didn't take.

A built-in resilience: any successful Quick Reply ACK also counts as a
heartbeat, so as long as you're interacting with the buddy it stays awake
even if the snapshot pipeline glitches.

### ERR keystroke failed (1002)

Accessibility permission missing. Re-read Section 2 — both `python3` AND
`osascript` need to be enabled.

### Buddy launches but no creature, just black

Framebuffer permission. Check that `/dev/fb0` is `666` (the launcher script
chmod's it, but if you're invoking the Python script directly you need to
do it yourself).

### Log getting huge

The buddy auto-rotates at 256 KB → `claude_buddy.log.1` with one prior
generation kept. The relay log on the Mac (`/tmp/buddy_relay.log`) doesn't
rotate — wipe it manually if it gets unruly.

## Optional: customize the look

- `claude_buddy_pixel.py:62` onwards — the Anthropic color palette. Swap
  hex values to retheme.
- `CREATURE_GRID` (line ~457) — change the creature shape. Each char in the
  string grid is one "pixel"; `#` = body, `x` = eye socket.
- `PX` — pixel scale. Bigger = chunkier creature.
- `quick_replies.txt` — your canned answers, one per line, max ~16 lines for
  comfortable navigation.

## Optional: convert /tmp/buddy_relay.log to a real path

The default plist points stdout/stderr at `<YOUR_HOME_DIR>/claude-buddy-r36s/mac/buddy_relay.std{out,err}`.
The script's own internal log goes to `/tmp/buddy_relay.log` (see
`buddy_relay.py`); if you want that persistent, edit the `LOG_PATH` in the
script.
