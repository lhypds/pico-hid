import time
import json
import board
import digitalio
import usb_hid
from adafruit_hid.keyboard import Keyboard
from adafruit_hid.keycode import Keycode
from adafruit_hid.keyboard_layout_us import KeyboardLayoutUS
from adafruit_hid.mouse import Mouse
from adafruit_hid.consumer_control import ConsumerControl
from adafruit_hid.consumer_control_code import ConsumerControlCode
import os
import sys
import wifi
import socketpool
import mdns
import microcontroller
import supervisor

print(sys.version)


def write_error_file(message):
    try:
        with open("/error.txt", "w") as f:
            f.write(message + "\n")
    except OSError as e:
        print(f"Could not write error.txt (is boot.py remounting storage?): {e}")


# Clear any stale error from a previous boot so error.txt reflects this run.
try:
    os.remove("/error.txt")
except OSError:
    pass

keyboard = Keyboard(usb_hid.devices)
keyboard_layout = KeyboardLayoutUS(keyboard)
mouse = Mouse(usb_hid.devices)
consumer_control = ConsumerControl(usb_hid.devices)

# Onboard LED as an activity light. On the Pico W it hangs off the WiFi chip
# rather than a GPIO, so guard the setup — a board without board.LED should
# still run the server.
try:
    status_led = digitalio.DigitalInOut(board.LED)
    status_led.direction = digitalio.Direction.OUTPUT
    status_led.value = False
except Exception as e:
    status_led = None
    print(f"No onboard LED available: {e}")

led_min_on = 0.05  # a single keystroke handles too fast to blink visibly
led_off_after = None  # when the LED is due off, or None while off


def led_on():
    global led_off_after
    if status_led is None:
        return
    status_led.value = True
    led_off_after = time.monotonic() + led_min_on


def service_led():
    """Turn the LED off from the main loop, so the blink never delays a keystroke."""
    global led_off_after
    if led_off_after is not None and time.monotonic() >= led_off_after:
        status_led.value = False
        led_off_after = None


# Hardware watchdog: once started, just before the main loop, the board
# hard-resets itself if nothing feeds it for WATCHDOG_TIMEOUT seconds — a hang
# anywhere (the WiFi stack, a USB report the host never takes, a stuck socket)
# ends in a reboot instead of a board that has to be replugged. wdt is None
# until then, so feed() costs nothing during setup.
WATCHDOG_TIMEOUT = 8  # the RP2040's counter tops out at about 8.3s
wdt = None


def feed():
    if wdt is not None:
        wdt.feed()


def nap(seconds):
    """time.sleep that goes on feeding the watchdog, for waits that can
    outlast it: a drag's hold and stay, a recorded path's gaps."""
    end = time.monotonic() + seconds
    while True:
        feed()
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 1))


# Why the board last came up: WATCHDOG means the watchdog had to reset it,
# SOFTWARE an /api/reboot (or ./reboot.sh), POWER_ON a plug-in.
try:
    reset_reason = str(microcontroller.cpu.reset_reason).split(".")[-1]
except Exception:
    reset_reason = "UNKNOWN"
print(f"Reset reason: {reset_reason}")

time.sleep(1)  # let the HID devices finish initializing
wt = 0.2
# Keys hold much shorter than wt: USB HID polls every few ms, and the board
# can't accept connections while sleeping — a slow hold loses keys when
# typing fast.
key_wt = 0.03

wifi_ssid = os.getenv("WIFI_SSID")
wifi_password = os.getenv("WIFI_PASSWORD")

if not wifi_ssid or not wifi_password:
    message = "WiFi SSID or Password not set in environment variables"
    print(message)
    write_error_file(message)
    sys.exit(1)

# Board identity: ph-<uid>, from the CPU's hardware UID — unique per board and
# stable across reboots. Used as the network name for both DHCP and mDNS.
uid_suffix = "".join(f"{b:02x}" for b in microcontroller.cpu.uid[-2:])
board_id = f"ph-{uid_suffix}"
print(f"Board id: {board_id}")

# Present the id to the router's DHCP; must be set before wifi.radio.connect().
try:
    wifi.radio.hostname = board_id
except Exception as e:
    print(f"Could not set WiFi hostname: {e}")

# Disable the CYW43 WiFi chip's power-save mode: with it on (the default) the
# chip naps after idle periods and stops answering network traffic — the
# server works at first, then turns unreachable minutes later. Power draw is
# a non-issue since the board runs off the target machine's USB.
try:
    import cyw43

    cyw43.set_power_management(cyw43.PM_DISABLED)
    print("WiFi power-save disabled")
except Exception as e:
    print(f"Could not disable WiFi power-save: {e}")

print("Connecting to WiFi: " + wifi_ssid + "...")

# After a soft reload (auto-reload on file save, or Ctrl-D) the CYW43 radio
# comes up wedged: every connect raises "Unknown failure 1", and neither
# toggling wifi.radio.enabled nor resetting power management recovers it.
# Only a hard reset does. So on a reload-run a single failed attempt is
# already conclusive — recover with microcontroller.reset() below. That run
# is then a fresh STARTUP, which keeps a genuinely dead network from
# reset-looping forever.
is_fresh_boot = supervisor.runtime.run_reason is supervisor.RunReason.STARTUP
max_attempts = 5 if is_fresh_boot else 1

# The STARTUP run alone can't stop a loop: the host writes to the drive as
# soon as it mounts it after the reset, auto-reload interrupts the STARTUP
# run, and the reload-run fails again. So a flag in NVM (which survives
# microcontroller.reset()) remembers that the last run already hard-reset
# for this, and allows it only once until WiFi connects again.
RESET_FLAG_INDEX = 0
RESET_FLAG = 0xA5


def wifi_reset_flag():
    try:
        return microcontroller.nvm[RESET_FLAG_INDEX] == RESET_FLAG
    except Exception:
        return False


def set_wifi_reset_flag(on):
    try:
        value = RESET_FLAG if on else 0
        if microcontroller.nvm[RESET_FLAG_INDEX] != value:
            microcontroller.nvm[RESET_FLAG_INDEX] = value
    except Exception:
        pass


# Errors that say the settings are wrong, not that the radio is stuck: a
# reset can't fix them, so they never trigger one.
SETTINGS_ERRORS = ("no network", "authentication", "auth fail")

