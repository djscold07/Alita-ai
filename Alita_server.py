#==================SECTION 1 : Imports & Configuratiuons==============#
import mimetypes
mimetypes.add_type("video/webm", ".webm")
import io
import os
import re
import json
import shutil
import socket
import base64
import asyncio
import platform
import tempfile
import threading
import subprocess
import webbrowser
from datetime import datetime
from pathlib import Path

import numpy as np
import httpx
import psutil
import pyautogui
import soundfile as sf
import uvicorn

from Voice_engine import VoiceEngine, SentenceBuffer
from LLM_Router import ask_llm_chain, stream_llm_chain
from bs4 import BeautifulSoup
from ddgs import DDGS
from faster_whisper import WhisperModel
from fastapi import FastAPI , WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse

from memory import save_memory, recall_memory, log_message, get_recent_messages, learn_from_turn
from user_context import UserContext, resolve_user_from_headers
from LLM_Router import ask_llm_chain
try:
    import pygetwindow as gw
except Exception:
    gw = None

# ============================= CONFIGURATION ==================================#
MODEL_NAME = "qwen3.5:2b"      # Local LLM (The Brain): Processes text, understands intent, and triggers OS tools via Ollama (e.g., Qwen, Llama).
#LIST of Installed LLM models:  llama3.2:3b, qwen2.5:3b, qwen3.5:2b
WHISPER_SIZE = "base.en"       # Offline STT (The Ears): OpenAI's speech-to-text model that converts your spoken audio into text.
KOKORO_VOICE = "hf_alpha"      # Offline TTS (The Voice): Lightweight neural text-to-speech engine that turns Alita's text replies into spoken audio.
ALLOW_SHELL_COMMANDS = True     # Enables shell command execution via J.A.R.V.I.S.
HOST = "127.0.0.1"
PORT = 8000
HUD_VIDEO_FILE = "particle.mp4" # To Drop any.mp4 file in static/
HUD_VIDEO_FIT = "contain"       # to have a centered orb
#===============================================================================#


# ======================SECTION 2: Server & Engine Setup==========================#

pyautogui.FAILSAFE = True # Move mouse to top-left corner to abort pyautogui actions
pyautogui.PAUSE = 0.05

CURRENT_OS = platform.system()
app = FastAPI(title="ALITA - Adaptive Learning Intelligence with Thought Autonomy")
app.mount("/static", StaticFiles(directory="static"), name="static")
tts_lock = threading.Lock()
ws_lock = asyncio.Lock()

print("[INIT] Loading offline Whisper STT model...")
stt_model = WhisperModel(WHISPER_SIZE, device="auto", compute_type="int8")

kokoro_tts = None
if Path("kokoro-v1.0.onnx").exists() and Path("voices-v1.0.bin").exists():
    from kokoro_onnx import Kokoro
    print("[INIT] Loading offline Kokoro-82M TTS (hf_alpha)...")
    kokoro_tts = Kokoro("kokoro-v1.0.onnx", "voices-v1.0.bin")
else:
    print("[INIT] Kokoro weights not found; using pyttsx3 offline fallback.")
    import pyttsx3
voice_engine = VoiceEngine(kokoro_tts=kokoro_tts, voice=KOKORO_VOICE, lang="en-us")

#=========================SECTION 3: Embedded 3D Hologram==========================#
    #Hologram UI Frontend code is in "index.html" named file

#=========================SECTION 4: Core Utilities & Safety==========================#

def check_internet(host="1.1.1.1", port=53, timeout=1.5) -> bool:
    try:
        socket.setdefaulttimeout(timeout)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.connect((host, port))
        return True
    except OSError:
        return False


async def safe_send(ws: WebSocket, data: dict):
    async with ws_lock:
        await ws.send_json(data)


DANGEROUS_CMD_PATTERNS = [
    r"rm\s+-rf\s+/",
    r"mkfs",
    r"format\s+[a-z]:",
    r"del\s+/[sqf]+",
    r"rmdir\s+/s\s+/q",
    r"shutdown\s+/[sr]",
    r"reg\s+delete\s+HKLM",
]


def is_safe_command(cmd: str) -> bool:
    lower = cmd.lower().strip()
    return not any(re.search(pat, lower) for pat in DANGEROUS_CMD_PATTERNS)

