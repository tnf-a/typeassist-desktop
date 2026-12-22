"""TypeAssist Desktop – KI-Textassistent für Windows.

Trigger am Textende (z.B. "..tre") oder Popup-Menü per Hotkey; der Text des aktiven
Eingabefelds wird über die Zwischenablage gelesen, an ein LLM geschickt und ersetzt.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import queue
import sys
import threading
import time
import tkinter as tk
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import keyboard
import mouse
import pyperclip
import pystray
from PIL import Image, ImageDraw

from providers import ProviderError, make_provider

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("TYPEASSIST_CONFIG", APP_DIR / "config.toml"))
LOG_PATH = APP_DIR / "typeassist.log"

logging.basicConfig(
    filename=LOG_PATH,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    encoding="utf-8",
)
log = logging.getLogger("typeassist")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

MODIFIERS = ("shift", "ctrl", "alt", "alt gr", "windows", "left windows", "right windows")
RESET_KEYS = {
    "enter", "tab", "esc", "up", "down", "left", "right", "home", "end",
    "page up", "page down", "delete", "insert",
}


# --------------------------------------------------------------------------- Win32 helpers

class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hwndActive", wt.HWND),
        ("hwndFocus", wt.HWND), ("hwndCapture", wt.HWND), ("hwndMenuOwner", wt.HWND),
        ("hwndMoveSize", wt.HWND), ("hwndCaret", wt.HWND), ("rcCaret", wt.RECT),
    ]


def foreground() -> int:
    return user32.GetForegroundWindow() or 0


def process_name(hwnd: int) -> str:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wt.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name.lower()
        return ""
    finally:
        kernel32.CloseHandle(h)


def caret_pos(hwnd: int) -> tuple[int, int]:
    """Screen position below the text caret, falling back to the mouse cursor."""
    info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    tid = user32.GetWindowThreadProcessId(hwnd, None)
    if user32.GetGUIThreadInfo(tid, ctypes.byref(info)) and info.hwndCaret:
        pt = wt.POINT(info.rcCaret.left, info.rcCaret.bottom)
        user32.ClientToScreen(info.hwndCaret, ctypes.byref(pt))
        if pt.x or pt.y:
            return pt.x, pt.y + 4
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x + 12, pt.y + 16


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


def cursor_pos() -> tuple[int, int]:
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def work_area(x: int, y: int) -> tuple[int, int, int, int]:
    """Work area (left, top, right, bottom) of the monitor containing the point."""
    user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
    user32.MonitorFromPoint.restype = wt.HMONITOR
    mon = user32.MonitorFromPoint(wt.POINT(x, y), 2)  # MONITOR_DEFAULTTONEAREST
    info = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
    user32.GetMonitorInfoW(mon, ctypes.byref(info))
    r = info.rcWork
    return r.left, r.top, r.right, r.bottom


def activate(hwnd: int) -> None:
    if not hwnd or foreground() == hwnd:
        return
    fg_tid = user32.GetWindowThreadProcessId(foreground(), None)
    my_tid = kernel32.GetCurrentThreadId()
    user32.AttachThreadInput(my_tid, fg_tid, True)
    try:
        # A synthetic key event lifts Windows' foreground lock. F24 first (harmless);
        # Alt only as last resort because a lone Alt can open a classic menu bar.
        for vk in (None, 0x87, 0x12):
            if vk:
                user32.keybd_event(vk, 0, 0, 0)
            user32.SetForegroundWindow(hwnd)
            if vk:
                user32.keybd_event(vk, 0, 2, 0)
            time.sleep(0.03)
            if foreground() == hwnd:
                break
        user32.BringWindowToTop(hwnd)
    finally:
        user32.AttachThreadInput(my_tid, fg_tid, False)
    for _ in range(20):
        if foreground() == hwnd:
            break
        time.sleep(0.02)


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
user32.SetWindowsHookExW.restype = wt.HHOOK
user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.WindowFromPoint.argtypes = [wt.POINT]
user32.WindowFromPoint.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetAncestor.restype = wt.HWND
kernel32.GetModuleHandleW.restype = wt.HMODULE


def parse_mouse_spec(spec: str) -> tuple[str, set[str]] | None:
    """'ctrl+alt+right' -> ('right', {'ctrl', 'alt'}); '' -> None."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        return None
    button = parts[-1].replace("click", "").strip() or "right"
    if button not in ("right", "middle"):
        raise ValueError(f"menu_mouse: Taste '{parts[-1]}' nicht unterstützt (right oder middle)")
    mods = {"control": "ctrl", "strg": "ctrl", "windows": "win"}
    return button, {mods.get(p, p) for p in parts[:-1]}


kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HGLOBAL
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
user32.OpenClipboard.argtypes = [wt.HWND]
user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
user32.SetClipboardData.restype = wt.HANDLE
user32.RegisterClipboardFormatW.argtypes = [wt.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wt.UINT

# Marker formats that keep our clipboard writes out of Win+V history, cloud sync and
# clipboard managers (https://learn.microsoft.com/windows/win32/dataxchg/clipboard-formats).
PRIVATE_CLIPBOARD_FORMATS = (
    "ExcludeClipboardContentFromMonitorProcessing",
    "CanIncludeInClipboardHistory",
    "CanUploadToCloudClipboard",
)


def _hglobal(data: bytes) -> int:
    h = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
    if not h:
        raise pyperclip.PyperclipException("GlobalAlloc fehlgeschlagen")
    ptr = kernel32.GlobalLock(h)
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(h)
    return h


def set_clipboard_private(text: str) -> None:
    """Put text on the clipboard without it ending up in the clipboard history."""
    for _ in range(50):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.01)
    else:
        raise pyperclip.PyperclipException("Zwischenablage ist belegt")
    try:
        user32.EmptyClipboard()
        items = [(13, (text + "\0").encode("utf-16-le"))]  # CF_UNICODETEXT
        items += [(user32.RegisterClipboardFormatW(n), b"\0\0\0\0") for n in PRIVATE_CLIPBOARD_FORMATS]
        for fmt, data in items:
            h = _hglobal(data)
            if not user32.SetClipboardData(fmt, h):
                kernel32.GlobalFree(h)
    finally:
        user32.CloseClipboard()


def focus_is_password() -> bool:
    """True when the keyboard focus is in a password field (UI Automation)."""
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            c = auto.GetFocusedControl()
            return bool(c is not None and c.IsPassword)
    except Exception:  # noqa: BLE001
        log.exception("Passwortfeld-Prüfung fehlgeschlagen")
        return False


def focus_is_editable(editor_apps: list[str]) -> bool:
    """UI Automation check whether the keyboard focus is in an editable text control.
    Errors count as editable, i.e. the old replace-in-place behaviour."""
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            c = auto.GetFocusedControl()
            if c is None:
                return True
            vp = c.GetPattern(auto.PatternId.ValuePattern)
            if vp is not None:
                return not vp.IsReadOnly
            if c.ControlType in (auto.ControlType.EditControl, auto.ControlType.ComboBoxControl):
                return True
            if c.ControlType == auto.ControlType.DocumentControl:
                # Word & Co. expose their document without ValuePattern; a web page or
                # Electron app does the same but is read-only.
                return process_name(foreground()) in editor_apps
            return False
    except Exception:  # noqa: BLE001
        log.exception("UI-Automation-Prüfung fehlgeschlagen")
        return True


HOTKEY_MODS = {
    "ctrl": ("ctrl",), "alt": ("alt", "alt gr"), "shift": ("shift",),
    "win": ("left windows", "right windows"),
}