# On a fresh boot it never gives up: a router that is down, or rebooting, at
# power-up is back sooner or later, and a board that had exited would sit
# dead until replugged. After max_attempts it slows to every WIFI_RETRY_S and
# says so in error.txt. No resets meanwhile — the radio isn't wedged on a fresh
# boot, and each reset would drop the USB devices off the target machine.
WIFI_RETRY_S = 30


def settings_hint(error):
    if any(s in error.lower() for s in SETTINGS_ERRORS):
        print(
            f"Check WIFI_SSID / WIFI_PASSWORD in settings.toml ({error}). "
            "The Pico W and Pico 2 W only join 2.4 GHz networks."
        )
        return True
    return False


connected = False
last_error = ""
attempt = 0
while True:
    attempt += 1
    try:
        wifi.radio.connect(wifi_ssid, wifi_password)
        print("Connected to WiFi")
        connected = True
        break
    except Exception as e:
        last_error = str(e)
        print(f"Failed to connect to WiFi (attempt {attempt}): {e}")
    if not is_fresh_boot and attempt >= max_attempts:
        break
    if attempt == max_attempts:
        settings_hint(last_error)
        message = (
            f"Could not connect to WiFi, still trying every {WIFI_RETRY_S}s: "
            f"{last_error}"
        )
        print(message)
        write_error_file(message)
    time.sleep(5 if attempt < max_attempts else WIFI_RETRY_S)

if connected:
    set_wifi_reset_flag(False)
    if attempt > max_attempts:
        try:
            os.remove("/error.txt")  # the "still trying" note is out of date
        except OSError:
            pass
else:
    # Only a reload-run gets here: a fresh boot keeps trying above.
    if not settings_hint(last_error) and not wifi_reset_flag():
        print("WiFi radio wedged by the soft reload -- hard-resetting to recover")
        set_wifi_reset_flag(True)
        time.sleep(1)  # let the message reach the serial console before USB drops
        microcontroller.reset()
    message = f"Could not connect to WiFi: {last_error}"
    print(message)
    write_error_file(message)
    sys.exit(1)

ip_address = wifi.radio.ipv4_address
print(f"IP Address: {ip_address}")

pool = socketpool.SocketPool(wifi.radio)

HOST = "0.0.0.0"
PORT = 80

# Write the IP and mDNS name to the CIRCUITPY drive so they can be read from
# the PC without scanning the network. Needs boot.py to remount storage
# writable; otherwise the filesystem is read-only and this is skipped.
try:
    with open("/ip.txt", "w") as f:
        f.write(f"{ip_address}\n")
    with open("/hostname.txt", "w") as f:
        f.write(f"{board_id}.local\n")
    print("Wrote IP to ip.txt and hostname to hostname.txt")
except OSError as e:
    print(f"Could not write ip.txt/hostname.txt (is boot.py remounting storage?): {e}")

# Advertise over mDNS so the board is reachable at a fixed name
# (http://<board_id>.local) regardless of the DHCP-assigned IP.
try:
    mdns_server = mdns.Server(wifi.radio)
    mdns_server.hostname = board_id
    mdns_server.advertise_service(service_type="_http", protocol="_tcp", port=PORT)
    print(f"mDNS advertised: http://{board_id}.local")
except Exception as e:
    print(f"Could not start mDNS: {e}")

try:
    server_socket = pool.socket(pool.AF_INET, pool.SOCK_STREAM)
    server_socket.setsockopt(pool.SOL_SOCKET, pool.SO_REUSEADDR, 1)
    server_socket.bind((HOST, PORT))
    # Backlog of 4: while a key is held this loop isn't in accept(), and with
    # a backlog of 1 the next request in a fast burst was refused outright —
    # a silently lost keystroke. The extra slots let bursts wait.
    server_socket.listen(4)
    server_socket.settimeout(1)  # so accept() doubles as the main-loop tick
except Exception as e:
    message = f"Could not start server on {HOST}:{PORT}: {e}"
    print(message)
    write_error_file(message)
    sys.exit(1)
print(f"Listening on {HOST}:{PORT}")

# Key names accepted in keycode= commands, mapped to (Keycode, needs_shift).
keycode_map = {}
for _c in "abcdefghijklmnopqrstuvwxyz":
    _code = getattr(Keycode, _c.upper())
    keycode_map[_c] = (_code, False)
    keycode_map[_c.upper()] = (_code, True)
for _digit, _shifted, _name in zip(
    "1234567890",
    "!@#$%^&*()",
    ("ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX", "SEVEN", "EIGHT", "NINE", "ZERO"),
):
    _code = getattr(Keycode, _name)
    keycode_map[_digit] = (_code, False)
    keycode_map[_shifted] = (_code, True)
for _i in range(1, 25):
    keycode_map[f"F{_i}"] = (getattr(Keycode, f"F{_i}"), False)
# Names matching Keycode attributes. Modifiers are only useful in a chord
# ("CTRL+c"); alone they do nothing. Punctuation is by physical key — the
# target machine's own layout decides what a shifted key actually types.
for _name in (
    "TAB ENTER SPACE CONTROL SHIFT ALT GUI "
    "ESCAPE BACKSPACE DELETE INSERT HOME END PAGE_UP PAGE_DOWN "
    "CAPS_LOCK PRINT_SCREEN SCROLL_LOCK PAUSE APPLICATION "
    "MINUS EQUALS LEFT_BRACKET RIGHT_BRACKET BACKSLASH SEMICOLON QUOTE "
    "GRAVE_ACCENT COMMA PERIOD FORWARD_SLASH"
).split():
    keycode_map[_name] = (getattr(Keycode, _name), False)
for _alias, _name in (
    ("UP", "UP_ARROW"),
    ("DOWN", "DOWN_ARROW"),
    ("LEFT", "LEFT_ARROW"),
    ("RIGHT", "RIGHT_ARROW"),
    ("CTRL", "CONTROL"),
    ("ESC", "ESCAPE"),
    ("OPTION", "ALT"),
    ("CMD", "GUI"),
    ("COMMAND", "GUI"),
    ("WIN", "GUI"),
    ("WINDOWS", "GUI"),
    ("META", "GUI"),
):
    keycode_map[_alias] = (getattr(Keycode, _name), False)


