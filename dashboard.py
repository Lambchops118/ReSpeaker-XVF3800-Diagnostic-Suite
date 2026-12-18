#!/usr/bin/env python3
"""Standalone Tkinter debug dashboard for the USB reSpeaker XVF3800."""

import argparse
from collections import deque
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
from threading import Event, Thread
import time

from xvf3800 import AECRestoreError, COEFFICIENTS, COMMANDS, USBError, XVF3800


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class DemoDevice:
    def __init__(self):
        self.started = time.monotonic()

    def read(self, resource, command, fmt):
        t = time.monotonic() - self.started
        angle = 142 + 105 * math.sin(t / 8)
        voice = int(t % 6 < 4)
        angles = (angle, (angle + 96) % 360, (angle - 55) % 360, angle)
        values = (
            (round(angle), voice), int(t % 12 > 2), int(t % 12 < 0.5),
            0.34 + 0.045 * math.sin(t / 4), tuple(map(math.radians, angles)),
            tuple(voice * weight * (0.72 + 0.26 * math.sin(t * 4 + i))
                  for i, weight in enumerate((0.065, 0.025, 0.042, 0.079))),
            9.0 + 2.5 * math.cos(t / 4), 12, 0,
            int(553_000 + 20_000 * math.sin(t * 3)),
        )
        return dict(zip(COMMANDS.values(), values))[(resource, command, fmt)]

    def filter_snapshot(self, far, mic, stop):
        t = time.monotonic() - self.started
        return [0.19 * math.sin(i * 0.48 + t / 5 + mic)
                * math.exp(-abs(i - 110 - mic * 20) / 68)
                + 0.008 * math.sin(i * 0.133) * math.exp(-i / 950)
                for i in range(3072)]

    def close(self):
        pass


