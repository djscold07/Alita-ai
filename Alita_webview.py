import socket
import threading
import time
import uvicorn
import webview
from Alita_server import app as fastapi_app

HOST = "127.0.0.1"
PORT = 8000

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

if __name__ == "__main__":
    threading.Thread(target=run_server, daemon=True).start()
    wait_for_server()
    webview.create_window(
        "ALITA // Neural Interface",
        f"http://{HOST}:{PORT}",
        width=1100,
        height=700,
        background_color="#050810",
    )
    webview.start(gui="edgechromium")