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

has_tty() { (: </dev/tty) 2>/dev/null; }

# confirm <question>: yes, or the script ends. -y answers for it.
confirm() {
    local answer
    [ "$YES" = 1 ] && return 0
    if ! has_tty; then
        echo "No terminal to ask on: pass -y to reboot without asking." >&2
        exit 1
    fi
    read -r -p "$1 [y/N] " answer </dev/tty
    case "$answer" in
    y | Y | yes | YES | Yes) return 0 ;;
    esac
    echo "Cancelled."
    exit 1
}

# menu <item>...: an arrow-key list on the terminal (drawn on stderr, read
# from /dev/tty, so it works inside $(...)); prints the index picked, or
# fails when cancelled.
menu() {
    local n=$# sel=0 i key rest item
    trap 'printf "\033[?25h" >&2' EXIT
    trap 'printf "\033[?25h" >&2; exit 130' INT
    printf '\033[?25l' >&2 # hide the cursor while the list is up
    while true; do
        i=0
        for item in "$@"; do
            if [ "$i" -eq "$sel" ]; then
                printf '\033[2K\033[7m > %s \033[0m\n' "$item" >&2
            else
                printf '\033[2K   %s\n' "$item" >&2
            fi
            i=$((i + 1))
        done
        printf '\033[2K\033[2m   Up/Down to choose, Enter to pick, q to cancel\033[0m\n' >&2
        IFS= read -rsn1 key </dev/tty || key=q
        case "$key" in
        $'\033')
            # An arrow is ESC [ A (or ESC O A); ESC alone cancels.
            IFS= read -rsn2 -t 1 rest </dev/tty || rest=""
            case "$rest" in
            "[A" | "OA") sel=$(((sel - 1 + n) % n)) ;;
            "[B" | "OB") sel=$(((sel + 1) % n)) ;;
            "") return 1 ;;
            esac
            ;;
        k) sel=$(((sel - 1 + n) % n)) ;;
        j) sel=$(((sel + 1) % n)) ;;
        "") break ;; # Enter
        q | Q) return 1 ;;
        esac
        printf '\033[%dA' $((n + 1)) >&2 # back up over the list to redraw it
    done
    printf '\033[?25h' >&2
    echo "$sel"
}

# --- Over the network ------------------------------------------------------

# The status JSON of http://$1/, or nothing if it isn't a pico-hid board.
board_status() {
    local status
    status=$(curl -s --connect-timeout 2 --max-time 4 "http://$1/api/status" 2>/dev/null) || return 1
    [[ "$status" == *'"device": "pico-hid"'* || "$status" == *'"device":"pico-hid"'* ]] || return 1
    echo "$status"
}

json_field() { # json_field <json> <name> -> the raw value
    [[ "$1" =~ \"$2\":\ *\"?([^\",}]*) ]] && echo "${BASH_REMATCH[1]}"
}

duration() { # 4000 -> 1h6m
    local s="${1:-0}"
    if [ "$s" -ge 86400 ]; then
        echo "$((s / 86400))d$((s % 86400 / 3600))h"
    elif [ "$s" -ge 3600 ]; then
        echo "$((s / 3600))h$((s % 3600 / 60))m"
    elif [ "$s" -ge 60 ]; then
        echo "$((s / 60))m"
    else
        echo "${s}s"
    fi
}

# "ip id" lines for every board on the local network: the whole /24, waited
# out to the end.
scan_boards() {
    ./local_board_scan.sh --once 2>/dev/null |
        awk '$1 ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ {print $1, $2}' || true
}

# One line about the board at $1 ($2 its id from the scan), for the list.
describe() {
    local status uptime usb reason
    if ! status=$(board_status "$1"); then
        printf '%-8s %-15s  (older firmware)' "$2" "$1"
        return
    fi
    uptime=$(json_field "$status" uptime)
    usb=$(json_field "$status" usb)
    reason=$(json_field "$status" reset_reason)
    printf '%-8s %-15s  up %-6s usb %-3s %s' "$2" "$1" "$(duration "$uptime")" \
        "$([ "$usb" = true ] && echo yes || echo no)" "${reason:+last reset: $reason}"
}

find_board() {
    local found count ip id pick
    local ips=() items=()
    # By id: its mDNS name answers without a scan.
    if [[ "$TARGET" =~ ^ph-[0-9a-f]{4}$ ]] && board_status "$TARGET.local" >/dev/null; then
        echo "$TARGET.local"
        return
    fi
    # By address or hostname: as it is.
    if [ -n "$TARGET" ] && ! [[ "$TARGET" =~ ^ph-[0-9a-f]{4}$ ]]; then
        echo "$TARGET"
        return
    fi
    echo "Scanning the whole local network for boards..." >&2
    found=$(scan_boards)
    if [ -n "$TARGET" ]; then
        found=$(echo "$found" | awk -v id="$TARGET" '$2 == id')
    fi
    count=$(echo -n "$found" | grep -c . || true)
    if [ "$count" -eq 0 ]; then
        echo "No board${TARGET:+ $TARGET} found on the network." >&2
        exit 1
    fi
    if [ -n "$TARGET" ] && [ "$count" -eq 1 ]; then
        echo "$found" | awk '{print $1}'
        return
    fi
    while read -r ip id; do
        ips+=("$ip")
        items+=("$(describe "$ip" "$id")")
    done <<<"$found"
    if ! has_tty; then
        echo "Found $count boards; name the one to reboot:" >&2
        for ip in "${items[@]}"; do echo "  $ip" >&2; done
        exit 1
    fi
    echo "Found $count board$([ "$count" -gt 1 ] && echo s). Which one to reboot?" >&2
    if ! pick=$(menu "${items[@]}"); then
        echo "Cancelled." >&2
        exit 1
    fi
    echo "${ips[$pick]}"
}

reboot_over_network() {
    local host status id reply code body
    host=$(find_board)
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

    # Down first — the reset drops WiFi at once — then back once it has
    # reconnected, which is a few seconds on a good network.
    for _ in $(seq 1 10); do
        board_status "$host" >/dev/null || break
        sleep 0.5
    done
    echo -n "Waiting for $id to come back"
    for _ in $(seq 1 60); do
        if status=$(board_status "$host"); then
            echo
            echo "$id is back at http://$host/ (up $(json_field "$status" uptime)s," \
                "reset reason: $(json_field "$status" reset_reason))"
            exit 0
        fi
        echo -n "."
        sleep 1
    done
    echo
    echo "$id did not come back within a minute. Its IP may have changed: ./local_board_scan.sh --once" >&2
    exit 1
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
