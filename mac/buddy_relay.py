#!/usr/bin/env python3
"""Buddy Relay -- bidirectional TCP forwarder so a remote R36S can act as
the Claude Hardware Buddy for the home Mac, over Tailscale.

Topology:
    Home Mac (Claude desktop) -- BLE NUS --> S3 dongle (Claude_R36S)
                                                |
                                                | USB tether (CDC-ECM)
                                                v
                                      Home R36S [THIS SCRIPT]
                                            | listens on 0.0.0.0:8867
                                            |
                                            | <-- Tailscale TCP -->
                                            |
                                       Remote R36S
                                            | Ports -> Claude Buddy
                                            | BUDDY_S3_HOST=<home tailnet ip>
                                            | BUDDY_S3_PORT=8867

Single client design: only one remote can be connected at a time (matches
the S3's own tcp_buddy single-client behavior). New incoming connection
drops any previous session and the previous link to the S3.

Renders a one-screen status TUI on /dev/tty0:
    - listening / one peer connected (with peer IP + bytes shuttled)
    - link to S3 (up / down)
    - press X / B to stop
"""
from __future__ import annotations

import errno
import os
import select
import socket
import struct
import sys
import threading
import time

# --- env / paths --------------------------------------------------------
S3_HOST      = os.environ.get("RELAY_S3_HOST", "192.168.0.1")
S3_PORT      = int(os.environ.get("RELAY_S3_PORT", "8767"))
LISTEN_HOST  = os.environ.get("RELAY_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT  = int(os.environ.get("RELAY_LISTEN_PORT", "8867"))
TTY_PATH     = os.environ.get("CUR_TTY", "/dev/tty0")
EV_DEV       = os.environ.get("EV_DEV", "/dev/input/event2")
LOG_PATH     = "/roms/ports/buddy_relay.log"

# --- evdev codes (SNES layout) -----------------------------------------
EV_KEY    = 1
BTN_SOUTH = 304   # B
BTN_EAST  = 305   # A
BTN_NORTH = 307   # X -- exit
BTN_WEST  = 308   # Y

# --- ANSI ---------------------------------------------------------------
RESET   = "\033[0m"; BOLD = "\033[1m"
FG_RED  = "\033[1;31m"; FG_GRN = "\033[1;32m"; FG_YEL = "\033[1;33m"
FG_CYN  = "\033[1;36m"; FG_WHT = "\033[1;37m"; FG_GREY = "\033[90m"

# --- log ----------------------------------------------------------------
try:
    LOG = open(LOG_PATH, "a", buffering=1)
except Exception:
    LOG = open("/tmp/buddy_relay.log", "a", buffering=1)

def log(msg):
    LOG.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    LOG.flush()


# --- shared state -------------------------------------------------------
class State:
    exit_flag      = False
    s3_up          = False
    peer_addr      = ""
    started        = time.monotonic()
    bytes_remote_to_s3 = 0    # remote -> S3 (Mac side)
    bytes_s3_to_remote = 0    # S3 -> remote
    session_count  = 0
S = State()


# --- input thread -------------------------------------------------------
# Only enabled when RELAY_INPUT=1 in the env. When the relay runs as a
# systemd-run unit (the normal "background daemon" mode) we should NOT read
# /dev/input/event2 because ES is also reading it -- our handler would see
# the user navigating the menus and interpret button presses as "exit".
def input_thread():
    if os.environ.get("RELAY_INPUT") != "1":
        log("input thread disabled (set RELAY_INPUT=1 to enable)")
        return
    try:
        fd = os.open(EV_DEV, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        log("open %s: %s" % (EV_DEV, e)); return
    fmt = "qqHHi"; size = struct.calcsize(fmt)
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
                if c in (BTN_NORTH, BTN_SOUTH):
                    log("X/B pressed -> exit")
                    S.exit_flag = True
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                log("input err: %s" % e); break
    try: os.close(fd)
    except Exception: pass


# --- relay session ------------------------------------------------------
def serve_session(remote_sock, peer):
    """Pipe bytes bidirectionally between a remote client and the S3."""
    S.peer_addr = peer
    S.bytes_remote_to_s3 = 0
    S.bytes_s3_to_remote = 0

    # Open a fresh connection to S3 for this session
    log("session: %s -- opening link to S3 %s:%d" % (peer, S3_HOST, S3_PORT))
    try:
        s3 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s3.settimeout(5.0)
        s3.connect((S3_HOST, S3_PORT))
        s3.settimeout(None)
        s3.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        S.s3_up = True
        log("session: S3 link up")
    except Exception as e:
        log("session: failed to connect S3: %s" % e)
        S.s3_up = False
        try: remote_sock.close()
        except Exception: pass
        return

    remote_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    try:
        while not S.exit_flag and not session_should_exit():
            try:
                r, _, _ = select.select([remote_sock, s3], [], [], 0.2)
            except (ValueError, OSError) as e:
                log("select err (peer dropped?): %s" % e)
                break
            if not r:
                continue
            if remote_sock in r:
                try:
                    data = remote_sock.recv(4096)
                except OSError as e:
                    log("remote recv err: %s" % e); break
                if not data:
                    log("remote closed"); break
                try:
                    s3.sendall(data)
                except OSError as e:
                    log("s3 send err: %s" % e); break
                S.bytes_remote_to_s3 += len(data)
            if s3 in r:
                try:
                    data = s3.recv(4096)
                except OSError as e:
                    log("s3 recv err: %s" % e); break
                if not data:
                    log("S3 closed link"); break
                try:
                    remote_sock.sendall(data)
                except OSError as e:
                    log("remote send err: %s" % e); break
                S.bytes_s3_to_remote += len(data)
    finally:
        try: remote_sock.close()
        except Exception: pass
        try: s3.close()
        except Exception: pass
        S.peer_addr = ""
        S.s3_up = False
        log("session ended")


# --- accept loop --------------------------------------------------------
class CurrentSession:
    sock = None     # type: socket.socket
    thread = None   # type: threading.Thread
    exit = False    # set by accept_loop when kicking out an old session
CS = CurrentSession()


def session_should_exit():
    return CS.exit

def accept_loop():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((LISTEN_HOST, LISTEN_PORT))
        srv.listen(1)
    except Exception as e:
        log("bind err: %s" % e); return
    log("listening on %s:%d" % (LISTEN_HOST, LISTEN_PORT))
    srv.settimeout(0.5)
    while not S.exit_flag:
        try:
            sock, addr = srv.accept()
        except socket.timeout:
            continue
        except Exception as e:
            log("accept err: %s" % e); break

        peer = "%s:%d" % addr
        log("accept from %s" % peer)
        # Drop previous session (single-client). Signal the old thread to
        # bail FIRST so it doesn't crash on a closed-fd select().
        if CS.thread is not None and CS.thread.is_alive():
            CS.exit = True
            CS.thread.join(timeout=1.5)
            if CS.thread.is_alive():
                log("warn: previous session thread didn't exit cleanly")
        if CS.sock is not None:
            try: CS.sock.shutdown(socket.SHUT_RDWR)
            except Exception: pass
            try: CS.sock.close()
            except Exception: pass

        CS.exit = False
        CS.sock = sock
        S.session_count += 1
        CS.thread = threading.Thread(
            target=serve_session, args=(sock, peer), daemon=True)
        CS.thread.start()
    try: srv.close()
    except Exception: pass


# --- TTY status renderer -----------------------------------------------
def _pad(s, w):
    return s + (" " * (w - len(s)) if w > len(s) else "")

def render(tty, t):
    out = ["\033[H"]
    out.append("  %s+======================================================+%s\n" %
               (FG_GREY, RESET))
    out.append("  %s|%s  %sBuddy Relay%s    home->Mac BLE bridge for remote R36S  %s|%s\n" %
               (FG_GREY, RESET, FG_YEL+BOLD, RESET, FG_GREY, RESET))
    out.append("  %s+------------------------------------------------------+%s\n" %
               (FG_GREY, RESET))

    uptime = int(t - S.started)
    h = uptime // 3600; m = (uptime % 3600) // 60; sec = uptime % 60
    upstr = "%dh%02dm%02ds" % (h, m, sec) if h else "%dm%02ds" % (m, sec)

    listen_line = "  listen   %s:%d" % (LISTEN_HOST, LISTEN_PORT)
    s3_line     = "  S3 link  %s:%d   %s%s%s" % (
        S3_HOST, S3_PORT,
        FG_GRN+BOLD if S.s3_up else FG_GREY, "UP" if S.s3_up else "down", RESET)
    peer_line   = "  peer     %s" % (
        S.peer_addr if S.peer_addr else "%s(none)%s" % (FG_GREY, RESET))
    bytes_line  = "  bytes    remote->S3 %d   S3->remote %d" % (
        S.bytes_remote_to_s3, S.bytes_s3_to_remote)
    misc_line   = "  uptime   %s   sessions %d" % (upstr, S.session_count)

    for ln in ("", listen_line, s3_line, peer_line, bytes_line, misc_line, ""):
        out.append("  %s|%s%s%s|%s\n" % (FG_GREY, RESET, _pad(ln, 54), FG_GREY, RESET))

    out.append("  %s+======================================================+%s\n" %
               (FG_GREY, RESET))
    out.append("  %s|%s   %s[X/B]%s exit                                          %s|%s\n" %
               (FG_GREY, RESET, FG_YEL, RESET, FG_GREY, RESET))
    out.append("  %s+======================================================+%s\n" %
               (FG_GREY, RESET))
    try: tty.write("".join(out)); tty.flush()
    except Exception: pass


# --- main ---------------------------------------------------------------
def main():
    try:
        tty = open(TTY_PATH, "w", buffering=1)
        tty.write("\033[?25l\033c"); tty.flush()
    except Exception as e:
        log("tty open %s: %s" % (TTY_PATH, e)); tty = sys.stderr

    threading.Thread(target=input_thread, daemon=True).start()
    threading.Thread(target=accept_loop, daemon=True).start()
    log("Buddy Relay started")

    try:
        while not S.exit_flag:
            render(tty, time.monotonic())
            time.sleep(0.5)
    finally:
        try: tty.write("\033[?25h\033c"); tty.flush()
        except Exception: pass
        log("exit")


if __name__ == "__main__":
    sys.exit(main())