# Names accepted in consumer= commands: HID Consumer Control usages, which is
# the channel a keyboard's media keys use — brightness, volume and playback
# land on any target. The last four are usages a Mac reads as its own
# function-row features; other machines mostly ignore them.
consumer_map = {
    "BRIGHTNESS_UP": ConsumerControlCode.BRIGHTNESS_INCREMENT,
    "BRIGHTNESS_DOWN": ConsumerControlCode.BRIGHTNESS_DECREMENT,
    "PREV_TRACK": ConsumerControlCode.SCAN_PREVIOUS_TRACK,
    "PLAY_PAUSE": ConsumerControlCode.PLAY_PAUSE,
    "NEXT_TRACK": ConsumerControlCode.SCAN_NEXT_TRACK,
    "MUTE": ConsumerControlCode.MUTE,
    "VOLUME_UP": ConsumerControlCode.VOLUME_INCREMENT,
    "VOLUME_DOWN": ConsumerControlCode.VOLUME_DECREMENT,
    "MISSION_CONTROL": 0x29F,  # AC Desktop Show All Windows
    "LAUNCHPAD": 0x2A0,  # AC Soft Key Left
    "SPOTLIGHT": 0x221,  # AC Search
    "DICTATION": 0xCF,  # Voice Command
}


def press_chord(chord):
    """Press every key in a "+"-joined chord at once, e.g. "CTRL+SHIFT+c".

    Held simultaneously and released together — that's what makes a shortcut
    register as a shortcut instead of separate keystrokes.
    """
    codes = []
    for token in chord.split("+"):
        token = token.strip()
        if not token:
            continue
        entry = keycode_map.get(token)
        if entry is None:
            print(f"Invalid key: {token}")
            return
        code, requires_shift = entry
        if requires_shift and Keycode.SHIFT not in codes:
            codes.append(Keycode.SHIFT)
        if code not in codes:
            codes.append(code)

    if not codes:
        return
    keyboard.press(*codes)
    time.sleep(key_wt)
    keyboard.release_all()
    time.sleep(key_wt)


def parse_mouse(action_str):
    """Split "MOVE(3,-4)" into ("MOVE", 3, -4, []) and "DRAG(3,-4,200,0)" into
    ("DRAG", 3, -4, [200, 0]); (None, 0, 0, []) if malformed."""
    try:
        action, rest = action_str.split("(", 1)
        numbers = [int(n) for n in rest.strip(") ").split(",")]
        if len(numbers) < 2:
            return None, 0, 0, []
        return action.strip(), numbers[0], numbers[1], numbers[2:]
    except ValueError:
        return None, 0, 0, []


# A drag the board plays out whole: DRAG(dx,dy,hold,stay) and
# DRAG_TO(x,y,hold,stay). It presses where the cursor is, holds the button
# down for hold milliseconds before setting off, glides to the end in
# DRAG_STEPS moves DRAG_STEP_S apart — the way Pob's own shells drag — rests
# there for stay milliseconds, and lets go. hold and stay may be left off.
#
# The hold is what an app tells a drag from a click by. One that takes the drag
# over itself — Chrome's tab strip, which is its titlebar, a web page's
# drag-and-drop — misses a drag that moved off before it decided; sent as
# PRESS, MOVE, RELEASE over the network, the wait between them is whatever the
# network made it. Here it is exact.
DRAG_HOLD_MS = 200
DRAG_STAY_MS = 0
DRAG_MAX_WAIT_MS = 10000
DRAG_STEPS = 20
DRAG_STEP_S = 0.016


def drag_times(extra):
    """hold and stay in seconds, from the numbers after x and y."""
    hold = extra[0] if len(extra) > 0 else DRAG_HOLD_MS
    stay = extra[1] if len(extra) > 1 else DRAG_STAY_MS
    clamp = lambda ms: max(0, min(ms, DRAG_MAX_WAIT_MS)) / 1000
    return clamp(hold), clamp(stay)


def move_relative(dx, dy):
    """A relative move of any size: a HID report carries at most 127 a way."""
    while dx or dy:
        sx = max(-127, min(127, dx))
        sy = max(-127, min(127, dy))
        mouse.move(sx, sy)
        dx -= sx
        dy -= sy


# Absolute positioning: MOVE_TO(x,y), through the extra pointer boot.py
# declares when MOUSE_ABSOLUTE is on. x and y are pixels of the target's screen,
# so its size has to be given; without it MOVE_TO stays off. absolute_mouse is
# None whenever it is off.
ABSOLUTE_RANGE = 32768
screen_width = int(os.getenv("SCREEN_WIDTH") or 0)
screen_height = int(os.getenv("SCREEN_HEIGHT") or 0)
# boot.py lists it after the standard mouse, so it is the second device that
# calls itself a mouse.
pointers = [d for d in usb_hid.devices if d.usage_page == 0x01 and d.usage == 0x02]
# The device itself, kept even while the size is missing, so POST /api/screen
# can turn MOVE_TO on without a reset.
absolute_device = pointers[1] if len(pointers) > 1 else None
absolute_mouse = absolute_device
if absolute_mouse and (screen_width <= 0 or screen_height <= 0):
    absolute_mouse = None
    write_error_file(
        "MOUSE_ABSOLUTE=1 needs SCREEN_WIDTH and SCREEN_HEIGHT, the target's "
        "screen size: MOVE_TO is off until they are set"
    )
if absolute_mouse:
    print(f"Absolute mouse: enabled, screen {screen_width}x{screen_height}")
else:
    print("Absolute mouse: disabled")


def scale_absolute(value, size):
    """Map a screen coordinate to the middle of its pixel in the HID range."""
    value = min(size - 1, max(0, value))
    return (2 * value + 1) * ABSOLUTE_RANGE // (2 * size)


# Where the last MOVE_TO put the cursor, in screen pixels, for DRAG_TO to glide
# from; None once a relative move has taken it somewhere unknown.
absolute_at = None


def move_absolute(x, y):
    global absolute_at
    x = min(screen_width - 1, max(0, x))
    y = min(screen_height - 1, max(0, y))
    absolute_at = (x, y)
    x = scale_absolute(x, screen_width)
    y = scale_absolute(y, screen_height)
    # Hosts may drop a report that repeats the last position, even when
    # relative moves have taken the cursor elsewhere since. Landing one unit
    # off first (less than a pixel) makes the real position always a change.
    for px, py in ((x ^ 1, y ^ 1), (x, y)):
        absolute_mouse.send_report(
            bytes((0, px & 0xFF, px >> 8, py & 0xFF, py >> 8))
        )


