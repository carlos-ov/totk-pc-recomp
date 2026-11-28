"""Live heart editor for a running TotK Recomp instance (Windows, standard library only).

Run it from the repository root:

    .venv\\Scripts\\python tools\\heart_tool.py

The window shows the player's current Life and MaxLife as hearts and lets the buttons or the slider change Life. It
writes the same live HUD game-data entry that runtime/lightbar.c reads: the value is in quarter-hearts (4 = one heart),
and the tool never writes below one quarter-heart or above MaxLife, so it cannot kill the player.

The offsets and key hashes were measured on game 1.4.3. The scene slot of 1.1.0 and 1.2.1 is tried too, but the hash
check is what accepts a chain, so a wrong version or a wrong address simply leaves the tool unable to find health.
It reads and writes only the running process's memory; it needs no game files.
"""
import ctypes
import ctypes.wintypes as wintypes
import struct
import sys
import time
import tkinter as tk
from tkinter import ttk

MAIN_BASE = 0x7000000000
SCENE_SLOTS = (0x3ADD238, 0x4630A68, 0x4728538)   # 1.4.3, 1.1.0, 1.2.1
LIFE_HASH = 0x31AB5580                            # game-data key "Life"
MAX_LIFE_HASH = 0xFBE01DA1                        # game-data key "MaxLife"
LIFE_ENTRY = 4
MAX_LIFE_ENTRY = 5
QUARTERS_PER_HEART = 4
MIN_LIFE = 1                                      # one quarter-heart; 0 is death
MAX_LIFE_LIMIT = 100 * QUARTERS_PER_HEART         # sanity limit for MaxLife
STILL_ACTIVE = 259
PROCESS_ACCESS = 0x438                            # VM_READ | VM_WRITE | VM_OPERATION | QUERY_INFORMATION
TH32CS_SNAPPROCESS = 0x2
MAX_PATH = 260

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32 = ctypes.WinDLL("user32", use_last_error=True)

k32.OpenProcess.restype = wintypes.HANDLE
k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
k32.CloseHandle.argtypes = (wintypes.HANDLE,)
k32.ReadProcessMemory.restype = wintypes.BOOL
k32.ReadProcessMemory.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                  ctypes.POINTER(ctypes.c_size_t))
k32.WriteProcessMemory.restype = wintypes.BOOL
k32.WriteProcessMemory.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                   ctypes.POINTER(ctypes.c_size_t))
k32.GetExitCodeProcess.restype = wintypes.BOOL
k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
k32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
k32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
k32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
u32.EnumWindows.argtypes = (WNDENUMPROC, wintypes.LPARAM)
u32.IsWindowVisible.argtypes = (wintypes.HWND,)
u32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
u32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
u32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * MAX_PATH)]


def _window_pid():
    """PID of the visible game window, or None."""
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
        if cls.value == "TotKRecompWindow" or title.value == "TotK Recomp":
            found.append(pid.value)
            return False
        return True

    u32.EnumWindows(visit, 0)
    return found[0] if found else None


def _process_pid():
    """PID of a running totk.exe found through a process snapshot, or None."""
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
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
            if not k32.Process32NextW(snap, ctypes.byref(entry)):
                break
    k32.CloseHandle(snap)
    return pid


def find_game_pid():
    """The game window's PID first, a totk.exe process second."""
    return _window_pid() or _process_pid()