class Collector:
    def __init__(self, args, path):
        self.args = args
        self.path = path
        self.stop = Event()
        self.events = SimpleQueue()
        self.filter_mic = None
        self.worker = Thread(target=self.run, name="USB telemetry")

    def publish(self, log, kind, **fields):
        record = {"time": timestamp(), "type": kind,
                  "source": "demo" if self.args.demo else "usb", **fields}
        log.write(json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n")
        self.events.put(record)

    def run(self):
        try:
            with self.path.open("x", encoding="utf-8", buffering=1) as log:
                self.collect(log)
        except OSError as exc:
            self.events.put({"type": "fatal", "message": str(exc)})

    def collect(self, log):
        period = 1 / self.args.rate
        device = None
        status = None
        last_filter_mic = None
        next_filter = 0.0
        try:
            while not self.stop.is_set():
                started = time.monotonic()
                if device is None:
                    try:
                        if self.args.demo:
                            device = DemoDevice()
                            version = "Simulated data"
                        else:
                            device = XVF3800(self.args.vid, self.args.pid)
                            version = ".".join(map(str, device.read(48, 0, "3B")))
                    except USBError as exc:
                        if device is not None:
                            device.close()
                            device = None
                        message = str(exc)
                        if message != status:
                            self.publish(log, "connection", connected=False, message=message)
                            status = message
                        self.stop.wait(1.0)
                        continue
                    status = None
                    next_filter = 0.0
                    self.publish(log, "connection", connected=True, firmware=version)

                values, errors = {}, {}
                lost = False
                for name, command in COMMANDS.items():
                    if self.stop.is_set():
                        return
                    try:
                        values[name] = device.read(*command)
                    except USBError as exc:
                        values[name] = None
                        errors[name] = str(exc)
                        if exc.code == -4:
                            lost = True
                            break

                if lost or not any(value is not None for value in values.values()):
                    device.close()
                    device = None
                    status = "USB control unavailable. Reconnecting…"
                    self.publish(log, "connection", connected=False, message=status, errors=errors)
                    self.stop.wait(1.0)
                    continue

                self.publish(log, "sample", values=values, errors=errors)
                mic = self.filter_mic
                if mic != last_filter_mic:
                    next_filter = 0.0
                    last_filter_mic = mic
                if mic is not None and started >= next_filter and not self.stop.is_set():
                    try:
                        coefficients = device.filter_snapshot(0, mic, self.stop)
                    except USBError as exc:
                        self.publish(log, "filter", mic=mic, far=0, error=str(exc))
                        if isinstance(exc, AECRestoreError):
                            self.filter_mic = None
                            self.events.put({"type": "filter_stopped", "message": str(exc)})
                    else:
                        if coefficients is not None:
                            self.publish(log, "filter", mic=mic, far=0,
                                         values={COEFFICIENTS: coefficients})
                    next_filter = time.monotonic() + self.args.filter_interval
                self.stop.wait(max(0.0, period - (time.monotonic() - started)))
        finally:
            if device is not None:
                device.close()


BG = "#0d1420"
PANEL = "#131f2e"
LINE = "#2c4054"
TEXT = "#edf5ff"
MUTED = "#a2b6cd"
CYAN = "#60e6dd"
GREEN = "#8aefac"
AMBER = "#ffc879"
RED = "#ff9c9c"
BEAMS = ("#86afff", "#c2a5ff", "#ffc879", "#60e6dd")
BEAM_LABELS = ("Beam 1", "Beam 2", "Free-running", "Auto-select")


class Dashboard:
    def __init__(self, root, tk, ttk, collector):
        self.root = root
        self.collector = collector
        self.latest = {}
        self.history = deque(maxlen=1200)
        self.connection = {}
        self.filter_data = {}
        self.sample_errors = {}
        self.last_sample = ""
        self.message = ""
        self.closing = False
        self.audio_preview = None

        root.title("ReSpeaker XVF3800 Diagnostics")
        root.geometry("1120x780")
        root.minsize(880, 665)
        root.configure(background=BG)

        self.canvas = tk.Canvas(root, bg=BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _: self.draw())
        toolbar = ttk.Frame(root, padding=(18, 5))
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="AEC filter").pack(side="left", padx=(0, 10))
        self.mic = tk.StringVar(value="Mic 1")
        box = ttk.Combobox(toolbar, textvariable=self.mic, state="readonly",
                           values=("Mic 1", "Mic 2", "Mic 3", "Mic 4"), width=8)
        box.pack(side="left", padx=(0, 10))
        box.bind("<<ComboboxSelected>>", self.configure_filter)
        self.enabled = tk.BooleanVar()
        self.toggle = ttk.Checkbutton(toolbar, text="Capture repeatedly",
                                      variable=self.enabled, command=self.configure_filter)
        self.toggle.pack(side="left")
        ttk.Label(toolbar, text="Echo cancellation pauses briefly during each read").pack(
            side="left", padx=12
        )
        self.audio_button = ttk.Button(toolbar, text="Audio waveform", command=self.show_audio)
        self.audio_button.pack(side="right")
        self.footer = ttk.Label(root, padding=(18, 5), wraplength=800)
        self.footer.pack(fill="x")
        self.footer.bind("<Configure>", self.resize_footer)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(50, self.update)

    def show_audio(self):
        from audio_preview import AudioPreview

        if self.audio_preview and self.audio_preview.window.winfo_exists():
            self.audio_preview.window.lift()
            return
        self.audio_preview = AudioPreview(self.root, self.collector.args)

    def resize_footer(self, event):
        width = max(400, event.width - 36)
        if self.footer.winfo_pixels(self.footer.cget("wraplength")) != width:
            self.footer.configure(wraplength=width)

    def configure_filter(self, _event=None):
        self.filter_data = {}
        self.collector.filter_mic = int(self.mic.get()[-1]) - 1 if self.enabled.get() else None
        self.draw()

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.toggle.state(["disabled"])
        self.audio_button.state(["disabled"])
        if self.audio_preview and self.audio_preview.window.winfo_exists():
            self.audio_preview.close()
        self.collector.stop.set()

    def update(self):
        changed = False
        while True:
            try:
                record = self.collector.events.get_nowait()
            except Empty:
                break
            changed = True
            kind = record["type"]
            if kind == "connection":
                self.connection = record
                self.message = record.get("message", "")
                if not record["connected"]:
                    self.latest = {}
                    self.filter_data = {}
                    self.sample_errors = {}
                    self.history.clear()
            elif kind == "sample":
                self.latest = record["values"]
                self.sample_errors = record["errors"]
                self.last_sample = record["time"][11:23] + " UTC"
                self.history.append((time.monotonic(), self.latest))
            elif kind == "filter" and record["mic"] == self.collector.filter_mic:
                self.filter_data = record
            elif kind == "filter_stopped":
                self.enabled.set(False)
                self.filter_data = {"error": record["message"]}
            elif kind == "fatal":
                self.message = f"Logging stopped — {record['message']}"
                self.connection = {}
                self.latest = {}
                self.history.clear()
                self.sample_errors = {}
                self.filter_data = {}
                self.enabled.set(False)
                self.toggle.state(["disabled"])

        audio_active = self.audio_preview is not None and self.audio_preview.active
        if self.closing and not self.collector.worker.is_alive() and not audio_active:
            self.root.destroy()
            return
        if changed:
            self.draw()
        self.root.after(50, self.update)

    def text(self, x, y, value, size=11, color=TEXT, anchor="nw", bold=False):
        self.canvas.create_text(x, y, text=value, anchor=anchor, fill=color,
                                font=("TkDefaultFont", size, "bold" if bold else "normal"))

    def panel(self, x, y, width, height, title, command):
        self.canvas.create_rectangle(x, y, x + width, y + height, fill=PANEL, outline=LINE)
        self.text(x + 16, y + 12, title, 15, bold=True)
        self.text(x + 16, y + 37, command, 10, MUTED)

    def draw(self):
        c = self.canvas
        width, height = c.winfo_width(), c.winfo_height()
        if width < 500 or height < 350:
            return
        c.delete("all")
        self.text(22, 11, "ReSpeaker XVF3800", 24, bold=True)
        source = "Simulated data" if self.collector.args.demo else "USB microphone diagnostics"
        self.text(23, 44, source, 12, MUTED)
        connected = self.connection.get("connected")
        status = ("DEMO" if self.collector.args.demo else "USB CONNECTED") if connected else "USB OFFLINE"
        if not self.connection and not self.message:
            status = "CONNECTING"
        state_color = GREEN if connected else AMBER
        self.text(width - 22, 15, status, 11, state_color, anchor="ne", bold=True)
        version = self.connection.get("firmware")
        if version and not self.collector.args.demo:
            self.text(width - 22, 39, f"Firmware {version}", 10, MUTED, anchor="ne")

        gap = 12
        left = 18
        right = round(width * 0.53)
        left_width = right - left - gap
        right_width = width - right - 18
        top = 70
        main_height = round((height - top - 15) * 0.58)
        lower = top + main_height + gap
        lower_height = height - lower - 13
        self.draw_direction(left, top, left_width, main_height)
        self.draw_energy(right, top, right_width, main_height)
        self.draw_filter(left, lower, left_width, lower_height)
        self.draw_system(right, lower, right_width, lower_height)
        if self.sample_errors:
            name, error = next(iter(self.sample_errors.items()))
            status = f"{name} — {error}"
            if len(self.sample_errors) > 1:
                status += f" · {len(self.sample_errors)} unavailable"
        else:
            status = self.message or self.last_sample or "Waiting for telemetry"
        self.footer.configure(text=f"{status}  ·  Log {self.collector.path}")

    def draw_direction(self, x, y, w, h):
        self.panel(x, y, w, h, "Direction of arrival", "DOA_VALUE  /  AEC_AZIMUTH_VALUES")
        doa = self.latest.get("DOA_VALUE")
        valid_angle = doa is not None and 0 <= doa[0] < 360
        vad = {0: "Quiet", 1: "Voice active"}.get(doa[1], "VAD unavailable") if doa else "VAD unavailable"
        self.text(x + w - 16, y + 15, vad, 11, GREEN if vad == "Voice active" else MUTED,
                  anchor="ne", bold=True)
        cx, cy = x + w * 0.37, y + (h + 54) / 2
        radius = min(w * 0.26, (h - 99) / 2)
        c = self.canvas
        for ratio in (0.34, 0.67, 1):
            r = ratio * radius
            c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=LINE)
        c.create_line(cx - radius, cy, cx + radius, cy, fill=LINE)
        c.create_line(cx, cy - radius, cx, cy + radius, fill=LINE)
        for label, px, py in (("0°", cx, cy - radius - 12), ("90°", cx + radius + 17, cy),
                              ("180°", cx, cy + radius + 12), ("270°", cx - radius - 19, cy)):
            self.text(px, py, label, 9, MUTED, anchor="center")
        angles = self.latest.get("AEC_AZIMUTH_VALUES") or [None] * 4
        for i, (angle, color, label) in enumerate(zip(angles, BEAMS, BEAM_LABELS)):
            degrees = math.degrees(angle) % 360 if angle is not None and angle >= 0 else None
            if degrees is not None:
                px = cx + radius * math.sin(angle)
                py = cy - radius * math.cos(angle)
                c.create_oval(px - 4, py - 4, px + 4, py + 4, outline=color, width=2)
            ly = y + h * 0.46 + i * 21
            self.text(x + w * 0.67, ly, label, 10, color)
            self.text(x + w - 15, ly, "—" if degrees is None else f"{degrees:.0f}°",
                      10, color, anchor="ne")
        if valid_angle:
            theta = math.radians(doa[0])
            c.create_line(cx, cy, cx + radius * 0.88 * math.sin(theta),
                          cy - radius * 0.88 * math.cos(theta),
                          fill=GREEN if doa[1] == 1 else MUTED, width=3, arrow="last")
        self.text(x + w * 0.67, y + h * 0.25, f"{doa[0]}°" if valid_angle else "—", 24, bold=True)

    def draw_energy(self, x, y, w, h):
        self.panel(x, y, w, h, "Speech energy", "AEC_SPENERGY_VALUES")
        energy = self.latest.get("AEC_SPENERGY_VALUES") or [None] * 4
        peak = max((value for value in energy if value is not None), default=0)
        scale = peak if peak > 0 else 1.0
        c = self.canvas
        step = (h - 82) / 4
        for i, (value, label, color) in enumerate(zip(energy, BEAM_LABELS, BEAMS)):
            row = y + 59 + i * step
            self.text(x + 16, row, label, 11, color)
            self.text(x + w - 16, row, "—" if value is None else f"{value:.4g}",
                      11, TEXT, anchor="ne")
            bar_y = row + 22
            c.create_rectangle(x + 16, bar_y, x + w - 16, bar_y + 7, fill=LINE, outline="")
            if value is not None and value > 0:
                c.create_rectangle(x + 16, bar_y, x + 16 + (w - 32) * value / scale,
                                   bar_y + 7, fill=color, outline="")
        converged = self.latest.get("AEC_AECCONVERGED")
        changed = self.latest.get("AEC_AECPATHCHANGE")
        self.text(x + 16, y + h - 24, {0: "AEC adapting", 1: "AEC converged"}.get(
            converged, "AEC unavailable"), 10, GREEN if converged == 1 else MUTED)
        self.text(x + w - 16, y + h - 24, {0: "Path stable", 1: "Path change detected"}.get(
            changed, "Path unavailable"), 10, AMBER if changed == 1 else MUTED, anchor="ne")

    def trace(self, values, x, y, w, h, lo, hi, color):
        points = []
        for fraction, value in values:
            if value is None:
                if len(points) >= 4:
                    self.canvas.create_line(*points, fill=color, width=1.5)
                points.clear()
            else:
                points.extend((x + fraction * w, y + (hi - value) * h / (hi - lo)))
        if len(points) >= 4:
            self.canvas.create_line(*points, fill=color, width=1.5)

    def draw_filter(self, x, y, w, h):
        self.panel(x, y, w, h, "AEC filter coefficients", COEFFICIENTS)
        if "error" in self.filter_data:
            self.canvas.create_text(x + 16, y + 67, anchor="nw", width=w - 32,
                                    text=self.filter_data["error"], fill=AMBER,
                                    font=("TkDefaultFont", 11))
            return
        data = self.filter_data.get("values", {}).get(COEFFICIENTS)
        if not data:
            status = "Waiting for snapshot…" if self.enabled.get() else "Capture off"
            self.text(x + 16, y + 68, status, 11, MUTED)
            return
        version = self.filter_data["time"][11:19]
        self.text(x + w - 16, y + 15, f"{len(data):,} taps", 10, CYAN, anchor="ne")
        graph_x, graph_y, graph_w, graph_h = x + 16, y + 68, w - 32, h - 96
        peak = max(map(abs, data)) or 1.0
        self.canvas.create_line(graph_x, graph_y + graph_h / 2,
                                graph_x + graph_w, graph_y + graph_h / 2, fill=LINE)
        # Draw the per-pixel min/max so narrow impulses survive downsampling.
        pixels = max(1, int(graph_w))
        step = max(1, math.ceil(len(data) / pixels))
        for start in range(0, len(data), step):
            segment = data[start:start + step]
            px = graph_x + start * graph_w / max(1, len(data) - 1)
            top = graph_y + (1 - max(segment) / peak) * graph_h / 2
            bottom = graph_y + (1 - min(segment) / peak) * graph_h / 2
            self.canvas.create_line(px, top, px, max(top + 1, bottom), fill=CYAN)
        self.text(graph_x, y + h - 22, f"Peak {max(map(abs, data)):.3g}", 10, MUTED)
        self.text(x + w - 16, y + h - 22, f"{version} UTC", 10, MUTED, anchor="ne")

    def draw_system(self, x, y, w, h):
        self.panel(x, y, w, h, "Signal & processing", "30-second history")
        rt60 = self.latest.get("AEC_RT60")
        gain = self.latest.get("PP_AGCGAIN")
        idle = self.latest.get("AEC_CURRENT_IDLE_TIME")
        delay = self.latest.get("AUDIO_MGR_SYS_DELAY")
        i2s = self.latest.get("I2S_INACTIVE")
        specs = (
            ("RT60", "—" if rt60 is None else f"{rt60:.3f} s" if valid_rt60(rt60) else "Invalid",
             "AEC_RT60", lambda value: value if valid_rt60(value) else None),
            ("AGC gain", "—" if gain is None else f"{gain:.2f}×", "PP_AGCGAIN", lambda value: value),
            ("DSP idle time", "—" if idle is None else f"{idle / 100_000:.2f} ms",
             "AEC_CURRENT_IDLE_TIME", lambda value: None if value is None else value / 100_000),
        )
        col = (w - 32) / 3
        now = time.monotonic()
        graph_y = y + 107
        graph_h = max(12, h - 151)
        for i, (label, value, command, convert) in enumerate(specs):
            px = x + 16 + i * col
            self.text(px, y + 61, label, 10, MUTED)
            self.text(px, y + 79, value, 14, TEXT, bold=True)
            points = [((sample_time - now + 30) / 30, convert(sample.get(command)))
                      for sample_time, sample in self.history if sample_time > now - 30]
            levels = [point[1] for point in points if point[1] is not None]
            self.canvas.create_line(px, graph_y + graph_h, px + col - 14, graph_y + graph_h, fill=LINE)
            if levels:
                lo, hi = min(levels), max(levels)
                padding = max((hi - lo) * 0.1, 0.001)
                self.trace(points, px, graph_y, col - 14, graph_h, lo - padding, hi + padding, CYAN)
        delay_text = "—" if delay is None else f"{delay} samples"
        self.text(x + 16, y + h - 25, f"Reference delay  {delay_text}", 10, MUTED)
        i2s_text = {0: "Active", 1: "Inactive"}.get(i2s, "Unavailable")
        self.text(x + w - 16, y + h - 25, f"I²S  {i2s_text}", 10, MUTED, anchor="ne")


