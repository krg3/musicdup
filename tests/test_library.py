import shutil
import time
import wave
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from mutagen.id3 import TALB, TIT2, TPE1, TRCK, TXXX
from mutagen.wave import WAVE

from musicdup.__main__ import create_app
from musicdup.library import Library


def album(folder, count=3, title="Animals", release="abc", total=3):
    folder.mkdir(parents=True)
    for i in range(1, count + 1):
        path = folder / f"{i}.wav"
        with wave.open(str(path), "wb") as w:
            w.setparams((1, 2, 8000, 0, "NONE", "none"))
            w.writeframes(bytes(16000))
        audio = WAVE(path)
        audio.add_tags()
        for tag in [
            TALB(text=title),
            TIT2(text=f"Song {i}"),
            TPE1(text="Pink Floyd"),
            TRCK(text=f"{i}/{total}"),
            TXXX(desc="MusicBrainz Album Id", text=release),
        ]:
            audio.tags.add(tag)
        audio.save()


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "music"
    album(root / "a")
    shutil.copytree(root / "a", root / "b")
    return Library(root, tmp_path / "state", 2)


def scan(lib):
    lib.scan()
    lib.refresh()
    return next(iter(lib.results))


def test_state_inside_library(tmp_path):
    root = tmp_path / "music"
    album(root / "a")
    shutil.copytree(root / "a", root / "b")
    album(root / "$RECYCLE.BIN" / "old")
    with pytest.raises(ValueError):
        Library(root, root / "a" / "state", 2)
    lib = Library(root, root / ".musicdup", 2)
    key = scan(lib)
    lib.act(key, "quarantine", 1)
    lib.scan()
    lib.refresh()
    assert not lib.results
    assert len(list(lib.db.execute("SELECT path FROM albums"))) == 1
    lib.act(lib.history[0]["id"], "restore")
    assert (root / "a").exists() and (root / "b").exists()


def test_candidates(lib):
    album(lib.root / "short", 2)
    album(lib.root / "remix", title="Animals (2018 Remix)")
    album(lib.root / "other", release="xyz")
    g = lib.detail(scan(lib))
    assert g["confidence"] == "Incomplete"
    assert [a["path"] for a in g["copies"]] == ["a", "b", "short"]
    assert g["copies"][0]["tracks"][0]["sec"] == 1
    with pytest.raises(ValueError):
        lib.act(g["id"], "quarantine", 2)
    lib.act(g["id"], "merge", 2)
    assert (lib.root / "short/3.wav").exists()
    lib.refresh()
    assert next(iter(lib.results.values()))["confidence"] == "High"


def test_cache_and_decision(lib):
    key = scan(lib)
    lib.act(key, "distinct")
    with patch("musicdup.library.read", side_effect=AssertionError):
        lib.scan()
    lib.refresh()
    assert not lib.results
    lib.act("", "reset")
    assert scan(lib) == key
    (lib.root / "b/1.wav").write_bytes(b"broken")
    scan(lib)
    assert lib.stats["unreadable"] == 1
    assert next(iter(lib.results.values()))["copies"][0]["path"] == "a"


def test_quarantine(lib):
    (lib.root / "b/log.txt").write_text("rip")
    key = scan(lib)
    lib.act(key, "quarantine")
    assert not (lib.root / "b").exists()
    reopened = Library(lib.root, lib.state, 2)
    uid = reopened.history[0]["id"]
    (lib.root / "b").mkdir()
    with pytest.raises(ValueError):
        reopened.act(uid, "restore")
    (lib.root / "b").rmdir()
    reopened.act(uid, "restore")
    assert (lib.root / "b/log.txt").read_text() == "rip"
    assert scan(reopened) == key


def test_stale(lib):
    key = scan(lib)
    (lib.root / "b/notes.xyz").write_text("new")
    with pytest.raises(ValueError):
        lib.act(key, "quarantine")
    with pytest.raises(ValueError):
        lib.act(scan(lib), "quarantine")
    assert (lib.root / "b").exists()


