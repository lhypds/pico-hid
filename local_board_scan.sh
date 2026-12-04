#!/usr/bin/env bash
# Scan the local /24 network for Pico HID boards on port 80.
#
#   ./scan.sh              scan this machine's subnet
#   ./scan.sh 192.168.1    scan 192.168.1.1 - 192.168.1.254
#
# A board answers GET / with a redirect to http://<ip>/ph-xxxx; that is what
# identifies it. Older firmware that serves the page at / directly is spotted
# by the page's <title>.
set -euo pipefail

PREFIX="${1:-}"

if [ -z "$PREFIX" ]; then
    IP=""
    if command -v route >/dev/null && [ "$(uname)" = "Darwin" ]; then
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
    local ip="$1" out code location
    out=$(curl -s -o /dev/null --connect-timeout 1 --max-time 3 \
        -w '%{http_code} %{redirect_url}' "http://$ip/" 2>/dev/null) || return 0
    code="${out%% *}"
    location="${out#* }"
    if [ "$code" = "302" ] && [[ "$location" =~ /(ph-[0-9a-f]{4})$ ]]; then
        echo "$ip ${BASH_REMATCH[1]} $location"
    elif [ "$code" = "200" ] &&
        curl -s --max-time 3 "http://$ip/" 2>/dev/null | grep -q '<title>pico-hid</title>'; then
        echo "$ip ? http://$ip/ (older firmware)"
    fi
}
export -f probe

echo "Scanning $PREFIX.1-254 on port 80..." >&2
RESULTS=$(seq 1 254 | sed "s/^/$PREFIX./" |
    xargs -P 64 -I{} bash -c 'probe "$1"' _ {} |
    sort -t. -k4,4n)

if [ -z "$RESULTS" ]; then
    echo "No boards found." >&2
    exit 1
fi

printf '%-16s %-8s %s\n' "IP" "BOARD" "URL"
while read -r ip id url rest; do
    printf '%-16s %-8s %s%s\n' "$ip" "$id" "$url" "${rest:+ $rest}"
done <<<"$RESULTS"