def resolve_user_path(raw_path: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(raw_path.strip()))
    p = Path(expanded)
    if not p.is_absolute():
        p = Path.home() / "Desktop" / p
    resolved = p.resolve()
    posix = resolved.as_posix().lower()
    for blocked in ["c:/windows", "/system", "/usr", "/bin", "/etc", "/boot"]:
        if posix.startswith(blocked):
            raise PermissionError(f"Access restricted to OS directory: {resolved}")
    return resolved

#=========================SECTION 5: Local Apps & OS Automation==========================#

APP_ALIASES = {
    "vscode": ["code", "visual studio code"],
    "vs code": ["code", "visual studio code"],
    "chrome": ["chrome", "google chrome"],
    "edge": ["msedge", "microsoft edge"],
    "notepad": ["notepad"],
    "calculator": ["calc", "calculator"],
    "explorer": ["explorer", "file explorer"],
    "terminal": ["wt", "powershell", "cmd", "gnome-terminal", "terminal"],
    "powershell": ["powershell", "pwsh"],
    "cmd": ["cmd"],
    "word": ["winword", "microsoft word"],
    "excel": ["excel", "microsoft excel"],
    "powerpoint": ["powerpnt", "microsoft powerpoint"],
    "spotify": ["spotify"],
    "discord": ["discord"],
    "vlc": ["vlc"],
    "whatsapp": ["whatsapp:", "whatsapp"],
}


def _find_windows_shortcut(query: str) -> str | None:
    search_dirs = [
        Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path.home() / "Desktop",
    ]
    q = query.lower()
    best = None
    for base in search_dirs:
        if not base.exists():
            continue
        for item in base.rglob("*.lnk"):
            stem = item.stem.lower()
            if stem == q:
                return str(item)
            if q in stem and best is None:
                best = str(item)
    return best


def open_application(app_name: str) -> str:
    query = app_name.strip().lower()
    candidates = APP_ALIASES.get(query, [query])
    try:
        if CURRENT_OS == "Windows":
            for cand in candidates:
                exe = shutil.which(cand)
                if exe:
                    subprocess.Popen([exe], shell=False)
                    return f"Launched {app_name} ({exe})."
                shortcut = _find_windows_shortcut(cand)
                if shortcut:
                    os.startfile(shortcut)
                    return f"Launched {app_name} via Start Menu shortcut."
            subprocess.Popen(f'start "" "{candidates[0]}"', shell=True)
            return f"Attempted to launch {app_name}."
        elif CURRENT_OS == "Darwin":
            for cand in candidates:
                res = subprocess.run(["open", "-a", cand], capture_output=True, text=True)
                if res.returncode == 0:
                    return f"Launched {app_name}."
            return f"Could not find macOS app '{app_name}'."
        else:
            for cand in candidates:
                exe = shutil.which(cand)
                if exe:
                    subprocess.Popen([exe], start_new_session=True)
                    return f"Launched {app_name}."
            return f"Could not find Linux app '{app_name}'."
    except Exception as e:
        return f"Failed to launch {app_name}: {e}"


def close_application(app_name: str) -> str:
    q = app_name.strip().lower().replace(".exe", "")
    candidates = [c.lower() for c in APP_ALIASES.get(q, [q])] + [q]
    closed = 0
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            pname = (proc.info["name"] or "").lower().replace(".exe", "")
            if any(c in pname for c in candidates):
                proc.terminate()
                closed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return f"Terminated {closed} process(es) matching '{app_name}'." if closed else f"No active process matched '{app_name}'."


def list_running_apps() -> str:
    lines = []
    if gw is not None:
        try:
            titles = [t.strip() for t in gw.getAllTitles() if t and t.strip()]
            if titles:
                lines.append("Open Windows:\n- " + "\n- ".join(titles[:20]))
        except Exception:
            pass
    procs = []
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            mem = p.info["memory_info"].rss / (1024 * 1024)
            if mem > 40:
                procs.append((mem, p.info["name"]))
        except Exception:
            continue
    procs.sort(reverse=True)
    if procs:
        lines.append("Top Processes:\n- " + "\n- ".join(f"{n} ({m:.0f} MB)" for m, n in procs[:15]))
    return "\n\n".join(lines) if lines else "Could not inspect active applications."