def parse_hotkey(spec: str) -> tuple[frozenset[str], frozenset[int]] | None:
    """'ctrl+alt+space' -> ({'ctrl','alt'}, scan codes of space). Matched by scan code, so
    AltGr characters (Strg+Alt = AltGr on German layouts) don't break it."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        return None
    alias = {"control": "ctrl", "strg": "ctrl", "windows": "win", "leertaste": "space"}
    parts = [alias.get(p, p) for p in parts]
    mods = frozenset(parts[:-1])
    if not mods <= HOTKEY_MODS.keys():
        raise ValueError(f"Hotkey '{spec}': unbekannter Modifier")
    return mods, frozenset(keyboard.key_to_scan_codes(parts[-1]))


def modifiers_down() -> set[str]:
    return {m for m, keys in HOTKEY_MODS.items() if any(keyboard.is_pressed(k) for k in keys)}


def single_instance() -> bool:
    kernel32.CreateMutexW(None, False, "TypeAssistDesktop_SingleInstance")
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


# --------------------------------------------------------------------------- config

@dataclass
class Command:
    label: str
    prompt: str
    trigger: str = ""
    mode: str = "replace"
    menu: bool = True
    custom: bool = False  # free-form instruction typed by the user: never logged

    @property
    def log_label(self) -> str:
        return "Eigene Anweisung" if self.custom else self.label


@dataclass
class Config:
    menu_hotkey: str = "ctrl+alt+space"
    menu_mouse: str = "ctrl+middle"
    popup_mode: str = "auto"
    pause_hotkey: str = "ctrl+alt+p"
    custom_prefix: str = "..:"
    custom_suffix: str = ".."
    undo_trigger: str = "..undo"
    scope: str = "all"
    paragraph_apps: list[str] = field(default_factory=list)
    ignore_apps: list[str] = field(default_factory=list)
    key_delay: float = 0.06
    clipboard_timeout: float = 1.0
    system_prompt: str = ""
    provider: dict = field(default_factory=dict)
    commands: list[Command] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "Config":
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        g = raw.get("general", {})
        cfg = cls(
            **{k: g[k] for k in (
                "menu_hotkey", "menu_mouse", "popup_mode", "pause_hotkey", "custom_prefix", "custom_suffix", "undo_trigger",
                "scope", "key_delay", "clipboard_timeout",
            ) if k in g},
            paragraph_apps=[a.lower() for a in g.get("paragraph_apps", [])],
            ignore_apps=[a.lower() for a in g.get("ignore_apps", [])],
            system_prompt=raw.get("prompts", {}).get("system", ""),
            provider=raw.get("provider", {}),
            commands=[Command(**c) for c in raw.get("commands", [])],
        )
        triggers = [c.trigger for c in cfg.commands if c.trigger] + [cfg.undo_trigger]
        for a in triggers:
            for b in triggers:
                if a != b and b.startswith(a):
                    log.warning("Trigger '%s' ist Präfix von '%s' – '%s' wird nie ausgelöst", a, b, b)
        return cfg


# --------------------------------------------------------------------------- UI (Tk, main thread)

class UI:
    """All Tk work happens on the main thread; other threads use call()."""

    def __init__(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.q: queue.Queue = queue.Queue()
        self.overlay = tk.Toplevel(self.root)
        self.overlay.withdraw()
        self.overlay.overrideredirect(True)
        self.overlay.attributes("-topmost", True, "-alpha", 0.93)
        self.overlay_label = tk.Label(
            self.overlay, text="", bg="#1f2430", fg="#f2f2f2", padx=10, pady=5,
            font=("Segoe UI", 10),
        )
        self.overlay_label.pack()
        self.overlay.update_idletasks()
        # never take focus away from the target app
        hwnd = user32.GetParent(self.overlay.winfo_id()) or self.overlay.winfo_id()
        GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = -20, 0x08000000, 0x00000080
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        self._hide_job = None
        self.root.after(30, self._poll)

    def _poll(self):
        try:
            while True:
                fn, args, done, box = self.q.get_nowait()
                try:
                    box["r"] = fn(*args)
                except Exception as e:  # noqa: BLE001
                    log.exception("UI-Fehler")
                    box["e"] = e
                done.set()
        except queue.Empty:
            pass
        self.root.after(30, self._poll)

    def call(self, fn, *args):
        done, box = threading.Event(), {}
        self.q.put((fn, args, done, box))
        done.wait()
        if "e" in box:
            raise box["e"]
        return box.get("r")

    # -- overlay
    def show(self, text: str, pos: tuple[int, int], color: str = "#1f2430", hide_after: float = 0):
        def _show():
            if self._hide_job:
                self.root.after_cancel(self._hide_job)
                self._hide_job = None
            self.overlay_label.config(text=text, bg=color)
            self.overlay.geometry(f"+{pos[0]}+{pos[1]}")
            self.overlay.deiconify()
            self.overlay.lift()
            if hide_after:
                self._hide_job = self.root.after(int(hide_after * 1000), self.overlay.withdraw)
        self.q.put((_show, (), threading.Event(), {}))

    def hide(self):
        self.q.put((self.overlay.withdraw, (), threading.Event(), {}))

    # -- popup menu (blocks until closed); returns chosen key or None
    def menu(self, items: list[tuple[str, str, str] | None], pos: tuple[int, int]):
        anchor = tk.Toplevel(self.root)
        anchor.overrideredirect(True)
        anchor.attributes("-topmost", True, "-alpha", 0.0)
        anchor.geometry(f"1x1+{pos[0]}+{pos[1]}")
        anchor.update()
        activate(user32.GetParent(anchor.winfo_id()) or anchor.winfo_id())
        anchor.focus_force()
        chosen = {"v": None}
        m = tk.Menu(anchor, tearoff=False, font=("Segoe UI", 10))
        keys = "123456789abcdefghijklmnopqrstuvwxyz"
        n = 0
        for it in items:
            if it is None:
                m.add_separator()
                continue
            key, label, trigger = it
            acc = keys[n] if n < len(keys) else " "
            n += 1
            m.add_command(label=f"{acc}   {label}", underline=0, accelerator=trigger,
                          command=lambda k=key: chosen.__setitem__("v", k))
        try:
            m.tk_popup(pos[0], pos[1])
        finally:
            m.grab_release()
        anchor.update()
        anchor.destroy()
        return chosen["v"]

    def popup(self, title: str, text: str, pos: tuple[int, int]):
        """Editable result window; closes on Esc or when focus leaves it."""
        win = tk.Toplevel(self.root)
        win.title(f"TypeAssist – {title}")
        win.attributes("-topmost", True)
        font = ("Segoe UI", 10)
        lines = sum(max(1, len(line) // 70 + 1) for line in text.splitlines() or [""])
        height = min(max(lines, 4), 24)
        frame = tk.Frame(win)
        frame.pack(fill="both", expand=True, padx=8, pady=(8, 4))
        sb = tk.Scrollbar(frame)
        sb.pack(side="right", fill="y")
        box = tk.Text(frame, wrap="word", width=72, height=height, font=font, undo=True,
                      relief="flat", padx=6, pady=4, yscrollcommand=sb.set)
        box.pack(side="left", fill="both", expand=True)
        sb.config(command=box.yview)
        box.insert("1.0", text)
        box.edit_reset()
        bar = tk.Frame(win)
        bar.pack(fill="x", padx=8, pady=(0, 8))

        def copy(_=None):
            try:
                sel = box.get("sel.first", "sel.last")
            except tk.TclError:
                sel = box.get("1.0", "end-1c")
            win.clipboard_clear()
            win.clipboard_append(sel)
            hint.config(text="Kopiert ✓")
            win.after(1500, lambda: hint.winfo_exists() and hint.config(text=HINT))

        HINT = "Esc oder Klick außerhalb schließt"
        tk.Button(bar, text="Kopieren", command=copy, font=font, padx=10).pack(side="left")
        hint = tk.Label(bar, text=HINT, fg="#777", font=("Segoe UI", 9))
        hint.pack(side="left", padx=10)

        def select_all(_=None):
            box.tag_add("sel", "1.0", "end-1c")
            return "break"

        def maybe_close(_=None):
            win.after(150, lambda: win.winfo_exists() and win.focus_get() is None and win.destroy())

        box.bind("<Control-a>", select_all)
        win.bind("<Escape>", lambda _: win.destroy())
        win.bind("<FocusOut>", maybe_close)
        win.update_idletasks()
        # open at the mouse, kept inside the work area of that monitor
        w, h = win.winfo_reqwidth(), win.winfo_reqheight() + 40  # + title bar
        mx, my = cursor_pos()
        left, top, right, bottom = work_area(mx, my)
        x = max(left, min(mx + 10, right - w - 10))
        y = max(top, min(my + 10, bottom - h - 10))
        win.geometry(f"+{x}+{y}")
        win.update()
        activate(user32.GetParent(win.winfo_id()) or win.winfo_id())
        win.focus_force()
        box.focus_set()

    def ask(self, title: str, pos: tuple[int, int]) -> str | None:
        win = tk.Toplevel(self.root)
        win.title(title)
        win.attributes("-topmost", True)
        win.resizable(False, False)
        win.geometry(f"+{pos[0]}+{pos[1]}")
        tk.Label(win, text=title, font=("Segoe UI", 10)).pack(anchor="w", padx=10, pady=(8, 2))
        var = tk.StringVar()
        entry = tk.Entry(win, textvariable=var, width=60, font=("Segoe UI", 10))
        entry.pack(padx=10, pady=(0, 10))
        result = {"v": None}

        def ok(_=None):
            result["v"] = var.get().strip() or None
            win.destroy()

        entry.bind("<Return>", ok)
        win.bind("<Escape>", lambda _: win.destroy())
        win.update()
        activate(user32.GetParent(win.winfo_id()) or win.winfo_id())
        win.focus_force()
        entry.focus_set()
        win.grab_set()
        win.wait_window()
        return result["v"]


# --------------------------------------------------------------------------- core

@dataclass
class HistoryEntry:
    hwnd: int
    original: str
    scope: str


class TypeAssist:
    def __init__(self, ui: UI):
        self.ui = ui
        self.cfg: Config = Config()
        self.provider = None
        self.buf = ""
        self.buf_hwnd = 0
        self.paused = False
        self.busy = False
        self.sending = False
        self.cancelled = False
        self.history: list[HistoryEntry] = []
        self.jobs: queue.Queue = queue.Queue()
        self.hk_menu = self.hk_pause = None
        self.mouse_spec = None
        self.icon: pystray.Icon | None = None
        self.reload()
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._mouse_hook_thread, daemon=True).start()
        keyboard.on_press(self._on_key)
        mouse.on_button(lambda *a: self._reset(), types=(mouse.DOWN,))

    # -- config
    def reload(self):
        try:
            cfg = Config.load(CONFIG_PATH)
            provider = make_provider(cfg.provider)
            mouse_spec = parse_mouse_spec(cfg.menu_mouse)
            hk_menu, hk_pause = parse_hotkey(cfg.menu_hotkey), parse_hotkey(cfg.pause_hotkey)
        except Exception as e:  # noqa: BLE001
            log.exception("Konfiguration fehlerhaft")
            self.notify(f"Konfiguration fehlerhaft: {e}")
            return
        self.cfg, self.provider, self.mouse_spec = cfg, provider, mouse_spec
        self.hk_menu, self.hk_pause = hk_menu, hk_pause
        log.info("Konfiguration geladen: %d Befehle, Provider %s/%s",
                 len(cfg.commands), cfg.provider.get("type"), cfg.provider.get("model"))

    def notify(self, msg: str):
        log.info("Hinweis: %s", msg)
        if self.icon and self.icon.HAS_NOTIFICATION:
            try:
                self.icon.notify(msg, "TypeAssist")
            except Exception:  # noqa: BLE001
                pass

    def toggle_pause(self):
        self.paused = not self.paused
        self._reset()
        self.update_icon()
        self.ui.show("TypeAssist pausiert" if self.paused else "TypeAssist aktiv",
                     caret_pos(foreground()), "#555" if self.paused else "#2e7d32", hide_after=1.2)

    # -- keystroke buffer (keyboard hook thread)
    def _reset(self):
        self.buf = ""

    @staticmethod
    def _hotkey_hit(ev: keyboard.KeyboardEvent, hk) -> bool:
        return bool(hk) and ev.scan_code in hk[1] and modifiers_down() == hk[0]

    def _on_key(self, ev: keyboard.KeyboardEvent):
        if self.busy and ev.name == "esc":  # we never send Esc ourselves
            self.cancelled = True
            return
        if self.sending or self.busy:
            return
        if self._hotkey_hit(ev, self.hk_pause):
            threading.Thread(target=self.toggle_pause, daemon=True).start()
            return
        if self._hotkey_hit(ev, self.hk_menu):
            return self._submit(("menu",))
        if self.paused:
            return
        name = ev.name or ""
        hwnd = foreground()
        if hwnd != self.buf_hwnd:
            self.buf_hwnd, self.buf = hwnd, ""
        if name == "space":
            ch = " "
        elif len(name) == 1:
            if keyboard.is_pressed("ctrl") and not keyboard.is_pressed("alt"):
                self.buf = ""
                return
            ch = name
        elif name == "backspace":
            self.buf = self.buf[:-1]
            return
        elif name in RESET_KEYS:
            self.buf = ""
            return
        else:
            return
        self.buf = (self.buf + ch)[-300:]
        self._check_triggers()

    def _check_triggers(self):
        cfg, buf = self.cfg, self.buf
        if buf.endswith(cfg.undo_trigger):
            return self._submit(("undo", len(cfg.undo_trigger)))
        for cmd in cfg.commands:
            if cmd.trigger and buf.endswith(cmd.trigger):
                return self._submit(("trigger", cmd, len(cmd.trigger)))
        pre, suf = cfg.custom_prefix, cfg.custom_suffix
        if pre and suf and buf.endswith(suf):
            start = buf.rfind(pre, 0, len(buf) - len(suf))
            if start >= 0:
                instr = buf[start + len(pre): len(buf) - len(suf)].strip()
                if instr:
                    cmd = Command(label=f"„{instr}“", prompt=instr, custom=True)
                    return self._submit(("trigger", cmd, len(buf) - start))

    def _submit(self, job: tuple, hwnd: int | None = None):
        if self.busy or self.paused and job[0] != "menu":
            return
        self.busy = True
        self.cancelled = False
        self.buf = ""
        self.jobs.put((job, hwnd or foreground()))

    # -- mouse hook for the menu (own WH_MOUSE_LL hook, so the click can be swallowed)
    def _mouse_hook_thread(self):
        WM_DOWN = {"right": 0x0204, "middle": 0x0207}
        WM_UP = {"right": 0x0205, "middle": 0x0208}
        # Read modifier state from the keyboard hook, not GetAsyncKeyState: the suppressing
        # menu hotkey holds back Ctrl/Alt key events until it knows whether they belong to it.
        MODS = {"ctrl": ("ctrl",), "alt": ("alt", "alt gr"), "shift": ("shift",),
                "win": ("left windows", "right windows")}
        swallowing = {"up": None}

        def mods_match(wanted: set[str]) -> bool:
            for name, keys in MODS.items():
                down = any(keyboard.is_pressed(k) for k in keys)
                if down != (name in wanted):
                    return False
            return True

        @HOOKPROC
        def proc(n_code, w_param, l_param):
            try:
                spec = self.mouse_spec
                if n_code == 0 and spec and not self.sending:
                    info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    button, mods = spec
                    if w_param == WM_DOWN[button] and mods_match(mods):
                        swallowing["up"] = WM_UP[button]
                        if mods & {"alt", "win"}:
                            # Mask key: without a key event between Alt/Win down and up (the click
                            # was swallowed) apps go into menu / access-key mode and ignore our
                            # Ctrl+C. A Ctrl tap reliably clears that; vkE8 covers Alt/Win alone.
                            mask = 0x11 if "ctrl" in mods else 0xE8
                            user32.keybd_event(mask, 0, 0, 0)
                            user32.keybd_event(mask, 0, 2, 0)
                        target = user32.GetAncestor(user32.WindowFromPoint(info.pt), 2) or foreground()
                        self._submit(("menu", (info.pt.x, info.pt.y)), target)
                        return 1
                    if w_param == swallowing["up"]:
                        swallowing["up"] = None
                        return 1
            except Exception:  # noqa: BLE001
                log.exception("Maus-Hook")
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        self._mouse_proc = proc  # keep a reference, or ctypes frees the callback
        if not user32.SetWindowsHookExW(14, proc, kernel32.GetModuleHandleW(None), 0):
            log.error("Maus-Hook konnte nicht installiert werden (%d)", ctypes.get_last_error())
            return
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    # -- worker thread
    def _worker(self):
        while True:
            job, hwnd = self.jobs.get()
            self.update_icon()
            try:
                if process_name(hwnd) in self.cfg.ignore_apps or focus_is_password():
                    continue
                kind = job[0]
                if kind == "trigger":
                    self._run_trigger(hwnd, job[1], job[2])
                elif kind == "undo":
                    self._run_undo(hwnd, job[1])
                elif kind == "menu":
                    self._run_menu(hwnd, job[1] if len(job) > 1 else None)
            except Exception as e:  # noqa: BLE001
                log.exception("Fehler bei %s", job[0])
                self.ui.show(f"Fehler: {e}", caret_pos(hwnd), "#b71c1c", hide_after=4)
            finally:
                self.sending = False
                self.busy = False
                self.buf = ""
                self.update_icon()

    def _wait_modifiers(self, timeout=2.0):
        end = time.time() + timeout
        while time.time() < end and any(keyboard.is_pressed(m) for m in MODIFIERS):
            time.sleep(0.02)

    def _send(self, combo: str, times: int = 1):
        self.sending = True
        for _ in range(times):
            keyboard.send(combo)
            time.sleep(0.008)
        time.sleep(self.cfg.key_delay)

    def _scope_for(self, hwnd: int) -> str:
        return "paragraph" if process_name(hwnd) in self.cfg.paragraph_apps else self.cfg.scope

    def _select(self, scope: str):
        self._send("ctrl+shift+up" if scope == "paragraph" else "ctrl+a")

    def _copy(self, timeout: float | None = None) -> str:
        seq = user32.GetClipboardSequenceNumber()
        self._send("ctrl+c")
        end = time.time() + (timeout or self.cfg.clipboard_timeout)
        while time.time() < end:
            if user32.GetClipboardSequenceNumber() != seq:
                time.sleep(0.03)
                try:
                    return pyperclip.paste()
                except pyperclip.PyperclipException:
                    return ""
            time.sleep(0.015)
        return ""

    def _paste(self, text: str):
        set_clipboard_private(text)
        time.sleep(0.03)
        self._send("ctrl+v")
        time.sleep(0.25)  # let the target app read the clipboard before we restore it

    @staticmethod
    def _save_clipboard() -> str | None:
        try:
            return pyperclip.paste()
        except pyperclip.PyperclipException:
            return None

    @staticmethod
    def _restore_clipboard(saved: str | None):
        if saved is not None:
            try:
                set_clipboard_private(saved)
            except pyperclip.PyperclipException:
                pass

    def _transform(self, cmd: Command, text: str, hwnd: int) -> str | None:
        """Run the LLM with an overlay; returns None when cancelled."""
        pos = caret_pos(hwnd)
        self.ui.show(f"⏳ {cmd.label} … (Esc = Abbrechen)", pos)
        result: dict = {}

        def run():
            try:
                result["text"] = self.provider.complete(
                    self.cfg.system_prompt, f"Instruction: {cmd.prompt}\n\nText:\n{text}"
                )
            except Exception as e:  # noqa: BLE001
                result["err"] = e

        t = threading.Thread(target=run, daemon=True)
        t0 = time.time()
        t.start()
        while t.is_alive() and not self.cancelled:  # Esc sets cancelled (see _on_key)
            t.join(0.05)
        if self.cancelled:
            self.ui.show("Abgebrochen", pos, "#555", hide_after=1.2)
            return None
        if "err" in result:
            err = result["err"]
            msg = str(err) if isinstance(err, ProviderError) else f"{type(err).__name__}: {err}"
            raise RuntimeError(msg)
        out = result["text"].strip("\n")
        log.info("%s: %d → %d Zeichen in %.1fs", cmd.log_label, len(text), len(out), time.time() - t0)
        self.ui.hide()
        return out

    def _apply(self, hwnd: int, cmd: Command, original: str, result: str, scope: str, saved):
        final = f"{original.rstrip()}\n\n{result}" if cmd.mode == "append" else result
        if foreground() != hwnd:
            set_clipboard_private(final)
            self.ui.show("Fenster gewechselt – Ergebnis liegt in der Zwischenablage",
                         caret_pos(foreground()), "#e65100", hide_after=4)
            return
        self._paste(final)
        self._restore_clipboard(saved)
        self.history = (self.history + [HistoryEntry(hwnd, original, scope)])[-20:]

    def _run_trigger(self, hwnd: int, cmd: Command, n_delete: int):
        time.sleep(self.cfg.key_delay * 2)
        self._wait_modifiers()
        saved = self._save_clipboard()
        self._send("backspace", n_delete)
        scope = self._scope_for(hwnd)
        self._select(scope)
        text = self._copy()
        if not text.strip():
            self._send("right")
            self._restore_clipboard(saved)
            self.ui.show("Kein Text gefunden", caret_pos(hwnd), "#555", hide_after=1.5)
            return
        try:
            result = self._transform(cmd, text, hwnd)
        except Exception:
            if foreground() == hwnd:
                self._send("right")
            self._restore_clipboard(saved)
            raise
        if result is None:
            if foreground() == hwnd:
                self._send("right")
            self._restore_clipboard(saved)
            return
        self._apply(hwnd, cmd, text, result, scope, saved)

    def _run_undo(self, hwnd: int, n_delete: int):
        time.sleep(self.cfg.key_delay * 2)
        self._wait_modifiers()
        self._send("backspace", n_delete)
        entry = next((h for h in reversed(self.history) if h.hwnd == hwnd), None)
        if not entry:
            self.ui.show("Nichts zum Rückgängigmachen", caret_pos(hwnd), "#555", hide_after=1.5)
            return
        self.history.remove(entry)
        if entry.scope == "selection":
            self._send("ctrl+z")  # selection can't be re-created reliably; use the app's own undo
            return
        saved = self._save_clipboard()
        self._select(entry.scope)
        self._paste(entry.original)
        self._restore_clipboard(saved)

    def _run_menu(self, hwnd: int, click_pos: tuple[int, int] | None = None):
        self._wait_modifiers()
        if foreground() != hwnd:  # clicked into a window that wasn't active
            activate(hwnd)
            time.sleep(self.cfg.key_delay)
        mode = self.cfg.popup_mode
        editable = mode != "always" and (mode == "never" or focus_is_editable(self.cfg.paragraph_apps))
        saved = self._save_clipboard()
        text = self._copy(timeout=0.3)  # empty when nothing is selected
        scope = "selection"
        if not text.strip():
            scope = self._scope_for(hwnd)
            self._select(scope)
            text = self._copy()
        self.sending = False
        pos = click_pos or caret_pos(hwnd)
        cfg = self.cfg
        items: list = [(str(i), c.label, c.trigger) for i, c in enumerate(cfg.commands) if c.menu]
        items += [None, ("custom", "Eigene Anweisung …", f"{cfg.custom_prefix}…{cfg.custom_suffix}")]
        if any(h.hwnd == hwnd for h in self.history):
            items.append(("undo", "Letzte Ersetzung rückgängig", cfg.undo_trigger))
        choice = self.ui.call(self.ui.menu, items, pos)
        log.info("Menü (%s, %d Zeichen, %s): Auswahl %s", scope, len(text),
                 "Textfeld" if editable else "Popup", choice)
        cmd = None
        if choice == "custom":
            instr = self.ui.call(self.ui.ask, "Anweisung an die KI:", pos)
            cmd = Command(label=f"„{instr}“", prompt=instr, custom=True) if instr else None
        elif choice and choice.isdigit():
            cmd = self.cfg.commands[int(choice)]
        activate(hwnd)
        time.sleep(self.cfg.key_delay)
        if choice == "undo":
            self._restore_clipboard(saved)
            return self._run_undo(hwnd, 0)
        if cmd is None:
            self._restore_clipboard(saved)
            return
        if not text.strip():
            self._restore_clipboard(saved)
            self.ui.show("Kein Text markiert", pos, "#555", hide_after=1.5)
            return
        result = self._transform(cmd, text, hwnd)
        if result is None:
            self._restore_clipboard(saved)
            return
        if not editable:
            self._restore_clipboard(saved)
            self.ui.q.put((self.ui.popup, (cmd.label, result, pos), threading.Event(), {}))
            return
        if scope == "all":
            self._select("all")  # re-establish the selection after the menu took focus
        self._apply(hwnd, cmd, text, result, scope, saved)

    # -- tray
    def _icon_image(self) -> Image.Image:
        color = "#9e9e9e" if self.paused else ("#ef6c00" if self.busy else "#2e7d32")
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((2, 2, 62, 62), radius=14, fill=color)
        d.text((19, 8), "T", fill="white", font_size=44)
        return img

    def update_icon(self):
        if self.icon:
            self.icon.icon = self._icon_image()
            self.icon.title = "TypeAssist – " + (
                "pausiert" if self.paused else "arbeitet …" if self.busy else "aktiv")

    def run_tray(self):
        def open_file(p):
            return lambda: os.startfile(p)

        def quit_app():
            self.icon.stop()
            self.ui.root.after(0, self.ui.root.destroy)

        menu = pystray.Menu(
            pystray.MenuItem(
                lambda _: "Fortsetzen" if self.paused else "Pausieren",
                lambda: self.toggle_pause(), default=True),
            pystray.MenuItem("Konfiguration öffnen", open_file(CONFIG_PATH)),
            pystray.MenuItem("Konfiguration neu laden", lambda: self.reload()),
            pystray.MenuItem("Log öffnen", open_file(LOG_PATH)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Beenden", quit_app),
        )
        self.icon = pystray.Icon("TypeAssist", self._icon_image(), "TypeAssist – aktiv", menu)
        self.icon.run_detached()


def main():
    if not single_instance():
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except OSError:
        pass
    ui = UI()
    app = TypeAssist(ui)
    app.run_tray()
    log.info("TypeAssist gestartet")
    try:
        ui.root.mainloop()
    finally:
        keyboard.unhook_all()
        mouse.unhook_all()
        log.info("TypeAssist beendet")
        os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