# The largest screen side /api/screen takes: past it a pixel is narrower than
# one step of the HID range anyway.
MAX_SCREEN_SIDE = 16384


def parse_screen(text):
    """"1920x1080" (or "1920,1080") to (1920, 1080), or None."""
    text = text.strip().lower().replace(",", "x")
    parts = text.split("x")
    if len(parts) != 2:
        return None
    try:
        w, h = int(parts[0].strip()), int(parts[1].strip())
    except ValueError:
        return None
    if not (0 < w <= MAX_SCREEN_SIDE and 0 < h <= MAX_SCREEN_SIDE):
        return None
    return w, h


def save_settings(values):
    """Set KEY=value lines in settings.toml, keeping every other line as it is
    and adding a key that isn't there. Written under a .part name and moved
    into place, so a cut-off write never leaves half a settings.toml."""
    try:
        with open("/settings.toml", "r") as f:
            lines = f.read().split("\n")
    except OSError:
        lines = []
    left = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in left:
            lines[i] = f"{key}={left.pop(key)}"
    if lines and lines[-1] == "":
        lines.pop()
    for key, value in left.items():
        lines.append(f"{key}={value}")
    with open("/settings.toml.part", "w") as f:
        f.write("\n".join(lines) + "\n")
    try:
        os.remove("/settings.toml")  # FAT's rename won't replace a file
    except OSError:
        pass
    os.rename("/settings.toml.part", "/settings.toml")


def set_screen(w, h):
    """The target's screen size, from POST /api/screen: in use at once — no
    reset, the USB devices stay as they are — and kept in settings.toml for
    the next boot. Returns an error message, or None."""
    global screen_width, screen_height, absolute_mouse, absolute_at
    if absolute_device is None:
        return (
            "Absolute positioning is off: put MOUSE_ABSOLUTE=1 in settings.toml "
            "and hard-reset the board (./reboot.sh) first"
        )
    try:
        save_settings({"SCREEN_WIDTH": w, "SCREEN_HEIGHT": h})
    except OSError as e:
        return f"Could not write settings.toml: {e}"
    screen_width, screen_height = w, h
    absolute_mouse = absolute_device
    absolute_at = None
    try:
        os.remove("/error.txt")  # a missing size is no longer the problem
    except OSError:
        pass
    print(f"Absolute mouse: screen set to {w}x{h}")
    return None


def drag(dx, dy, extra):
    """DRAG(dx,dy,hold,stay): by an offset, from wherever the cursor is."""
    hold, stay = drag_times(extra)
    mouse.press(Mouse.LEFT_BUTTON)
    nap(hold)
    # Each step goes to its share of the whole, rounded, so the steps add up
    # to exactly (dx, dy) however it divides.
    done_x = done_y = 0
    for i in range(1, DRAG_STEPS + 1):
        to_x = round(dx * i / DRAG_STEPS)
        to_y = round(dy * i / DRAG_STEPS)
        move_relative(to_x - done_x, to_y - done_y)
        done_x, done_y = to_x, to_y
        time.sleep(DRAG_STEP_S)
    nap(stay)
    mouse.release(Mouse.LEFT_BUTTON)


# A recorded drag replayed whole: drag=x,y,t;x,y,t;… — points on the screen,
# each with the milliseconds since the first, the same command Pob's own
# server takes. The button goes down at the first point and comes up at the
# last, and every point in between is reached at its own time. Sent instead
# as a MOVE_TO a point, a drag is as many requests as it has points, more than
# the board answers in time; one that fails then leaves the drag where it got
# to. Needs absolute positioning, like MOVE_TO; at most a minute long.
DRAG_PATH_MAX_MS = 60000


def drag_path(text):
    points = []
    for part in text.split(";"):
        part = part.strip()
        if not part:
            continue
        x, y, t = (int(n) for n in part.split(","))
        points.append((x, y, t))
    if len(points) < 2:
        print("drag= needs at least two points")
        return
    first = points[0][2]
    move_absolute(points[0][0], points[0][1])
    mouse.press(Mouse.LEFT_BUTTON)
    started = time.monotonic()
    for x, y, t in points[1:]:
        due = max(0, min(t - first, DRAG_PATH_MAX_MS)) / 1000
        wait = due - (time.monotonic() - started)
        if wait > 0:
            nap(wait)
        else:
            feed()  # a minute of points with no gaps still feeds it
        move_absolute(x, y)
    mouse.release(Mouse.LEFT_BUTTON)


def drag_to(x, y, extra):
    """DRAG_TO(x,y,hold,stay): to a point on the screen, from wherever the
    cursor is. It glides from where the last MOVE_TO left it; after a relative
    move that is unknown, and it goes there in one."""
    hold, stay = drag_times(extra)
    start = absolute_at
    mouse.press(Mouse.LEFT_BUTTON)
    nap(hold)
    if start is None:
        move_absolute(x, y)
    else:
        for i in range(1, DRAG_STEPS + 1):
            move_absolute(
                start[0] + round((x - start[0]) * i / DRAG_STEPS),
                start[1] + round((y - start[1]) * i / DRAG_STEPS),
            )
            time.sleep(DRAG_STEP_S)
    nap(stay)
    mouse.release(Mouse.LEFT_BUTTON)


def type_text(text):
    """keyboard_layout.write, a slice at a time: 8KB of text takes longer to
    type than the watchdog waits."""
    for i in range(0, len(text), 32):
        keyboard_layout.write(text[i : i + 32])
        feed()


# Periodic mouse jiggle. Interval defaults to 30s when MOUSE_MOVE_INTERVAL is
# unset; AUTOMOVE_AUTOSTART=0 boots with it off. Either way it stays
# controllable at runtime via automove=START / automove=STOP.
mouse_move_interval = int(os.getenv("MOUSE_MOVE_INTERVAL") or 30)
last_mouse_move_time = time.monotonic()
auto_move_enabled = str(
    os.getenv("AUTOMOVE_AUTOSTART") or "on"
).strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
print(f"Auto movement: {'enabled' if auto_move_enabled else 'disabled'}")
print(f"Interval: {mouse_move_interval}s")