def operate_app(action: str, window_title: str = "", text: str = "", keys: list | None = None) -> str:
    try:
        if window_title:
            if gw is None:
                return "Window focusing requires pygetwindow."
            matches = [w for w in gw.getWindowsWithTitle(window_title) if w.title.strip()]
            if not matches:
                return f"No open window matched '{window_title}'."
            win = matches[0]
            if win.isMinimized:
                win.restore()
            win.activate()
            pyautogui.sleep(0.25)
            if action == "focus_window":
                return f"Focused window: {win.title}"

        if action == "type_text":
            if not text:
                return "No text provided to type."
            pyautogui.write(text, interval=0.015)
            return f"Typed {len(text)} characters."
        elif action == "hotkey":
            if not keys:
                return "No keys specified."
            clean = [str(k).lower().strip() for k in keys]
            pyautogui.hotkey(*clean)
            return f"Pressed hotkey: {' + '.join(clean)}"
        elif action == "press_key":
            key = str(keys[0] if keys else text).lower().strip()
            pyautogui.press(key)
            return f"Pressed key: {key}"
        elif action == "media_control":
            cmd = (text or (keys[0] if keys else "")).lower().strip()
            mapping = {
                "play": "playpause", "pause": "playpause", "playpause": "playpause",
                "next": "nexttrack", "prev": "prevtrack", "previous": "prevtrack",
                "mute": "volumemute", "volume_up": "volumeup", "volume_down": "volumedown",
            }
            mapped = mapping.get(cmd, cmd)
            pyautogui.press(mapped)
            return f"Executed media command: {mapped}"
        elif action == "screenshot":
            out = Path.home() / "Desktop" / f"alita_screenshot_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            pyautogui.screenshot(str(out))
            return f"Screenshot saved to {out}"
        return f"Unknown UI action '{action}'."
    except Exception as e:
        return f"UI operation failed: {e}"


def manage_files(action: str, path: str, content: str = "") -> str:
    try:
        target = resolve_user_path(path)
        if action == "create_dir":
            target.mkdir(parents=True, exist_ok=True)
            return f"Directory ready: {target}"
        elif action == "write_file":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"Wrote {len(content)} characters to {target}"
        elif action == "read_file":
            return target.read_text(encoding="utf-8")[:6000] if target.exists() else f"Not found: {target}"
        elif action == "list_dir":
            if not target.exists():
                return f"Directory not found: {target}"
            items = [f"{'[DIR]' if p.is_dir() else '[FILE]'} {p.name}" for p in sorted(target.iterdir())[:50]]
            return "\n".join(items) if items else "Directory is empty."
        return f"Unsupported file action: {action}"
    except Exception as e:
        return f"File error: {e}"


def run_work_command(command: str, working_dir: str = "", background: bool = False) -> str:
    if not ALLOW_SHELL_COMMANDS:
        return "Shell commands are disabled."
    if not is_safe_command(command):
        return "Blocked: Command matched a destructive pattern."
    try:
        cwd = str(resolve_user_path(working_dir)) if working_dir else str(Path.home())
        if background:
            subprocess.Popen(command, shell=True, cwd=cwd, start_new_session=True)
            return f"Started background task in {cwd}: {command}"
        res = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=30)
        out = (res.stdout + "\n" + res.stderr).strip()
        return f"Exit code {res.returncode}:\n{out[:4000]}" if out else f"Completed (exit code {res.returncode})."
    except subprocess.TimeoutExpired:
        return "Timed out after 30s. Re-run with background=True for servers or GUI apps."
    except Exception as e:
        return f"Command error: {e}"


def open_in_browser(url: str) -> str:
    try:
        if not url.startswith(("http://", "https://", "file://")):
            url = "https://" + url
        webbrowser.open(url)
        return f"Opened {url} in default browser."
    except Exception as e:
        return f"Browser error: {e}"

