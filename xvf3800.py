#!/usr/bin/env python3
"""USB telemetry from the Seeed reSpeaker XVF3800."""

import ctypes as C
from ctypes.util import find_library
import math
import os
import struct
import time


COMMANDS = {
    "DOA_VALUE": (20, 18, "HH"),
    "AEC_AECCONVERGED": (33, 3, "i"),
    "AEC_AECPATHCHANGE": (33, 0, "i"),
    "AEC_RT60": (33, 9, "f"),
    "AEC_AZIMUTH_VALUES": (33, 75, "4f"),
    "AEC_SPENERGY_VALUES": (33, 80, "4f"),
    "PP_AGCGAIN": (17, 13, "f"),
    "AUDIO_MGR_SYS_DELAY": (35, 26, "i"),
    "I2S_INACTIVE": (35, 24, "B"),
    "AEC_CURRENT_IDLE_TIME": (33, 77, "I"),
}
COEFFICIENTS = "SPECIAL_CMD_AEC_FILTER_COEFFS"


class USBError(OSError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class AECRestoreError(USBError):
    pass


class XVF3800:
    def __init__(self, vid, pid):
        library = os.environ.get("XVF_LIBUSB") or find_library("usb-1.0")
        if not library:
            for candidate in ("/opt/homebrew/lib/libusb-1.0.dylib",
                              "/usr/local/lib/libusb-1.0.dylib"):
                if os.path.isfile(candidate):
                    library = candidate
                    break
        if not library:
            raise USBError("libusb 1.0 is required. On macOS, run brew install libusb.")
        try:
            self.usb = C.CDLL(library)
        except OSError as exc:
            raise USBError(f"Could not load {library}: {exc}") from exc
        bindings = {
            "init": ([C.POINTER(C.c_void_p)], C.c_int),
            "exit": ([C.c_void_p], None),
            "open_device_with_vid_pid": ([C.c_void_p, C.c_uint16, C.c_uint16], C.c_void_p),
            "close": ([C.c_void_p], None),
            "error_name": ([C.c_int], C.c_char_p),
            "control_transfer": (
                [C.c_void_p, C.c_uint8, C.c_uint8, C.c_uint16, C.c_uint16,
                 C.c_void_p, C.c_uint16, C.c_uint], C.c_int
            ),
        }
        for name, (arguments, result) in bindings.items():
            function = getattr(self.usb, "libusb_" + name)
            function.argtypes = arguments
            function.restype = result
        self.context = C.c_void_p()
        self.check(self.usb.libusb_init(C.byref(self.context)))
        self.handle = self.usb.libusb_open_device_with_vid_pid(self.context, vid, pid)
        if not self.handle:
            self.usb.libusb_exit(self.context)
            raise USBError(f"Could not open USB {vid:04x}:{pid:04x}; check connection and USB access.")

    def close(self):
        self.usb.libusb_close(self.handle)
        self.usb.libusb_exit(self.context)

    def check(self, count):
        if count < 0:
            raise USBError(self.usb.libusb_error_name(count).decode("ascii"), count)
        return count

    def transfer(self, request, resource, command, buffer):
        return self.check(self.usb.libusb_control_transfer(
            self.handle, request, 0, command, resource, buffer, len(buffer), 180
        ))

    def read(self, resource, command, fmt):
        layout = struct.Struct("<" + fmt)
        buffer = C.create_string_buffer(layout.size + 1)
        for attempt in range(4):
            count = self.transfer(0xC0, resource, command | 0x80, buffer)
            if not count:
                raise USBError("Empty control response")
            status = buffer.raw[0]
            if status == 0x40 and attempt < 3:
                time.sleep(0.006)
                continue
            if status != 0:
                raise USBError(f"Firmware status 0x{status:02x}")
            if count != len(buffer):
                raise USBError(f"Expected {len(buffer)} bytes, received {count}")
            values = layout.unpack_from(buffer, 1)
            if any(not math.isfinite(value) for value in values):
                raise USBError("Firmware returned a non-finite value")
            return values[0] if len(values) == 1 else values

    def write(self, resource, command, fmt, *values):
        payload = struct.pack("<" + fmt, *values)
        buffer = C.create_string_buffer(payload, len(payload))
        if self.transfer(0x40, resource, command, buffer) != len(payload):
            raise USBError(f"Incomplete USB write for resource {resource}, command {command}")

    def filter_snapshot(self, far, mic, stop):
        """Use the XMOS snapshot sequence and restore the original bypass state."""
        length = self.read(33, 93, "i")
        if not 0 < length <= 65536:
            raise USBError(f"Invalid AEC filter length {length}")
        bypass = self.read(33, 70, "B")
        if bypass not in (0, 1):
            raise USBError(f"Unexpected AEC bypass state {bypass}")

        taps = []
        try:
            if bypass == 0:
                self.write(33, 70, "B", 1)
            self.write(33, 90, "ii", far, mic)
            for offset in range(0, length, 15):
                if stop.is_set():
                    return None
                self.write(33, 91, "i", offset)
                taps.extend(self.read(33, 92, "15f"))
            return taps[:length]
        finally:
            try:
                if len(taps) < length:
                    self.write(33, 94, "i", 0)
            finally:
                if bypass == 0:
                    try:
                        self.write(33, 70, "B", bypass)
                        if self.read(33, 70, "B") != bypass:
                            raise USBError("Device did not confirm restored AEC state")
                    except USBError as exc:
                        raise AECRestoreError(
                            f"Could not restore AEC bypass: {exc}", exc.code
                        ) from exc
