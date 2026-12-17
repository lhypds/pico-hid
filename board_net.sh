# Shared by reboot.sh and update.sh (sourced, not run): finding a board on the
# network, asking before acting on it, and waiting for it to come back after a
# reset. The caller sets YES (1 = don't ask) and TARGET (an id, address or
# hostname, or empty to scan and pick).

has_tty() { (: </dev/tty) 2>/dev/null; }

# confirm <question>: yes, or the script ends. -y answers for it.
confirm() {
    local answer
    [ "$YES" = 1 ] && return 0
    if ! has_tty; then
        echo "No terminal to ask on: pass -y to go ahead without asking." >&2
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

# checklist <item>...: menu's look, with a checkbox on each line: Space
# ticks one, a ticks or clears them all, Enter takes the ticked ones. Prints
# their indexes, space-separated, or fails when cancelled or none is ticked.
checklist() {
    local n=$# sel=0 i key rest item all picked=""
    local ticked=()
    for ((i = 0; i < n; i++)); do ticked[i]=0; done
    trap 'printf "\033[?25h" >&2' EXIT
    trap 'printf "\033[?25h" >&2; exit 130' INT
    printf '\033[?25l' >&2
    while true; do
        i=0
        for item in "$@"; do
            local box="[ ]"
            [ "${ticked[i]}" = 1 ] && box="[x]"
            if [ "$i" -eq "$sel" ]; then
                printf '\033[2K\033[7m > %s %s \033[0m\n' "$box" "$item" >&2
            else
                printf '\033[2K   %s %s\n' "$box" "$item" >&2
            fi
            i=$((i + 1))
        done
        printf '\033[2K\033[2m   Up/Down to move, Space to tick, a for all, Enter to go, q to cancel\033[0m\n' >&2
        IFS= read -rsn1 key </dev/tty || key=q
        case "$key" in
        $'\033')
            IFS= read -rsn2 -t 1 rest </dev/tty || rest=""
            case "$rest" in
            "[A" | "OA") sel=$(((sel - 1 + n) % n)) ;;
            "[B" | "OB") sel=$(((sel + 1) % n)) ;;
            "") return 1 ;;
            esac
            ;;
        k) sel=$(((sel - 1 + n) % n)) ;;
        j) sel=$(((sel + 1) % n)) ;;
        " ") ticked[sel]=$((1 - ticked[sel])) ;;
        a | A)
            # All ticked already: clear them; otherwise tick them all.
            all=1
            for ((i = 0; i < n; i++)); do [ "${ticked[i]}" = 1 ] || all=0; done
            for ((i = 0; i < n; i++)); do ticked[i]=$((1 - all)); done
            ;;
        "") break ;; # Enter
        q | Q) return 1 ;;
        esac
        printf '\033[%dA' $((n + 1)) >&2
    done
    printf '\033[?25h' >&2
    for ((i = 0; i < n; i++)); do
        [ "${ticked[i]}" = 1 ] && picked+="$i "
    done
    [ -n "$picked" ] || return 1
    echo "${picked% }"
}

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

# find_board <verb>: the address of the board TARGET names, or of the one
# picked from a scan ("Which one to <verb>?").
find_board() {
    local verb="$1" found count ip id pick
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
        echo "Found $count boards; name the one to $verb:" >&2
        for ip in "${items[@]}"; do echo "  $ip" >&2; done
        exit 1
    fi
    echo "Found $count board$([ "$count" -gt 1 ] && echo s). Which one to $verb?" >&2
    if ! pick=$(menu "${items[@]}"); then
        echo "Cancelled." >&2
        exit 1
    fi
    echo "${ips[$pick]}"
}

# pick_boards <verb>: scan the network and tick boards from a checklist;
# prints their addresses, one a line.
pick_boards() {
    local verb="$1" found count ip id picks pick
    local ips=() items=()
    echo "Scanning the whole local network for boards..." >&2
    found=$(scan_boards)
    count=$(echo -n "$found" | grep -c . || true)
    if [ "$count" -eq 0 ]; then
        echo "No board found on the network." >&2
        exit 1
    fi
    while read -r ip id; do
        ips+=("$ip")
        items+=("$(describe "$ip" "$id")")
    done <<<"$found"
    if ! has_tty; then
        echo "Found $count board$([ "$count" -gt 1 ] && echo s); name the ones to $verb:" >&2
        for ip in "${items[@]}"; do echo "  $ip" >&2; done
        exit 1
    fi
    echo "Found $count board$([ "$count" -gt 1 ] && echo s). Which ones to $verb?" >&2
    if ! picks=$(checklist "${items[@]}"); then
        echo "Cancelled: no board picked." >&2
        exit 1
    fi
    for pick in $picks; do
        echo "${ips[$pick]}"
    done
}

# wait_for_reboot <host> <id>: down first — the reset drops WiFi at once —
# then back once it has reconnected, which is a few seconds on a good network.
wait_for_reboot() {
    local host="$1" id="$2" status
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
            return 0
        fi
        echo -n "."
        sleep 1
    done
    echo
    echo "$id did not come back within a minute. Its IP may have changed: ./local_board_scan.sh --once" >&2
    return 1
}