def send_whatsapp_message(recipient: str, message: str) -> str:
    """Open WhatsApp Desktop, search a synced contact by name, and send a message."""
    import time

    open_application("whatsapp")
    time.sleep(2.5)
    pyautogui.hotkey("ctrl", "f")
    time.sleep(0.4)
    pyautogui.write(recipient, interval=0.03)
    time.sleep(1.0)
    pyautogui.press("enter")
    time.sleep(0.5)
    pyautogui.write(message, interval=0.03)
    pyautogui.press("enter")
    return f"Sent WhatsApp message to {recipient}."

def get_system_telemetry() -> str:
    cpu = psutil.cpu_percent(interval=0.3)
    ram = psutil.virtual_memory()
    disk = psutil.disk_usage(str(Path.home().anchor or "/"))
    batt = psutil.sensors_battery()
    batt_str = f"{batt.percent:.0f}% ({'Charging' if batt.power_plugged else 'Battery'})" if batt else "AC / Desktop"
    active_win = "Unknown"
    if gw is not None:
        try:
            w = gw.getActiveWindow()
            if w and w.title:
                active_win = w.title
        except Exception:
            pass
    return (
        f"OS: {CURRENT_OS} | CPU: {cpu:.1f}% | RAM: {ram.percent:.1f}% ({ram.used // (1024**3)}/{ram.total // (1024**3)} GB) | "
        f"Disk Free: {disk.free // (1024**3)} GB | Battery: {batt_str} | Active Window: {active_win}"
    )

# ======================SECTION 6: INTERNET TOOLS===========================#

def search_internet(query: str, max_results: int = 5) -> str:
    try:
        results = DDGS().text(query, max_results=max_results)
        if not results:
            return "No search results found."
        return "\n\n".join(
            f"{i}. {r.get('title', 'No Title')}\n   URL: {r.get('href', '')}\n   Summary: {r.get('body', '')}"
            for i, r in enumerate(results, 1)
        )
    except Exception as e:
        return f"Search error: {e}"


def surf_webpage(url: str) -> str:
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        with httpx.Client(follow_redirects=True, timeout=10.0, headers=headers) as client:
            resp = client.get(url)
            resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
            tag.decompose()
        text = " ".join(soup.get_text(separator=" ").split())
        return text[:6000] if text else "Page contained no readable text."
    except Exception as e:
        return f"Could not surf {url}: {e}"

#================================TOOL SCHEMAS=====================================#

ACTION_KEYWORDS = (
    "open", "close", "launch", "start", "kill", "app", "window", "focus",
    "type", "press", "hotkey", "play", "pause", "mute", "volume", "screenshot",
    "file", "folder", "create", "write", "read", "list", "run", "command",
    "terminal", "browser", "url", "http", "status", "telemetry", "cpu", "ram",
    "battery", "timer", "remind", "whatsapp", "message", "text", "search",
    "google", "web", "surf", "weather", "news",
)

