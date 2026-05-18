#!/bin/bash
# Claude Buddy Pixel.sh -- framebuffer-based pixel UI for the R36S handheld.
# Stops EmulationStation, takes over /dev/fb0, renders BGRA frames via PIL.
#
# Routing:
#   - Local mode (S3 dongle plugged directly into the R36S via USB-C):
#       BUDDY_S3_HOST defaults to 192.168.0.1 (USB-Ethernet)
#   - Remote mode (connecting via Tailscale to a relay):
#       export BUDDY_S3_HOST=<your-mac-tailscale-ip>
#       export BUDDY_S3_PORT=8867
#       export BUDDY_TYPER_HOST=<your-mac-tailscale-ip>
# The simplest way to set those is via a one-line wrapper -- see
# "Claude Buddy Remote.sh".

set +e

if [ -d "/opt/system/Tools/PortMaster/" ]; then
    controlfolder="/opt/system/Tools/PortMaster"
elif [ -d "/opt/tools/PortMaster/" ]; then
    controlfolder="/opt/tools/PortMaster"
else
    controlfolder="/roms/tools/PortMaster"
fi
[ -f "$controlfolder/control.txt" ] && source "$controlfolder/control.txt"

LOG="/roms/ports/claude_buddy.log"
PORT_DIR="/roms/ports/Claude Buddy"
PY_SCRIPT="$PORT_DIR/claude_buddy_pixel.py"
CUR_TTY=/dev/tty0
EV_DEV=/dev/input/event2

# Defaults assume local S3 dongle via USB-Ethernet. Override via env for remote.
export BUDDY_S3_HOST=${BUDDY_S3_HOST:-192.168.0.1}
export BUDDY_S3_PORT=${BUDDY_S3_PORT:-8767}

# Detach from ES's cgroup so when we stop ES, our own script doesn't die.
if [ -z "$BUDDY_DETACHED" ]; then
    export BUDDY_DETACHED=1
    exec $ESUDO systemd-run --scope --quiet --collect \
        --unit="claudebuddypixel-$$" \
        --setenv=BUDDY_DETACHED=1 \
        --setenv=BUDDY_S3_HOST="$BUDDY_S3_HOST" \
        --setenv=BUDDY_S3_PORT="$BUDDY_S3_PORT" \
        --setenv=BUDDY_TYPER_HOST="$BUDDY_TYPER_HOST" \
        --setenv=BUDDY_TYPER_PORT="$BUDDY_TYPER_PORT" \
        --setenv=CUR_TTY="$CUR_TTY" \
        --setenv=EV_DEV="$EV_DEV" \
        --setenv=TERM=linux \
        --setenv=PATH="$PATH" \
        --setenv=HOME="$HOME" \
        bash "$0" "$@"
fi

exec >>"$LOG" 2>&1
echo
echo "=== $(date) Claude Buddy Pixel starting (detached, pid $$) ==="

$ESUDO chmod 666 $CUR_TTY $EV_DEV /dev/fb0 /dev/tty1 2>/dev/null
export TERM=linux
export CUR_TTY=$CUR_TTY
export EV_DEV=$EV_DEV

command -v python3 >/dev/null || { echo "python3 missing"; sleep 5; exit 1; }
[ -e "$PY_SCRIPT" ] || { echo "$PY_SCRIPT missing"; sleep 5; exit 1; }

python3 "$PY_SCRIPT"
STATUS=$?

printf "\033c" > $CUR_TTY
echo "=== Claude Buddy Pixel exited ($STATUS) ==="
exit $STATUS
