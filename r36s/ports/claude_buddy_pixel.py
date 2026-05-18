#!/usr/bin/env python3
"""Claude Buddy Pixel -- Tamagotchi-style colorful pixel-art version.

Bypasses the Linux console's 16-color limit by rendering full BGRA frames
to /dev/fb0 directly (same recipe as LoT Radio per playbook gotcha #28
about Debian 13's broken SDL fbcon). All drawing is done with PIL's
ImageDraw on a 640x480 canvas, then converted to BGRA bytes and pwrite'd
to the framebuffer.

Reuses the same protocol/state machine as the text-mode claude_buddy.py.
Stop ES before launch so we have exclusive use of the framebuffer +
gamepad event device.

Controls (clone SNES layout per playbook gotcha #10):
   A (BTN_EAST  305)  -> approve pending prompt
   B (BTN_SOUTH 304)  -> deny
   X (BTN_NORTH 307)  -> exit port
   Y (BTN_WEST  308)  -> deny (alt)
"""
from __future__ import annotations

import errno
import json
import math
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time

from PIL import Image, ImageDraw, ImageFont

# --- env / paths -----------------------------------------------------
S3_HOST    = os.environ.get("BUDDY_S3_HOST", "192.168.0.1")
S3_PORT    = int(os.environ.get("BUDDY_S3_PORT", "8767"))
EV_DEV     = os.environ.get("EV_DEV", "/dev/input/event2")
LOG_PATH   = "/roms/ports/claude_buddy.log"

# Mac typer daemon for the Quick Reply mode (osascript-driven text injection)
TYPER_HOST = os.environ.get("BUDDY_TYPER_HOST", "192.168.0.1")  # default = USB-Ethernet to Mac; for remote use set to your Mac's Tailscale IP
TYPER_PORT = int(os.environ.get("BUDDY_TYPER_PORT", "8868"))
QUICK_REPLIES_FILE = "/roms/ports/Claude Buddy/quick_replies.txt"

FB_DEV    = "/dev/fb0"
SCREEN_W  = 640
SCREEN_H  = 480
FRAME_SZ  = SCREEN_W * SCREEN_H * 4   # BGRA, 4 bytes/pixel

# --- buttons (SNES layout on this clone) -----------------------------
EV_KEY    = 1
BTN_SOUTH = 304   # B = deny / back
BTN_EAST  = 305   # A = approve / send
BTN_NORTH = 307   # X = exit
BTN_WEST  = 308   # Y = open Quick Reply
KEY_DPAD_UP    = 544
KEY_DPAD_DOWN  = 545

# --- palette (sci-fi HUD) -------------------------------------------
# Anthropic brand palette — names kept for diff-friendliness.
# Slate Dark/Medium/Light, Book Cloth, Kraft, Manilla, Cloud, Ivory, Focus, Error.
C_BG       = (25,  25,  25)        # Slate Dark #191919  -- canvas
C_BG_GRID  = (64,  64,  62)        # Slate Light #40403E -- grid / scanlines
C_PANEL    = (38,  38,  37)        # Slate Medium #262625 -- panel interior
C_CYAN     = (204, 120, 92)        # Book Cloth #CC785C  -- hero accent (was cyan)
C_CYAN_DIM = (153, 86,  64)        # darker Book Cloth   -- supporting accent
C_CYAN_GLO = (235, 219, 188)       # Manilla #EBDBBC     -- pale highlight
C_MAGENTA  = (97,  170, 242)       # Focus #61AAF2       -- selected / active
C_YELLOW   = (212, 162, 127)       # Kraft #D4A27F       -- alerts / warmth
C_GREEN    = (212, 162, 127)       # Kraft (no green in Anthropic palette)
C_RED      = (191, 77,  67)        # Error #BF4D43       -- critical
C_ORANGE   = (204, 120, 92)        # Book Cloth -- creature body (matches hero)
C_ORANGE_S = (140, 80,  60)        # darker Book Cloth -- creature shadow
C_BLACK    = (0,   0,   0)
C_WHITE    = (250, 250, 247)       # Ivory Light #FAFAF7 -- body text
C_DARK     = (25,  25,  25)        # Slate Dark
C_GREY     = (145, 145, 141)       # Cloud Medium #91918D -- dim text

# Per-state accent (drives badges, alert color, eye glow)
STATE_COLOR = {
    "sleep":     C_CYAN_DIM,
    "idle":      C_CYAN,
    "busy":      C_YELLOW,
    "attention": C_MAGENTA,
    "heart":     C_RED,
    "celebrate": C_YELLOW,
    "dizzy":     C_MAGENTA,
}

# --- shared state -----------------------------------------------------
class S:
    sock           = None
    last_hb        = 0.0
    snapshot       = {}
    state          = "sleep"
    state_until    = 0.0
    last_tokens_bucket = -1
    pending_prompt = None
    last_prompt_at = 0.0
    pending_started = 0.0
    appr           = 0
    deny           = 0
    sleep_total    = 0.0
    sleep_since    = None
    exit_flag      = False
    owner_name     = "Harsha"
    device_name    = "Claude_R36S"
    # Quick Reply mode (Y opens, D-pad navigates, A sends, B exits)
    ui_mode        = "main"     # "main" | "reply"
    replies        = []         # list of canned strings
    reply_idx      = 0          # selected index
    reply_status   = ""         # "sending..." / "sent!" / "ERR..."
    reply_status_until = 0.0

