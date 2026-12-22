import argparse
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .library import Library, audio_tool


def create_app(lib):
    app = FastAPI()
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"]
    )
    lock = threading.Lock()
    status = dict(busy=False, error="")

    @app.get("/")
    def home():
        return FileResponse(Path(__file__).with_name("index.html"))

    @app.get("/status")
    def state():
        with lock:
            if status["busy"]:
                return dict(busy=True, progress=lib.progress)
            return dict(
                **status,
                stats=lib.stats,
                history=lib.history,
                root=str(lib.root),
                hidden=lib.hidden,
                ffmpeg=bool(audio_tool("ffmpeg")),
                fpcalc=bool(audio_tool("fpcalc")),
                groups=[
                    {**g, "copies": len(g["copies"])} for g in lib.results.values()
                ],
            )

    @app.get("/group/{key}")
    def group(key: str):
        with lock:
            if status["busy"] or key not in lib.results:
                raise HTTPException(409)
            return lib.detail(key)

    @app.post("/action")
    def action(request: Request, action: str, key: str = "", index: int = 0):
        if request.headers.get("X-Musicdup") != "1":
            raise HTTPException(403)

        def work():
            try:
                lib.act(key, action, index)
            except Exception as exc:
                status["error"] = str(exc) or "Action failed"
            finally:
                try:
                    lib.refresh()
                except Exception as exc:
                    lib.results = {}
                    status["error"] = str(exc)
                with lock:
                    status["busy"] = False

        with lock:
            if status["busy"]:
                raise HTTPException(409)
            status.update(busy=True, error="")
            lib.progress = "Working…"
            threading.Thread(target=work).start()
        return {"started": True}

    return app


def main():
    p = argparse.ArgumentParser(prog="musicdup")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("library", nargs="?", type=Path)
    source.add_argument(
        "--choose",
        action="store_true",
        help="Choose a folder with Tk and open a browser",
    )

    p.add_argument("--state", type=Path)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args()
    if args.choose:
        from tkinter import Tk, filedialog

        window = Tk()
        window.withdraw()
        try:
            folder = filedialog.askdirectory(
                parent=window, title="Select music library", mustexist=True
            )
        finally:
            window.destroy()
        if not folder:
            return
        args.library = Path(folder)
    if args.workers < 1 or not 1 <= args.port <= 65535:
        p.error("Use at least one worker and a port from 1 to 65535")
    if args.library.resolve().parent == args.library.resolve():
        p.error("Select a music folder below the drive root")
    lib = Library(
        args.library,
        args.state
        or args.library.resolve().with_name(
            "." + args.library.resolve().name + ".musicdup"
        ),
        args.workers,
    )
    server = uvicorn.Server(
        uvicorn.Config(create_app(lib), host="127.0.0.1", port=args.port)
    )
    if args.choose:

        def open_browser():
            while not server.started:
                time.sleep(0.1)
            webbrowser.open(f"http://127.0.0.1:{args.port}/")

        threading.Thread(target=open_browser, daemon=True).start()
    server.run()


if __name__ == "__main__":
    main()
