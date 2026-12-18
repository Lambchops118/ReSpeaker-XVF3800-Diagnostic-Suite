"""Live waveform preview and optional WAV export for the reSpeaker USB input."""

from array import array
from collections import deque
from contextlib import ExitStack, contextmanager
import ctypes as C
from ctypes.util import find_library
from datetime import datetime
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
from tempfile import mkdtemp
from threading import Event, Thread
import time
import tkinter as tk
from tkinter import filedialog, ttk
import wave

from xvf3800 import USBError, XVF3800


class DeviceInfo(C.Structure):
    _fields_ = [
        ("version", C.c_int), ("name", C.c_char_p), ("host_api", C.c_int),
        ("inputs", C.c_int), ("outputs", C.c_int),
        ("low_input_latency", C.c_double), ("low_output_latency", C.c_double),
        ("high_input_latency", C.c_double), ("high_output_latency", C.c_double),
        ("sample_rate", C.c_double),
    ]


class StreamParameters(C.Structure):
    _fields_ = [
        ("device", C.c_int), ("channel_count", C.c_int), ("sample_format", C.c_ulong),
        ("latency", C.c_double), ("host_info", C.c_void_p),
    ]


class AudioError(OSError):
    pass


class PortAudio:
    INPUT_OVERFLOWED = -9981

    def __init__(self):
        library = os.environ.get("XVF_PORTAUDIO") or find_library("portaudio")
        if not library:
            library = next((str(path) for path in (
                Path("/opt/homebrew/lib/libportaudio.dylib"),
                Path("/usr/local/lib/libportaudio.dylib"),
            ) if path.is_file()), None)
        if not library:
            raise AudioError("PortAudio is required for live audio. On macOS, run brew install portaudio.")
        self.api = C.CDLL(library)
        for name, arguments, result in (
            ("Initialize", [], C.c_int),
            ("Terminate", [], C.c_int),
            ("GetDeviceCount", [], C.c_int),
            ("GetDeviceInfo", [C.c_int], C.POINTER(DeviceInfo)),
            ("GetErrorText", [C.c_int], C.c_char_p),
            ("OpenStream", [C.POINTER(C.c_void_p), C.POINTER(StreamParameters), C.c_void_p,
                            C.c_double, C.c_ulong, C.c_ulong, C.c_void_p, C.c_void_p], C.c_int),
            ("StartStream", [C.c_void_p], C.c_int),
            ("CloseStream", [C.c_void_p], C.c_int),
            ("GetStreamReadAvailable", [C.c_void_p], C.c_long),
            ("ReadStream", [C.c_void_p, C.c_void_p, C.c_ulong], C.c_int),
        ):
            function = getattr(self.api, "Pa_" + name)
            function.argtypes = arguments
            function.restype = result

    def check(self, result):
        if result < 0:
            raise AudioError(self.api.Pa_GetErrorText(result).decode(errors="replace"))
        return result

    @contextmanager
    def input_stream(self):
        self.check(self.api.Pa_Initialize())
        stream = C.c_void_p()
        try:
            matches = []
            for index in range(self.check(self.api.Pa_GetDeviceCount())):
                pointer = self.api.Pa_GetDeviceInfo(index)
                if not pointer:
                    continue
                device = pointer.contents
                name = device.name.decode(errors="replace").lower()
                if device.inputs and ("respeaker" in name or "xvf3800" in name):
                    matches.append((index, device))
            if not matches:
                raise AudioError("No reSpeaker input found. Check USB and microphone access.")
            if len(matches) > 1:
                raise AudioError("Multiple reSpeaker audio inputs found. Connect just the board to preview.")
            index, device = matches[0]
            parameters = StreamParameters(index, device.inputs, 1, device.low_input_latency, None)
            self.check(self.api.Pa_OpenStream(
                C.byref(stream), C.byref(parameters), None, device.sample_rate, 0, 0, None, None
            ))
            self.check(self.api.Pa_StartStream(stream))
            yield stream, device.inputs, round(device.sample_rate)
        finally:
            if stream:
                self.api.Pa_CloseStream(stream)
            self.api.Pa_Terminate()

    def read(self, stream, channels):
        frames = min(2048, self.check(self.api.Pa_GetStreamReadAvailable(stream)))
        if not frames:
            return None
        samples = (C.c_float * (frames * channels))()
        result = self.api.Pa_ReadStream(stream, samples, frames)
        if result != self.INPUT_OVERFLOWED:
            self.check(result)
        return samples


