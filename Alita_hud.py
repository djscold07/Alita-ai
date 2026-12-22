import argparse
import threading
import webview


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    args = parser.parse_args()

    closing = False
    window = None

    def _safe_destroy():
        try:
            if window is not None:
                window.destroy()
        except Exception:
            pass

    def toggle_mode():
        nonlocal closing
        if window is not None and not closing:
            closing = True
            threading.Timer(0.05, _safe_destroy).start()

    window = webview.create_window(
        "ALITA // Neural Interface",
        args.url,
        width=1120,
        height=720,
        background_color="#050810",
    )
    window.expose(toggle_mode)
    webview.start()


if __name__ == "__main__":
    main()