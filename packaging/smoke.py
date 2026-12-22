"""Exercise an installed launcher from outside the checkout, with a temporary library."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave
from pathlib import Path

from mutagen.id3 import TALB, TIT2, TPE1, TRCK
from mutagen.wave import WAVE


def sample(root):
    folder = root / "original"
    folder.mkdir()
    path = folder / "test.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 11025, 0, "NONE", "none"))
        audio.writeframes(bytes(11025 * 2 * 125))
    tags = WAVE(path)
    tags.add_tags()
    for tag in (
        TALB(text="Album"),
        TIT2(text="Track"),
        TPE1(text="Artist"),
        TRCK(text="1"),
    ):
        tags.tags.add(tag)
    tags.save()
    shutil.copytree(folder, root / "copy")


def check_audio(url):
    def get(path):
        with urllib.request.urlopen(url + path, timeout=5) as response:
            return json.load(response)

    state = get("/status")
    assert state["ffmpeg"] and state["fpcalc"]
    key = ""
    for action in ("scan", "verify", "fingerprint"):
        request = urllib.request.Request(
            f"{url}/action?action={action}&key={key}",
            headers={"X-Musicdup": "1"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert json.load(response)["started"]
        for _ in range(300):
            state = get("/status")
            if not state["busy"]:
                break
            time.sleep(0.1)
        assert not state["busy"] and not state["error"], state
        key = state["groups"][0]["id"]
    copies = get("/group/" + key)["copies"]
    assert all(a["verified"] for a in copies)
    assert copies[1]["tracks"][0]["similarity"] == 100


def smoke(command):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve() / "Music collection"
        root.mkdir()
        sample(root)
        if os.name == "nt":
            os.environ["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        process = subprocess.Popen([*command, str(root), "--port", str(port)], cwd=temp)
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError("Launcher exited early")
                try:
                    with urllib.request.urlopen(url, timeout=2) as page:
                        assert b"Musicdup" in page.read()
                    break
                except OSError:
                    time.sleep(0.2)
            else:
                raise RuntimeError("Server did not start")
            with urllib.request.urlopen(url + "/status", timeout=5) as response:
                assert Path(json.load(response)["root"]).samefile(root)
            check_audio(url)
            assert (root.parent / ".Music collection.musicdup/index.sqlite").is_file()
        finally:
            if os.name == "nt" and process.poll() is None:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"], check=True
                )
            elif process.poll() is None:
                process.terminate()
            process.wait(timeout=10)


if __name__ == "__main__":
    smoke(sys.argv[1:])