# --- logging ---------------------------------------------------------
# Rotate at 256 KB, keep one prior generation (.1). The buddy logs every
# button press and every reconnect, so unbounded growth on a /roms tmpfs
# would eventually bite. Check size every 50 writes -- cheap.
LOG_MAX_BYTES = 256 * 1024
_log_writes_since_check = 0

try:
    LOG = open(LOG_PATH, "a", buffering=1)
except Exception:
    LOG = open("/tmp/claude_buddy.log", "a", buffering=1)

def _maybe_rotate_log():
    global LOG
    try:
        if LOG.tell() < LOG_MAX_BYTES: return
        path = LOG.name
        LOG.close()
        try: os.replace(path, path + ".1")
        except OSError: pass
        LOG = open(path, "a", buffering=1)
        LOG.write("[%s] log rotated (prev -> %s.1)\n" %
                  (time.strftime("%H:%M:%S"), path)); LOG.flush()
    except Exception:
        # Last resort: re-open in case close+replace left us with a closed fd.
        try: LOG = open(LOG_PATH, "a", buffering=1)
        except Exception: pass

def log(msg):
    global _log_writes_since_check
    LOG.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg)); LOG.flush()
    _log_writes_since_check += 1
    if _log_writes_since_check >= 50:
        _log_writes_since_check = 0
        _maybe_rotate_log()


# --- notification beep ----------------------------------------------
BEEP_WAV = "/roms/ports/Claude Buddy/beep.wav"

def _ensure_beep_wav():
    if os.path.exists(BEEP_WAV): return
    try:
        import wave, struct as st, math
        sr = 22050
        samples = []
        def gen(freq, dur_s):
            n = int(sr * dur_s); fade = max(1, int(sr * 0.005))
            for i in range(n):
                env = 1.0
                if i < fade: env = i / fade
                elif i > n - fade: env = (n - i) / fade
                samples.append(int(20000 * env * math.sin(2 * math.pi * freq * i / sr)))
        gen(800, 0.08); gen(1200, 0.12)
        with wave.open(BEEP_WAV, "wb") as f:
            f.setnchannels(1); f.setsampwidth(2); f.setframerate(sr)
            f.writeframes(b"".join(st.pack("<h", s) for s in samples))
    except Exception as e:
        log("beep wav gen err: %s" % e)

def _play_beep():
    try:
        _ensure_beep_wav()
        if not os.path.exists(BEEP_WAV): return
        subprocess.run(["aplay", "-q", "-D", "plughw:CARD=rockchiprk817co,DEV=0", BEEP_WAV],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2, check=False)
    except Exception as e:
        log("beep err: %s" % e)

def attention_beep():
    threading.Thread(target=_play_beep, daemon=True).start()


# --- network --------------------------------------------------------
def connect_and_loop():
    while not S.exit_flag:
        try:
            log("connecting to %s:%d" % (S3_HOST, S3_PORT))
            s = socket.socket(); s.settimeout(10.0)
            s.connect((S3_HOST, S3_PORT)); s.settimeout(None)
            S.sock = s; log("connected"); recv_loop(s)
        except Exception as e:
            log("conn err: %s" % e)
        finally:
            try:
                if S.sock: S.sock.close()
            except Exception: pass
            S.sock = None
        time.sleep(2.0)


def recv_loop(sock):
    buf = b""
    while not S.exit_flag:
        try: chunk = sock.recv(4096)
        except OSError as e: log("recv err: %s" % e); return
        if not chunk: log("peer closed"); return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1); line = line.strip()
            if not line: continue
            try: obj = json.loads(line.decode("utf-8", "replace"))
            except Exception as e: log("bad JSON: %s" % e); continue
            handle_msg(obj)


def send(obj):
    if S.sock is None: return
    try:
        b = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        S.sock.sendall(b)
    except Exception as e:
        log("send err: %s" % e)


def read_battery():
    bdir = "/sys/class/power_supply/battery"
    try:
        with open(bdir + "/capacity") as f: cap = int(f.read().strip())
        with open(bdir + "/voltage_now") as f: mV = int(f.read().strip()) // 1000
        with open(bdir + "/status") as f: sta = f.read().strip()
        return {"pct": cap, "mV": mV, "mA": 0, "usb": sta in ("Charging", "Full")}
    except Exception:
        return {"pct": 0, "mV": 0, "mA": 0, "usb": False}


