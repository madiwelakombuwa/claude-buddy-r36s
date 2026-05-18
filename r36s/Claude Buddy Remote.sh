#!/bin/bash
# Claude Buddy Remote.sh -- buddy port for a REMOTE R36S, routed through
# Tailscale to a Mac that hosts buddy_relay.py + mac_typer.py.
#
# Edit these two lines to point at YOUR Mac's Tailscale IP:
export BUDDY_S3_HOST=<YOUR_MAC_TAILSCALE_IP>     # e.g. 100.99.88.77
export BUDDY_S3_PORT=8867                         # buddy_relay listen port

# Quick Reply (typing into Claude desktop) -- same host, different port:
export BUDDY_TYPER_HOST=<YOUR_MAC_TAILSCALE_IP>
export BUDDY_TYPER_PORT=8868

exec "/roms/ports/Claude Buddy Pixel.sh" "$@"
