import base64
import ctypes
from ctypes import wintypes
import io
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import wave

import numpy as np
import sounddevice as sd
from websockets.sync.client import connect as ws_connect

from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QWidget,
)

# Optional decoder (graceful fallback for standard PCM WAV)
try:
    import soundfile as sf
except ImportError:
    sf = None

# --- Geometry & Visual Constants ---
SHADOW_PAD = 14
PILL_W = 432
PILL_H = 60
NOTCH_W = 60
TOAST_GAP = 8
MAX_TOAST_H = 190
SNAP_DIST = 26
COLLAPSE_DELAY = 6.0

# Win32 Hotkey Constants
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000
VK_SPACE = 0x20
VK_V = 0x56

STATE_COLORS = {
    "idle": QColor(245, 247, 250),
    "listening": QColor(239, 68, 68),
    "thinking": QColor(255, 179, 51),
    "surfing": QColor(56, 189, 248),
    "speaking": QColor(255, 122, 51),
}


def _rounded_rect_path(rect: QRectF, tl: float, tr: float, br: float, bl: float) -> QPainterPath:
    """Build a crisp clockwise rounded rectangle with independent per-corner radii."""
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    max_r = min(w / 2.0, h / 2.0)
    tl = max(0.0, min(tl, max_r))
    tr = max(0.0, min(tr, max_r))
    br = max(0.0, min(br, max_r))
    bl = max(0.0, min(bl, max_r))

    p = QPainterPath()
    p.moveTo(x + tl, y)
    p.lineTo(x + w - tr, y)
    if tr > 0:
        p.arcTo(x + w - 2 * tr, y, 2 * tr, 2 * tr, 90, -90)
    p.lineTo(x + w, y + h - br)
    if br > 0:
        p.arcTo(x + w - 2 * br, y + h - 2 * br, 2 * br, 2 * br, 0, -90)
    p.lineTo(x + bl, y + h)
    if bl > 0:
        p.arcTo(x, y + h - 2 * bl, 2 * bl, 2 * bl, 270, -90)
    p.lineTo(x, y + tl)
    if tl > 0:
        p.arcTo(x, y, 2 * tl, 2 * tl, 180, -90)
    p.closeSubpath()
    return p


def _make_tray_icon() -> QIcon:
    """Generate a crisp golden LOQ ring icon procedurally (no .ico file needed)."""
    size = 64
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    bg = QRadialGradient(QPointF(size / 2, size / 2), size * 0.48)
    bg.setColorAt(0.0, QColor(32, 26, 18, 245))
    bg.setColorAt(1.0, QColor(8, 10, 15, 255))
    p.setBrush(bg)
    p.setPen(QPen(QColor(255, 179, 51, 120), 2.5))
    p.drawEllipse(QRectF(4, 4, size - 8, size - 8))

    pen = QPen(QColor(255, 195, 77), 6.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawArc(QRectF(16, 16, size - 32, size - 32), 45 * 16, 255 * 16)

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 210, 102))
    p.drawEllipse(QPointF(size / 2, size / 2), 5.0, 5.0)
    p.end()
    return QIcon(pm)


