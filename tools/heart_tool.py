
"""Live heart editor and Link blink monitor for TotK Recomp.

Run from repository root:
    .venv\Scripts\python tools\heart_tool.py

Dependencies:
    pip install mss
"""

import ctypes
import ctypes.wintypes as wintypes
import struct
import sys
import time
import csv
import statistics
from datetime import datetime
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import mss


# ============================================================
# GAME MEMORY SETTINGS
# ============================================================

MAIN_BASE = 0x7000000000
SCENE_SLOTS = (0x3ADD238, 0x4630A68, 0x4728538)

LIFE_HASH = 0x31AB5580
MAX_LIFE_HASH = 0xFBE01DA1

LIFE_ENTRY = 4
MAX_LIFE_ENTRY = 5

QUARTERS_PER_HEART = 4
MIN_LIFE = 1
MAX_LIFE_LIMIT = 100 * QUARTERS_PER_HEART

STILL_ACTIVE = 259
PROCESS_ACCESS = 0x438
TH32CS_SNAPPROCESS = 0x2
MAX_PATH = 260


# ============================================================
# WINDOWS API
# ============================================================

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32 = ctypes.WinDLL("user32", use_last_error=True)

k32.OpenProcess.restype = wintypes.HANDLE
k32.OpenProcess.argtypes = (
    wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
)

k32.CloseHandle.argtypes = (wintypes.HANDLE,)

k32.ReadProcessMemory.restype = wintypes.BOOL
k32.ReadProcessMemory.argtypes = (
    wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)
)

k32.WriteProcessMemory.restype = wintypes.BOOL
k32.WriteProcessMemory.argtypes = (
    wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)
)

k32.GetExitCodeProcess.restype = wintypes.BOOL
k32.GetExitCodeProcess.argtypes = (
    wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)
)

k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
k32.CreateToolhelp32Snapshot.argtypes = (
    wintypes.DWORD, wintypes.DWORD
)

k32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
k32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)

WNDENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
)

u32.EnumWindows.argtypes = (WNDENUMPROC, wintypes.LPARAM)
u32.IsWindowVisible.argtypes = (wintypes.HWND,)

u32.GetWindowThreadProcessId.argtypes = (
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
)

u32.GetClassNameW.argtypes = (
    wintypes.HWND, wintypes.LPWSTR, ctypes.c_int
)

u32.GetWindowTextW.argtypes = (
    wintypes.HWND, wintypes.LPWSTR, ctypes.c_int
)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * MAX_PATH),
    ]


# ============================================================
# PROCESS DETECTION
# ============================================================

def _window_pid():
    found = []

    @WNDENUMPROC
    def visit(hwnd, _):
        if not u32.IsWindowVisible(hwnd):
            return True

        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        cls = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(hwnd, cls, 64)

        title = ctypes.create_unicode_buffer(128)
        u32.GetWindowTextW(hwnd, title, 128)

        if (
            cls.value == "TotKRecompWindow"
            or title.value == "TotK Recomp"
        ):
            found.append(pid.value)
            return False

        return True

    u32.EnumWindows(visit, 0)
    return found[0] if found else None


def _process_pid():
    snap = k32.CreateToolhelp32Snapshot(
        TH32CS_SNAPPROCESS, 0
    )

    if not snap or snap == ctypes.c_void_p(-1).value:
        return None

    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)

    pid = None

    if k32.Process32FirstW(snap, ctypes.byref(entry)):
        while True:
            if entry.szExeFile.lower() == "totk.exe":
                pid = entry.th32ProcessID
                break

            if not k32.Process32NextW(
                snap, ctypes.byref(entry)
            ):
                break

    k32.CloseHandle(snap)
    return pid


def find_game_pid():
    return _window_pid() or _process_pid()


# ============================================================
# GAME HEALTH MEMORY
# ============================================================