AUDIO_ROUTES = ((15, "2B"), (19, "2B"), (28, "2B"), (29, "2B"), (30, "2B"), (31, "2B"))
BEAM_NAMES = ("Beam 1", "Beam 2", "Free-running beam", "Auto-select beam")


def channel_labels(device, channels):
    try:
        packed = device.read(35, 13, "2B")
    except USBError:
        packed = ()
    asr = None
    labels = []
    for index in range(channels):
        name = f"USB {index + 1}"
        if index < 2:
            name += (" (L)", " (R)")[index]
        signal = "Route unavailable"
        if index < len(AUDIO_ROUTES):
            if index < len(packed) and packed[index]:
                signal = "Packed audio"
            else:
                try:
                    route, source = device.read(35, *AUDIO_ROUTES[index])
                except USBError:
                    pass
                else:
                    if route == 7 and asr is None:
                        try:
                            asr = device.read(33, 35, "i")
                        except USBError:
                            asr = -1
                    signal = describe_route(route, source, asr)
        labels.append(f"{name} · {signal}")
    return labels


def describe_route(route, source, asr):
    if route == 0:
        return "Muted"
    if route == 1 and source < 4:
        return f"Raw mic {source + 1}"
    if route in (3, 11) and source < 4:
        return f"Amplified mic {source + 1}"
    if route == 6 and source < len(BEAM_NAMES):
        return f"Processed audio ({BEAM_NAMES[source]})"
    if route == 7 and source < len(BEAM_NAMES):
        if asr == 1:
            return f"Speech recognition (ASR) · {BEAM_NAMES[source]}"
        if asr == 0:
            return f"AEC residual · Mic {source + 1}"
        return "Speech recognition / AEC residual"
    if route == 8 and source < 2:
        return "Conference audio (processed)"
    return f"Device route {route}/{source}"


class RouteRestoreError(AudioError):
    pass


@contextmanager
def preview_route(device, mic):
    if mic is None:
        yield
        return
    if device.read(35, 13, "2B")[0]:
        raise AudioError("USB channel 1 is packed. Raw preview requires its normal unpacked mode.")
    original = device.read(35, 15, "2B")
    requested = (1, mic)
    if original == requested:
        yield
        return
    try:
        device.write(35, 15, "2B", *requested)
        if device.read(35, 15, "2B") != requested:
            raise AudioError("The device did not confirm the raw microphone route.")
        yield
    finally:
        try:
            current = device.read(35, 15, "2B")
            if current == requested:
                device.write(35, 15, "2B", *original)
                if device.read(35, 15, "2B") != original:
                    raise USBError("The device did not confirm the restored route.")
        except USBError as exc:
            raise RouteRestoreError(
                f"Could not restore USB channel 1: {exc}. Reconnect the reSpeaker to reload its saved routing."
            ) from exc


def pcm32(samples):
    data = array("i", (
        max(-2147483648, min(2147483647, round(sample * 2147483648)))
        if math.isfinite(sample) else 0
        for sample in samples
    ))
    if sys.byteorder == "big":
        data.byteswap()
    return data.tobytes()


