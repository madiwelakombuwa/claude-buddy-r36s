#!/usr/bin/env python3
"""mac_typer.py -- types text into Claude desktop's chat window.

Listens on TCP 8868 (Tailscale-reachable). Each newline-terminated JSON
message is:
    {"text": "continue", "newline": true}

The script activates Claude.app via osascript and sends keystrokes through
System Events. Requires the calling process (Terminal / Python / launchd
agent) to have Accessibility permission:

    System Settings -> Privacy & Security -> Accessibility -> Terminal ON
                                                            -> Python ON  (whichever)

Single-client design with thread-per-connection; multiple R36S devices
could connect simultaneously (won't hurt anything, just races).
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

LISTEN_HOST = os.environ.get("TYPER_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("TYPER_LISTEN_PORT", "8868"))
LOG_PATH    = os.environ.get("TYPER_LOG", "/tmp/mac_typer.log")

try:
    LOG = open(LOG_PATH, "a", buffering=1)
except Exception:
    LOG = sys.stderr

def log(msg):
    LOG.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    LOG.flush()


def _osa_escape(text):
    """Escape a string for embedding in an AppleScript double-quoted literal."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def type_into_claude(text, newline=True):
    """Activate Claude, type text, optionally press Return. Returns (ok, err)."""
    if not text:
        return True, ""
    # 1. Bring Claude to front
    r1 = subprocess.run(["osascript", "-e", 'tell application "Claude" to activate'],
                        capture_output=True, text=True, timeout=5)
    if r1.returncode != 0:
        return False, "activate failed: " + r1.stderr.strip()
    time.sleep(0.35)

    # 2. Send keystrokes via System Events. Splitting the keystroke from the
    # newline is more reliable than embedding "& return" in a single string.
    esc = _osa_escape(text)
    r2 = subprocess.run(
        ["osascript", "-e",
         'tell application "System Events" to tell process "Claude" to keystroke "%s"' % esc],
        capture_output=True, text=True, timeout=5)
    if r2.returncode != 0:
        return False, "keystroke failed: " + r2.stderr.strip()

    if newline:
        time.sleep(0.15)
        r3 = subprocess.run(
            ["osascript", "-e",
             'tell application "System Events" to key code 36'],   # 36 = Return
            capture_output=True, text=True, timeout=5)
        if r3.returncode != 0:
            return False, "return failed: " + r3.stderr.strip()
    return True, ""


def handle_client(sock, addr):
    peer = "%s:%d" % addr
    log("client %s connected" % peer)
    buf = b""
    try:
        sock.settimeout(60.0)
        while True:
            try:
                chunk = sock.recv(4096)
            except OSError as e:
                log("recv err %s: %s" % (peer, e)); break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line: continue
                try:
                    obj = json.loads(line.decode("utf-8", "replace"))
                except Exception as e:
                    err_resp = {"ok": False, "err": "bad JSON: %s" % e}
                    sock.sendall((json.dumps(err_resp) + "\n").encode())
                    continue
                text    = obj.get("text", "")
                newline = obj.get("newline", True)
                log("type request from %s: %r (newline=%s)" % (peer, text[:60], newline))
                ok, err = type_into_claude(text, newline)
                resp = {"ok": ok, "err": err}
                try:
                    sock.sendall((json.dumps(resp) + "\n").encode())
                except OSError:
                    break
    finally:
        try: sock.close()
        except Exception: pass
        log("client %s disconnected" % peer)


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((LISTEN_HOST, LISTEN_PORT))
        srv.listen(4)
    except Exception as e:
        log("bind err: %s" % e); sys.exit(1)
    log("mac_typer listening on %s:%d" % (LISTEN_HOST, LISTEN_PORT))
    while True:
        sock, addr = srv.accept()
        t = threading.Thread(target=handle_client, args=(sock, addr), daemon=True)
        t.start()


if __name__ == "__main__":
    main()