# What a person opens sits at the top, what a program calls sits under /api:
#
#   GET  /             the status page (also at /index.html and /<board_id>)
#   GET  /control      drive the target: text field, keyboard mirror, trackpad
#   GET  /api/status   the board's state, as JSON
#   POST /api/control  one command: typing, keycode, consumer, mouse, automove
#   POST /api/reboot   hard-reset the board, as ./reboot.sh does over USB
#   POST /api/screen   set the target's screen size, "1920x1080", for MOVE_TO
#   POST /api/update/start   begin an update: clear the staging folder
#   PUT  /api/update/<path>  stage one file (code.py, boot.py, settings.toml,
#                            public/…, lib/…), the raw bytes as the body
#   POST /api/update/apply   move the staged files into place and hard-reset
#
# /<board_id> is kept so links to the old address (where "/" used to redirect)
# still work. local_board_scan.sh identifies a board by the id /api/status gives.
#
# Each page is one self-contained file — CSS and JS inlined — so loading it
# costs one request instead of one per asset.
print(f"Home page: http://{ip_address}/")
STATIC_FILES = {
    "/": ("public/index.html", "text/html"),
    "/index.html": ("public/index.html", "text/html"),
    f"/{board_id}": ("public/index.html", "text/html"),
    "/control": ("public/control.html", "text/html"),
}
CONTROL_PATH = "/api/control"
STATUS_PATH = "/api/status"
REBOOT_PATH = "/api/reboot"
SCREEN_PATH = "/api/screen"
UPDATE_PATH = "/api/update"

started_at = time.monotonic()
command_count = 0  # commands run since boot, for the status page


def send_all(sock, data):
    view = memoryview(data)
    sent = 0
    while sent < len(view):
        feed()  # each send may wait out its 5s timeout; a page takes many
        sent += sock.send(view[sent:])


def read_request(sock):
    """Read one full HTTP request: headers plus Content-Length bytes of body.
    Returns (text, rest, content_length).

    A single recv can return just the first TCP segment, and closing the
    socket with unread bytes left turns the close into a RST — the browser
    then reports a network error for a request that actually ran, retries it,
    and a keystroke comes out doubled.

    A PUT (a file for an update) stops at the end of the headers: its body can
    be far bigger than the 8KB cap, so text is just the headers and rest the
    part of the body that came in with them, for stage_file to stream on.
    """
    buffer = bytearray(2048)
    request = b""
    body_start = -1
    content_length = 0
    # 8KB cap so a malformed request can't grow the buffer unbounded.
    while len(request) < 8192:
        feed()  # a slow client gets 5s a read, and may take several
        n = sock.recv_into(buffer)
        if n == 0:  # client closed its end, nothing more is coming
            break
        if not request:
            # First byte arrived, so this is a real request, not an idle
            # speculative connection — from here a slow client gets 5s per
            # read (a send() tripping a short timeout would lose the reply).
            sock.settimeout(5)
        request += bytes(buffer[:n])
        if body_start < 0:
            i = request.find(b"\r\n\r\n")
            if i >= 0:
                body_start = i + 4
                for line in str(request[:i], "utf8").split("\r\n")[1:]:
                    if line.lower().startswith("content-length:"):
                        try:
                            content_length = int(line[15:].strip())
                        except ValueError:
                            pass
                if request.startswith(b"PUT "):
                    return str(request[:body_start], "utf8"), request[body_start:], content_length
        if body_start >= 0 and len(request) - body_start >= content_length:
            break
    return str(request, "utf8"), b"", content_length