def _decode_audio_bytes(raw: bytes):
    """Decode WAV/OGG/FLAC bytes to (float32 ndarray [frames, channels], samplerate)."""
    if sf is not None:
        data, sr = sf.read(io.BytesIO(raw), dtype="float32", always_2d=True)
        return data, int(sr)

    with wave.open(io.BytesIO(raw), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if sw == 2:
        arr = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 4:
        arr = np.frombuffer(frames, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sw}")
    return arr.reshape(-1, ch), int(sr)


# ==============================================================================
# Native Low-Latency Audio Engine (Capture + 50ms-Sliced Playback & Barge-In)
# ==============================================================================
class AudioEngine:
    def __init__(self, on_playback_idle):
        self._on_playback_idle = on_playback_idle
        self._closed = False

        self._rec_lock = threading.Lock()
        self._rec_stream = None
        self._rec_chunks = []
        self._is_recording = False
        self.mic_rms = 0.0

        self._play_queue: queue.Queue = queue.Queue()
        self._stop_playback = threading.Event()
        self.spk_rms = 0.0
        self.is_speaking = False
        self._play_thread = threading.Thread(target=self._playback_loop, daemon=True)
        self._play_thread.start()

    def start_recording(self) -> bool:
        if self._is_recording:
            return True
        self.stop_playback()

        def _cb(indata, frames, time_info, status):
            if not self._is_recording:
                return
            chunk = indata.copy()
            with self._rec_lock:
                self._rec_chunks.append(chunk)
            f = chunk.astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(f * f))) if f.size else 0.0
            self.mic_rms = min(1.0, rms * 7.5)

        try:
            with self._rec_lock:
                self._rec_chunks.clear()
            self._rec_stream = sd.InputStream(
                samplerate=16000,
                channels=1,
                dtype="int16",
                blocksize=1024,
                callback=_cb,
            )
            self._is_recording = True
            self._rec_stream.start()
            return True
        except Exception as exc:
            print(f"[AUDIO] Mic capture failed: {exc}")
            self._is_recording = False
            self._rec_stream = None
            return False

    def stop_recording(self) -> bytes | None:
        self._is_recording = False
        self.mic_rms = 0.0
        stream = self._rec_stream
        self._rec_stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

        with self._rec_lock:
            if not self._rec_chunks:
                return None
            pcm = np.concatenate(self._rec_chunks, axis=0)
            self._rec_chunks.clear()

        if pcm.size < 1600:
            return None

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm.tobytes())
        return buf.getvalue()

    def enqueue_b64(self, b64_audio: str):
        if not b64_audio or self._closed:
            return
        try:
            raw = base64.b64decode(b64_audio)
            arr, sr = _decode_audio_bytes(raw)
            self._stop_playback.clear()
            self._play_queue.put((arr, sr))
        except Exception as exc:
            print(f"[AUDIO] Decode error: {exc}")

    def stop_playback(self):
        self._stop_playback.set()
        while True:
            try:
                self._play_queue.get_nowait()
            except queue.Empty:
                break
        self.spk_rms = 0.0
        self.is_speaking = False

    def _playback_loop(self):
        stream = None
        cur_fmt = None

        def _close_stream():
            nonlocal stream, cur_fmt
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
                stream = None
                cur_fmt = None

        while not self._closed:
            try:
                arr, sr = self._play_queue.get(timeout=0.35)
            except queue.Empty:
                if self.is_speaking:
                    self.is_speaking = False
                    self.spk_rms = 0.0
                    _close_stream()
                    self._on_playback_idle()
                continue

            if self._stop_playback.is_set():
                continue

            ch = arr.shape[1]
            fmt = (sr, ch)
            if fmt != cur_fmt:
                _close_stream()
                try:
                    stream = sd.OutputStream(samplerate=sr, channels=ch, dtype="float32")
                    stream.start()
                    cur_fmt = fmt
                except Exception as exc:
                    print(f"[AUDIO] Speaker init failed: {exc}")
                    continue

            self.is_speaking = True
            slice_len = max(256, int(sr * 0.05))
            total = arr.shape[0]
            for start in range(0, total, slice_len):
                if self._closed or self._stop_playback.is_set():
                    break
                piece = np.ascontiguousarray(arr[start : start + slice_len], dtype=np.float32)
                rms = float(np.sqrt(np.mean(piece * piece))) if piece.size else 0.0
                self.spk_rms = min(1.0, rms * 4.5)
                try:
                    stream.write(piece)
                except Exception as exc:
                    print(f"[AUDIO] Write error: {exc}")
                    _close_stream()
                    break

            if self._stop_playback.is_set():
                self.is_speaking = False
                self.spk_rms = 0.0
                _close_stream()

        _close_stream()

    def close(self):
        self._closed = True
        self.stop_playback()
        self.stop_recording()


# ==============================================================================
# Thread-Safe WebSocket Bridge (Pauses Cleanly While Full HUD Is Active)
# ==============================================================================
class WsSignals(QObject):
    connected = Signal(bool)
    network = Signal(bool)
    status = Signal(str, str)
    transcript = Signal(str)
    reply_text = Signal(str)
    audio_chunk = Signal(str)


class WsBridge:
    def __init__(self, ws_url: str, signals: WsSignals):
        self.ws_url = ws_url
        self.signals = signals
        self._outbox: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def send_json(self, payload: dict):
        self._outbox.put(json.dumps(payload))

    def pause(self):
        self._paused.set()
        while True:
            try:
                self._outbox.get_nowait()
            except queue.Empty:
                break

    def resume(self):
        self._paused.clear()

    def stop(self):
        self._stop.set()

    def _run(self):
        delay = 0.5
        while not self._stop.is_set():
            if self._paused.is_set():
                time.sleep(0.15)
                continue
            try:
                with ws_connect(self.ws_url, open_timeout=5, max_size=32 * 1024 * 1024) as ws:
                    delay = 0.5
                    self.signals.connected.emit(True)
                    while not self._stop.is_set() and not self._paused.is_set():
                        while True:
                            try:
                                msg = self._outbox.get_nowait()
                                ws.send(msg)
                            except queue.Empty:
                                break

                        try:
                            raw = ws.recv(timeout=0.04)
                        except TimeoutError:
                            continue

                        if not raw:
                            continue
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            continue

                        mtype = data.get("type")
                        if mtype == "network":
                            self.signals.network.emit(bool(data.get("online")))
                        elif mtype == "status":
                            self.signals.status.emit(
                                str(data.get("state") or "idle"),
                                str(data.get("detail") or ""),
                            )
                        elif mtype == "transcript":
                            self.signals.transcript.emit(str(data.get("text") or ""))
                        elif mtype == "audio_chunk":
                            if data.get("audio"):
                                self.signals.audio_chunk.emit(data["audio"])
                        elif mtype == "response_text":
                            txt = str(data.get("text") or "")
                            if txt:
                                self.signals.reply_text.emit(txt)
                        elif mtype == "response":
                            txt = str(data.get("text") or "")
                            if txt:
                                self.signals.reply_text.emit(txt)
                            if data.get("audio"):
                                self.signals.audio_chunk.emit(data["audio"])
            except Exception:
                if not self._paused.is_set():
                    self.signals.connected.emit(False)
                if self._stop.is_set():
                    break
                if not self._paused.is_set():
                    time.sleep(delay)
                    delay = min(delay * 1.8, 8.0)


