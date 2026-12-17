import os
import storage
import usb_hid

# Remount the CIRCUITPY filesystem so that code.py (CircuitPython) can WRITE
# to it (needed for ip.txt / hostname.txt / error.txt). By default this
# would make the drive READ-ONLY to the PC; disable_concurrent_write_protection
# keeps it writable from both sides. Tradeoff: if the PC and the board happen
# to write at the exact same instant, the filesystem could get corrupted.
# Acceptable here since the board only writes briefly at boot / on a fatal
# error, not continuously.
storage.remount("/", readonly=False, disable_concurrent_write_protection=True)

# Absolute mouse positioning (MOUSE_ABSOLUTE=1 in settings.toml, together with
# SCREEN_WIDTH and SCREEN_HEIGHT, which code.py checks). The standard
# CircuitPython mouse is relative only, so this adds a second pointer, next to
# the default devices, that reports a position from 0 to 32767 on each axis.
# USB devices can only be declared here, so changing the setting takes a hard
# reset (./reboot.sh), not just a reload of code.py.
#
# The buttons are declared because hosts use them to recognise a mouse, but
# code.py always presses through the standard mouse and reports them as up.
ABSOLUTE_MOUSE_DESCRIPTOR = bytes(
    (
        0x05, 0x01,        # Usage Page (Generic Desktop)
        0x09, 0x02,        # Usage (Mouse)
        0xA1, 0x01,        # Collection (Application)
        0x85, 0x04,        #   Report ID (4) - the defaults use 1 to 3
        0x09, 0x01,        #   Usage (Pointer)
        0xA1, 0x00,        #   Collection (Physical)
        0x05, 0x09,        #     Usage Page (Button)
        0x19, 0x01,        #     Usage Minimum (1)
        0x29, 0x03,        #     Usage Maximum (3)
        0x15, 0x00,        #     Logical Minimum (0)
        0x25, 0x01,        #     Logical Maximum (1)
        0x75, 0x01,        #     Report Size (1)
        0x95, 0x03,        #     Report Count (3)
        0x81, 0x02,        #     Input (Data, Variable, Absolute)
        0x75, 0x05,        #     Report Size (5)
        0x95, 0x01,        #     Report Count (1)
        0x81, 0x03,        #     Input (Constant) - padding
        0x05, 0x01,        #     Usage Page (Generic Desktop)
        0x09, 0x30,        #     Usage (X)
        0x09, 0x31,        #     Usage (Y)
        0x16, 0x00, 0x00,  #     Logical Minimum (0)
        0x26, 0xFF, 0x7F,  #     Logical Maximum (32767)
        0x75, 0x10,        #     Report Size (16)
        0x95, 0x02,        #     Report Count (2)
        0x81, 0x02,        #     Input (Data, Variable, Absolute)
        0xC0,              #   End Collection
        0xC0,              # End Collection
    )
)

if str(os.getenv("MOUSE_ABSOLUTE") or "0").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
):
    absolute_mouse = usb_hid.Device(
        report_descriptor=ABSOLUTE_MOUSE_DESCRIPTOR,
        usage_page=0x01,
        usage=0x02,
        report_ids=(4,),
        in_report_lengths=(5,),  # buttons, x (2 bytes), y (2 bytes)
        out_report_lengths=(0,),
    )
    # The standard mouse stays ahead of it: adafruit_hid's Mouse takes the
    # first device with the mouse usage.
    usb_hid.enable(
        (
            usb_hid.Device.KEYBOARD,
            usb_hid.Device.MOUSE,
            usb_hid.Device.CONSUMER_CONTROL,
            absolute_mouse,
        )
    )