def valid_rt60(value):
    return value is not None and 0.25 <= value <= 0.9 + 1e-7


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rate", type=float, default=10, help="telemetry polls per second (default 10)")
    parser.add_argument("--filter-interval", type=float, default=5,
                        help="seconds between the end of a filter read and the next read (default 5)")
    parser.add_argument("--log-dir", type=Path, default=Path("logs"), help="directory for JSONL session logs")
    parser.add_argument("--demo", action="store_true", help="show clearly labeled simulated data")
    parser.add_argument("--headless", action="store_true", help="record without opening Tkinter")
    parser.add_argument("--seconds", type=float, help="run headless logging for a fixed duration")
    parser.add_argument("--filter-mic", type=int, choices=range(1, 5),
                        help="enable repeated filter snapshots for microphone 1–4 at launch")
    parser.add_argument("--vid", type=lambda value: int(value, 0), default=0x2886, help="USB vendor ID")
    parser.add_argument("--pid", type=lambda value: int(value, 0), default=0x001A, help="USB product ID")
    args = parser.parse_args()
    if not 0.1 <= args.rate <= 30:
        parser.error("--rate must be between 0.1 and 30")
    if not math.isfinite(args.filter_interval) or args.filter_interval < 2:
        parser.error("--filter-interval must be at least 2 seconds")
    if args.seconds is not None and (
            not args.headless or not math.isfinite(args.seconds) or args.seconds <= 0):
        parser.error("--seconds requires --headless and a positive duration")
    if not (0 <= args.vid <= 65535 and 0 <= args.pid <= 65535):
        parser.error("USB vendor and product IDs must fit in 16 bits")
    return args