def send_response(sock, status, content_type, body):
    if isinstance(body, str):
        body = body.encode("utf8")
    headers = (
        f"HTTP/1.1 {status}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    )
    send_all(sock, headers.encode("utf8") + body)


# Allocated once at startup, while the heap is still unfragmented.
file_buffer = bytearray(1024)


def serve_static(sock, path):
    entry = STATIC_FILES.get(path)
    if entry is None:
        send_response(sock, "404 Not Found", "text/plain", "Not Found")
        return
    file_path, content_type = entry
    # Streamed in small chunks through one reused buffer, never read whole: a
    # Pico W (RP2040) has far less free heap than a Pico 2 W once WiFi is up,
    # and holding the ~27KB page — plus a second copy with the headers joined
    # on — fails there with MemoryError.
    try:
        size = os.stat(file_path)[6]
        f = open(file_path, "rb")
    except OSError as e:
        print(f"Could not read {file_path}: {e}")
        send_response(
            sock, "500 Internal Server Error", "text/plain", "Internal Server Error"
        )
        return
    # From here a failure is the socket's, and headers may already be out —
    # no 500 after them; the main loop logs it and closes the connection.
    with f:
        headers = (
            "HTTP/1.1 200 OK\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {size}\r\n"
            "Connection: close\r\n"
            "\r\n"
        )
        send_all(sock, headers.encode("utf8"))
        view = memoryview(file_buffer)
        while True:
            n = f.readinto(file_buffer)
            if not n:
                break
            send_all(sock, view[:n])


def send_status(sock):
    """The board's state as JSON. "device" is what a network scan looks for."""
    try:
        rssi = wifi.radio.ap_info.rssi
    except Exception:  # ap_info is None for a moment while reconnecting
        rssi = None
    status = {
        "device": "pico-hid",
        "id": board_id,
        "hostname": f"{board_id}.local",
        "ip": str(wifi.radio.ipv4_address),
        "ssid": wifi_ssid,
        "rssi": rssi,
        "usb": supervisor.runtime.usb_connected,
        "uptime": int(time.monotonic() - started_at),
        # Why it last came up: WATCHDOG means it hung and reset itself.
        "reset_reason": reset_reason,
        "watchdog": wdt is not None,
        "reboot": True,  # takes POST /api/reboot
        "update": True,  # takes /api/update (update.sh over the network)
        "commands": command_count,
        "automove": auto_move_enabled,
        "automove_interval": mouse_move_interval,
        "mouse_absolute": absolute_mouse is not None,
        # Takes DRAG and DRAG_TO, with a hold and a stay: Pob asks before
        # sending one, and drags older firmware a command at a time.
        "drag": True,
        # Takes drag=x,y,t;… — a whole recorded path — when positioning
        # absolutely.
        "drag_path": True,
        "screen": [screen_width, screen_height] if absolute_mouse else None,
        # Takes POST /api/screen: Pob sets the size itself rather than asking
        # for settings.toml to be edited.
        "screen_set": absolute_device is not None,
        "circuitpython": ".".join(str(n) for n in sys.implementation.version[:3]),
    }
    send_response(sock, "200 OK", "application/json", json.dumps(status))


# Seq token of the most recently executed command. The web UI retries a
# command when the response got lost even though the request may have run —
# a repeat of this token identifies such a retry so it isn't run twice.
last_seq = None


def hard_reset(reason):
    """Let go of everything held on the target, then reset the board: boot.py
    and code.py run again from power-up, WiFi included."""
    print(reason)
    keyboard.release_all()
    mouse.release_all()
    time.sleep(0.5)  # let a reply leave and the line reach the console
    microcontroller.reset()


# Updating over the network: what update.sh does when the board isn't plugged
# into this machine. Files are staged in UPDATE_DIR first, one PUT each, and
# only moved into place by /api/update/apply, so an upload that breaks off
# halfway leaves the running files as they were. boot.py has the filesystem
# writable from here; a host with the drive mounted sees the new files once
# the reset that follows remounts it.
UPDATE_DIR = "/.update"
UPDATE_FILES = ("code.py", "boot.py", "settings.toml")
UPDATE_FOLDERS = ("public/", "lib/")


def is_dir(path):
    return os.stat(path)[0] & 0x4000


def make_dirs(path):
    built = ""
    for part in path.split("/"):
        if part:
            built += "/" + part
            try:
                os.mkdir(built)
            except OSError:  # already there
                pass


def remove_tree(path):
    try:
        names = os.listdir(path)
    except OSError:  # not there
        return
    for name in names:
        feed()
        child = path + "/" + name
        if is_dir(child):
            remove_tree(child)
        else:
            os.remove(child)
    os.rmdir(path)


def update_target(name):
    """The file a PUT may stage, from what follows /api/update/ — or None."""
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if name in UPDATE_FILES:
        return name
    for folder in UPDATE_FOLDERS:
        if name.startswith(folder):
            return name
    return None


def stage_file(sock, name, rest, length):
    """Stream a PUT's body into UPDATE_DIR/name. Written under a .part name
    and renamed when complete, so a cut-off upload never looks staged."""
    stat = os.statvfs("/")
    if length > stat[0] * stat[3] - 4096:  # block size × free blocks, less a margin
        send_response(sock, "507 Insufficient Storage", "text/plain", "Not enough space on the board")
        return
    staged = UPDATE_DIR + "/" + name
    make_dirs(staged.rsplit("/", 1)[0])
    part = staged + ".part"
    received = 0
    try:
        with open(part, "wb") as f:
            if rest:
                f.write(rest)
                received = len(rest)
            view = memoryview(file_buffer)
            while received < length:
                feed()
                n = sock.recv_into(file_buffer, min(len(file_buffer), length - received))
                if n == 0:
                    break
                f.write(view[:n])
                received += n
        if received < length:
            raise OSError(f"got {received} of {length} bytes")
        try:
            os.remove(staged)
        except OSError:
            pass
        os.rename(part, staged)
    except Exception as e:
        try:
            os.remove(part)
        except OSError:
            pass
        print(f"Update: staging {name} failed: {e}")
        send_response(sock, "500 Internal Server Error", "text/plain", f"Staging {name} failed: {e}")
        return
    print(f"Update: staged {name} ({length} bytes)")
    send_response(sock, "200 OK", "text/plain", f"Staged {name} ({length} bytes)")


def apply_staged(src, dest, moved):
    """Move every file under src to the same place under dest."""
    for name in os.listdir(src):
        feed()
        source = src + "/" + name
        target = dest + "/" + name
        if is_dir(source):
            make_dirs(target)
            apply_staged(source, target, moved)
        else:
            try:
                os.remove(target)  # FAT's rename won't replace a file
            except OSError:
                pass
            os.rename(source, target)
            moved.append(target[1:])


# Losing the network while running. Every WIFI_CHECK_S the loop asks whether
# the radio is still on the network; dropped off it, the board rejoins in
# place for up to RECONNECT_FOR_S, and hard-resets if it can't — the reset
# then comes up on a fresh boot, which goes on trying without resetting
# again, so a router that is off for an hour costs one reset, not a loop.
#
# The radio can also stay "connected" while nothing gets through, the CYW43
# wedged. So every PING_EVERY_S it pings the gateway, and PING_FAILS_MAX
# misses in a row reset the board — but only a gateway that has answered
# once: one that ignores pings says nothing about the board.
WIFI_CHECK_S = 5
RECONNECT_FOR_S = 60
PING_EVERY_S = 30
PING_FAILS_MAX = 3
last_wifi_check = time.monotonic()
last_ping = 0
ping_fails = 0
gateway_answers = False


def wifi_connected():
    try:
        return wifi.radio.connected and wifi.radio.ipv4_address is not None
    except AttributeError:  # older CircuitPython without radio.connected
        return wifi.radio.ipv4_address is not None


def gateway_ok(now):
    global last_ping, ping_fails, gateway_answers
    if now - last_ping < PING_EVERY_S:
        return True
    last_ping = now
    try:
        gateway = wifi.radio.ipv4_gateway
        answered = gateway is not None and wifi.radio.ping(gateway, timeout=1) is not None
    except Exception:
        answered = False
    if answered:
        gateway_answers = True
        ping_fails = 0
        return True
    if not gateway_answers:
        return True
    ping_fails += 1
    print(f"WiFi: gateway did not answer a ping ({ping_fails}/{PING_FAILS_MAX})")
    return ping_fails < PING_FAILS_MAX


def reconnect_wifi():
    """Back on the network in place if it can be — no reset, so the target
    keeps its USB devices — or a hard reset if not."""
    message = "WiFi: lost the network, reconnecting"
    print(message)
    write_error_file(message)
    deadline = time.monotonic() + RECONNECT_FOR_S
    while time.monotonic() < deadline:
        feed()
        try:
            # timeout under the watchdog's, so a slow attempt isn't a hang
            wifi.radio.connect(wifi_ssid, wifi_password, timeout=5)
        except Exception as e:
            print(f"WiFi: reconnect failed: {e}")
            nap(2)
            continue
        if str(wifi.radio.ipv4_address) != str(ip_address):
            # ip.txt, mDNS and the listening socket all have the old one
            hard_reset(
                f"WiFi: back on a new IP ({wifi.radio.ipv4_address}) -- hard-resetting"
            )
        print("WiFi: reconnected")
        try:
            os.remove("/error.txt")
        except OSError:
            pass
        return
    hard_reset(f"WiFi: not back after {RECONNECT_FOR_S}s -- hard-resetting")


# Started last, once everything above has come up: the WiFi connect can
# legitimately take longer than the timeout. Every pass of the loop below
# feeds it — accept() times out each second even when nothing arrives — and so
# does anything inside that can run long.
try:
    from watchdog import WatchDogMode

    wdt = microcontroller.watchdog
    wdt.timeout = WATCHDOG_TIMEOUT
    wdt.mode = WatchDogMode.RESET
    print(f"Watchdog: on, resets after {WATCHDOG_TIMEOUT}s without a feed")
except Exception as e:
    wdt = None
    print(f"Watchdog: unavailable ({e})")

# The finally stops the watchdog whenever code.py ends — Ctrl-C (stop.sh,
# reboot.sh), an auto-reload after a file is saved — or it would reset the
# board from under the REPL, or under a reload still connecting to WiFi.
try:
    while True:
        feed()
        current_time = time.monotonic()
        service_led()

        if current_time - last_wifi_check >= WIFI_CHECK_S:
            last_wifi_check = current_time
            if not wifi_connected():
                reconnect_wifi()
            elif not gateway_ok(current_time):
                hard_reset("WiFi: the gateway stopped answering -- hard-resetting")

        client_socket = None
        try:
            client_socket, client_address = server_socket.accept()
            led_on()
            # The accepted socket inherits the listener's 1s timeout, meant for
            # polling accept(). Don't jump straight to a long timeout: Safari
            # (iOS above all) opens speculative connections it never sends a byte
            # on, and this single-threaded loop would sit blocked on each one
            # while real requests queue behind it. So 0.5s for the first byte;
            # read_request() relaxes to 5s once data is actually flowing.
            client_socket.settimeout(0.5)

            request_str, rest, content_length = read_request(client_socket)

            request_line = request_str.split("\r\n", 1)[0]
            request_parts = request_line.split(" ")
            method = request_parts[0] if request_parts else ""
            path = request_parts[1] if len(request_parts) > 1 else "/"
            # A page is the same page with a query or a slash after it.
            path = path.split("?")[0].rstrip("/") or "/"
            body = request_str.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in request_str else ""

            print(f"{method} {path}{' ' + body if body else ''} from {client_address[0]}")

            if not request_str:
                pass  # closed without asking for anything; nobody to answer
            elif method == "GET" and path == STATUS_PATH:
                send_status(client_socket)
            elif method == "PUT" and path.startswith(UPDATE_PATH + "/"):
                name = update_target(path[len(UPDATE_PATH) + 1 :])
                if name is None:
                    send_response(
                        client_socket,
                        "403 Forbidden",
                        "text/plain",
                        "Only code.py, boot.py, settings.toml, public/ and lib/ can be updated",
                    )
                else:
                    stage_file(client_socket, name, rest, content_length)
            elif method == "GET" and path not in (CONTROL_PATH, REBOOT_PATH, SCREEN_PATH):
                serve_static(client_socket, path)
            elif method != "POST":
                send_response(
                    client_socket,
                    "405 Method Not Allowed",
                    "text/plain",
                    "Method Not Allowed",
                )
            elif path == REBOOT_PATH:
                # POST only, so a browser prefetching the address can't set it
                # off. Answer first: once reset, nothing is left to reply.
                send_response(client_socket, "200 OK", "text/plain", "Rebooting")
                client_socket.close()
                client_socket = None
                hard_reset(f"Reboot requested by {client_address[0]} -- hard-resetting")
            elif path == SCREEN_PATH:
                size = parse_screen(body)
                if size is None:
                    send_response(
                        client_socket,
                        "400 Bad Request",
                        "text/plain",
                        f"Send the screen size as WIDTHxHEIGHT, e.g. 1920x1080 (each 1 to {MAX_SCREEN_SIDE})",
                    )
                else:
                    error = set_screen(*size)
                    if error:
                        send_response(client_socket, "409 Conflict", "text/plain", error)
                    else:
                        send_response(client_socket, "200 OK", "text/plain", f"Screen {size[0]}x{size[1]}")
            elif path == UPDATE_PATH + "/start":
                remove_tree(UPDATE_DIR)
                os.mkdir(UPDATE_DIR)
                print(f"Update: started by {client_address[0]}")
                send_response(client_socket, "200 OK", "text/plain", "Ready")
            elif path == UPDATE_PATH + "/apply":
                moved = []
                try:
                    apply_staged(UPDATE_DIR, "", moved)
                    remove_tree(UPDATE_DIR)
                except OSError as e:
                    message = f"Update: applying failed after {len(moved)} files: {e}"
                    print(message)
                    write_error_file(message)
                    send_response(client_socket, "500 Internal Server Error", "text/plain", message)
                else:
                    if moved:
                        summary = "Updated " + ", ".join(moved) + " -- rebooting"
                        send_response(client_socket, "200 OK", "text/plain", summary)
                        client_socket.close()
                        client_socket = None
                        hard_reset(f"Update: {summary}")
                    send_response(
                        client_socket,
                        "409 Conflict",
                        "text/plain",
                        "Nothing staged: POST /api/update/start, then PUT the files",
                    )
            elif path != CONTROL_PATH:
                send_response(
                    client_socket,
                    "404 Not Found",
                    "text/plain",
                    "Not Found - POST commands to /api/control",
                )
            else:
                # Reply before running the command: HID actions are slow on
                # purpose and the caller doesn't need a result, so answering
                # afterwards just surfaces as "Failed to fetch" in the browser
                # even though the command ran fine.
                send_response(client_socket, "200 OK", "text/plain", "OK")
                client_socket.close()
                client_socket = None

                # Commands from the web UI carry a "seq=<token>&" prefix; commands
                # sent without one (curl, the Go client) always execute.
                duplicate = False
                if body.startswith("seq="):
                    parts = body.split("&", 1)
                    seq = parts[0][4:]
                    body = parts[1] if len(parts) > 1 else ""
                    duplicate = seq == last_seq
                    last_seq = seq

                if not duplicate:
                    command_count += 1

                if duplicate:
                    print(f"Duplicate command (seq {last_seq}), skipping")

                # "," separates keys pressed one after another, "+" joins keys
                # held together as a chord: "CTRL+c" or "CTRL+c,CTRL+v".
                elif body.startswith("keycode="):
                    for chord in body.split("=", 1)[1].strip().split(","):
                        press_chord(chord)
                        feed()

                # "," separates consumer-control taps sent one after another.
                # These don't chord — the HID consumer report carries one usage
                # at a time, and none of them mean anything held together.
                elif body.startswith("consumer="):
                    for name in body.split("=", 1)[1].strip().split(","):
                        name = name.strip()
                        code = consumer_map.get(name)
                        if code is None:
                            print(f"Invalid consumer control: {name}")
                            continue
                        consumer_control.send(code)
                        time.sleep(key_wt)
                        feed()

                elif body.startswith("typing="):
                    # No strip() here: fetch bodies arrive exact, and a lone or
                    # trailing space is a real keystroke — the web UI's mirror
                    # mode sends each space as its own typing= command.
                    text = body.split("=", 1)[1]
                    print(f"Typing text: {text}")
                    type_text(text)

                elif body.startswith("automove="):
                    command = body.split("=", 1)[1].strip()
                    if command == "START":
                        auto_move_enabled = True
                        last_mouse_move_time = current_time
                        print("Auto mouse movement started")
                    elif command == "STOP":
                        auto_move_enabled = False
                        print("Auto mouse movement stopped")
                    else:
                        print(f"Invalid automove command: {command}")

                elif body.startswith("drag="):
                    if absolute_mouse:
                        try:
                            drag_path(body.split("=", 1)[1])
                        except ValueError:
                            print("Invalid drag path")
                            mouse.release(Mouse.LEFT_BUTTON)
                    else:
                        print("drag= needs MOUSE_ABSOLUTE=1, SCREEN_WIDTH, SCREEN_HEIGHT and a hard reset")

                elif body.startswith("mouse="):
                    action, x, y, extra = parse_mouse(body.split("=", 1)[1].strip())
                    print(f"Mouse event: {action} ({x},{y}){' ' + str(extra) if extra else ''}")
                    # A relative move leaves the cursor somewhere MOVE_TO did not
                    # put it, so DRAG_TO no longer knows where it starts from.
                    if action not in ("MOVE_TO", "DRAG_TO", "SCROLL") and (x or y):
                        absolute_at = None
                    # The pre-click sleep lets the host settle after a real move;
                    # clicking in place (0,0) — all the web UI ever sends — skips
                    # it, so a click lands the moment the command arrives.
                    if action == "CLICK":
                        if x or y:
                            mouse.move(x, y)
                            time.sleep(wt)
                        mouse.click(Mouse.LEFT_BUTTON)
                        time.sleep(wt)
                    elif action == "RIGHT_CLICK":
                        if x or y:
                            mouse.move(x, y)
                            time.sleep(wt)
                        mouse.click(Mouse.RIGHT_BUTTON)
                        time.sleep(wt)
                    elif action == "DOUBLE_CLICK":
                        # While the left button is held (a PRESS the web UI ends
                        # with a quick in-place lift), pressing again is a no-op,
                        # so this lands as up, down, up — completing the held
                        # press into a double-click with tight timing.
                        if x or y:
                            mouse.move(x, y)
                            time.sleep(wt)
                        mouse.click(Mouse.LEFT_BUTTON)
                        mouse.click(Mouse.LEFT_BUTTON)
                        time.sleep(wt)
                    elif action == "MOVE_TO":
                        # A point on the screen rather than an offset; the
                        # actions above then act wherever it landed, as on Pob.
                        if absolute_mouse:
                            move_absolute(x, y)
                        else:
                            print("MOVE_TO needs MOUSE_ABSOLUTE=1, SCREEN_WIDTH, SCREEN_HEIGHT and a hard reset")
                    elif action == "MOVE":
                        # No trailing sleep: the web UI's trackpad drag sends many
                        # of these in a row, so latency here is directly felt.
                        mouse.move(x, y)
                    elif action == "PRESS":
                        # Hold the left button down until RELEASE; MOVEs in
                        # between become a drag. No sleeps: these bracket a
                        # stream of MOVEs, and USB HID keeps events ordered.
                        mouse.move(x, y)
                        mouse.press(Mouse.LEFT_BUTTON)
                    elif action == "RELEASE":
                        mouse.move(x, y)
                        mouse.release(Mouse.LEFT_BUTTON)
                    elif action == "DRAG":
                        drag(x, y, extra)
                    elif action == "DRAG_TO":
                        if absolute_mouse:
                            drag_to(x, y, extra)
                        else:
                            print("DRAG_TO needs MOUSE_ABSOLUTE=1, SCREEN_WIDTH, SCREEN_HEIGHT and a hard reset")
                    elif action == "SCROLL":
                        # Wheel notches in y; positive scrolls up. Coalesced
                        # client-side like MOVE, so no trailing sleep either.
                        mouse.move(0, 0, y)
                    else:
                        print(f"Invalid mouse action: {action}")

        except Exception as e:
            # errno 116 (ETIMEDOUT) is the accept() poll finding no connection,
            # or an accepted connection that never sent a byte (browsers abandon
            # speculative connections). getattr because not every exception has
            # an errno.
            if getattr(e, "errno", None) == 116:
                pass
            else:
                message = f"An unexpected error occurred: {e}"
                print(message)
                write_error_file(message)
        finally:
            # Always close the client socket — each leaked socket is gone for
            # good, and an exhausted pool stops the server accepting entirely.
            if client_socket is not None:
                client_socket.close()

        if auto_move_enabled and current_time - last_mouse_move_time >= mouse_move_interval:
            mouse.move(1, 0)
            time.sleep(wt)
            mouse.move(-1, 0)
            last_mouse_move_time = current_time
finally:
    if wdt is not None:
        try:
            wdt.deinit()
        except Exception:
            pass
