#!/usr/bin/env bash
# Hard-reset the board: over USB when it is plugged into this machine,
# otherwise over the network (POST /api/reboot). Asks before it resets.
#
#   ./reboot.sh                     USB if plugged in, else scan the network and pick
#   ./reboot.sh --net               scan the network and pick, even if plugged in
#   ./reboot.sh ph-3f9a             that board, by id (ph-3f9a.local, else a scan)
#   ./reboot.sh 192.168.1.50        that board, by address
#   ./reboot.sh /dev/cu.usbmodemX   that serial port
#   ./reboot.sh -y ...              without asking (for scripts)
#
# The scan goes over the whole network, then lists every board it found to
# pick one from with the arrow keys and Enter; q or Esc cancels.
set -euo pipefail

cd "$(dirname "$0")"

PORT=""
TARGET=""
NET=0
YES=0
for arg in "$@"; do
    case "$arg" in
    --net) NET=1 ;;
    -y | --yes) YES=1 ;;
    -h | --help)
        sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
        exit 0
        ;;
    /dev/*) PORT="$arg" ;;
    *) TARGET="$arg" ;;
    esac
done

source ./board_net.sh

reboot_over_network() {
    local host status id reply code body
    host=$(find_board reboot)
    if ! status=$(board_status "$host"); then
        echo "$host does not answer as a pico-hid board." >&2
        exit 1
    fi
    id=$(json_field "$status" id)
    confirm "Reboot $id at http://$host/ ?"
    echo "Rebooting $id over the network..."

    reply=$(curl -s -X POST --max-time 5 -w '\n%{http_code}' "http://$host/api/reboot" 2>/dev/null || true)
    code="${reply##*$'\n'}"
    body="${reply%$'\n'*}"
    if [ "$code" = "404" ]; then
        echo "$id has firmware from before /api/reboot: run ./update.sh with it plugged in first." >&2
        exit 1
    fi
    if [ "$code" != "200" ]; then
        echo "No answer to the reboot request (${code:-no response}${body:+: $body})." >&2
        exit 1
    fi
    echo "Reboot command sent."

    wait_for_reboot "$host" "$id"
    exit $?
}

if [ "$NET" = 1 ] || [ -n "$TARGET" ]; then
    reboot_over_network
fi

# --- Over USB --------------------------------------------------------------

if [ -z "$PORT" ]; then
    PORT=$(ls /dev/cu.usbmodem* 2>/dev/null | head -n1 || true)
fi

if [ -z "$PORT" ]; then
    echo "No board on USB (looked for /dev/cu.usbmodem*): trying the network."
    reboot_over_network
fi

confirm "Reboot the board on $PORT?"

# Stop code.py first — it still owns the console otherwise, and the reboot
# command below wouldn't be read as a command at all.
./stop.sh "$PORT"
sleep 1

ERR=$(mktemp)
trap 'rm -f "$ERR"' EXIT

echo "Rebooting board on $PORT..."

# microcontroller.reset() performs a real hardware reset (same as the
# physical reset button / a power cycle), so boot.py runs again too —
# unlike Ctrl-D, which only soft-reloads code.py.
printf 'import microcontroller; microcontroller.reset()\r\n' 2>"$ERR" >"$PORT"

echo "Reboot command sent."

# The hardware reset drops the USB serial port off the bus while the board
# re-enumerates. Wait out that window before touching the port again —
# attaching screen mid-re-enumeration makes it terminate immediately.
# Both loops fall through on timeout rather than failing: a fast
# re-enumeration can hide the disappearance entirely.
for _ in $(seq 1 20); do # up to ~2s for the port to disappear
    [ ! -e "$PORT" ] && break
    sleep 0.1
done
for _ in $(seq 1 60); do # up to ~15s for it to come back
    [ -e "$PORT" ] && break
    sleep 0.25
done
if [ ! -e "$PORT" ]; then
    echo "$PORT did not reappear after the reset — unplug and replug the board." >&2
    exit 1
fi
sleep 1 # let the OS finish setting up the port before opening it

# A hard reset can leave the board sitting at the REPL instead of
# auto-starting code.py. Nudge it with Ctrl-D — harmless either way: it
# starts code.py if idle, or just soft-reloads it if it's already running.
printf '\x04' 2>/dev/null >"$PORT" || true

rm -f "$ERR"
exec ./screen.sh "$PORT"