def test_api(lib):
    client = TestClient(create_app(lib))
    assert client.get("/").status_code == 200
    assert client.post("/action?action=scan").status_code == 403
    assert client.post("/action?action=scan", headers={"X-Musicdup": "1"}).is_success
    for _ in range(100):
        state = client.get("/status").json()
        if not state["busy"]:
            break
        time.sleep(0.02)
    assert not state["error"]
    assert (
        client.get("/group/" + state["groups"][0]["id"]).json()["confidence"] == "High"
    )


def test_allowed_hosts(lib):
    local = TestClient(create_app(lib), base_url="http://192.168.1.20")
    assert local.get("/").status_code == 400
    lan = TestClient(create_app(lib, ["192.168.1.20"]), base_url="http://192.168.1.20")
    assert lan.get("/").status_code == 200
    assert lan.get("/", headers={"Host": "evil.example"}).status_code == 400


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_auto(lib):
    key = scan(lib)
    lib.act("", "auto")
    assert (lib.root / "b").exists()
    lib.act(key, "verify")
    lib.refresh()
    lib.act("", "auto")
    assert not (lib.root / "b").exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_encodings(lib):
    import subprocess

    for name, extension, opts in [
        ("Lossless", "flac", []),
        ("Medium", "mp3", ["-b:a", "320k"]),
        ("Low", "mp3", ["-b:a", "128k"]),
    ]:
        folder = lib.root / name
        folder.mkdir()
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=4",
                "-metadata",
                "album=The Wall",
                "-metadata",
                "artist=Pink Floyd",
                "-metadata",
                "title=Intro",
                "-metadata",
                "track=1",
                *opts,
                str(folder / ("1." + extension)),
            ],
            check=True,
        )
    scan(lib)
    g = next(g for g in lib.results.values() if g["album"] == "The Wall")
    assert [a["path"] for a in g["copies"]] == ["Lossless", "Medium", "Low"]


def test_discs_and_directory_hints(lib):
    for folder in ["one", "two", "2018 Remix"]:
        for disc in ["Disc 1", "Disc 2"]:
            album(lib.root / folder / disc, title="Echoes")
    scan(lib)
    g = next(g for g in lib.results.values() if g["album"] == "Echoes")
    assert [a["path"] for a in g["copies"]] == ["one", "two"]
    assert g["copies"][0]["count"] == 6
    lib.act(g["id"], "quarantine")
    lib.refresh()
    lib.act(lib.history[0]["id"], "restore")
    assert (lib.root / "two/Disc 2/2.wav").is_file()


def test_fingerprint_only_for_review(lib):
    key = scan(lib)
    with (
        patch("musicdup.library.shutil.which", return_value="fpcalc"),
        patch("musicdup.library.fingerprint", return_value=[1, 2, 3]) as fp,
    ):
        with pytest.raises(ValueError):
            lib.act(key, "fingerprint")
        fp.assert_not_called()
        album(lib.root / "partial", count=2)
        key = scan(lib)
        lib.act(key, "fingerprint")
        assert lib.detail(key)["copies"][1]["tracks"][0]["similarity"] == 100


def test_duration_mismatch(lib):
    from musicdup.catalog import match

    scan(lib)
    a, b = lib.cache["a"][0], lib.cache["b"][0]
    assert match(a, b)
    b["positions"]["1.1"] = ("song 1", 10, "pink floyd")
    assert not match(a, b)


def test_bundled_tools_precede_path(tmp_path, monkeypatch):
    from musicdup import library

    monkeypatch.setattr(library, "__file__", str(tmp_path / "library.py"))
    tools = tmp_path / "tools"
    tools.mkdir()
    with patch("musicdup.library.shutil.which", return_value="/external/tool"):
        for name in ("fpcalc", "ffmpeg"):
            assert library.audio_tool(name) == "/external/tool"
            binary = tools / (name + ".exe")
            binary.touch()
            assert library.audio_tool(name) == str(binary.resolve())