class Health:

    def __init__(self, pid):
        self.pid = pid
        self.h = k32.OpenProcess(
            PROCESS_ACCESS, False, pid
        )

        if not self.h:
            raise OSError(
                f"OpenProcess({pid}) failed: "
                f"{ctypes.WinError(ctypes.get_last_error())}"
            )

        self.life_ptr = 0
        self.max_ptr = 0

    def close(self):
        if self.h:
            k32.CloseHandle(self.h)
        self.h = 0

    def alive(self):
        code = wintypes.DWORD()

        return bool(
            self.h
            and k32.GetExitCodeProcess(
                self.h, ctypes.byref(code)
            )
            and code.value == STILL_ACTIVE
        )

    def _read(self, addr, size):
        if not addr:
            return None

        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t()

        if not k32.ReadProcessMemory(
            self.h,
            ctypes.c_void_p(addr),
            buf,
            size,
            ctypes.byref(got)
        ):
            return None

        if got.value != size:
            return None

        return buf.raw

    def _u64(self, addr):
        data = self._read(addr, 8)
        return struct.unpack("<Q", data)[0] if data else 0

    def _i32(self, addr):
        data = self._read(addr, 4)
        return struct.unpack("<i", data)[0] if data else None

    def _record(self, entry):
        data = self._read(entry, 16)

        if not data:
            return None

        _, value, key = struct.unpack("<QII", data)
        return value, key

    def _player_actor(self, slot):
        module = self._u64(MAIN_BASE + slot)
        scene = self._u64(module + 0x1E8) if module else 0

        count = self._i32(scene + 0x50) if scene else None

        if count is None or not 14 <= count <= 256:
            return 0

        comps = self._u64(scene + 0x58)
        resident = (
            self._u64(comps + 13 * 8) if comps else 0
        )

        count = (
            self._i32(resident + 0x20) if resident else None
        )

        if count is None or not 1 <= count <= 64:
            return 0

        links = self._u64(resident + 0x28)

        for i in range(count):
            data = (
                self._u64(links + i * 0x70 + 8)
                if links else 0
            )

            actor = self._u64(data + 0x40) if data else 0
            name = self._u64(actor + 0x218) if actor else 0

            text = self._read(name, 7) if name else None

            if text == b"Player\x00":
                return actor

        return 0

    def _entries(self, actor):
        comp = self._u64(actor + 0x228)
        obj = self._u64(comp + 0x308) if comp else 0

        if obj < 0x20:
            return 0, 0

        block = self._u64(obj - 0x20 + 8)

        if not block:
            return 0, 0

        entries = block + 0x88

        return (
            self._u64(entries + LIFE_ENTRY * 8),
            self._u64(entries + MAX_LIFE_ENTRY * 8)
        )

    def _valid(self, life_ptr, max_ptr):
        life = self._record(life_ptr) if life_ptr else None
        max_life = self._record(max_ptr) if max_ptr else None

        if not life or not max_life:
            return None

        if life[1] != LIFE_HASH:
            return None

        if max_life[1] != MAX_LIFE_HASH:
            return None

        if not 1 <= max_life[0] <= MAX_LIFE_LIMIT:
            return None

        return life[0], max_life[0]

    def find(self):
        for slot in SCENE_SLOTS:
            actor = self._player_actor(slot)

            if not actor:
                continue

            life_ptr, max_ptr = self._entries(actor)
            state = self._valid(life_ptr, max_ptr)

            if state:
                self.life_ptr = life_ptr
                self.max_ptr = max_ptr
                return True

        self.life_ptr = 0
        self.max_ptr = 0

        return False

    def read(self):
        state = self._valid(
            self.life_ptr, self.max_ptr
        )

        if state:
            return state

        if self.find():
            return self._valid(
                self.life_ptr, self.max_ptr
            )

        return None

    def write(self, value):
        state = self.read()

        if not state:
            return None

        value = max(
            MIN_LIFE,
            min(int(value), state[1])
        )

        buf = ctypes.create_string_buffer(
            struct.pack("<I", value), 4
        )

        got = ctypes.c_size_t()

        if not k32.WriteProcessMemory(
            self.h,
            ctypes.c_void_p(self.life_ptr + 8),
            buf,
            4,
            ctypes.byref(got)
        ):
            return None

        return value if got.value == 4 else None


# ============================================================
# LINK BLINK MONITOR
# ============================================================