class Health:
    """The live Life and MaxLife entries of the player's HUD, with their addresses cached between reads."""

    def __init__(self, pid):
        self.pid = pid
        self.h = k32.OpenProcess(PROCESS_ACCESS, False, pid)
        if not self.h:
            raise OSError(f"OpenProcess({pid}) failed: {ctypes.WinError(ctypes.get_last_error())}")
        self.life_ptr = 0
        self.max_ptr = 0

    def close(self):
        if self.h:
            k32.CloseHandle(self.h)
        self.h = 0

    def alive(self):
        code = wintypes.DWORD()
        return bool(self.h and k32.GetExitCodeProcess(self.h, ctypes.byref(code)) and code.value == STILL_ACTIVE)

    def _read(self, addr, size):
        if not addr:
            return None
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t()
        if not k32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), buf, size, ctypes.byref(got)) or got.value != size:
            return None
        return buf.raw

    def _u64(self, addr):
        data = self._read(addr, 8)
        return struct.unpack("<Q", data)[0] if data else 0

    def _i32(self, addr):
        data = self._read(addr, 4)
        return struct.unpack("<i", data)[0] if data else None

    def _record(self, entry):
        """(value, hash) of a {u64 vtable, u32 value, u32 hash} game-data entry, or None."""
        data = self._read(entry, 16)
        if not data:
            return None
        _vtable, value, key = struct.unpack("<QII", data)
        return value, key

    def _player_actor(self, slot):
        module = self._u64(MAIN_BASE + slot)
        scene = self._u64(module + 0x1E8) if module else 0
        count = self._i32(scene + 0x50) if scene else None
        if count is None or not 14 <= count <= 256:
            return 0
        comps = self._u64(scene + 0x58)
        resident = self._u64(comps + 13 * 8) if comps else 0
        count = self._i32(resident + 0x20) if resident else None
        if count is None or not 1 <= count <= 64:
            return 0
        links = self._u64(resident + 0x28)
        for i in range(count):
            data = self._u64(links + i * 0x70 + 8) if links else 0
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
        return self._u64(entries + LIFE_ENTRY * 8), self._u64(entries + MAX_LIFE_ENTRY * 8)

    def _valid(self, life_ptr, max_ptr):
        life = self._record(life_ptr) if life_ptr else None
        max_life = self._record(max_ptr) if max_ptr else None
        if not life or not max_life or life[1] != LIFE_HASH or max_life[1] != MAX_LIFE_HASH:
            return None
        if not 1 <= max_life[0] <= MAX_LIFE_LIMIT:
            return None
        return life[0], max_life[0]

    def find(self):
        """Walk from the player actor to the two entries; True when both carry their keys."""
        for slot in SCENE_SLOTS:
            actor = self._player_actor(slot)
            if not actor:
                continue
            life_ptr, max_ptr = self._entries(actor)
            state = self._valid(life_ptr, max_ptr)
            if state:
                self.life_ptr, self.max_ptr = life_ptr, max_ptr
                return True
        self.life_ptr = self.max_ptr = 0
        return False

    def read(self):
        state = self._valid(self.life_ptr, self.max_ptr)
        if state:
            return state
        if self.find():
            return self._valid(self.life_ptr, self.max_ptr)
        return None

    def write(self, value):
        """Write Life, clamped to [MIN_LIFE, MaxLife]; the written value, or None."""
        state = self.read()
        if not state:
            return None
        value = max(MIN_LIFE, min(int(value), state[1]))
        buf = ctypes.create_string_buffer(struct.pack("<I", value), 4)
        got = ctypes.c_size_t()
        if not k32.WriteProcessMemory(self.h, ctypes.c_void_p(self.life_ptr + 8), buf, 4, ctypes.byref(got)):
            return None
        return value if got.value == 4 else None


