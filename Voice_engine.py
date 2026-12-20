import io
import os
import re
import base64
import platform
import tempfile
import threading
from pathlib import Path
import soundfile as sf
import pyttsx3

CURRENT_OS = platform.system()
tts_lock = threading.Lock()


class VoiceEngine:
    def __init__(self, kokoro_tts=None, voice="hf_alpha", lang="en-us"):
        self.kokoro_tts = kokoro_tts
        self.voice = voice
        self.lang = lang

    def clean_text(self, text: str) -> str:
        """Strip markdown symbols so Alita doesn't try to speak them."""
        return text.replace("*", "").replace("#", "").strip()

    def synthesize_b64(self, text: str) -> str:
        """Convert a single text chunk into a base64-encoded WAV string."""
        clean = self.clean_text(text)
        if not clean:
            return ""

        if self.kokoro_tts:
            samples, sr = self.kokoro_tts.create(
                clean,
                voice=self.voice,
                speed=1.0,
                lang=self.lang,
            )
            buf = io.BytesIO()
            sf.write(buf, samples, sr, format="WAV")
            return base64.b64encode(buf.getvalue()).decode("utf-8")

        # Fallback to pyttsx3 if Kokoro isn't loaded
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


class SentenceBuffer:
    """
    Collects streamed LLM tokens and only flushes a chunk when:
    1. It hits sentence-ending punctuation (. ! ?), AND
    2. The buffer has at least `min_chars` (prevents 0.5s buffer underruns).
    """
    def __init__(self, min_chars: int = 50):
        self.buffer = ""
        self.min_chars = min_chars

    def add(self, token: str) -> str | None:
        self.buffer += token
        if len(self.buffer) >= self.min_chars:
            match = re.search(r"([.!?])(\s|$)", self.buffer)
            if match:
                cut_idx = match.end()
                chunk = self.buffer[:cut_idx].strip()
                self.buffer = self.buffer[cut_idx:].lstrip()
                return chunk
        return None

    def flush(self) -> str | None:
        """Flush whatever text is left at the very end of the LLM reply."""
        chunk = self.buffer.strip()
        self.buffer = ""
        return chunk if chunk else None