class BlinkMonitor:

    def __init__(self):
        self.sct = mss.mss()

        # Primary monitor.
        self.screen = self.sct.monitors[1]

        self.width = self.screen["width"]
        self.height = self.screen["height"]

        # Central region where Link is expected to appear.
        # Coordinates adapt to screen resolution.
        self.region = {
            "left": int(self.width * 0.40),
            "top": int(self.height * 0.38),
            "width": int(self.width * 0.20),
            "height": int(self.height * 0.62),
        }

        self.normal_reference = None
        self.red_reference = None

        self.state = None
        self.pending = None
        self.pending_count = 0

        self.last_change = None
        self.state_started = None

        self.intervals = []
        self.red_times = []
        self.normal_times = []

        self.events = []
        self.transitions = 0

    def score(self):
        """Calculate average red chroma in the capture region."""

        shot = self.sct.grab(self.region)
        raw = shot.raw

        total = 0.0
        count = 0

        # BGRA pixels, sample every four pixels.
        for i in range(0, len(raw) - 3, 16):
            b = raw[i]
            g = raw[i + 1]
            r = raw[i + 2]

            brightness = r + g + b

            if brightness < 100:
                continue

            chroma = (
                r - max(g, b)
            ) / brightness

            total += chroma
            count += 1

        return total / max(count, 1)

    def calibrate_normal(self):
        self.normal_reference = self.score()
        self.reset_detection()
        return self.normal_reference

    def calibrate_red(self):
        self.red_reference = self.score()
        self.reset_detection()
        return self.red_reference

    def calibrated(self):
        return (
            self.normal_reference is not None
            and self.red_reference is not None
        )

    def reset_detection(self):
        self.state = None
        self.pending = None
        self.pending_count = 0
        self.last_change = None
        self.state_started = None

    def update(self):
        if not self.calibrated():
            return None

        now = time.perf_counter_ns()
        value = self.score()

        difference = (
            self.red_reference - self.normal_reference
        )

        if abs(difference) < 0.008:
            return None

        direction = 1 if difference > 0 else -1

        threshold = (
            self.normal_reference + self.red_reference
        ) / 2

        margin = abs(difference) * 0.12

        if self.state == "RED":
            detected = (
                "NORMAL"
                if (
                    value < threshold - margin
                    if direction == 1
                    else value > threshold + margin
                )
                else "RED"
            )
        else:
            detected = (
                "RED"
                if (
                    value > threshold + margin
                    if direction == 1
                    else value < threshold - margin
                )
                else "NORMAL"
            )

        if detected == self.pending:
            self.pending_count += 1
        else:
            self.pending = detected
            self.pending_count = 1

        # Require two consecutive observations.
        if self.pending_count < 2:
            return None

        if self.state is None:
            self.state = detected
            self.state_started = now
            self.last_change = now
            return ("INITIAL", 0.0, detected)

        if detected == self.state:
            return None

        duration = (
            now - self.state_started
        ) / 1_000_000

        interval = (
            now - self.last_change
        ) / 1_000_000

        previous_state = self.state

        if previous_state == "RED":
            self.red_times.append(duration)
        else:
            self.normal_times.append(duration)

        self.intervals.append(interval)

        timestamp = datetime.now().isoformat(
            timespec="milliseconds"
        )

        self.events.append({
            "timestamp": timestamp,
            "previous": previous_state,
            "current": detected,
            "duration_ms": duration,
            "interval_ms": interval,
            "score": value,
        })

        self.transitions += 1

        self.state = detected
        self.state_started = now
        self.last_change = now

        return detected, duration, detected

    def reset(self):
        self.intervals.clear()
        self.red_times.clear()
        self.normal_times.clear()
        self.events.clear()
        self.transitions = 0
        self.reset_detection()

    def close(self):
        self.sct.close()


# ============================================================
# GUI
# ============================================================

