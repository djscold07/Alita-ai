# Alita Adaptive-Learning-Intelligence-with-Thought-Autonomous (formerly Jarvis AI)

A local, privacy-first, voice-interactive AI assistant designed for natural responses, contextual memory, and future desktop autonomy.

 ✨ Current Features (v3)
1) Local LLM Routing (`LLM_Router.py`):** Dynamically routes prompts and manages local model inference via Ollama.
2) Persistent Memory (`memory.py`):** Maintains conversational context and state across interactions.
3) Voice Pipeline:** Integrates local Speech-to-Text (Whisper) and Text-to-Speech (Kokoro TTS) for hands-free interaction.
4) Web Server & UI (`jarvis_server.py` & `static/`):** Local backend server paired with a lightweight frontend interface.

# 🛠️ Tech Stack #
1) Language:** Python
2) LLM Engine:** Ollama (Local Inference)
3) Speech-to-Text (STT):** Whisper
4) Text-to-Speech (TTS):** Kokoro TTS
5) Frontend:** HTML / CSS / JavaScript (`static/`)

# 🚀 Getting Started #

# Prerequisites #
* Python 3.10+
* [Ollama](https://ollama.com/) installed and running locally

# Installation #
1. Clone the repository:
   bash
   git clone [https://github.com/djscold07/jarvis-ai.git](https://github.com/djscold07/jarvis-ai.git)
   cd jarvis-ai
# Install dependencies #
   pip install -r requirements.txt
#   Run the server:  #
python jarvis_server.py (or run Alita_server.py) # as the Ai is rebranded to ALita

🗺️ Roadmap
V-Series (Foundation & Optimization)
[x] v1–v2: Core voice pipeline, local LLM integration, and initial UI.

[x] v3: Rebrand to Alita, modular LLM_Router.py, and memory.py architecture.

[ ] v4: Extreme latency optimization and smoother TTS pacing (fixing micro-pauses).

[ ] v5–v7: Custom voice cloning integration and expanded desktop automation tools.

M-Series (Master / Autonomous Phase)
[ ] Idle background processing loop (continuous presence between prompts).

[ ] OS sensory hooks (active window & system audio awareness).

[ ] Custom model fine-tuning.

📄 License



   
