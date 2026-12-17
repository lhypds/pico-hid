#!/usr/bin/env bash
# Stage the board's files in upload-to-board/ and put them on the board: onto
# the CIRCUITPY drive when it is mounted here, otherwise over the network
# (/api/update) to every board picked, which reboot when done. Asks first.
#
#   ./update.sh                  the mounted drive if there is one, else scan and tick boards
#   ./update.sh --net            scan the network and tick boards, even if the drive is mounted
#   ./update.sh ph-3f9a ph-71c0  those boards, by id (ph-3f9a.local, else a scan)
#   ./update.sh 192.168.1.50     that board, by address
#   ./update.sh --all ...        lib/ too
#   ./update.sh -y ...           without asking (for scripts)
set -euo pipefail

cd "$(dirname "$0")"

DEST="upload-to-board"

# Default upload is code.py, boot.py, public/ and settings.toml. boot.py goes
# every time because code.py depends on the USB devices it declares (the
# absolute mouse): an old one left on the board silently turns features off.
# EXTRA_ITEMS ship only with --all, or automatically when the board doesn't
# have them yet.
EXTRA_ITEMS=(lib)

ALL=0
NET=0
YES=0
TARGET=""
TARGETS=()
for arg in "$@"; do
    case "$arg" in
        --all) ALL=1 ;;
        --net) NET=1 ;;
        -y | --yes) YES=1 ;;
        -h | --help)
            sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        -*)
            echo "Unknown option: $arg (see $0 --help)" >&2
            exit 1
            ;;
        *) TARGETS+=("$arg") ;;
    esac
done
[ "${#TARGETS[@]}" -gt 0 ] && NET=1

source ./board_net.sh

# Look for a mounted CIRCUITPY drive (macOS, and common Linux mount points).
# Done before staging so we can check which files the board is missing.
BOARD=""
if [ "$NET" = 0 ]; then
    for candidate in /Volumes/CIRCUITPY /media/*/CIRCUITPY /run/media/*/CIRCUITPY; do
        if [ -d "$candidate" ]; then
            BOARD="$candidate"
            break
        fi
    done
fi

ITEMS=(code.py boot.py public settings.toml)
if [ "$ALL" -eq 1 ]; then
    ITEMS+=("${EXTRA_ITEMS[@]}")
elif [ -n "$BOARD" ]; then
    for item in "${EXTRA_ITEMS[@]}"; do
        if [ ! -e "$BOARD/$item" ]; then
            echo "$item is missing on the board — including it in this upload."
            ITEMS+=("$item")
        elif [ "$item" = "lib" ] && [ -d lib ]; then
            # A fresh CircuitPython install creates an empty lib/, so the
            # folder being there says nothing: check each library inside.
            for library in lib/*; do
                if [ ! -e "$BOARD/$library" ]; then
                    echo "$library is missing on the board — including lib/ in this upload."
                    ITEMS+=("lib")
                    break
                fi
            done
        fi
    done
else
    echo "No board mounted to check for missing files — staging only code.py, boot.py, public/ and settings.toml. Use --all to stage lib/ too." >&2
fi

rm -rf "$DEST"
mkdir -p "$DEST"

for item in "${ITEMS[@]}"; do
    if [ ! -e "$item" ]; then
        if [ "$item" = "settings.toml" ]; then
            echo "Warning: settings.toml not found. Copy settings.toml.example to settings.toml and fill in your WiFi credentials, then re-run this script." >&2
        else
            echo "Warning: $item not found locally — skipping it." >&2
        fi
        continue
    fi
    cp -r "$item" "$DEST"/
done

# Shrink the pages in the staging copy only, so the ones in public/ stay
# readable. Deliberately line-based: newlines survive, which keeps trailing
# "//" comments and JavaScript's semicolon insertion valid. A smarter
# minifier would save a few hundred more bytes and risk breaking the page.
if command -v python3 >/dev/null 2>&1; then
    python3 - "$DEST"/public/*.html <<'PY'
import os
import re
import sys

for path in sys.argv[1:]:
    with open(path) as f:
        source = f.read()

    stripped = re.sub(r"<!--[\s\S]*?-->", "", source)  # HTML comments
    stripped = re.sub(r"/\*[\s\S]*?\*/", "", stripped)  # CSS block comments

    lines = []
    for line in stripped.split("\n"):
        line = line.strip()
        if not line or line.startswith("//"):  # blank lines and JS comment lines
            continue
        lines.append(line)
    minified = "\n".join(lines) + "\n"

    with open(path, "w") as f:
        f.write(minified)

    print(f"Minified {os.path.basename(path)}: {len(source)} -> {len(minified)} bytes")
PY
else
    echo "python3 not found — shipping the pages unminified." >&2
fi

echo "Upload-ready files placed in $DEST/"

# request <method> <url> [curl args...]: sets CODE (empty when nothing
# answered) and BODY.
request() {
    local method="$1" url="$2" reply
    shift 2
    reply=$(curl -s -X "$method" -H 'Expect:' -w '\n%{http_code}' "$@" "$url" 2>/dev/null || true)
    CODE="${reply##*$'\n'}"
    BODY="${reply%$'\n'*}"
    [ "$CODE" = "000" ] && CODE=""
    return 0
}

