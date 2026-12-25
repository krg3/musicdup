import argparse
import ipaddress
import sys
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .library import Library, audio_tool


LOCAL_HOSTS = ["localhost", "127.0.0.1", "testserver"]
WILDCARDS = {"", "0.0.0.0", "::"}


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def create_app(lib, hosts=()):
    app = FastAPI()
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=[*LOCAL_HOSTS, *hosts]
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
                logs=lib.logs,
                report=lib.report,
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

    @app.get("/log/{name}")
    def log(name: str):
        if name not in lib.logs:
            raise HTTPException(404)
        return FileResponse(lib.log_dir / name, media_type="text/csv", filename=name)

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
    p.add_argument(
        "--host",
        default="127.0.0.1",
        help="Address to listen on (default 127.0.0.1; 0.0.0.0 for all interfaces)",
    )
    p.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="NAME",
        help="Extra hostname or address browsers may use to reach the server; "
        "repeat for each name, or * to accept any",
    )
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
    hosts = list(args.allow_host)
    if args.host not in WILDCARDS and args.host not in LOCAL_HOSTS:
        hosts.append(args.host)
    if args.host in WILDCARDS and not hosts:
        p.error(
            "Listening on all interfaces needs --allow-host with the name or "
            "address you will open in the browser, e.g. --allow-host 192.168.1.20"
        )
    if not is_loopback(args.host):
        print(
            "Warning: Musicdup has no login. Anyone who can reach "
            f"{args.host}:{args.port} can move albums and copy tracks.",
            file=sys.stderr,
        )
    root = args.library.resolve()
    if args.state:
        state = args.state
    elif root.parent == root:
        # A drive or share root has no sibling on the same filesystem
        state = root / ".musicdup"
    else:
        state = root.with_name("." + root.name + ".musicdup")
    try:
        lib = Library(args.library, state, args.workers)
    except (OSError, ValueError) as exc:
        p.error(str(exc))
    server = uvicorn.Server(
        uvicorn.Config(create_app(lib, hosts), host=args.host, port=args.port)
    )
    if args.choose:

        def open_browser():
            while not server.started:
                time.sleep(0.1)
            host = "127.0.0.1" if args.host in WILDCARDS else args.host
            if ":" in host:
                host = f"[{host}]"
            webbrowser.open(f"http://{host}:{args.port}/")

        threading.Thread(target=open_browser, daemon=True).start()
    server.run()


if __name__ == "__main__":
    main()