class App:
    def __init__(self, root):
        self.root = root
        root.title("TotK Recomp - live hearts")
        root.resizable(False, False)
        self.health = None
        self.next_scan = 0.0
        self.dragging = False

        frame = ttk.Frame(root, padding=12)
        frame.grid(sticky="nsew")

        self.status = ttk.Label(frame, text="Looking for totk.exe...")
        self.status.grid(row=0, column=0, sticky="w")

        self.info = tk.StringVar(value="--")
        ttk.Label(frame, textvariable=self.info, font=("Segoe UI", 15, "bold")).grid(row=1, column=0, pady=(8, 2))

        background = ttk.Style().lookup("TFrame", "background") or "#f0f0f0"
        self.canvas = tk.Canvas(frame, width=760, height=54, highlightthickness=0, bg=background)
        self.canvas.grid(row=2, column=0, pady=(0, 8))

        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, sticky="ew")
        for column, (text, delta) in enumerate((("-1 heart", -4), ("-1/4", -1), ("+1/4", 1), ("+1 heart", 4))):
            ttk.Button(buttons, text=text, command=lambda d=delta: self.adjust(d)).grid(row=0, column=column, padx=2)
        ttk.Button(buttons, text="Full", command=self.fill).grid(row=0, column=4, padx=(12, 2))

        slider_row = ttk.Frame(frame)
        slider_row.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        self.scale = tk.Scale(slider_row, from_=1, to=20, orient=tk.HORIZONTAL, resolution=1, showvalue=False,
                              length=620, command=self._scale_moved)
        self.scale.pack(side=tk.LEFT)
        self.scale.bind("<ButtonPress-1>", lambda _event: setattr(self, "dragging", True))
        self.scale.bind("<ButtonRelease-1>", self._scale_released)
        self.scale_value = ttk.Label(slider_row, text="", width=16)
        self.scale_value.pack(side=tk.LEFT, padx=(8, 0))

        ttk.Label(frame, text="Minimum: 1 quarter-heart (Life 1). The value is clamped to MaxLife.",
                  foreground="#666666").grid(row=5, column=0, sticky="w", pady=(8, 0))

        self.root.after(150, self.refresh)

    def _scale_moved(self, value):
        try:
            life = int(round(float(value)))
        except ValueError:
            return
        self.scale_value.configure(text=f"{life / QUARTERS_PER_HEART:g} hearts")

    def _scale_released(self, _event):
        self.dragging = False
        self.set_life(int(round(self.scale.get())))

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
        self._set_status(f"Connected to PID {self.health.pid}")
        self.info.set(f"{life / QUARTERS_PER_HEART:g} / {max_life / QUARTERS_PER_HEART:g} hearts"
                      f"   ({life}/{max_life} quarter-hearts)")
        self.scale.configure(to=max_life, state=tk.NORMAL)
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

        state = self.health.read() if self.health else None
        if not state:
            if self.health:
                self._clear(f"Connected to PID {self.health.pid}; health not found (loading screen?)")
            else:
                self._clear("totk.exe not found; start the game.")
        else:
            self._show_state(state)
        self.root.after(250, self.refresh)

    def _draw(self, life, max_life):
        self.canvas.delete("all")
        if max_life <= 0:
            return
        hearts = (max_life + QUARTERS_PER_HEART - 1) // QUARTERS_PER_HEART
        width = int(self.canvas.cget("width"))
        spacing = min(30.0, (width - 20) / hearts)
        x0 = (width - hearts * spacing) / 2
        size = max(7, min(20, int(spacing * 0.85)))
        for i in range(hearts):
            quarters = max(0, min(QUARTERS_PER_HEART, life - i * QUARTERS_PER_HEART))
            if quarters == QUARTERS_PER_HEART:
                glyph, color = "\u2665", "#e03030"       # full
            elif quarters:
                glyph, color = "\u2665", "#ff8c00"       # partial
            else:
                glyph, color = "\u2661", "#555555"       # empty
            self.canvas.create_text(x0 + i * spacing + spacing / 2, 27, text=glyph, fill=color,
                                    font=("Segoe UI Symbol", size))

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
            self._set_status("Could not write Life; the player may be loading.")
            return
        self._show_state(self.health.read() or (written, state[1]))

    def close(self):
        self._drop()
        self.root.destroy()


def main():
    if sys.platform != "win32":
        sys.exit("heart_tool.py is Windows-only while the game runs.")
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    root = tk.Tk()
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app.close)
    root.mainloop()


if __name__ == "__main__":
    main()