# ==============================================================================
# Win32 Global Hotkeys Thread (Alt + Space Summon, Alt + V Voice Barge-In)
# ==============================================================================
class HotkeySignals(QObject):
    summon = Signal()
    voice = Signal()


class HotkeyThread:
    def __init__(self, signals: HotkeySignals):
        self.signals = signals
        self._tid = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        self._tid = kernel32.GetCurrentThreadId()
        ok1 = bool(user32.RegisterHotKey(None, 1, MOD_ALT | MOD_NOREPEAT, VK_SPACE))
        ok2 = bool(user32.RegisterHotKey(None, 2, MOD_ALT | MOD_NOREPEAT, VK_V))
        print(f"[HOTKEY] Alt+Space={'ON' if ok1 else 'TAKEN'} | Alt+V={'ON' if ok2 else 'TAKEN'}")

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    if msg.wParam == 1:
                        self.signals.summon.emit()
                    elif msg.wParam == 2:
                        self.signals.voice.emit()
        finally:
            if ok1:
                user32.UnregisterHotKey(None, 1)
            if ok2:
                user32.UnregisterHotKey(None, 2)

    def stop(self):
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)


# ==============================================================================
# The Standalone Dynamic Island Pill (Translucent Per-Pixel QPainter Canvas)
# ==============================================================================
class AlitaPill(QWidget):
    _playback_idle_sig = Signal()

    def __init__(self, host: str = "127.0.0.1", port: int = 8000, on_quit=None, start_hud: bool = False):
        super().__init__()
        self.http_url = f"http://{host}:{port}"
        self.ws_url = f"ws://{host}:{port}/ws"
        self._on_quit = on_quit

        self.setWindowTitle("ALITA // Dynamic Island")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setWindowIcon(_make_tray_icon())

        # Visual & Docking State
        self._state = "idle"
        self._server_online = False
        self._net_online = True
        self._docks: set[str] = set()
        self._collapsed = False
        self._mini_orb = False
        self._pill_w = float(PILL_W)
        self._toast_h = 0
        self._last_interaction = time.monotonic()
        self._hovered = False
        self._toast_hovered = False

        # Animation state
        self._phase = 0.0
        self._amp = 0.0
        self._last_tick = time.monotonic()
        self._drag_offset: QPoint | None = None
        self._press_global: QPoint | None = None
        self._dragging = False
        self._drag_moved = False

        # On-demand Full HUD subprocess state (mutually exclusive with pill)
        self._hud_proc: subprocess.Popen | None = None
        self._hud_active = False
        self._hud_watch_timer = QTimer(self)
        self._hud_watch_timer.timeout.connect(self._check_hud_closed)

        self._build_controls()

        self._morph_anim = QVariantAnimation(self)
        self._morph_anim.setDuration(220)
        self._morph_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._morph_anim.valueChanged.connect(self._on_morph_tick)

        self._frame_timer = QTimer(self)
        self._frame_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._frame_timer.timeout.connect(self._tick)
        self._frame_timer.start(42)

        self._idle_timer = QTimer(self)
        self._idle_timer.timeout.connect(self._check_auto_collapse)
        self._idle_timer.start(500)

        self._toast_fade_timer = QTimer(self)
        self._toast_fade_timer.setSingleShot(True)
        self._toast_fade_timer.timeout.connect(self._hide_toast)

        self._playback_idle_sig.connect(self._on_playback_finished)
        self.audio = AudioEngine(on_playback_idle=lambda: self._playback_idle_sig.emit())

        self.ws_signals = WsSignals()
        self.ws_signals.connected.connect(self._on_ws_connected)
        self.ws_signals.network.connect(self._on_network)
        self.ws_signals.status.connect(self._on_server_status)
        self.ws_signals.reply_text.connect(self._show_toast)
        self.ws_signals.audio_chunk.connect(self.audio.enqueue_b64)
        self.ws = WsBridge(self.ws_url, self.ws_signals)

        self.hk_signals = HotkeySignals()
        self.hk_signals.summon.connect(self.toggle_summon)
        self.hk_signals.voice.connect(self.toggle_voice)
        self.hotkeys = HotkeyThread(self.hk_signals)

        self._setup_tray()

        screen = QGuiApplication.primaryScreen().availableGeometry()
        start_x = screen.center().x() - (PILL_W // 2) - SHADOW_PAD
        start_y = screen.top() + 18 - SHADOW_PAD
        self.setGeometry(start_x, start_y, PILL_W + 2 * SHADOW_PAD, PILL_H + 2 * SHADOW_PAD)
        self._layout_children()

        if start_hud:
            QTimer.singleShot(0, self.toggle_hud)
        else:
            self.show()
        print(f"[ISLAND] Standalone PySide6 pill ready ({self.ws_url})")

    def _build_controls(self):
        self.input_edit = QLineEdit(self)
        self.input_edit.setPlaceholderText("Ask Alita...")
        self.input_edit.setFrame(False)
        self.input_edit.setFont(QFont("Segoe UI", 10))
        self.input_edit.setStyleSheet("""
            QLineEdit {
                background: transparent;
                color: #f3f4f6;
                selection-background-color: rgba(255, 179, 51, 0.4);
                padding: 0 2px;
            }
        """)
        self.input_edit.returnPressed.connect(self._send_text)
        self.input_edit.textEdited.connect(self._touch_activity)

        btn_css = """
            QPushButton {
                background: rgba(255, 255, 255, 14);
                border: 1px solid rgba(255, 255, 255, 32);
                border-radius: 16px;
                color: #e5e7eb;
                font-size: 13px;
            }
            QPushButton:hover {
                background: rgba(255, 179, 51, 48);
                border: 1px solid rgba(255, 179, 51, 140);
                color: #ffe08a;
            }
            QPushButton[listening="true"] {
                background: rgba(239, 68, 68, 72);
                border: 1px solid rgba(239, 68, 68, 220);
                color: #fecaca;
            }
        """

        self.mic_btn = QPushButton("🎙", self)
        self.mic_btn.setToolTip("Voice Command / Barge-In (Alt+V)")
        self.mic_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mic_btn.setStyleSheet(btn_css)
        self.mic_btn.setProperty("listening", "false")
        self.mic_btn.clicked.connect(self.toggle_voice)

        self.hud_btn = QPushButton("⤢", self)
        self.hud_btn.setToolTip("Switch to Full Particle HUD")
        self.hud_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.hud_btn.setStyleSheet(btn_css)
        self.hud_btn.clicked.connect(self.toggle_hud)

        self.toast_scroll = QScrollArea(self)
        self.toast_scroll.setWidgetResizable(True)
        self.toast_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.toast_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.toast_scroll.setStyleSheet("""
            QScrollArea { background: transparent; }
            QScrollBar:vertical {
                width: 4px; background: transparent; margin: 2px 0;
            }
            QScrollBar::handle:vertical {
                background: rgba(255, 179, 51, 90); border-radius: 2px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """)
        self.toast_label = QLabel("")
        self.toast_label.setWordWrap(True)
        self.toast_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.toast_label.setFont(QFont("Segoe UI", 9))
        self.toast_label.setStyleSheet("color: #f3f4f6; background: transparent; padding: 2px;")
        self.toast_scroll.setWidget(self.toast_label)
        self.toast_scroll.hide()

        mini_css = """
            QPushButton {
                background: rgba(255, 179, 51, 30);
                border: 1px solid rgba(255, 179, 51, 95);
                border-radius: 9px;
                color: #ffe08a;
                font-size: 9px;
                font-weight: 600;
                padding: 0 8px;
            }
            QPushButton:hover { background: rgba(255, 179, 51, 70); }
        """
        self.copy_btn = QPushButton("Copy", self)
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.setStyleSheet(mini_css)
        self.copy_btn.clicked.connect(self._copy_toast)
        self.copy_btn.hide()

        self.close_toast_btn = QPushButton("×", self)
        self.close_toast_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_toast_btn.setStyleSheet("""
            QPushButton {
                background: rgba(255, 255, 255, 16);
                border: 1px solid rgba(255, 255, 255, 40);
                border-radius: 9px;
                color: #9ca3af;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover { background: rgba(255, 255, 255, 38); color: #fff; }
        """)
        self.close_toast_btn.clicked.connect(self._hide_toast)
        self.close_toast_btn.hide()

    def _setup_tray(self):
        self.tray = QSystemTrayIcon(_make_tray_icon(), self)
        self.tray.setToolTip("ALITA // Standalone Island")
        menu = QMenu()
        menu.setStyleSheet("""
            QMenu {
                background: #0d1018;
                color: #e5e7eb;
                border: 1px solid rgba(255, 179, 51, 80);
                padding: 4px;
            }
            QMenu::item { padding: 6px 18px; border-radius: 4px; }
            QMenu::item:selected { background: rgba(255, 179, 51, 45); color: #ffe08a; }
        """)

        act_toggle = QAction("Show / Hide Pill (Alt+Space)", self)
        act_toggle.triggered.connect(self.toggle_summon)
        menu.addAction(act_toggle)

        act_voice = QAction("Voice Command (Alt+V)", self)
        act_voice.triggered.connect(self.toggle_voice)
        menu.addAction(act_voice)

        act_hud = QAction("Switch Pill / Full HUD", self)
        act_hud.triggered.connect(self.toggle_hud)
        menu.addAction(act_hud)

        act_center = QAction("Snap Top Center", self)
        act_center.triggered.connect(self._reset_position)
        menu.addAction(act_center)

        menu.addSeparator()
        act_quit = QAction("Quit Alita", self)
        act_quit.triggered.connect(self.quit_all)
        menu.addAction(act_quit)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self.toggle_summon()
            if reason == QSystemTrayIcon.ActivationReason.Trigger
            else None
        )
        self.tray.show()

    def _pill_rect(self) -> QRectF:
        if "bottom" in self._docks and self._toast_h > 0:
            y = SHADOW_PAD + self._toast_h + TOAST_GAP
        else:
            y = SHADOW_PAD
        return QRectF(SHADOW_PAD, y, self._pill_w, PILL_H)

    def _toast_rect(self) -> QRectF:
        if self._toast_h <= 0:
            return QRectF()
        if "bottom" in self._docks:
            return QRectF(SHADOW_PAD, SHADOW_PAD, self._pill_w, self._toast_h)
        return QRectF(SHADOW_PAD, SHADOW_PAD + PILL_H + TOAST_GAP, self._pill_w, self._toast_h)

    def _corner_radii(self, h: float, is_toast: bool = False):
        r = 18.0 if is_toast else h / 2.0
        tl = tr = br = bl = r
        if "left" in self._docks:
            tl = bl = 0.0
        if "right" in self._docks:
            tr = br = 0.0
        if "top" in self._docks and not is_toast:
            tl = tr = 0.0
        if "bottom" in self._docks and not is_toast:
            bl = br = 0.0
        return tl, tr, br, bl

    def _resize_preserving_anchor(self, new_w: float, new_toast_h: int):
        old_geo = self.geometry()
        total_w = int(round(new_w)) + 2 * SHADOW_PAD
        extra = (TOAST_GAP + new_toast_h) if new_toast_h > 0 else 0
        total_h = PILL_H + extra + 2 * SHADOW_PAD

        new_x = old_geo.x()
        new_y = old_geo.y()
        if "right" in self._docks:
            new_x = old_geo.right() + 1 - total_w
        if "bottom" in self._docks:
            new_y = old_geo.bottom() + 1 - total_h

        self._pill_w = float(new_w)
        self._toast_h = new_toast_h
        self.setGeometry(new_x, new_y, total_w, total_h)
        self._layout_children()
        self.update()

    def _layout_children(self):
        pr = self._pill_rect()
        expanded = self._pill_w > 220

        self.input_edit.setVisible(expanded)
        self.mic_btn.setVisible(expanded)
        self.hud_btn.setVisible(expanded)

        if expanded:
            btn_s = 32
            hud_x = int(pr.right() - 12 - btn_s)
            mic_x = hud_x - 8 - btn_s
            by = int(pr.center().y() - btn_s / 2)
            self.hud_btn.setGeometry(hud_x, by, btn_s, btn_s)
            self.mic_btn.setGeometry(mic_x, by, btn_s, btn_s)

            in_x = int(pr.left() + 58)
            in_w = max(40, mic_x - 10 - in_x)
            self.input_edit.setGeometry(in_x, int(pr.top() + 14), in_w, PILL_H - 28)

        show_toast = expanded and self._toast_h > 0
        self.toast_scroll.setVisible(show_toast)
        self.copy_btn.setVisible(show_toast)
        self.close_toast_btn.setVisible(show_toast)
        if show_toast:
            tr = self._toast_rect()
            self.toast_scroll.setGeometry(
                int(tr.left() + 14),
                int(tr.top() + 10),
                int(tr.width() - 28),
                max(20, int(tr.height() - 40)),
            )
            btn_y = int(tr.bottom() - 26)
            self.close_toast_btn.setGeometry(int(tr.right() - 36), btn_y, 24, 19)
            self.copy_btn.setGeometry(int(tr.right() - 92), btn_y, 50, 19)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        pr = self._pill_rect()
        state_col = STATE_COLORS.get(self._state, STATE_COLORS["idle"])

        shapes = [(pr, self._corner_radii(PILL_H))]
        if self._toast_h > 0 and self._pill_w > 220:
            shapes.append((self._toast_rect(), self._corner_radii(self._toast_h, is_toast=True)))

        for rect, radii in shapes:
            for layer in range(6, 0, -1):
                spread = layer * 1.9
                alpha = int(16 * (1.0 - layer / 7.5))
                s_rect = rect.adjusted(-spread, -spread + 2.0, spread, spread + 2.0)
                tl, tr, br, bl = (c + spread if c > 0 else 0.0 for c in radii)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(0, 0, 0, alpha))
                p.drawPath(_rounded_rect_path(s_rect, tl, tr, br, bl))

        if self._toast_h > 0 and self._pill_w > 220:
            tr = self._toast_rect()
            t_path = _rounded_rect_path(tr, *self._corner_radii(self._toast_h, is_toast=True))
            p.setBrush(QColor(10, 13, 20, 242))
            p.setPen(QPen(QColor(255, 255, 255, 30), 1.0))
            p.drawPath(t_path)

            p.setPen(QColor(255, 207, 110, 180))
            p.setFont(QFont("Segoe UI", 7, QFont.Weight.DemiBold))
            p.drawText(int(tr.left() + 16), int(tr.bottom() - 12), "ALITA // REPLY")

        p_path = _rounded_rect_path(pr, *self._corner_radii(PILL_H))
        p.fillPath(p_path, QColor(8, 10, 15, 248))

        glow_cx = pr.center().x() if self._pill_w <= 100 else pr.left() + 30
        glow_r = 48.0 if self._pill_w <= 100 else 190.0
        glow_alpha = int(42 + self._amp * 55) if self._state != "idle" else 28
        grad = QRadialGradient(QPointF(glow_cx, pr.center().y()), glow_r)
        g_col = QColor(255, 195, 77, glow_alpha) if self._state == "idle" else QColor(
            state_col.red(), state_col.green(), state_col.blue(), glow_alpha
        )
        grad.setColorAt(0.0, g_col)
        grad.setColorAt(1.0, QColor(8, 10, 15, 0))
        p.fillPath(p_path, grad)

        border_col = (
            QColor(state_col.red(), state_col.green(), state_col.blue(), 110)
            if self._state != "idle"
            else QColor(255, 255, 255, 38)
        )
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(border_col, 1.0))
        p.drawPath(p_path)

        rc = QPointF(pr.center().x() if self._pill_w <= 100 else pr.left() + 30, pr.center().y())
        ring_r = 12.5 + self._amp * 2.2

        bloom_r = ring_r + 10.0 + self._amp * 6.0
        bloom = QRadialGradient(rc, bloom_r)
        bloom_a = int(68 + self._amp * 90) if self._state != "idle" else int(
            36 + 18 * math.sin(self._phase)
        )
        bloom.setColorAt(0.0, QColor(state_col.red(), state_col.green(), state_col.blue(), bloom_a))
        bloom.setColorAt(1.0, QColor(state_col.red(), state_col.green(), state_col.blue(), 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bloom)
        p.drawEllipse(rc, bloom_r, bloom_r)

        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 36), 2.8))
        p.drawEllipse(rc, ring_r, ring_r)

        arc_pen = QPen(state_col, 2.9)
        arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(arc_pen)
        arc_rect = QRectF(rc.x() - ring_r, rc.y() - ring_r, ring_r * 2, ring_r * 2)
        if self._state == "thinking":
            start_deg = -(self._phase * 280) % 360
            span_deg = 225
        elif self._state == "surfing":
            start_deg = -(self._phase * 195) % 360
            span_deg = 175
        elif self._state == "speaking":
            start_deg = 90 + math.sin(self._phase * 2.4) * 28
            span_deg = 240 + self._amp * 95
        elif self._state == "listening":
            start_deg = 90 + math.sin(self._phase * 3.0) * 18
            span_deg = 220 + self._amp * 110
        else:
            start_deg = 40 + math.sin(self._phase * 0.5) * 20
            span_deg = 250
        p.drawArc(arc_rect, int(start_deg * 16), int(span_deg * 16))

        dot_col = state_col if self._server_online else QColor(248, 113, 113)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(rc, 3.0 + self._amp * 1.4, 3.0 + self._amp * 1.4)

        if self._pill_w > 220 and self._server_online:
            pip_col = QColor(74, 222, 128, 190) if self._net_online else QColor(251, 191, 36, 190)
            p.setBrush(pip_col)
            p.drawEllipse(QPointF(pr.left() + 45, pr.top() + 17), 2.5, 2.5)

        p.end()

    def _tick(self):
        if not self.isVisible():
            return
        now = time.monotonic()
        dt = min(0.1, now - self._last_tick)
        self._last_tick = now

        active = self._state != "idle" or self._hovered
        self._frame_timer.setInterval(16 if active else 42)

        target_amp = (
            self.audio.mic_rms
            if self._state == "listening"
            else (self.audio.spk_rms if self._state == "speaking" else 0.0)
        )
        self._amp = self._amp * 0.68 + target_amp * 0.32
        self._phase += dt * (2.2 if active else 1.4)
        self.update()

    def _morph_to(self, target_w: float):
        if abs(self._pill_w - target_w) < 1.0:
            self._resize_preserving_anchor(target_w, self._toast_h)
            return
        self._morph_anim.stop()
        self._morph_anim.setStartValue(self._pill_w)
        self._morph_anim.setEndValue(float(target_w))
        self._morph_anim.start()

    def _on_morph_tick(self, val):
        self._resize_preserving_anchor(float(val), self._toast_h)

    def _check_auto_collapse(self):
        if self._collapsed or self._mini_orb or not self.isVisible():
            return
        if not (("left" in self._docks) or ("right" in self._docks)):
            return
        if self._state != "idle" or self._hovered or self._toast_h > 0 or self.input_edit.hasFocus():
            self._last_interaction = time.monotonic()
            return
        if time.monotonic() - self._last_interaction >= COLLAPSE_DELAY:
            self._collapsed = True
            self._morph_to(NOTCH_W)

    def _expand_if_collapsed(self):
        if self._collapsed or self._mini_orb:
            self._collapsed = False
            self._mini_orb = False
            self._morph_to(PILL_W)
        self._last_interaction = time.monotonic()

    def _snap_to_edges(self):
        screen_obj = QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()
        area = screen_obj.availableGeometry()
        pr = self._pill_rect()
        pill_screen = QRectF(
            self.x() + pr.left(),
            self.y() + pr.top(),
            pr.width(),
            pr.height(),
        )

        docks = set()
        target_x = self.x()
        target_y = self.y()

        if abs(pill_screen.left() - area.left()) <= SNAP_DIST:
            docks.add("left")
            target_x = area.left() - SHADOW_PAD
        elif abs(pill_screen.right() - area.right()) <= SNAP_DIST:
            docks.add("right")
            target_x = area.right() - int(self._pill_w) - SHADOW_PAD

        if abs(pill_screen.top() - area.top()) <= SNAP_DIST:
            docks.add("top")
            target_y = area.top() - SHADOW_PAD
        elif abs(pill_screen.bottom() - area.bottom()) <= SNAP_DIST:
            docks.add("bottom")
            target_y = area.bottom() - int(pr.height()) - int(pr.top())

        self._docks = docks
        self.move(target_x, target_y)
        self._layout_children()
        self.update()

    def _reset_position(self):
        self._docks.clear()
        self._collapsed = False
        self._mini_orb = False
        self._morph_to(PILL_W)
        screen = QGuiApplication.primaryScreen().availableGeometry()
        self.move(screen.center().x() - (PILL_W // 2) - SHADOW_PAD, screen.top() + 18 - SHADOW_PAD)
        self.show()
        self.raise_()

    def _in_ring_zone(self, pos: QPoint) -> bool:
        pr = self._pill_rect()
        if self._pill_w <= 100:
            return pr.contains(pos)
        return QRectF(pr.left(), pr.top(), 54, PILL_H).contains(pos)

    def enterEvent(self, event):
        self._hovered = True
        if self._collapsed:
            self._expand_if_collapsed()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._toast_hovered = False
        self._last_interaction = time.monotonic()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self._drag_offset = self._press_global - self.pos()
            self._dragging = True
            self._drag_moved = False
            self._touch_activity()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pos = event.position().toPoint()
        if self._dragging and self._drag_offset is not None:
            gp = event.globalPosition().toPoint()
            if (gp - self._press_global).manhattanLength() >= 4:
                self._drag_moved = True
                if self._docks:
                    self._docks.clear()
                self.move(gp - self._drag_offset)
            return

        self._toast_hovered = self._toast_h > 0 and self._toast_rect().contains(pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            if self._drag_moved:
                self._snap_to_edges()
            elif self._collapsed or self._mini_orb:
                self._expand_if_collapsed()
                self._focus_input()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._in_ring_zone(event.position().toPoint()):
            if self._mini_orb or self._collapsed:
                self._expand_if_collapsed()
            else:
                self._hide_toast()
                self._mini_orb = True
                self._morph_to(NOTCH_W)
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        self.tray.contextMenu().exec(event.globalPos())

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if self._toast_h > 0:
                self._hide_toast()
            else:
                self.input_edit.clearFocus()
        super().keyPressEvent(event)

    def _touch_activity(self):
        self._last_interaction = time.monotonic()

    def _update_placeholder(self):
        if not self._server_online:
            self.input_edit.setPlaceholderText("Connecting to Alita...")
        elif self._state == "listening":
            self.input_edit.setPlaceholderText("Listening...")
        elif self._state == "thinking":
            self.input_edit.setPlaceholderText("Thinking...")
        elif self._state == "surfing":
            self.input_edit.setPlaceholderText("Searching web...")
        elif self._state == "speaking":
            self.input_edit.setPlaceholderText("Speaking... (Alt+V to interrupt)")
        else:
            self.input_edit.setPlaceholderText("Ask Alita...")

    def _set_state(self, state: str):
        self._state = state or "idle"
        is_lst = self._state == "listening"
        self.mic_btn.setProperty("listening", "true" if is_lst else "false")
        self.mic_btn.style().unpolish(self.mic_btn)
        self.mic_btn.style().polish(self.mic_btn)
        self._update_placeholder()
        self.update()

    def _focus_input(self):
        self.raise_()
        self.activateWindow()
        try:
            user32.SetForegroundWindow(int(self.winId()))
        except Exception:
            pass
        if self._pill_w > 220:
            self.input_edit.setFocus()

    def _send_text(self):
        txt = self.input_edit.text().strip()
        if not txt:
            return
        self.input_edit.clear()
        self._hide_toast()
        self.audio.stop_playback()
        self._set_state("thinking")
        self.ws.send_json({"type": "text", "text": txt})
        self._touch_activity()

    def toggle_voice(self):
        if self._hud_active:
            return
        self._expand_if_collapsed()
        self._touch_activity()
        if not self.audio._is_recording:
            if self.audio.start_recording():
                self._set_state("listening")
            else:
                self._show_toast("Microphone unavailable. Check Windows mic permissions.")
        else:
            wav_bytes = self.audio.stop_recording()
            if wav_bytes:
                self._set_state("thinking")
                b64 = base64.b64encode(wav_bytes).decode("ascii")
                self.ws.send_json({"type": "audio", "data": b64})
            else:
                self._set_state("idle")

    def toggle_summon(self):
        if self._hud_active:
            self.toggle_hud()
            return
        if not self.isVisible():
            self.show()
            self._expand_if_collapsed()
            self._focus_input()
        elif self._collapsed or self._mini_orb:
            self._expand_if_collapsed()
            self._focus_input()
        elif self.input_edit.hasFocus():
            self.hide()
        else:
            self._focus_input()

    def _on_ws_connected(self, ok: bool):
        self._server_online = ok
        self._update_placeholder()
        self.update()

    def _on_network(self, online: bool):
        self._net_online = online
        self.update()

    def _on_server_status(self, state: str, detail: str):
        if state == "idle" and self.audio.is_speaking:
            return
        self._set_state(state)

    def _on_playback_finished(self):
        if self._state == "speaking":
            self._set_state("idle")

    def _show_toast(self, text: str):
        if not text:
            return
        if self._collapsed or self._mini_orb:
            self._expand_if_collapsed()
        self.toast_label.setText(text)
        fm = QFontMetrics(self.toast_label.font())
        rect = fm.boundingRect(
            0, 0, PILL_W - 36, 1000,
            Qt.TextFlag.TextWordWrap, text
        )
        needed = min(MAX_TOAST_H, max(72, rect.height() + 52))
        self._resize_preserving_anchor(self._pill_w, needed)
        self._schedule_toast_fade()

    def _schedule_toast_fade(self):
        self._toast_fade_timer.start(9000)

    def _hide_toast(self):
        if self._toast_hovered:
            self._schedule_toast_fade()
            return
        self._toast_fade_timer.stop()
        if self._toast_h > 0:
            self._resize_preserving_anchor(self._pill_w, 0)

    def _copy_toast(self):
        QGuiApplication.clipboard().setText(self.toast_label.text())
        self.copy_btn.setText("Copied!")
        QTimer.singleShot(1400, lambda: self.copy_btn.setText("Copy"))

    # --- Mutually Exclusive Pill <-> Full HUD Handoff ---
    def _pause_for_hud(self):
        self._hud_active = True
        self._frame_timer.stop()
        self._idle_timer.stop()
        self._toast_fade_timer.stop()
        self.audio.stop_playback()
        if self.audio._is_recording:
            self.audio.stop_recording()
        self._set_state("idle")
        if self._toast_h > 0:
            self._resize_preserving_anchor(self._pill_w, 0)
        self.ws.pause()
        self.hide()

    def _resume_from_hud(self):
        self._hud_watch_timer.stop()
        self._hud_proc = None
        self._hud_active = False
        self.ws.resume()
        self._last_interaction = time.monotonic()
        self._expand_if_collapsed()
        self.show()
        self._frame_timer.start(42)
        self._idle_timer.start(500)
        self._focus_input()

    def _check_hud_closed(self):
        if self._hud_proc is None or self._hud_proc.poll() is not None:
            self._resume_from_hud()

    def toggle_hud(self):
        if self._hud_proc and self._hud_proc.poll() is None:
            try:
                self._hud_proc.terminate()
            except Exception:
                pass
            self._resume_from_hud()
            return
        hud_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Alita_hud.py")
        if not os.path.exists(hud_script):
            self.show()
            self._show_toast("Alita_hud.py not found in project folder.")
            return
        self._pause_for_hud()
        self._hud_proc = subprocess.Popen(
            [sys.executable, hud_script, "--url", self.http_url],
            cwd=os.path.dirname(hud_script),
        )
        self._hud_watch_timer.start(300)

    def _cleanup(self):
        self._hud_watch_timer.stop()
        self._frame_timer.stop()
        self._idle_timer.stop()
        self.hotkeys.stop()
        self.ws.stop()
        self.audio.close()
        if self._hud_proc and self._hud_proc.poll() is None:
            try:
                self._hud_proc.terminate()
            except Exception:
                pass
        self.tray.hide()

    def quit_all(self):
        self._cleanup()
        if self._on_quit:
            self._on_quit()
        QApplication.quit()


def run_island(host: str = "127.0.0.1", port: int = 8000, start_hud: bool = False):
    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    pill = AlitaPill(host=host, port=port, start_hud=start_hud)
    return app.exec()


if __name__ == "__main__":
    sys.exit(run_island())