def run_headless(collector, seconds):
    deadline = time.monotonic() + seconds if seconds is not None else math.inf
    connected = False
    try:
        while time.monotonic() < deadline:
            try:
                record = collector.events.get(timeout=min(0.2, max(0, deadline - time.monotonic())))
            except Empty:
                continue
            kind = record["type"]
            if kind == "connection":
                connected = record["connected"]
                print(f"Connected ({record['firmware']})" if connected else record["message"], flush=True)
            elif kind == "fatal":
                print(record["message"], file=sys.stderr)
                return 1
            elif kind == "filter_stopped":
                print(record["message"], file=sys.stderr)
                return 1
    except KeyboardInterrupt:
        return 0
    return 0 if connected else 1


def main():
    args = parse_args()
    try:
        args.log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create log folder: {exc}", file=sys.stderr)
        return 1
    date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    path = (args.log_dir / f"xvf3800-{'demo-' if args.demo else ''}{date}.jsonl").absolute()
    collector = Collector(args, path)
    if not args.headless:
        try:
            import tkinter as tk
            from tkinter import ttk
        except ImportError as exc:
            print(f"Tkinter is required for the dashboard: {exc}. Use --headless to record.",
                  file=sys.stderr)
            return 1
        try:
            root = tk.Tk()
        except (RuntimeError, tk.TclError) as exc:
            print(f"Cannot open Tkinter dashboard: {exc}. Use --headless to record.", file=sys.stderr)
            return 1
        app = Dashboard(root, tk, ttk, collector)
        if args.filter_mic is not None:
            app.mic.set(f"Mic {args.filter_mic}")
            app.enabled.set(True)
            app.configure_filter()
    elif args.filter_mic is not None:
        collector.filter_mic = args.filter_mic - 1
    print(f"Logging to {path}", flush=True)
    collector.worker.start()
    try:
        if args.headless:
            return run_headless(collector, args.seconds)
        root.mainloop()
    finally:
        if not args.headless and app.audio_preview and app.audio_preview.capture:
            capture = app.audio_preview.capture
            capture.stop.set()
            capture.thread.join()
        collector.stop.set()
        collector.worker.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
