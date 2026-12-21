import ctypes
from ctypes import wintypes
import os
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
ISLAND_W, ISLAND_H = 740, 145

# Windows hotkey constants (Alt + Space)
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000
VK_SPACE = 0x20
WM_HOTKEY = 0x0312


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

    def _screen_size(self):
        user32 = ctypes.windll.user32
        return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)

    def set_mode(self, mode: str):
        if not self.window:
            return
        self.mode = mode
        sw, sh = self._screen_size()

        if mode == "island":
            self.window.on_top = True
            self.window.resize(ISLAND_W, ISLAND_H)
            self.window.move((sw - ISLAND_W) // 2, 18)
        else:
            self.window.on_top = False
            self.window.resize(HUD_W, HUD_H)
            self.window.move((sw - HUD_W) // 2, max(20, (sh - HUD_H) // 2))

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
        """Intercept the X button: hide to system tray unless Quit was clicked."""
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
    ctrl.tray = pystray.Icon("AlitaAI", make_tray_icon(), "ALITA // Neural Interface", menu)
    ctrl.tray.run()


def hotkey_listener(ctrl: AlitaController):
    user32 = ctypes.windll.user32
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
    threading.Thread(target=run_server, daemon=True).start()
    wait_for_server()

    ctrl = AlitaController()
    window = webview.create_window(
        "ALITA // Neural Interface",
        f"http://{HOST}:{PORT}",
        width=HUD_W,
        height=HUD_H,
        background_color="#050810",
    )
    ctrl.window = window
    window.expose(ctrl.toggle_mode)
    window.events.closing += ctrl.on_closing

    threading.Thread(target=start_tray, args=(ctrl,), daemon=True).start()
    threading.Thread(target=hotkey_listener, args=(ctrl,), daemon=True).start()

    webview.start(gui="edgechromium")