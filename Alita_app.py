import ctypes
from ctypes import wintypes
import os
import sys
import shutil
import subprocess
import urllib.request
import socket
import threading
import time
import uvicorn
import webview
import pystray
from PIL import Image, ImageDraw
from Alita_server import app as fastapi_app

HOST = "127.0.0.1"
PORT = 8000

# Window geometry
HUD_W, HUD_H = 1100, 700
ISLAND_W, ISLAND_H = 420, 68
ISLAND_CORNER_RADIUS = 34  # Soft pill curve
SNAP_DIST = 48             # Magnetic snap distance (px) from screen edges

# Windows hotkey & window style constants
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000
VK_SPACE = 0x20
VK_LBUTTON = 0x01
WM_HOTKEY = 0x0312

GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SPI_GETWORKAREA = 0x0030
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_DONOTROUND = 1
DWMWCP_ROUND = 2
DWMWA_BORDER_COLOR = 34
DWMWA_COLOR_NONE = 0xFFFFFFFE
DWMWA_COLOR_DEFAULT = 0xFFFFFFFF
RGN_OR = 2

WINDOW_TITLE = "ALITA // Neural Interface"

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
dwmapi = ctypes.windll.dwmapi

# 64-bit safe Win32 handle types
user32.FindWindowW.restype = wintypes.HWND
gdi32.CreateRoundRectRgn.restype = wintypes.HRGN
gdi32.CreateRectRgn.restype = wintypes.HRGN
gdi32.CombineRgn.argtypes = [wintypes.HRGN, wintypes.HRGN, wintypes.HRGN, ctypes.c_int]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]

# To Auto-start Ollama server 
OLLAMA_VERSION_URL = "http://127.0.0.1:11434/api/version"

def _ollama_is_up(timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 11434), timeout=timeout):
            return True
    except OSError:
        return False