def handle_msg(obj):
    if "cmd" in obj:
        cmd = obj["cmd"]
        if cmd == "status":
            send({"ack": "status", "ok": True, "data": {
                "name": S.device_name, "sec": False, "bat": read_battery(),
                "sys": {"up": int(time.monotonic()), "heap": 0},
                "stats": {"appr": S.appr, "deny": S.deny, "vel": 0,
                          "nap": int(S.sleep_total // 60), "lvl": (S.snapshot.get("tokens",0) or 0)//50000},
            }})
        elif cmd in ("name", "owner", "unpair"):
            send({"ack": cmd, "ok": True})    # ack but ignore (locked to Harsha)
        else:
            send({"ack": cmd, "ok": False, "err": "unsupported"})
        return

    if any(k in obj for k in ("total", "running", "msg", "prompt", "tokens")):
        S.snapshot = obj
        S.last_hb  = time.monotonic()
        tk = obj.get("tokens")
        if isinstance(tk, int):
            bucket = tk // 50_000
            if S.last_tokens_bucket != -1 and bucket > S.last_tokens_bucket:
                S.state = "celebrate"
                S.state_until = time.monotonic() + 3.5
            S.last_tokens_bucket = bucket
        prompt = obj.get("prompt")
        if isinstance(prompt, dict) and prompt.get("id"):
            new_id = prompt.get("id")
            if S.pending_prompt is None or S.pending_prompt.get("id") != new_id:
                S.pending_started = time.monotonic()
                attention_beep()
            S.pending_prompt = prompt
            S.last_prompt_at = time.monotonic()
        else:
            S.pending_prompt = None
        return


# --- state derivation ----------------------------------------------
def derive_state():
    now = time.monotonic()
    if S.state in ("heart", "celebrate") and now < S.state_until:
        _track_sleep(False); return
    if now - S.last_hb > 30:
        S.state = "sleep"; _track_sleep(True); return
    if S.pending_prompt is not None:
        S.state = "attention"; _track_sleep(False); return
    S.state = "busy" if (S.snapshot.get("running", 0) or 0) > 0 else "idle"
    _track_sleep(False)


def _track_sleep(in_sleep):
    now = time.monotonic()
    if in_sleep and S.sleep_since is None: S.sleep_since = now
    elif not in_sleep and S.sleep_since is not None:
        S.sleep_total += now - S.sleep_since; S.sleep_since = None


# --- input ---------------------------------------------------------
def input_thread():
    try: fd = os.open(EV_DEV, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e: log("open evdev: %s" % e); return
    fmt  = "qqHHi"; size = struct.calcsize(fmt)
    while not S.exit_flag:
        try:
            r, _, _ = select.select([fd], [], [], 0.1)
            if not r: continue
            buf = os.read(fd, size * 16)
            for i in range(0, len(buf), size):
                chunk = buf[i:i+size]
                if len(chunk) < size: break
                _, _, t, c, v = struct.unpack(fmt, chunk)
                if t != EV_KEY or v != 1: continue
                handle_button(c)
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                log("input err: %s" % e); break
    try: os.close(fd)
    except Exception: pass


def handle_button(code):
    log("btn %d  mode=%s pending=%s" % (code, S.ui_mode, bool(S.pending_prompt)))

    # ---- Quick Reply mode -----------------------------------
    if S.ui_mode == "reply":
        if code == BTN_SOUTH:                 # B -- back to main
            S.ui_mode = "main"; return
        if code == BTN_NORTH:                 # X -- exit port
            S.exit_flag = True; return
        if code == KEY_DPAD_UP:
            if S.replies: S.reply_idx = (S.reply_idx - 1) % len(S.replies)
            return
        if code == KEY_DPAD_DOWN:
            if S.replies: S.reply_idx = (S.reply_idx + 1) % len(S.replies)
            return
        if code == BTN_EAST:                  # A -- send selected
            if S.replies:
                text = S.replies[S.reply_idx]
                threading.Thread(target=send_quick_reply,
                                 args=(text,), daemon=True).start()
            return
        return

    # ---- Main mode --------------------------------------------
    if code == BTN_NORTH:                     # X -- exit
        S.exit_flag = True; return
    if code == BTN_WEST:                      # Y -- open Quick Reply
        if not S.replies:
            S.replies = load_quick_replies()
        S.reply_idx = 0
        S.ui_mode = "reply"; return
    if S.pending_prompt is None: return
    pid = S.pending_prompt.get("id")
    if code == BTN_EAST:                      # A -- approve
        send({"cmd": "permission", "id": pid, "decision": "once"})
        S.appr += 1; S.pending_prompt = None
        if time.monotonic() - S.last_prompt_at <= 5.0:
            S.state = "heart"; S.state_until = time.monotonic() + 3.0
    elif code == BTN_SOUTH:                   # B -- deny
        send({"cmd": "permission", "id": pid, "decision": "deny"})
        S.deny += 1; S.pending_prompt = None


# ---- Quick Reply helpers -------------------------------------
DEFAULT_REPLIES = [
    "continue", "yes", "no", "go ahead", "skip this",
    "looks good", "try again", "explain more",
    "show me the diff", "run git status",
    "nevermind, stop", "what's next?", "commit and push",
]

def load_quick_replies():
    try:
        with open(QUICK_REPLIES_FILE) as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        return lines or list(DEFAULT_REPLIES)
    except Exception:
        return list(DEFAULT_REPLIES)


def send_quick_reply(text):
    """Open one-shot TCP to Mac typer, send text, wait briefly for ack."""
    log("send_quick_reply: %r -> %s:%d" % (text[:40], TYPER_HOST, TYPER_PORT))
    S.reply_status = "sending..."
    S.reply_status_until = time.monotonic() + 5
    try:
        sock = socket.socket(); sock.settimeout(5.0)
        sock.connect((TYPER_HOST, TYPER_PORT))
        sock.sendall((json.dumps({"text": text, "newline": True}) + "\n").encode("utf-8"))
        try:
            data = sock.recv(1024)
            obj = json.loads(data.split(b"\n", 1)[0].decode("utf-8", "replace"))
            ok = obj.get("ok", False); err = obj.get("err") or ""
        except Exception as e:
            ok = False; err = "no ack: %s" % e
        sock.close()
    except Exception as e:
        ok = False; err = str(e)
    if ok:
        S.reply_status = "sent: %s" % text[:32]
        # ACK from mac_typer proves the Mac is reachable -- count as heartbeat
        # so the buddy doesn't slip into "sleep" just because the BLE snapshot
        # pipeline went quiet. Keeps the UI honest: you're interacting => alive.
        S.last_hb = time.monotonic()
    else:
        S.reply_status = "ERR: %s" % err[:48]
    S.reply_status_until = time.monotonic() + 3
    log("send_quick_reply result: ok=%s err=%s" % (ok, err))


# --- drawing helpers (sci-fi HUD) -----------------------------------
def chamfer_poly(x, y, w, h, ch):
    """Return polygon vertices for a chamfered (corner-cut) rectangle."""
    return [
        (x + ch, y),         (x + w - ch, y),
        (x + w, y + ch),     (x + w, y + h - ch),
        (x + w - ch, y + h), (x + ch, y + h),
        (x, y + h - ch),     (x, y + ch),
    ]


def panel(draw, x, y, w, h, ch=10, fill=C_PANEL, outline=C_CYAN, lw=2):
    """Sci-fi chamfered panel."""
    pts = chamfer_poly(x, y, w, h, ch)
    if fill is not None:
        draw.polygon(pts, fill=fill)
    # outline as line segments so we get crisp corners
    for i in range(len(pts)):
        a, b = pts[i], pts[(i + 1) % len(pts)]
        draw.line([a, b], fill=outline, width=lw)


def corner_brackets(draw, x, y, w, h, ch=12, length=18, color=C_CYAN, lw=2):
    """L-shaped brackets at the four corners -- looks like targeting reticle."""
    # top-left
    draw.line([(x + ch, y), (x + ch + length, y)], fill=color, width=lw)
    draw.line([(x, y + ch), (x, y + ch + length)], fill=color, width=lw)
    # top-right
    draw.line([(x + w - ch - length, y), (x + w - ch, y)], fill=color, width=lw)
    draw.line([(x + w, y + ch), (x + w, y + ch + length)], fill=color, width=lw)
    # bottom-right
    draw.line([(x + w - ch - length, y + h), (x + w - ch, y + h)], fill=color, width=lw)
    draw.line([(x + w, y + h - ch - length), (x + w, y + h - ch)], fill=color, width=lw)
    # bottom-left
    draw.line([(x + ch, y + h), (x + ch + length, y + h)], fill=color, width=lw)
    draw.line([(x, y + h - ch - length), (x, y + h - ch)], fill=color, width=lw)


def hex_pattern_bg(draw, x, y, w, h, color=C_BG_GRID, step=12):
    """Subtle dot-grid backdrop -- HUD ambience."""
    for yy in range(y, y + h, step):
        for xx in range(x, x + w, step):
            offset = (step // 2) if (yy // step) % 2 else 0
            px = xx + offset
            if y <= yy < y + h and x <= px < x + w:
                draw.point((px, yy), fill=color)


def bar(draw, x, y, w, h, filled_n, total_n, color_on, color_off=C_GREY, gap=2):
    """Segmented bar gauge."""
    seg_w = (w - gap * (total_n - 1)) // total_n
    for i in range(total_n):
        sx = x + i * (seg_w + gap)
        c = color_on if i < filled_n else color_off
        draw.rectangle([sx, y, sx + seg_w, y + h], fill=c)


def tick_marks(draw, x, y, count, spacing=4, h=4, color=C_CYAN_DIM):
    for i in range(count):
        draw.line([(x + i * spacing, y), (x + i * spacing, y + h)],
                  fill=color, width=1)


# --- the blocky pixel creature -------------------------------------
# Inspired by the reference: stubby orange critter, square eyes that
# carry the entire expression. Drawn from a tiny grid + scaled up.
#
# Pixel grid for the body. Each cell is `PX` framebuffer pixels.
# '#'=body  '.'=transparent  'x'=eye slot (drawn separately by state)
#
# Reference: square box body, two square eyes in upper portion, two
# square hands sticking out the sides at mid-height, four rectangular
# legs at the bottom.
#
# col:    0 1 2 3 4 5 6 7 8 9 10 11 12
CREATURE_GRID = [
    "..#########..",   # row 0 - top of body
    "..#########..",   # row 1
    "..#xx###xx#..",   # row 2 - eyes (cols 3-4 and 8-9)
    "..#xx###xx#..",   # row 3
    "..#########..",   # row 4
    "#############",   # row 5 - HANDS stick out full width
    "#############",   # row 6 - hands
    "..#########..",   # row 7 - body resumes
    "..#########..",   # row 8
    "...#.#.#.#...",   # row 9 - 4 leg stumps at cols 3,5,7,9
    "...#.#.#.#...",   # row 10
]
PX = 14  # pixel scale -> creature ~182x154 (commands attention)

def draw_creature(draw, cx, cy, state, t):
    rows = len(CREATURE_GRID); cols = len(CREATURE_GRID[0])
    grid_w = cols * PX; grid_h = rows * PX
    x0 = cx - grid_w // 2; y0 = cy - grid_h // 2

    # Subtle vertical bob -- gives the otherwise-static sprite a pulse.
    if   state == "sleep":     bob = int(math.sin(t * 1.2) * 1)
    elif state == "busy":      bob = int(math.sin(t * 7) * 3)
    elif state == "heart":     bob = int(math.sin(t * 3) * 3)
    elif state == "celebrate": bob = int(math.sin(t * 4) * 4)
    elif state == "dizzy":     bob = int(math.sin(t * 9) * 4)
    elif state == "attention": bob = int(math.sin(t * 6) * 2)
    else:                      bob = int(math.sin(t * 2) * 1)
    y0 += bob

    # Color (sleep desaturated, attention reddish)
    body_color = C_ORANGE
    if state == "sleep":     body_color = (190, 130, 120)
    elif state == "attention": body_color = (245, 130, 100)
    elif state == "heart":   body_color = (255, 130, 130)

    # Paint each cell as a solid square (no anti-aliasing -> looks pixel).
    eye_cells = []  # collect eye positions so we can decorate after
    for ry, row in enumerate(CREATURE_GRID):
        for cx_i, ch in enumerate(row):
            px = x0 + cx_i * PX
            py = y0 + ry * PX
            if ch == "#":
                draw.rectangle([px, py, px + PX - 1, py + PX - 1], fill=body_color)
            elif ch == "x":
                # leave gap (eye socket) -- record for eye drawing.
                eye_cells.append((px, py))

    # Group eye_cells into LEFT + RIGHT eye boxes by midpoint.
    if eye_cells:
        mid_x = (min(c[0] for c in eye_cells) + max(c[0] for c in eye_cells)) / 2
        left  = [c for c in eye_cells if c[0] <  mid_x]
        right = [c for c in eye_cells if c[0] >= mid_x]
        for group in (left, right):
            if not group: continue
            xs = [c[0] for c in group]; ys = [c[1] for c in group]
            ex0 = min(xs); ey0 = min(ys)
            ew  = max(xs) - ex0 + PX
            eh  = max(ys) - ey0 + PX
            draw_eye(draw, ex0, ey0, ew, eh, state, t)

    # State accents (above the creature)
    if state == "attention":
        # Big exclamation mark in cyan
        ex_x = cx - 4
        draw.rectangle([ex_x, y0 - 26, ex_x + 8, y0 - 10], fill=C_MAGENTA)
        draw.rectangle([ex_x, y0 - 6,  ex_x + 8, y0 - 2],  fill=C_MAGENTA)
    elif state == "sleep":
        for i, ch in enumerate(["z", "Z", "z"]):
            draw.text((cx + 40 + i * 8, y0 - 22 - i * 8), ch, fill=C_CYAN_DIM)
    elif state == "celebrate":
        # sparkles around the creature
        for i in range(6):
            ang = i * (math.pi * 2 / 6) + t
            sx = cx + int(math.cos(ang) * 55)
            sy = cy + int(math.sin(ang) * 35)
            draw.rectangle([sx-2, sy-2, sx+2, sy+2], fill=C_YELLOW)
    elif state == "heart":
        # plus-symbols floating up (geometric "hearts")
        for i in range(3):
            hx = cx - 40 + i * 40
            hy = y0 - 18 + int(math.sin(t * 4 + i) * 3)
            draw.rectangle([hx-1, hy-5, hx+1, hy+5], fill=C_RED)
            draw.rectangle([hx-5, hy-1, hx+5, hy+1], fill=C_RED)


def draw_eye(draw, x, y, w, h, state, t):
    """Render one square eye in the (x,y,w,h) socket area.

    The whole expressive range of the creature comes from these two
    eye boxes. Each variant draws a small pixel-art glyph inside the
    socket.
    """
    # Slight inset so the eye is a touch smaller than the socket.
    inset = 1
    bx, by = x + inset, y + inset
    bw, bh = w - inset * 2, h - inset * 2

    # blink decision for "neutral" states
    blink = state in ("idle", "busy") and int(t * 2) % 16 == 0

    if state == "sleep" or blink:
        # closed: thin horizontal slit centered
        mid_y = by + bh // 2
        draw.rectangle([bx + 2, mid_y - 1, bx + bw - 2, mid_y + 1], fill=C_BLACK)
        return

    if state == "dizzy":
        # X eyes
        draw.line([(bx + 2, by + 2), (bx + bw - 2, by + bh - 2)], fill=C_BLACK, width=2)
        draw.line([(bx + 2, by + bh - 2), (bx + bw - 2, by + 2)], fill=C_BLACK, width=2)
        return

    if state == "attention":
        # Wide alert eyes: full square outlined in magenta with bright dot
        draw.rectangle([bx, by, bx + bw, by + bh], fill=C_BLACK)
        draw.rectangle([bx, by, bx + bw, by + bh], outline=C_MAGENTA, width=2)
        # tiny pulsing pupil
        pulse = (int(t * 4) % 2)
        s = 2 if pulse else 3
        draw.rectangle([bx + bw//2 - s, by + bh//2 - s,
                        bx + bw//2 + s, by + bh//2 + s], fill=C_MAGENTA)
        return

    if state == "heart":
        # Plus-sign eyes (heart-equivalent in pixel)
        cxx = bx + bw // 2; cyy = by + bh // 2
        draw.rectangle([cxx - 1, by + 1, cxx + 1, by + bh - 1], fill=C_RED)
        draw.rectangle([bx + 1, cyy - 1, bx + bw - 1, cyy + 1], fill=C_RED)
        return

    if state == "celebrate":
        # Star (asterisk-style) eyes
        cxx = bx + bw // 2; cyy = by + bh // 2
        for dx, dy in [(0,-3),(0,3),(-3,0),(3,0),(-2,-2),(2,2),(-2,2),(2,-2)]:
            draw.rectangle([cxx + dx, cyy + dy, cxx + dx + 1, cyy + dy + 1], fill=C_YELLOW)
        return

    if state == "busy":
        # Vertical pupil (focused). Eye whole filled black with a cyan slit
        draw.rectangle([bx, by, bx + bw, by + bh], fill=C_BLACK)
        draw.rectangle([bx + bw//2 - 1, by + 2, bx + bw//2 + 1, by + bh - 2], fill=C_CYAN)
        return

    # default (idle): solid black square pupil
    draw.rectangle([bx, by, bx + bw, by + bh], fill=C_BLACK)


# --- top bar (sci-fi HUD header) ----------------------------------
def draw_topbar(draw, t):
    # Header strip with chamfered cut on the right end -- looks like a panel tab
    pts = [(0, 0), (SCREEN_W - 24, 0), (SCREEN_W, 24),
           (SCREEN_W, 40), (0, 40)]
    draw.polygon(pts, fill=C_PANEL)
    # bottom rule
    draw.line([(0, 40), (SCREEN_W, 40)], fill=C_CYAN, width=2)
    # left accent block
    draw.rectangle([0, 0, 14, 40], fill=C_CYAN)
    draw.rectangle([18, 6, 22, 34], fill=C_CYAN_DIM)
    # title text
    title = "%s/CLAUDE_R36S" % S.owner_name.upper()
    draw.text((34, 14), title, fill=C_CYAN_GLO)
    # ticking time marker pulse
    if int(t * 2) % 2 == 0:
        draw.rectangle([220, 17, 228, 25], fill=C_CYAN)

    # State badge on the right (chamfered)
    sl = "::%s" % S.state.upper()
    sc = STATE_COLOR.get(S.state, C_CYAN)
    bb = draw.textbbox((0, 0), sl)
    bw = bb[2] - bb[0]
    panel(draw, SCREEN_W - bw - 30, 6, bw + 22, 28, ch=6,
          fill=C_DARK, outline=sc, lw=2)
    draw.text((SCREEN_W - bw - 18, 14), sl, fill=sc)


# --- sidebar (sci-fi data panel) --------------------------------
def draw_sidebar(draw):
    # Panel area: right half of the screen, below header.
    px, py, pw, ph = 320, 56, 308, 350
    panel(draw, px, py, pw, ph, ch=10, fill=C_DARK, outline=C_CYAN_DIM, lw=2)
    corner_brackets(draw, px, py, pw, ph, ch=10, length=14, color=C_CYAN, lw=2)

    # Panel title bar
    draw.rectangle([px + 8, py + 8, px + pw - 16, py + 24], fill=C_PANEL)
    draw.text((px + 14, py + 12), "STATS / TELEMETRY", fill=C_CYAN)
    draw.line([(px + 8, py + 30), (px + pw - 8, py + 30)], fill=C_CYAN_DIM, width=1)

    # Stat values
    mood = max(0, min(4, 4 + S.appr // 5 - S.deny // 2 - (S.appr + S.deny) // 8))
    fed  = max(0, min(10, S.appr - S.deny // 2))
    energy = {"sleep":6, "idle":5, "heart":5, "busy":2,
              "attention":3, "celebrate":4, "dizzy":1}.get(S.state, 4)
    tokens       = S.snapshot.get("tokens", 0) or 0
    tokens_today = S.snapshot.get("tokens_today", 0) or 0
    lvl     = tokens // 50_000
    running = S.snapshot.get("running", 0) or 0

    y = py + 44
    # Bar gauges
    def gauge(label, filled, total, color_on):
        nonlocal y
        draw.text((px + 14, y), label.upper().ljust(7), fill=C_CYAN_DIM)
        bar(draw, px + 90, y + 2, pw - 100, 12, filled, total, color_on, C_GREY)
        draw.text((px + pw - 36, y), "%d/%d" % (filled, total), fill=C_CYAN_GLO)
        y += 22

    gauge("MOOD",   mood, 4,    C_RED)
    gauge("FED",    fed, 10,    C_GREEN)
    gauge("ENERGY", energy, 6,  C_YELLOW)

    # divider
    y += 6
    draw.line([(px + 8, y), (px + pw - 8, y)], fill=C_CYAN_DIM, width=1)
    y += 8

    # Level + running badges
    panel(draw, px + 14, y, 70, 24, ch=4, fill=C_PANEL, outline=C_CYAN, lw=1)
    draw.text((px + 24, y + 8), "LVL_%02d" % lvl, fill=C_CYAN_GLO)
    if running > 0:
        panel(draw, px + 92, y, 90, 24, ch=4, fill=C_PANEL, outline=C_YELLOW, lw=1)
        draw.text((px + 100, y + 8), "RUN x %d" % running, fill=C_YELLOW)
    y += 36

    # Counters as data rows
    def row(label, val, color=C_CYAN_GLO):
        nonlocal y
        draw.text((px + 14, y), "> " + label.upper(), fill=C_CYAN_DIM)
        s = str(val)
        bb = draw.textbbox((0, 0), s)
        sw = bb[2] - bb[0]
        draw.text((px + pw - sw - 14, y), s, fill=color)
        # dot-leader between
        dots_x0 = px + 14 + len("> " + label.upper()) * 6 + 6
        dots_x1 = px + pw - sw - 18
        if dots_x1 > dots_x0:
            for dx in range(dots_x0, dots_x1, 4):
                draw.point((dx, y + 8), fill=C_CYAN_DIM)
        y += 16

    row("APPR",   S.appr,                   C_GREEN)
    row("DENY",   S.deny,                   C_MAGENTA if S.deny else C_CYAN_GLO)
    row("TOK",    _fmt_tokens(tokens))
    row("TODAY",  _fmt_tokens(tokens_today))

    # tick decoration at panel bottom-right
    tick_marks(draw, px + pw - 60, py + ph - 12, 12, spacing=4, h=4, color=C_CYAN_DIM)


def _fmt_tokens(n):
    if not isinstance(n, int): return "0"
    if n >= 1_000_000: return "%.1fM" % (n / 1_000_000)
    if n >= 1_000:     return "%.1fK" % (n / 1_000)
    return str(n)


# --- bottom bar (sci-fi command rail) ----------------------------
def draw_bottom(draw):
    y0 = SCREEN_H - 48
    if S.pending_prompt is not None:
        # Magenta alert banner with chamfered cut
        pts = [(0, y0), (24, y0 - 8), (SCREEN_W - 24, y0 - 8),
               (SCREEN_W, y0), (SCREEN_W, SCREEN_H), (0, SCREEN_H)]
        draw.polygon(pts, fill=C_DARK)
        draw.line([(24, y0 - 8), (SCREEN_W - 24, y0 - 8)], fill=C_MAGENTA, width=2)
        tool = S.pending_prompt.get("tool", "?")
        hint = S.pending_prompt.get("hint", "") or ""
        # Pulsing alert tag
        pulse = (int(time.monotonic() * 3) % 2 == 0)
        tag_c = C_MAGENTA if pulse else C_RED
        draw.rectangle([8, y0 + 4, 90, y0 + 18], fill=tag_c)
        draw.text((14, y0 + 6), "ALERT", fill=C_BLACK)
        draw.text((100, y0 + 6), ">> %s" % tool.upper(), fill=C_MAGENTA)
        draw.text((10, y0 + 22), hint[:64], fill=C_CYAN_GLO)
        # countdown
        elapsed = int(time.monotonic() - S.pending_started)
        rem = max(0, 120 - elapsed)
        draw.text((SCREEN_W - 60, y0 + 6), "%ds" % rem, fill=C_MAGENTA)
        # button chips (small, cyan-bordered)
        panel(draw, SCREEN_W - 240, y0 + 22, 70, 22, ch=4, fill=C_DARK, outline=C_GREEN, lw=1)
        draw.text((SCREEN_W - 232, y0 + 28), "A:ALLOW", fill=C_GREEN)
        panel(draw, SCREEN_W - 160, y0 + 22, 60, 22, ch=4, fill=C_DARK, outline=C_RED, lw=1)
        draw.text((SCREEN_W - 152, y0 + 28), "B:DENY", fill=C_RED)
    else:
        draw.rectangle([0, y0, SCREEN_W, SCREEN_H], fill=C_DARK)
        draw.line([(0, y0), (SCREEN_W, y0)], fill=C_CYAN_DIM, width=1)
        if S.ui_mode == "reply":
            items = [("A", "SEND",  C_GREEN),
                     ("B", "BACK",  C_CYAN),
                     ("X", "EXIT",  C_MAGENTA)]
        else:
            items = [("A", "APPROVE", C_GREEN),
                     ("B", "DENY",    C_RED),
                     ("Y", "REPLY",   C_CYAN),
                     ("X", "EXIT",    C_YELLOW)]
        xx = 14
        draw.text((xx, y0 + 18), ">", fill=C_CYAN_GLO)
        xx += 14
        for key, lbl, c in items:
            # bracket + key in color
            draw.text((xx, y0 + 18), "[%s]" % key, fill=c)
            xx += 28
            draw.text((xx, y0 + 18), lbl, fill=C_CYAN_GLO)
            xx += len(lbl) * 7 + 24


# --- background (sci-fi HUD ambience) --------------------------
def draw_background(draw):
    draw.rectangle([0, 0, SCREEN_W, SCREEN_H], fill=C_BG)
    # subtle dot grid
    for yy in range(40, SCREEN_H - 50, 8):
        for xx in range(0, SCREEN_W, 8):
            offset = 4 if (yy // 8) % 2 else 0
            draw.point((xx + offset, yy), fill=C_BG_GRID)
    # vertical accent rules
    draw.line([(310, 50), (310, SCREEN_H - 52)], fill=C_BG_GRID, width=1)
    # left-side telemetry tick marks
    for ty in range(60, SCREEN_H - 60, 18):
        draw.line([(2, ty), (8, ty)], fill=C_CYAN_DIM, width=1)


def draw_creature_panel(draw, t):
    """Bordered display zone for the creature -- left side of the screen."""
    px, py, pw, ph = 12, 56, 296, 350
    panel(draw, px, py, pw, ph, ch=10, fill=C_DARK, outline=C_CYAN_DIM, lw=2)
    corner_brackets(draw, px, py, pw, ph, ch=10, length=14, color=C_CYAN, lw=2)
    # mini header
    draw.rectangle([px + 8, py + 8, px + pw - 16, py + 24], fill=C_PANEL)
    draw.text((px + 14, py + 12), "UNIT_01 / CLAUDE", fill=C_CYAN)
    draw.line([(px + 8, py + 30), (px + pw - 8, py + 30)], fill=C_CYAN_DIM, width=1)
    # creature in the middle of the panel
    draw_creature(draw, px + pw // 2, py + ph // 2 + 8, S.state, t)
    # state label below the creature
    sl = ":: %s ::" % S.state.upper()
    bb = draw.textbbox((0, 0), sl)
    tw = bb[2] - bb[0]
    draw.text((px + (pw - tw) // 2, py + ph - 36),
              sl, fill=STATE_COLOR.get(S.state, C_CYAN))
    # uptime-style mini stat at panel bottom
    up = int(time.monotonic())
    draw.text((px + 14, py + ph - 18), "UP %02d:%02d:%02d" % (up//3600, (up//60)%60, up%60),
              fill=C_CYAN_DIM)


# --- frame composition ----------------------------------------
def render_frame(t):
    img = Image.new('RGB', (SCREEN_W, SCREEN_H), C_BG)
    draw = ImageDraw.Draw(img)
    draw_background(draw)
    draw_topbar(draw, t)

    if S.ui_mode == "reply":
        draw_quick_reply(draw, t)
    else:
        draw_creature_panel(draw, t)
        draw_sidebar(draw)

    draw_bottom(draw)
    return img.tobytes("raw", "BGRX")    # 4 bytes/pixel, BGRX order


def draw_quick_reply(draw, t):
    """Sci-fi canned-response selector."""
    # Outer panel
    px, py, pw, ph = 12, 56, SCREEN_W - 24, 350
    panel(draw, px, py, pw, ph, ch=10, fill=C_DARK, outline=C_CYAN_DIM, lw=2)
    corner_brackets(draw, px, py, pw, ph, ch=10, length=14, color=C_CYAN, lw=2)
    # title bar
    draw.rectangle([px + 8, py + 8, px + pw - 16, py + 24], fill=C_PANEL)
    draw.text((px + 14, py + 12), "QUICK_REPLY / INJECT", fill=C_CYAN)
    draw.text((px + pw - 220, py + 12), "TARGET: CLAUDE_DESKTOP", fill=C_CYAN_DIM)
    draw.line([(px + 8, py + 30), (px + pw - 8, py + 30)], fill=C_CYAN_DIM, width=1)

    if not S.replies:
        draw.text((px + 16, py + 44), "(no replies loaded)", fill=C_GREY)
        return

    # Status banner
    now = time.monotonic()
    sy = py + 40
    if S.reply_status and now < S.reply_status_until:
        is_err = S.reply_status.startswith("ERR")
        c = C_MAGENTA if is_err else C_GREEN
        panel(draw, px + 14, sy, pw - 28, 24, ch=4, fill=C_DARK, outline=c, lw=2)
        draw.text((px + 22, sy + 8), S.reply_status[:60], fill=c)
        sy += 30
    else:
        sy += 6

    # List
    row_h = 22
    visible = 11
    n = len(S.replies)
    if S.reply_idx < 0: S.reply_idx = 0
    if S.reply_idx >= n: S.reply_idx = n - 1
    scroll = max(0, S.reply_idx - visible // 2)
    scroll = min(scroll, max(0, n - visible))

    for i in range(visible):
        idx = scroll + i
        if idx >= n: break
        ry = sy + i * row_h
        text = S.replies[idx]
        if idx == S.reply_idx:
            # selected row: chamfered cyan-on-dark
            panel(draw, px + 14, ry - 1, pw - 28, row_h - 2, ch=3,
                  fill=C_CYAN_DIM, outline=C_CYAN, lw=1)
            draw.text((px + 24, ry + 4), "> " + text.upper(), fill=C_BG)
        else:
            draw.text((px + 24, ry + 4), "  " + text.upper(), fill=C_CYAN_GLO)

    # Scroll indicator on the right
    if n > visible:
        track_x = px + pw - 10
        track_y0 = sy + 4
        track_y1 = sy + visible * row_h - 4
        draw.line([(track_x, track_y0), (track_x, track_y1)], fill=C_CYAN_DIM, width=1)
        # thumb
        thumb_h = max(8, int((visible / n) * (track_y1 - track_y0)))
        thumb_y = int(track_y0 + (scroll / n) * (track_y1 - track_y0))
        draw.rectangle([track_x - 2, thumb_y, track_x + 2, thumb_y + thumb_h], fill=C_CYAN)


# --- main loop --------------------------------------------------
def setup_framebuffer():
    """Stop ES, take over /dev/fb0, return an open fd."""
    subprocess.run(["sudo", "systemctl", "stop", "emulationstation"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)
    subprocess.run(["sudo", "chmod", "666", "/dev/fb0", "/dev/tty1"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["sudo", "chvt", "2"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        return os.open(FB_DEV, os.O_WRONLY)
    except Exception as e:
        log("fb open err: %s" % e); return -1


def teardown_framebuffer(fd):
    if fd >= 0:
        try: os.close(fd)
        except Exception: pass
    subprocess.run(["sudo", "chvt", "1"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.Popen(["sudo", "systemctl", "start", "emulationstation"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    log("Claude Buddy Pixel starting")
    fb_fd = setup_framebuffer()

    threading.Thread(target=input_thread, daemon=True).start()
    threading.Thread(target=connect_and_loop, daemon=True).start()

    start_t = time.monotonic()
    try:
        while not S.exit_flag:
            t = time.monotonic() - start_t
            derive_state()
            frame_bytes = render_frame(t)
            if fb_fd >= 0:
                try:
                    os.pwrite(fb_fd, frame_bytes, 0)
                except OSError as e:
                    log("pwrite err: %s" % e); break
            time.sleep(0.12)   # ~8 fps
    finally:
        teardown_framebuffer(fb_fd)
        log("exit")


if __name__ == "__main__":
    sys.exit(main())