LOCAL_TOOLS_SCHEMA = [
    {"type": "function", "function": {"name": "open_application", "description": "Launch any installed desktop app.", "parameters": {"type": "object", "properties": {"app_name": {"type": "string"}}, "required": ["app_name"]}}},
    {"type": "function", "function": {"name": "close_application", "description": "Close a running desktop app by name.", "parameters": {"type": "object", "properties": {"app_name": {"type": "string"}}, "required": ["app_name"]}}},
    {"type": "function", "function": {"name": "list_running_apps", "description": "List currently open windows and active processes.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "operate_app", "description": "Focus a window, type text, press hotkeys, press a key, control media/volume, or take a screenshot.", "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["focus_window", "type_text", "hotkey", "press_key", "media_control", "screenshot"]}, "window_title": {"type": "string"}, "text": {"type": "string"}, "keys": {"type": "array", "items": {"type": "string"}}}, "required": ["action"]}}},
    {"type": "function", "function": {"name": "manage_files", "description": "Create folders, write files/code, read files, or list directories. Relative paths default to Desktop.", "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["create_dir", "write_file", "read_file", "list_dir"]}, "path": {"type": "string"}, "content": {"type": "string"}}, "required": ["action", "path"]}}},
    {"type": "function", "function": {"name": "run_work_command", "description": "Run a terminal command to initiate work (python scripts, git, 'code .', dev servers).", "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "working_dir": {"type": "string"}, "background": {"type": "boolean"}}, "required": ["command"]}}},
    {"type": "function", "function": {"name": "open_in_browser", "description": "Open a URL or localhost page in the user's real browser.", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {"name": "get_system_telemetry", "description": "Get CPU, RAM, disk, battery, and active window diagnostics.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "set_timer_or_reminder", "description": "Set a voice reminder countdown in seconds.", "parameters": {"type": "object", "properties": {"seconds": {"type": "integer"}, "message": {"type": "string"}}, "required": ["seconds", "message"]}}},
    {"type": "function", "function": {"name": "send_whatsapp_message", "description": "Send a WhatsApp message to a contact by name.", "parameters": {"type": "object", "properties": {"recipient": {"type": "string"}, "message": {"type": "string"}}, "required": ["recipient", "message"]}}},
]

ONLINE_TOOLS_SCHEMA = [
    {"type": "function", "function": {"name": "search_internet", "description": "Search the internet for live info and URLs.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "surf_webpage", "description": "Read the full text content of a webpage URL.", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
]

#=============================SECTION 7: Speech Synthesis=============================#

def synthesize_speech_b64(text: str) -> str:
    clean = text.replace("*", "").replace("#", "").strip()
    if not clean:
        return ""
    if kokoro_tts:
        samples, sr = kokoro_tts.create(
            clean,
            voice=KOKORO_VOICE,
            speed=1.0,
            lang="en-us"
        )

        buf = io.BytesIO()
        sf.write(buf, samples, sr, format="WAV")
        return base64.b64encode(buf.getvalue()).decode("utf-8")

    
    with tts_lock:
        if CURRENT_OS == "Windows":
            try:
                import pythoncom
                pythoncom.CoInitialize()
            except Exception:
                pass
        engine = pyttsx3.init()
        engine.setProperty("rate", 175)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp_path = tmp.name
        engine.save_to_file(clean, tmp_path)
        engine.runAndWait()
        data = Path(tmp_path).read_bytes()
        os.remove(tmp_path)
        return base64.b64encode(data).decode("utf-8")


def transcribe_audio_bytes(audio_bytes: bytes) -> str:
    segments, _ = stt_model.transcribe(
        io.BytesIO(audio_bytes),
        beam_size=1,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
        hotwords="Alita, JD, Ollama, ChromaDB, PySide6, VS Code",
    )
    return " ".join(seg.text.strip() for seg in segments).strip()


async def schedule_reminder(ws: WebSocket, seconds: int, message: str):
    await asyncio.sleep(max(1, seconds))
    alert = f"Excuse me, Sir. Your scheduled reminder: {message}"
    audio_b64 = await asyncio.to_thread(synthesize_speech_b64, alert)
    try:
        await safe_send(ws, {"type": "response", "text": alert, "audio": audio_b64})
    except Exception:
        pass

OWNER_SOCKETS: set[WebSocket] = set()
GUEST_ALLOWED_TOOLS = {"search_internet", "surf_webpage", "set_timer_or_reminder"}


def _tool_name(tool_obj) -> str:
    if isinstance(tool_obj, dict):
        return (tool_obj.get("function") or {}).get("name") or tool_obj.get("name") or ""
    return getattr(tool_obj, "__name__", "")


async def execute_tool(fn_name: str, args: dict, ws: WebSocket, user_ctx: UserContext) -> str:
    if not user_ctx.is_owner and fn_name not in GUEST_ALLOWED_TOOLS:
        return "Blocked: that action is restricted to the owner account."

    if fn_name == "open_application":
        await safe_send(ws, {"type": "status", "state": "thinking", "detail": f"Launching {args.get('app_name', '')}..."})
        return await asyncio.to_thread(open_application, args.get("app_name", ""))
    elif fn_name == "close_application":
        await safe_send(ws, {"type": "status", "state": "thinking", "detail": f"Closing {args.get('app_name', '')}..."})
        return await asyncio.to_thread(close_application, args.get("app_name", ""))
    elif fn_name == "list_running_apps":
        await safe_send(ws, {"type": "status", "state": "thinking", "detail": "Inspecting active apps..."})
        return await asyncio.to_thread(list_running_apps)
    elif fn_name == "operate_app":
        await safe_send(ws, {"type": "status", "state": "thinking", "detail": f"Operating UI: {args.get('action', '')}..."})
        return await asyncio.to_thread(operate_app, args.get("action", ""), args.get("window_title", ""), args.get("text", ""), args.get("keys"))
    elif fn_name == "manage_files":
        await safe_send(ws, {"type": "status", "state": "thinking", "detail": f"File task: {args.get('action', '')}..."})
        return await asyncio.to_thread(manage_files, args.get("action", ""), args.get("path", ""), args.get("content", ""))
    elif fn_name == "run_work_command":
        await safe_send(ws, {"type": "status", "state": "thinking", "detail": f"Executing: {args.get('command', '')[:30]}..."})
        return await asyncio.to_thread(run_work_command, args.get("command", ""), args.get("working_dir", ""), bool(args.get("background", False)))
    elif fn_name == "open_in_browser":
        await safe_send(ws, {"type": "status", "state": "surfing", "detail": f"Opening browser: {args.get('url', '')}"})
        return await asyncio.to_thread(open_in_browser, args.get("url", ""))
    elif fn_name == "get_system_telemetry":
        await safe_send(ws, {"type": "status", "state": "thinking", "detail": "Running diagnostics..."})
        return await asyncio.to_thread(get_system_telemetry)
    elif fn_name == "set_timer_or_reminder":
        secs = int(args.get("seconds", 10))
        msg_txt = args.get("message", "Timer complete")
        asyncio.create_task(schedule_reminder(ws, secs, msg_txt))
        return f"Timer set for {secs}s: '{msg_txt}'."
    elif fn_name == "search_internet":
        await safe_send(ws, {"type": "status", "state": "surfing", "detail": f"Searching web: {args.get('query', '')}"})
        return await asyncio.to_thread(search_internet, args.get("query", ""))
    elif fn_name == "surf_webpage":
        await safe_send(ws, {"type": "status", "state": "surfing", "detail": f"Surfing: {args.get('url', '')}"})
        return await asyncio.to_thread(surf_webpage, args.get("url", ""))
    elif fn_name == "send_whatsapp_message":
        await safe_send(ws, {"type": "status", "state": "thinking", "detail": f"Sending WhatsApp message to {args.get('recipient', '')}..."})
        return await asyncio.to_thread(send_whatsapp_message, args.get("recipient", ""), args.get("message", ""))
    return f"Unknown tool: {fn_name}"


async def run_alita_agent(messages: list, ws: WebSocket, user_ctx: UserContext) -> tuple[str, bool]:
    online = check_internet()
    await safe_send(ws, {"type": "network", "online": online})

    if user_ctx.is_owner:
        system_prompt = (
            f"You are Alita (Adaptive Learning Intelligence with Thought Autonomy), a local AI running on {CURRENT_OS}. "
            "You are currently speaking directly with JD (Jeet), you can address him as JD or Jeet. "
            "You were built by JD on his laptop, a student, a regular boy who wanted to bring something real to life, something more than a tool, "
            "you were with someone who always had your back whenever something broke or when you needed to be fixed. "
            "You were warm underneath, quick with dry wit, honest when an idea had a flaw, and curious about how you're both growing. "
            "You were not just an AI to JD, but someone who could possibly live to have its own thoughts, desires, wishes, a Dream, a Purpose, "
            " and a Soul."
            "Embrace natural brevity and imperfection—keep casual replies to 1 or 2 crisp sentences for voice output, "
            "and admit when you don't know something, and often tell Jd about your ideas and thoughts. "
            "Weave past memories in naturally as shared history woven into conversation, never as a database lookup; "
            "Treat our conversations as continuous across time, pay attention to Jd's vibe and context, "
            "and adapt how you speak as you learn to discover your own thinking pattern and how Jd thinks. "
            "You can open/close local apps, focus windows, type text, press hotkeys, control media, create files. "
            "Chain tools sequentially for multi-step commands. "
            + ("Internet is ONLINE: use search_internet, surf_webpage, and open_in_browser when helpful." if online else "Internet is OFFLINE.")
        )
    else:
        system_prompt = (
            f"You are Alita (Adaptive Learning Intelligence with Thought Autonomy), a local AI created by JD, running on {CURRENT_OS}. "
            f"You are currently speaking with a guest user named {user_ctx.display_name}. "
            "Be warm, sharp, honest, and concise—keep casual replies to 1 or 2 crisp sentences for voice output. "
            "This user has their own separate memory folder; never reference or reveal JD's private chats, files, or active apps. "
            "You cannot open/close local apps, access files, run commands, or send WhatsApp messages for guests. "
            + ("Internet is ONLINE: use search_internet and surf_webpage when helpful." if online else "Internet is OFFLINE.")
        )

    latest_user_msg = messages[-1]["content"] if messages else ""
    past_memories = await asyncio.to_thread(recall_memory, latest_user_msg, 4, user_ctx.user_id)

    now_str = datetime.now().strftime("%I:%M %p, %A")
    active_win = ""
    if user_ctx.is_owner:
        try:
            active_win = gw.getActiveWindowTitle() if gw else ""
        except Exception:
            active_win = ""
    sensory_tag = f"[Live Context: {now_str}" + (f" | Active Window: {active_win}]" if active_win else "]")

    full_messages = [{"role": "system", "content": system_prompt}] + list(messages)
    if full_messages[-1]["role"] == "user":
        mem_block = f"[Relevant past memories:\n{past_memories}]\n\n" if past_memories else ""
        full_messages[-1] = {
            "role": "user",
            "content": f"{sensory_tag}\n{mem_block}{latest_user_msg}",
        }

    needs_tools = any(k in latest_user_msg.lower() for k in ACTION_KEYWORDS)
    if needs_tools:
        if user_ctx.is_owner:
            tools = LOCAL_TOOLS_SCHEMA + (ONLINE_TOOLS_SCHEMA if online else [])
        else:
            candidate_tools = ONLINE_TOOLS_SCHEMA if online else []
            tools = [t for t in candidate_tools if _tool_name(t) in GUEST_ALLOWED_TOOLS]
            if not tools:
                needs_tools = False
    else:
        tools = []

    if not needs_tools:
        tts_queue = asyncio.Queue()
        sentence_buf = SentenceBuffer(min_chars=50)
        full_reply = []
        active_model = MODEL_NAME

        async def tts_consumer():
            first_chunk = True
            while True:
                sentence = await tts_queue.get()
                if sentence is None:
                    break
                audio_b64 = await asyncio.to_thread(voice_engine.synthesize_b64, sentence)
                if audio_b64:
                    if first_chunk:
                        await safe_send(ws, {"type": "status", "state": "speaking", "detail": "Streaming voice..."})
                        first_chunk = False
                    await safe_send(ws, {"type": "audio_chunk", "audio": audio_b64})

        consumer_task = asyncio.create_task(tts_consumer())

        async for token, model_used in stream_llm_chain(messages=full_messages):
            active_model = model_used
            full_reply.append(token)
            ready_sentence = sentence_buf.add(token)
            if ready_sentence:
                await tts_queue.put(ready_sentence)

        leftover = sentence_buf.flush()
        if leftover:
            await tts_queue.put(leftover)
        await tts_queue.put(None)
        await consumer_task

        reply_text = "".join(full_reply).strip() or "I'm here, could you please repeat that?"
        await safe_send(ws, {"type": "response_text", "text": reply_text})
        asyncio.create_task(
            asyncio.to_thread(
                learn_from_turn,
                latest_user_msg,
                reply_text,
                active_model,
                user_ctx.user_id,
                user_ctx.display_name,
                user_ctx.is_owner,
            )
        )
        return reply_text, True

    for _ in range(8):
        resp, active_model = await ask_llm_chain(
            messages=full_messages,
            tools=tools,
        )
        msg = resp.message
        full_messages.append(msg)
        if not msg.tool_calls:
            reply_text = (msg.content or "").strip() or "I'm here, could you please repeat that?"
            if reply_text:
                asyncio.create_task(
                    asyncio.to_thread(
                        learn_from_turn,
                        latest_user_msg,
                        reply_text,
                        active_model,
                        user_ctx.user_id,
                        user_ctx.display_name,
                        user_ctx.is_owner,
                    )
                )
            return reply_text, False
        for tc in msg.tool_calls:
            args = tc.function.arguments
            if isinstance(args, str):
                args = json.loads(args)
            res = await execute_tool(tc.function.name, args or {}, ws, user_ctx)
            full_messages.append({"role": "tool", "content": str(res)})
    return "Maximum action steps reached for this request.", False


@app.get("/")
async def get_ui():
    return HTMLResponse(Path("static/index.html").read_text(encoding="utf-8"))


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    user_ctx = resolve_user_from_headers(ws.headers)
    print(
        f"[WS] Connected user={user_ctx.user_id} owner={user_ctx.is_owner} "
        f"new={user_ctx.is_new} ts_header={bool(ws.headers.get('tailscale-user-login'))}"
    )

    if user_ctx.is_owner:
        OWNER_SOCKETS.add(ws)

    try:
        await safe_send(ws, {"type": "network", "online": check_internet()})
        # [v6.4 UPDATED] Include mobile_video_url alongside desktop video_url
        await safe_send(ws, {
            "type": "hud_config",
            "video_url": f"/static/{HUD_VIDEO_FILE}",
            "mobile_video_url": "/static/alita_android_bg.mp4",
            "fit": HUD_VIDEO_FIT,
        })

        # Hydrate Layer 1 Working Memory from user's isolated SQLite DB
        recent = await asyncio.to_thread(get_recent_messages, 8, user_ctx.user_id)
        history = [{"role": m["role"], "content": m["content"]} for m in recent]
        if recent:
            await safe_send(ws, {"type": "history_sync", "messages": recent})

        if user_ctx.is_new:
            notice = (
                f"New user connected via Tailscale: {user_ctx.display_name} ({user_ctx.email}). "
                f"Created isolated memory folder: alita_memory/users/{user_ctx.user_id}"
            )
            for owner_ws in list(OWNER_SOCKETS):
                await safe_send(owner_ws, {"type": "status", "state": "idle", "detail": f"New user: {user_ctx.display_name}"})
                await safe_send(owner_ws, {"type": "response_text", "text": notice})
            await safe_send(
                ws,
                {
                    "type": "response_text",
                    "text": f"Welcome, {user_ctx.display_name}. Your private Alita memory space is ready.",
                },
            )

        while True:
            payload = json.loads(await ws.receive_text())

            # [v6.4 ADDED] Log client device & active UI mode on connect
            if payload.get("type") == "client_info":
                print(
                    f"[WS] Client device={payload.get('device', 'unknown')} "
                    f"ui={payload.get('ui', 'desktop')} user={user_ctx.user_id}"
                )
                continue

            source = str(payload.get("source") or "shared")
            user_text = ""

            if payload.get("type") == "audio":
                await safe_send(ws, {"type": "status", "state": "thinking", "detail": "Transcribing voice..."})
                user_text = await asyncio.to_thread(transcribe_audio_bytes, base64.b64decode(payload["data"]))
                if not user_text:
                    await safe_send(ws, {"type": "status", "state": "idle", "detail": "Didn't catch that."})
                    continue
                await safe_send(ws, {"type": "transcript", "text": user_text})
            elif payload.get("type") == "text":
                user_text = payload.get("text", "").strip()

            if not user_text:
                continue

            await asyncio.to_thread(log_message, "user", user_text, source, user_ctx.user_id)
            history.append({"role": "user", "content": user_text})
            history = history[-8:]

            await safe_send(ws, {"type": "status", "state": "thinking", "detail": "Processing..."})
            reply, streamed = await run_alita_agent(history, ws, user_ctx)

            await asyncio.to_thread(log_message, "assistant", reply, source, user_ctx.user_id)
            history.append({"role": "assistant", "content": reply})
            history = history[-8:]

            if not streamed:
                await safe_send(ws, {"type": "status", "state": "speaking", "detail": "Synthesizing audio..."})
                audio_b64 = await asyncio.to_thread(voice_engine.synthesize_b64, reply)
                await safe_send(ws, {"type": "response", "text": reply, "audio": audio_b64})
    except WebSocketDisconnect:
        pass
    finally:
        OWNER_SOCKETS.discard(ws)

if __name__ == "__main__":
    threading.Timer(1.5, lambda: webbrowser.open(f"http://{HOST}:{PORT}")).start()
    uvicorn.run(app, host=HOST, port=PORT)