def ensure_ollama_running(wait_seconds: int = 30) -> bool:
    if _ollama_is_up():
        print("[OLLAMA] Server already running.")
        return True

    ollama_bin = shutil.which("ollama")
    if not ollama_bin:
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        candidate = (
            os.path.join(local_app_data, "Programs", "Ollama", "ollama.exe")
            if local_app_data
            else ""
        )
        if candidate and os.path.exists(candidate):
            ollama_bin = candidate

    if not ollama_bin:
        print("[OLLAMA] Executable not found on PATH or default install path.")
        return False

    print(f"[OLLAMA] Starting background server ({ollama_bin})...")
    try:
        proc = subprocess.Popen(
            [ollama_bin, "serve"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError as exc:
        print(f"[OLLAMA] Failed to launch: {exc}")
        return False

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if _ollama_is_up():
            print("[OLLAMA] Server ready.")
            return True
        if proc.poll() is not None:
            err = (proc.stderr.read() or b"").decode("utf-8", errors="replace").strip()
            print(f"[OLLAMA] Exited early (code {proc.returncode}): {err}")
            return False
        time.sleep(0.5)

    print("[OLLAMA] Timed out waiting for server on port 11434.")
    return False

def run_server():
    config = uvicorn.Config(fastapi_app, host=HOST, port=PORT, log_level="warning")
    uvicorn.Server(config).run()


def wait_for_server():
    for _ in range(80):
        try:
            with socket.create_connection((HOST, PORT), timeout=0.2):
                return
        except OSError:
            time.sleep(0.25)


def make_tray_icon():
    """Generate a crisp gold-on-obsidian circular Alita icon."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=(10, 12, 18, 255), outline=(255, 179, 51, 255), width=4)
    draw.ellipse((20, 20, 44, 44), fill=(255, 195, 77, 255))
    return img


class AlitaController:
    def __init__(self):
        self.window = None
        self.tray = None
        self.mode = "hud"      # "hud" or "island"
        self.visible = True
        self.force_quit = False
        self._hwnd = None
        self._hud_style = None
        self._snap_timer = None
        self._snapping = False
        self._last_docks = set()
        self._last_island_pos = None

    def _get_hwnd(self):
        if not self._hwnd:
            self._hwnd = user32.FindWindowW(None, WINDOW_TITLE)
            if self._hwnd and self._hud_style is None:
                self._hud_style = user32.GetWindowLongW(self._hwnd, GWL_STYLE)
        return self._hwnd

    def _screen_size(self):
        return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)

    def _work_area(self):
        """Usable desktop area excluding the Windows taskbar."""
        rect = wintypes.RECT()
        user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
        return rect

    def _update_island_region(self, hwnd, docks):
        """Clear any legacy GDI clip so Windows 11 DWM handles smooth rounded corners."""
        user32.SetWindowRgn(hwnd, None, True)

    def _sync_dock_css(self, docks):
        dock_classes = " ".join(f"dock-{d}" for d in sorted(docks))
        try:
            self.window.evaluate_js(f"window.setIslandDock && window.setIslandDock('{dock_classes}')")
        except Exception:
            pass

    def _apply_window_shape(self, island: bool):
        hwnd = self._get_hwnd()
        if not hwnd:
            return

        if island:
            frameless_style = self._hud_style & ~(WS_CAPTION | WS_THICKFRAME)
            user32.SetWindowLongW(hwnd, GWL_STYLE, frameless_style)
            user32.SetWindowPos(
                hwnd, None, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED
            )

            # Wait for pywebview resize() to settle so we clip the real Island size, not HUD size
            for _ in range(15):
                rect = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)) and (rect.bottom - rect.top) < 200:
                    break
                time.sleep(0.04)

            if self._last_island_pos:
                px, py = self._last_island_pos
                user32.SetWindowPos(
                    hwnd, None, px, py, 0, 0,
                    SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
                )

            # Use Windows 11's native anti-aliased rounded corners without the grey border
            round_pref = ctypes.c_int(DWMWCP_ROUND)
            dwmapi.DwmSetWindowAttribute(
                 hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(round_pref), ctypes.sizeof(round_pref)
            )
            no_border = ctypes.c_uint(DWMWA_COLOR_NONE)
            dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_BORDER_COLOR, ctypes.byref(no_border), ctypes.sizeof(no_border)
            )

            self._update_island_region(hwnd, self._last_docks)
            self._sync_dock_css(self._last_docks)
            time.sleep(0.1)
            self._snapping = False
        else:
            user32.SetWindowRgn(hwnd, None, True)
            if self._hud_style is not None:
                user32.SetWindowLongW(hwnd, GWL_STYLE, self._hud_style)
                user32.SetWindowPos(
                    hwnd, None, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED
                )
            pref = ctypes.c_int(DWMWCP_ROUND)
            dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref)
            )
            def_border = ctypes.c_uint(DWMWA_COLOR_DEFAULT)
            dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_BORDER_COLOR, ctypes.byref(def_border), ctypes.sizeof(def_border)
            )
    
    def on_moved(self):
        """Debounce drag events and magnetically snap once the mouse is released."""
        if self.mode != "island" or self._snapping:
            return
        if self._snap_timer:
            self._snap_timer.cancel()
        self._snap_timer = threading.Timer(0.15, self._check_snap)
        self._snap_timer.daemon = True
        self._snap_timer.start()

    def _check_snap(self):
        if self.mode != "island" or self._snapping:
            return

        # Wait until the user releases the left mouse button
        if user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000:
            self._snap_timer = threading.Timer(0.12, self._check_snap)
            self._snap_timer.daemon = True
            self._snap_timer.start()
            return

        hwnd = self._get_hwnd()
        if not hwnd:
            return

        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return

        work = self._work_area()
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        x, y = rect.left, rect.top
        docks = set()

        # Check horizontal edges
        if abs(x - work.left) <= SNAP_DIST:
            x = work.left
            docks.add("left")
        elif abs(rect.right - work.right) <= SNAP_DIST:
            x = work.right - w
            docks.add("right")

        # Check vertical edges (top border or right above taskbar)
        if abs(y - work.top) <= SNAP_DIST:
            y = work.top
            docks.add("top")
        elif abs(rect.bottom - work.bottom) <= SNAP_DIST:
            y = work.bottom - h
            docks.add("bottom")

        self._last_island_pos = (x, y)
        self._last_docks = docks

        if x != rect.left or y != rect.top:
            self._snapping = True
            user32.SetWindowPos(
                hwnd, None, x, y, 0, 0,
                SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
            )
            self._update_island_region(hwnd, docks)
            self._sync_dock_css(docks)
            time.sleep(0.15)
            self._snapping = False
        else:
            self._update_island_region(hwnd, docks)
            self._sync_dock_css(docks)

    def set_mode(self, mode: str):
        if not self.window:
            return
        self.mode = mode
        sw, sh = self._screen_size()

        if mode == "island":
            self._snapping = True
            self.window.on_top = True
            self.window.resize(ISLAND_W, ISLAND_H)
            if not self._last_island_pos:
                self.window.move((sw - ISLAND_W) // 2, 18)
            threading.Thread(target=self._apply_window_shape, args=(True,), daemon=True).start()
        else:
            self._snapping = True
            self._apply_window_shape(False)
            self.window.on_top = False
            self.window.resize(HUD_W, HUD_H)
            self.window.move((sw - HUD_W) // 2, max(20, (sh - HUD_H) // 2))
            self._snapping = False

        try:
            self.window.evaluate_js(f"window.setAlitaMode && window.setAlitaMode('{mode}')")
        except Exception:
            pass

    def toggle_mode(self):
        self.set_mode("island" if self.mode == "hud" else "hud")
        return self.mode

    def show_window(self, mode: str = None):
        if not self.window:
            return
        if mode:
            self.set_mode(mode)
        self.window.restore()
        self.window.show()
        self.visible = True
        try:
            self.window.evaluate_js("window.focusCommandInput && window.focusCommandInput()")
        except Exception:
            pass

    def hide_window(self):
        if not self.window:
            return
        self.window.hide()
        self.visible = False

    def toggle_summon(self):
        """Global Alt + Space: summon in Dynamic Island mode, or hide to tray."""
        if self.visible:
            self.hide_window()
        else:
            self.show_window("island")

    def on_closing(self):
        if self.force_quit:
            return True
        threading.Thread(target=self.hide_window, daemon=True).start()
        return False

    def quit_app(self):
        self.force_quit = True
        if self.tray:
            self.tray.stop()
        if self.window:
            self.window.destroy()
        os._exit(0)


def start_tray(ctrl: AlitaController):
    menu = pystray.Menu(
        pystray.MenuItem("Dynamic Island (Alt+Space)", lambda icon, item: ctrl.show_window("island"), default=True),
        pystray.MenuItem("Open Full HUD", lambda icon, item: ctrl.show_window("hud")),
        pystray.MenuItem("Hide to Tray", lambda icon, item: ctrl.hide_window()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit Alita", lambda icon, item: ctrl.quit_app()),
    )
    ctrl.tray = pystray.Icon("AlitaAI", make_tray_icon(), WINDOW_TITLE, menu)
    ctrl.tray.run()


def hotkey_listener(ctrl: AlitaController):
    if not user32.RegisterHotKey(None, 1, MOD_ALT | MOD_NOREPEAT, VK_SPACE):
        print("[HOTKEY] Alt+Space is already claimed by another app.")
        return

    print("[HOTKEY] Global Alt+Space active.")
    msg = wintypes.MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY and msg.wParam == 1:
                ctrl.toggle_summon()
    finally:
        user32.UnregisterHotKey(None, 1)


if __name__ == "__main__":
    threading.Thread(target=ensure_ollama_running, daemon=True).start()
    threading.Thread(target=run_server, daemon=True).start()
    wait_for_server()

    from Alita_island import run_island
    start_hud = "--hud" in sys.argv
    sys.exit(run_island(host=HOST, port=PORT, start_hud=start_hud))

    ctrl = AlitaController()
    window = webview.create_window(
        WINDOW_TITLE,
        f"http://{HOST}:{PORT}",
        width=HUD_W,
        height=HUD_H,
        background_color="#050810",
    )
    ctrl.window = window
    window.expose(ctrl.toggle_mode)
    window.events.closing += ctrl.on_closing
    window.events.moved += ctrl.on_moved

    threading.Thread(target=start_tray, args=(ctrl,), daemon=True).start()
    threading.Thread(target=hotkey_listener, args=(ctrl,), daemon=True).start()

    webview.start(gui="edgechromium")