# push_board <host> <id>: stage every file on it and apply them, which
# reboots it. Fails, with the reason on stderr, if it doesn't take them.
push_board() {
    local host="$1" id="$2" file
    echo "$id (http://$host/):"
    request POST "http://$host/api/update/start" --max-time 10
    if [ "$CODE" != "200" ]; then
        echo "  $id did not start the update (${CODE:-no response}${BODY:+: $BODY})." >&2
        return 1
    fi
    for file in "${FILES[@]}"; do
        printf '  %-44s ' "$file"
        request PUT "http://$host/api/update/$file" --max-time 60 --data-binary "@$DEST/$file"
        if [ "$CODE" != "200" ]; then
            echo "failed"
            echo "  $id did not take $file (${CODE:-no response}${BODY:+: $BODY}). Nothing was changed on it." >&2
            return 1
        fi
        echo "ok"
    done
    request POST "http://$host/api/update/apply" --max-time 30
    if [ "$CODE" != "200" ]; then
        echo "  $id did not apply the update (${CODE:-no response}${BODY:+: $BODY})." >&2
        echo "  Check it at http://$host/ — over USB if it doesn't answer." >&2
        return 1
    fi
    echo "  $BODY"
}

# wait_back <host> <id> <applied_at>: back once it answers with an uptime
# shorter than the time since the update was applied — it may have rebooted
# and come back while the next board was being updated.
wait_back() {
    local host="$1" id="$2" since="$3" status uptime
    while [ $(($(date +%s) - since)) -lt 75 ]; do
        if status=$(board_status "$host"); then
            uptime=$(json_field "$status" uptime)
            if [ "${uptime:-999999}" -le $(($(date +%s) - since + 1)) ]; then
                echo "  $id is back at http://$host/ (up ${uptime}s)"
                return 0
            fi
        fi
        sleep 1
    done
    echo "  $id did not come back within a minute. Its IP may have changed: ./local_board_scan.sh --once" >&2
    return 1
}

update_over_network() {
    local host status id file i
    local hosts=() ids=() applied=() failed=()
    FILES=()

    if [ "${#TARGETS[@]}" -gt 0 ]; then
        for TARGET in "${TARGETS[@]}"; do
            host=$(find_board update)
            hosts+=("$host")
        done
    else
        while IFS= read -r host; do
            hosts+=("$host")
        done < <(pick_boards update)
        [ "${#hosts[@]}" -gt 0 ] || exit 1
    fi

    # Every board has to be able to take it before any is touched.
    for host in "${hosts[@]}"; do
        if ! status=$(board_status "$host"); then
            echo "$host does not answer as a pico-hid board." >&2
            exit 1
        fi
        id=$(json_field "$status" id)
        if [ "$(json_field "$status" update)" != "true" ]; then
            echo "$id has firmware from before /api/update: run ./update.sh with it plugged in first." >&2
            exit 1
        fi
        ids+=("$id")
    done

    while IFS= read -r file; do
        FILES+=("$file")
    done < <(cd "$DEST" && find . -type f ! -name '.*' ! -path '*/__pycache__/*' | sed 's#^\./##' | sort)

    echo
    echo "Files to upload: ${FILES[*]}"
    if [ "${#hosts[@]}" -eq 1 ]; then
        confirm "Update ${ids[0]} at http://${hosts[0]}/ with these files and reboot it? This overwrites them on the board."
    else
        confirm "Update ${#hosts[@]} boards (${ids[*]}) with these files and reboot them? This overwrites them on each."
    fi

    for i in "${!hosts[@]}"; do
        echo
        if push_board "${hosts[$i]}" "${ids[$i]}"; then
            applied+=("$i:$(date +%s)")
        else
            failed+=("${ids[$i]}")
        fi
    done

    if [ "${#applied[@]}" -gt 0 ]; then
        echo
        echo "Waiting for ${#applied[@]} board$([ "${#applied[@]}" -gt 1 ] && echo s) to come back..."
        for entry in "${applied[@]}"; do
            i="${entry%%:*}"
            wait_back "${hosts[$i]}" "${ids[$i]}" "${entry#*:}" || failed+=("${ids[$i]} (not back)")
        done
    fi

    echo
    if [ "${#failed[@]}" -gt 0 ]; then
        echo "Updated $((${#hosts[@]} - ${#failed[@]})) of ${#hosts[@]}. Failed: ${failed[*]}" >&2
        return 1
    fi
    echo "Updated ${#hosts[@]} board$([ "${#hosts[@]}" -gt 1 ] && echo s): ${ids[*]}"
}

if [ -z "$BOARD" ]; then
    [ "$NET" = 0 ] && echo "No CIRCUITPY drive found: updating over the network."
    update_over_network
    exit $?
fi

echo
echo "Files to upload: $(ls "$DEST")"
confirm "Found board at $BOARD — copy $DEST/ onto it now? This overwrites those files on the board."

if cp -rv "$DEST"/. "$BOARD"/; then
    echo "Uploaded to $BOARD."
else
    echo "Failed to copy files to $BOARD." >&2
    echo "If the error above says the file system is read-only, see the README's 'Finding the board's address' section." >&2
    exit 1
fi
