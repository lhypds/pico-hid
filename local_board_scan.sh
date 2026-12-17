#!/usr/bin/env bash
# Watch the local /24 network for Pico HID boards on port 80. Scans over and
# over, adding each board to the list the first time it answers, and noting a
# board that comes back on a new IP. Ctrl-C stops it and prints the list.
#
#   ./local_board_scan.sh              watch this machine's subnet
#   ./local_board_scan.sh 192.168.1    watch 192.168.1.1 - 192.168.1.254
#   ./local_board_scan.sh --once       scan once, print the list, exit
#   INTERVAL=30 ./local_board_scan.sh  wait 30s between scans (default 10)
#
# A board is identified by the id GET /api/status gives. Older firmware that
# redirects / to http://<ip>/ph-xxxx is spotted by that redirect, and older
# still, with no /api/status, by the page's <title>.
set -euo pipefail

ONCE=0
PREFIX=""
for arg in "$@"; do
    case "$arg" in
    --once) ONCE=1 ;;
    -h | --help)
        sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
        exit 0
        ;;
    *) PREFIX="$arg" ;;
    esac
done
INTERVAL="${INTERVAL:-10}"

if [ -z "$PREFIX" ]; then
    IP=""
    if [ "$(uname)" = "Darwin" ]; then
        IFACE=$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')
        [ -n "$IFACE" ] && IP=$(ipconfig getifaddr "$IFACE" 2>/dev/null || true)
    elif command -v ip >/dev/null; then
        IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}')
    fi
    if [ -z "$IP" ]; then
        echo "Could not work out this machine's IP. Pass the subnet, e.g.: $0 192.168.0" >&2
        exit 1
    fi
    PREFIX="${IP%.*}"
fi

PREFIX="${PREFIX%.}"
if ! [[ "$PREFIX" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
    echo "Subnet should be the first three parts of an IP, e.g. 192.168.0" >&2
    exit 1
fi

probe() {
    local ip="$1" out code location status
    out=$(curl -s -o /dev/null --connect-timeout 1 --max-time 3 \
        -w '%{http_code} %{redirect_url}' "http://$ip/" 2>/dev/null) || return 0
    code="${out%% *}"
    location="${out#* }"
    if [ "$code" = "200" ]; then
        status=$(curl -s --max-time 3 "http://$ip/api/status" 2>/dev/null || true)
    fi
    if [ "$code" = "200" ] && [[ "$status" =~ \"id\":\ *\"(ph-[0-9a-f]{4})\" ]]; then
        echo "$ip ${BASH_REMATCH[1]} http://$ip/"
    elif [ "$code" = "302" ] && [[ "$location" =~ /(ph-[0-9a-f]{4})$ ]]; then
        echo "$ip ${BASH_REMATCH[1]} $location"
    elif [ "$code" = "200" ] &&
        curl -s --max-time 3 "http://$ip/" 2>/dev/null | grep -q '<title>pico-hid</title>'; then
        echo "$ip ? http://$ip/"
    fi
}
export -f probe

scan() {
    seq 1 254 | sed "s/^/$PREFIX./" |
        xargs -P 64 -I{} bash -c 'probe "$1"' _ {} |
        sort -t. -k4,4n
}

# The list: one "key ip id url" line per board. Keyed by board id, so a board
# that moves to a new IP stays one entry; older firmware has no id to give, so
# it is keyed by IP.
LIST=$(mktemp -t pico-hid-boards.XXXXXX)

print_list() {
    if [ ! -s "$LIST" ]; then
        echo "No boards found."
        return
    fi
    printf '%-16s %-8s %s\n' "IP" "BOARD" "URL"
    sort -t' ' -k2,2 "$LIST" | while read -r _ ip id url; do
        printf '%-16s %-8s %s%s\n' "$ip" "$id" "$url" \
            "$([ "$id" = "?" ] && echo " (older firmware)")"
    done
}

finish() {
    trap - INT TERM
    echo
    print_list
    rm -f "$LIST"
    exit 0
}

if [ "$ONCE" = 1 ]; then
    scan | while read -r ip id url; do
        key="$id"; [ "$id" = "?" ] && key="$ip"
        echo "$key $ip $id $url" >>"$LIST"
    done
    print_list
    found=$([ -s "$LIST" ] && echo 1 || echo 0)
    rm -f "$LIST"
    [ "$found" = 1 ]
    exit
fi

trap finish INT TERM
echo "Watching $PREFIX.1-254 on port 80, every ${INTERVAL}s. Ctrl-C to stop." >&2

while true; do
    while read -r ip id url; do
        [ -z "$ip" ] && continue
        key="$id"; [ "$id" = "?" ] && key="$ip"
        now=$(date +%H:%M:%S)
        old=$(awk -v k="$key" '$1 == k' "$LIST")
        if [ -z "$old" ]; then
            echo "$key $ip $id $url" >>"$LIST"
            echo "$now  + $id  $url$([ "$id" = "?" ] && echo " (older firmware)")"
        elif [ "$(echo "$old" | awk '{print $2}')" != "$ip" ]; then
            awk -v k="$key" '$1 != k' "$LIST" >"$LIST.tmp"
            echo "$key $ip $id $url" >>"$LIST.tmp"
            mv "$LIST.tmp" "$LIST"
            echo "$now  ~ $id  now at $url"
        fi
    done < <(scan)
    sleep "$INTERVAL" &
    wait $! 2>/dev/null || true
done