class WaveClip:
    """Write the same capture blocks to two mono WAVs at the input sample rate."""

    def __init__(self, parent, rate, source):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.folder = Path(mkdtemp(prefix=f"xvf3800-{source}-{stamp}-", dir=parent))
        self.paths = [self.folder / f"usb-{channel}.wav" for channel in (1, 2)]
        self.files = ExitStack()
        self.writers = []
        self.frames = 0
        try:
            for path in self.paths:
                stream = self.files.enter_context(path.open("xb"))
                writer = self.files.enter_context(wave.open(stream, "wb"))
                writer.setparams((1, 4, rate, 0, "NONE", "not compressed"))
                self.writers.append(writer)
        except (OSError, wave.Error):
            self.discard()
            raise

    def write(self, channels):
        left, right = channels[:2]
        self.writers[0].writeframesraw(pcm32(left))
        self.writers[1].writeframesraw(pcm32(right))
        self.frames += len(left)

    def finish(self):
        if not self.frames:
            self.discard()
            return False
        self.files.close()
        return True

    def discard(self):
        try:
            self.files.close()
        finally:
            for path in self.paths:
                path.unlink(missing_ok=True)
            self.folder.rmdir()


class Capture:
    def __init__(self, args, mic):
        self.args = args
        self.mic = mic
        self.stop = Event()
        self.info = None
        self.waveforms = None
        self.error = None
        self.record_requests = SimpleQueue()
        self.record_updates = SimpleQueue()
        self.clip = None
        self.thread = Thread(target=self.run, name="USB audio preview")
        self.thread.start()

    def run(self):
        try:
            if self.args.demo:
                self.demo()
            else:
                self.live()
        except OSError as exc:
            self.error = str(exc)
            if isinstance(exc, RouteRestoreError):
                print(self.error, file=sys.stderr, flush=True)
        finally:
            self.finish_recording()

    def update_recording(self, rate):
        try:
            folder = self.record_requests.get_nowait()
        except Empty:
            return
        if folder is None:
            self.finish_recording()
            return
        source = "usb" if self.mic is None else f"raw-mic-{self.mic + 1}"
        if self.args.demo:
            source = f"demo-{source}"
        try:
            self.clip = WaveClip(folder, rate, source)
        except (OSError, wave.Error) as exc:
            self.record_updates.put((False, f"Could not start recording: {exc}"))
        else:
            self.record_updates.put((True, f"Recording USB 1 and 2  ·  {self.clip.folder}"))

    def write_recording(self, channels):
        if self.clip is None:
            return
        try:
            self.clip.write(channels)
        except (OSError, wave.Error) as exc:
            clip, self.clip = self.clip, None
            try:
                clip.discard()
            except OSError:
                self.record_updates.put((False, f"Recording failed: {exc}. Incomplete files may remain in {clip.folder}"))
            else:
                self.record_updates.put((False, f"Recording failed: {exc}"))

    def finish_recording(self):
        if self.clip is None:
            return
        clip, self.clip = self.clip, None
        try:
            saved = clip.finish()
        except (OSError, wave.Error) as exc:
            message = f"Could not finalize the WAV files in {clip.folder}: {exc}"
            print(message, file=sys.stderr, flush=True)
        else:
            message = f"Saved usb-1.wav and usb-2.wav in {clip.folder}" if saved else "No samples recorded."
            if saved:
                print(message, flush=True)
        self.record_updates.put((False, message))

    def live(self):
        audio = PortAudio()
        with audio.input_stream() as (stream, channels, rate):
            if self.stop.is_set():
                return
            device = XVF3800(self.args.vid, self.args.pid)
            try:
                with preview_route(device, self.mic):
                    self.info = (rate, channel_labels(device, channels))
                    self.consume(audio, stream, channels, rate)
            finally:
                device.close()

    def consume(self, audio, stream, channels, rate):
        history = [deque(maxlen=rate // 4) for _ in range(channels)]
        last_input = last_update = time.monotonic()
        while not self.stop.wait(0.012):
            self.update_recording(rate)
            data = audio.read(stream, channels)
            now = time.monotonic()
            if data is None:
                if now - last_input > 4:
                    raise AudioError("The reSpeaker audio stream stopped delivering samples.")
                continue
            last_input = now
            channel_samples = [data[channel::channels] for channel in range(channels)]
            for samples, block in zip(history, channel_samples):
                samples.extend(block)
            self.write_recording(channel_samples)
            if now - last_update >= 0.05:
                self.waveforms = tuple(tuple(samples) for samples in history)
                last_update = now

    def demo(self):
        first = ("USB 1 (L) · Simulated conference audio" if self.mic is None
                 else f"USB 1 (L) · Simulated raw mic {self.mic + 1}")
        rate = 16000
        self.info = (rate, [first, "USB 2 (R) · Simulated speech recognition (ASR)"])
        history = [deque(maxlen=rate // 4), deque(maxlen=rate // 4)]
        start = 0
        block_size = rate // 20
        while not self.stop.wait(0.05):
            self.update_recording(rate)
            block = [tuple(
                amplitude * math.sin(i * frequency) * (0.6 + 0.4 * math.sin(i * 0.006))
                for i in range(start, start + block_size)
            ) for amplitude, frequency in ((0.38, 0.092), (0.24, 0.126))]
            start += block_size
            for samples, channel in zip(history, block):
                samples.extend(channel)
            self.waveforms = tuple(tuple(samples) for samples in history)
            self.write_recording(block)


class AudioPreview:
    def __init__(self, root, args):
        self.args = args
        self.capture = None
        self.closing = False
        self.recording = False
        self.record_pending = False
        self.last_folder = Path.cwd()
        self.window = tk.Toplevel(root)
        self.window.title("ReSpeaker USB audio")
        self.window.geometry("850x560")
        self.window.minsize(625, 420)
        toolbar = ttk.Frame(self.window, padding=(12, 8))
        toolbar.pack(fill="x")
        self.mode = ttk.Combobox(
            toolbar, state="readonly", width=28,
            values=("Current USB audio", *(f"Raw mic {mic} → USB 1" for mic in range(1, 5))),
        )
        self.mode.current(0)
        self.mode.pack(side="left", padx=(0, 8))
        self.button = ttk.Button(toolbar, text="Start preview", command=self.toggle)
        self.button.pack(side="left")
        self.zoom = tk.BooleanVar()
        ttk.Checkbutton(toolbar, text="Vertical zoom ×10", variable=self.zoom).pack(side="right")
        self.status = ttk.Label(self.window, padding=(12, 6), wraplength=600,
                                text="Raw mic mode temporarily changes USB channel 1 for other apps too.")
        self.status.pack(fill="x", side="bottom")
        export = ttk.Frame(self.window, padding=(12, 6))
        export.pack(fill="x", side="bottom")
        self.record = ttk.Button(export, text="Record USB 1 + 2",
                                 command=self.toggle_recording, state="disabled")
        self.record.pack(side="left", padx=(0, 10))
        self.clip_status = ttk.Label(export, wraplength=440, text="Export two mono WAV clips")
        self.clip_status.pack(side="left", fill="x", expand=True)
        export.bind("<Configure>", lambda event: self.clip_status.configure(
            wraplength=max(240, event.width - 185)
        ))
        self.canvas = tk.Canvas(self.window, bg="#0d1420", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.after(75, self.refresh)

    @property
    def active(self):
        return self.capture is not None and self.capture.thread.is_alive()

    def close(self):
        self.closing = True
        if self.capture:
            self.capture.stop.set()
        self.button.configure(state="disabled")
        self.record.configure(state="disabled")

    def toggle(self):
        if self.active:
            self.capture.stop.set()
            self.button.configure(text="Stopping…", state="disabled")
        else:
            selection = self.mode.current()
            self.capture = Capture(self.args, None if selection == 0 else selection - 1)
            self.mode.configure(state="disabled")
            self.button.configure(text="Stop preview")
            self.canvas.delete("all")
            self.status.configure(text="Opening reSpeaker audio…")

    def toggle_recording(self):
        capture = self.capture
        if not capture or not self.active or capture.stop.is_set() or self.record_pending:
            return
        if self.recording:
            capture.record_requests.put(None)
            self.clip_status.configure(text="Finalizing WAV files…")
        else:
            if not capture.info or len(capture.info[1]) < 2:
                return
            folder = filedialog.askdirectory(
                parent=self.window, title="Choose a folder for the WAV clips",
                initialdir=self.last_folder, mustexist=True,
            )
            if not folder or self.capture is not capture or not self.active or capture.stop.is_set():
                return
            self.last_folder = Path(folder)
            capture.record_requests.put(self.last_folder)
            self.clip_status.configure(text="Starting recording…")
        self.record_pending = True
        self.record.configure(state="disabled")

    def refresh(self):
        if self.closing and not self.active:
            self.window.destroy()
            return
        if self.capture:
            while True:
                try:
                    self.recording, message = self.capture.record_updates.get_nowait()
                except Empty:
                    break
                self.record_pending = False
                self.clip_status.configure(text=message)
        if self.capture and not self.active:
            error = self.capture.error
            self.mode.configure(state="readonly")
            self.button.configure(text="Start preview", state="normal")
            self.status.configure(text=error or "Preview stopped.")
            self.canvas.delete("all")
            self.capture = None
            self.recording = self.record_pending = False
        elif self.capture and self.capture.info and not self.capture.stop.is_set():
            rate, labels = self.capture.info
            self.status.configure(text=f"{rate:,} Hz  ·  {len(labels)} channels  ·  Last 250 ms")
            if self.capture.waveforms:
                self.draw(labels, self.capture.waveforms)
        can_record = (self.active and not self.capture.stop.is_set() and not self.record_pending
                      and self.capture.waveforms and len(self.capture.waveforms) >= 2)
        self.record.configure(text="Stop and save" if self.recording else "Record USB 1 + 2",
                              state="normal" if can_record else "disabled")
        self.window.after(75, self.refresh)

    def draw(self, labels, waveforms):
        c = self.canvas
        c.delete("all")
        width, height = c.winfo_width(), c.winfo_height()
        if width < 180 or height < 65:
            return
        lane = (height - 16) / len(labels)
        left, right = 14, width - 14
        zoom = 10 if self.zoom.get() else 1
        for i, (label, samples) in enumerate(zip(labels, waveforms)):
            y = 8 + i * lane
            c.create_rectangle(left, y, right, y + lane - 5, fill="#131f2e", outline="#2c4054")
            level = math.sqrt(sum(value * value for value in samples) / len(samples)) if samples else 0
            level_text = f"{20 * math.log10(level):.1f} dBFS RMS" if level > 0 else "−∞ dBFS RMS"
            c.create_text(left + 10, y + 5, text=label, fill="#edf5ff", anchor="nw",
                          font=("TkDefaultFont", 11, "bold"))
            c.create_text(right - 10, y + 6, text=level_text, fill="#a2b6cd", anchor="ne")
            top, bottom = y + 24, y + lane - 9
            center = (top + bottom) / 2
            c.create_line(left + 9, center, right - 9, center, fill="#2c4054")
            bins = max(1, min(300, int(right - left - 20)))
            step = max(1, math.ceil(len(samples) / bins))
            scale = max(1, (bottom - top) / 2)
            for start in range(0, len(samples), step):
                values = samples[start:start + step]
                px = left + 10 + start / max(1, len(samples) - 1) * (right - left - 20)
                low = center - max(-1, min(1, max(values) * zoom)) * scale
                high = center - max(-1, min(1, min(values) * zoom)) * scale
                c.create_line(px, low, px, max(low + 1, high), fill="#60e6dd")