class App:

    def __init__(self, root):
        self.root = root

        root.title("TotK Recomp - Heart Editor & Blink Monitor")
        root.resizable(False, False)

        self.health = None
        self.next_scan = 0.0
        self.dragging = False
        self.monitor_running = True

        frame = ttk.Frame(root, padding=12)
        frame.grid(sticky="nsew")

        # ----------------------------------------------------
        # HEALTH EDITOR
        # ----------------------------------------------------

        self.status = ttk.Label(
            frame,
            text="Looking for totk.exe..."
        )
        self.status.grid(row=0, column=0, sticky="w")

        self.info = tk.StringVar(value="--")

        ttk.Label(
            frame,
            textvariable=self.info,
            font=("Segoe UI", 15, "bold")
        ).grid(row=1, column=0, pady=(8, 2))

        background = (
            ttk.Style().lookup("TFrame", "background")
            or "#f0f0f0"
        )

        self.canvas = tk.Canvas(
            frame,
            width=760,
            height=54,
            highlightthickness=0,
            bg=background
        )

        self.canvas.grid(
            row=2, column=0, pady=(0, 8)
        )

        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, sticky="ew")

        for column, (text, delta) in enumerate((
            ("-1 heart", -4),
            ("-1/4", -1),
            ("+1/4", 1),
            ("+1 heart", 4)
        )):
            ttk.Button(
                buttons,
                text=text,
                command=lambda d=delta: self.adjust(d)
            ).grid(
                row=0, column=column, padx=2
            )

        ttk.Button(
            buttons,
            text="Full",
            command=self.fill
        ).grid(row=0, column=4, padx=(12, 2))

        slider_row = ttk.Frame(frame)

        slider_row.grid(
            row=4, column=0,
            sticky="ew", pady=(8, 0)
        )

        self.scale = tk.Scale(
            slider_row,
            from_=1,
            to=20,
            orient=tk.HORIZONTAL,
            resolution=1,
            showvalue=False,
            length=620,
            command=self._scale_moved
        )

        self.scale.pack(side=tk.LEFT)

        self.scale.bind(
            "<ButtonPress-1>",
            lambda _: setattr(self, "dragging", True)
        )

        self.scale.bind(
            "<ButtonRelease-1>",
            self._scale_released
        )

        self.scale_value = ttk.Label(
            slider_row, text="", width=16
        )

        self.scale_value.pack(
            side=tk.LEFT, padx=(8, 0)
        )

        ttk.Label(
            frame,
            text=(
                "Minimum: 1 quarter-heart (Life 1). "
                "The value is clamped to MaxLife."
            ),
            foreground="#666666"
        ).grid(
            row=5, column=0,
            sticky="w", pady=(8, 0)
        )

        # ----------------------------------------------------
        # BLINK MONITOR
        # ----------------------------------------------------

        ttk.Separator(
            frame
        ).grid(
            row=6, column=0,
            sticky="ew", pady=12
        )

        ttk.Label(
            frame,
            text="Link Blink Monitor",
            font=("Segoe UI", 12, "bold")
        ).grid(row=7, column=0, sticky="w")

        self.blink = BlinkMonitor()

        self.blink_status = tk.StringVar(
            value="Calibration required"
        )

        self.blink_interval = tk.StringVar(
            value="Last duration: --"
        )

        self.blink_stats = tk.StringVar(
            value="Average: -- | Min: -- | Max: --"
        )

        self.blink_counts = tk.StringVar(
            value="Transitions: 0"
        )

        self.blink_score = tk.StringVar(
            value="Normal: -- | Red: --"
        )

        ttk.Label(
            frame,
            textvariable=self.blink_status,
            font=("Segoe UI", 10, "bold")
        ).grid(row=8, column=0, sticky="w", pady=2)

        ttk.Label(
            frame,
            textvariable=self.blink_interval
        ).grid(row=9, column=0, sticky="w")

        ttk.Label(
            frame,
            textvariable=self.blink_stats
        ).grid(row=10, column=0, sticky="w")

        ttk.Label(
            frame,
            textvariable=self.blink_counts
        ).grid(row=11, column=0, sticky="w")

        ttk.Label(
            frame,
            textvariable=self.blink_score,
            foreground="#666666"
        ).grid(row=12, column=0, sticky="w")

        # Calibration buttons.
        calibration = ttk.Frame(frame)
        calibration.grid(
            row=13, column=0,
            sticky="w", pady=6
        )

        ttk.Button(
            calibration,
            text="Calibrate NORMAL",
            command=self.calibrate_normal
        ).pack(side=tk.LEFT, padx=2)

        ttk.Button(
            calibration,
            text="Calibrate RED",
            command=self.calibrate_red
        ).pack(side=tk.LEFT, padx=2)

        controls = ttk.Frame(frame)
        controls.grid(
            row=14, column=0,
            sticky="w", pady=4
        )

        ttk.Button(
            controls,
            text="Reset measurements",
            command=self.reset_blink
        ).pack(side=tk.LEFT, padx=2)

        ttk.Button(
            controls,
            text="Export CSV",
            command=self.export_blink
        ).pack(side=tk.LEFT, padx=2)

        ttk.Label(
            frame,
            text=(
                "Calibrate each state while Link is clearly visible. "
                "Capture runs independently of the health editor."
            ),
            foreground="#666666",
            wraplength=740
        ).grid(
            row=15, column=0,
            sticky="w", pady=(5, 0)
        )

        self.root.after(150, self.refresh)
        self.root.after(15, self.monitor_blink)

    # --------------------------------------------------------
    # HEALTH EDITOR METHODS
    # --------------------------------------------------------

    def _scale_moved(self, value):
        try:
            life = int(round(float(value)))
        except ValueError:
            return

        self.scale_value.configure(
            text=f"{life / QUARTERS_PER_HEART:g} hearts"
        )

    def _scale_released(self, _event):
        self.dragging = False
        self.set_life(
            int(round(self.scale.get()))
        )

    def _set_status(self, text):
        self.status.configure(text=text)

    def _connect(self):
        pid = find_game_pid()

        if not pid:
            return False

        try:
            self.health = Health(pid)
        except OSError as error:
            self._set_status(str(error))
            return False

        return True

    def _drop(self):
        if self.health:
            self.health.close()

        self.health = None

    def _show_state(self, state):
        life, max_life = state

        self._set_status(
            f"Connected to PID {self.health.pid}"
        )

        self.info.set(
            f"{life / QUARTERS_PER_HEART:g} / "
            f"{max_life / QUARTERS_PER_HEART:g} hearts"
            f"   ({life}/{max_life} quarter-hearts)"
        )

        self.scale.configure(
            to=max_life,
            state=tk.NORMAL
        )

        if not self.dragging:
            self.scale.set(life)

        self._draw(life, max_life)

    def _clear(self, status):
        self._set_status(status)
        self.info.set("--")
        self.canvas.delete("all")

        self.scale.configure(state=tk.DISABLED)
        self.scale_value.configure(text="")

    def refresh(self):
        now = time.monotonic()

        if self.health and not self.health.alive():
            self._drop()

        if not self.health and now >= self.next_scan:
            self.next_scan = now + 1.0
            self._connect()

        state = (
            self.health.read()
            if self.health else None
        )

        if not state:
            if self.health:
                self._clear(
                    f"Connected to PID {self.health.pid}; "
                    "health not found (loading screen?)"
                )
            else:
                self._clear(
                    "totk.exe not found; start the game."
                )
        else:
            self._show_state(state)

        self.root.after(250, self.refresh)

    def _draw(self, life, max_life):
        self.canvas.delete("all")

        if max_life <= 0:
            return

        hearts = (
            max_life + QUARTERS_PER_HEART - 1
        ) // QUARTERS_PER_HEART

        width = int(self.canvas.cget("width"))

        spacing = min(
            30.0,
            (width - 20) / hearts
        )

        x0 = (width - hearts * spacing) / 2

        size = max(
            7,
            min(20, int(spacing * 0.85))
        )

        for i in range(hearts):
            quarters = max(
                0,
                min(
                    QUARTERS_PER_HEART,
                    life - i * QUARTERS_PER_HEART
                )
            )

            if quarters == QUARTERS_PER_HEART:
                glyph, color = "\u2665", "#e03030"
            elif quarters:
                glyph, color = "\u2665", "#ff8c00"
            else:
                glyph, color = "\u2661", "#555555"

            self.canvas.create_text(
                x0 + i * spacing + spacing / 2,
                27,
                text=glyph,
                fill=color,
                font=("Segoe UI Symbol", size)
            )

    def adjust(self, delta):
        if not self.health:
            return

        state = self.health.read()

        if not state:
            return

        self.set_life(state[0] + delta)

    def fill(self):
        if not self.health:
            return

        state = self.health.read()

        if state:
            self.set_life(state[1])

    def set_life(self, value):
        if not self.health:
            return

        state = self.health.read()

        if not state:
            return

        written = self.health.write(value)

        if written is None:
            self._set_status(
                "Could not write Life; "
                "the player may be loading."
            )
            return

        self._show_state(
            self.health.read() or (written, state[1])
        )

    # --------------------------------------------------------
    # BLINK MONITOR METHODS
    # --------------------------------------------------------

    def calibrate_normal(self):
        value = self.blink.calibrate_normal()

        self.blink_score.set(
            f"Normal: {value:.5f} | "
            f"Red: {self._red_score()}"
        )

        self.blink_status.set(
            "Normal state calibrated. Now calibrate RED."
            if self.blink.red_reference is None
            else "Calibration updated."
        )

    def calibrate_red(self):
        value = self.blink.calibrate_red()

        self.blink_score.set(
            f"Normal: {self._normal_score()} | "
            f"Red: {value:.5f}"
        )

        self.blink_status.set(
            "Red state calibrated. Ready to detect."
            if self.blink.normal_reference is not None
            else "Red calibrated. Now calibrate NORMAL."
        )

    def _normal_score(self):
        value = self.blink.normal_reference
        return f"{value:.5f}" if value is not None else "--"

    def _red_score(self):
        value = self.blink.red_reference
        return f"{value:.5f}" if value is not None else "--"

    def monitor_blink(self):
        if not self.monitor_running:
            return

        try:
            result = self.blink.update()

            if result:
                state, duration, current = result

                if state == "INITIAL":
                    self.blink_status.set(
                        f"Initial state: {current}"
                    )
                else:
                    self.blink_status.set(
                        "LINK RED"
                        if current == "RED"
                        else "LINK NORMAL"
                    )

                    self.blink_interval.set(
                        f"Last state duration: {duration:.2f} ms"
                    )

                    values = self.blink.intervals

                    if values:
                        self.blink_stats.set(
                            f"Average: {statistics.mean(values):.2f} ms | "
                            f"Min: {min(values):.2f} ms | "
                            f"Max: {max(values):.2f} ms"
                        )

                    self.blink_counts.set(
                        f"Transitions: {self.blink.transitions}"
                    )

            if not self.blink.calibrated():
                self.blink_status.set(
                    "Calibrate NORMAL and RED states first."
                )

            elif (
                abs(
                    self.blink.red_reference
                    - self.blink.normal_reference
                ) < 0.008
            ):
                self.blink_status.set(
                    "Calibration difference too small. "
                    "Try again with clearer states."
                )

        except Exception as error:
            self.blink_status.set(
                f"Capture error: {error}"
            )

        self.root.after(15, self.monitor_blink)

    def reset_blink(self):
        self.blink.reset()

        self.blink_interval.set(
            "Last state duration: --"
        )

        self.blink_stats.set(
            "Average: -- | Min: -- | Max: --"
        )

        self.blink_counts.set(
            "Transitions: 0"
        )

        self.blink_status.set(
            "Measurements reset."
        )

    def export_blink(self):
        if not self.blink.events:
            messagebox.showinfo(
                "Export CSV",
                "No transitions have been recorded yet."
            )
            return

        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv")],
            initialfile="totk_blink_timings.csv"
        )

        if not path:
            return

        with open(
            path, "w", newline="", encoding="utf-8-sig"
        ) as file:

            writer = csv.writer(file)

            writer.writerow([
                "Timestamp",
                "Previous State",
                "Current State",
                "State Duration (ms)",
                "Transition Interval (ms)",
                "Color Score"
            ])

            for event in self.blink.events:
                writer.writerow([
                    event["timestamp"],
                    event["previous"],
                    event["current"],
                    f'{event["duration_ms"]:.4f}',
                    f'{event["interval_ms"]:.4f}',
                    f'{event["score"]:.6f}'
                ])

        messagebox.showinfo(
            "Export CSV",
            f"Measurements exported:\n{path}"
        )

    # --------------------------------------------------------
    # CLOSE
    # --------------------------------------------------------

    def close(self):
        self.monitor_running = False

        self.blink.close()
        self._drop()

        self.root.destroy()


# ============================================================
# MAIN
# ============================================================

def main():
    if sys.platform != "win32":
        sys.exit(
            "heart_tool.py is Windows-only while the game runs."
        )

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    root = tk.Tk()

    app = App(root)

    root.protocol(
        "WM_DELETE_WINDOW",
        app.close
    )

    root.mainloop()


if __name__ == "__main__":
    main()
