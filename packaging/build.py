"""Cross-build Debian and portable Windows packages from the checkout."""

import argparse
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
RUNTIME = "cpython-3.13.18-windows-x86_64-none"


def copy_app(dest):
    dest.mkdir(parents=True)
    for path in (ROOT / "musicdup").iterdir():
        if path.suffix in {".py", ".html"}:
            shutil.copyfile(path, dest / path.name)


def tar_tree(tree):
    output = io.BytesIO()
    with tarfile.open(
        fileobj=output, mode="w:gz", format=tarfile.GNU_FORMAT
    ) as archive:
        for path in sorted(tree.rglob("*")):
            info = archive.gettarinfo(
                str(path), "./" + path.relative_to(tree).as_posix()
            )
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mode = 0o755 if path.is_dir() or path.name == "musicdup" else 0o644
            if path.is_file():
                with path.open("rb") as stream:
                    archive.addfile(info, stream)
            else:
                archive.addfile(info)
    return output.getvalue()


def debian(work):
    data = work / "data"
    copy_app(data / "usr/share/musicdup/musicdup")
    doc = data / "usr/share/doc/musicdup"
    doc.mkdir(parents=True)
    shutil.copyfile(ROOT / "README.md", doc / "README.md")
    launcher = data / "usr/bin/musicdup"
    launcher.parent.mkdir(parents=True)
    launcher.write_bytes(b"""#!/usr/bin/python3 -I
import runpy
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, "/usr/share/musicdup")
runpy.run_module("musicdup", run_name="__main__", alter_sys=True)
""")
    control = work / "control"
    control.mkdir()
    (control / "control").write_text(
        f"""Package: musicdup
Version: {VERSION}-2
Architecture: all
Section: sound
Priority: optional
Maintainer: Musicdup maintainers <musicdup@localhost>
Depends: python3 (>= 3.11), python3-fastapi (>= 0.115), python3-uvicorn (>= 0.30), python3-mutagen (>= 1.47), python3-pil (>= 11), ffmpeg, libchromaprint-tools, python3-tk
Description: Local music library duplicate album reviewer
 Compare tagged album folders in a web browser and quarantine duplicates.
""",
        encoding="ascii",
        newline="\n",
    )
    dest = DIST / f"musicdup_{VERSION}-2_all.deb"
    # Debian binary format 2.0 is a Unix ar archive with three ordered members.
    with dest.open("wb") as output:
        output.write(b"!<arch>\n")
        for name, blob in [
            ("debian-binary", b"2.0\n"),
            ("control.tar.gz", tar_tree(control)),
            ("data.tar.gz", tar_tree(data)),
        ]:
            output.write(
                f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(blob):<10}`\n".encode()
            )
            output.write(blob)
            if len(blob) % 2:
                output.write(b"\n")
    return dest


def uv(*args):
    if not shutil.which("uv"):
        sys.exit("uv is required: https://docs.astral.sh/uv/getting-started/installation/")
    subprocess.run(["uv", *args], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)


AUDIO_TOOLS = {
    "ffmpeg": (
        "https://files.pythonhosted.org/packages/d9/07/73b19acba7237928a8199c5526d9370b842bf51db457c4cbe835d7d2b9cd/imageio_ffmpeg-0.8.2-py3-none-win_amd64.whl",
        "c5d528e1daa9c17c71d7a600c31e1a0983ca739a20dd014159b2b7431b0b1ea7",
        "imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v9.0.2.exe",
    ),
    "fpcalc": (
        "https://github.com/acoustid/chromaprint/releases/download/v1.6.2/chromaprint-fpcalc-1.6.2-windows-x86_64.zip",
        "b74369726676670af3ab0eadff45f960cf969fdf4a87a971ba37eaf8d530e874",
        "chromaprint-fpcalc-1.6.2-windows-x86_64/fpcalc.exe",
    ),
}


def download(url, out):
    # Python's OpenSSL often rejects valid certificates on Windows, because
    # Windows fetches root certificates on demand. curl.exe ships with Windows
    # and uses the system TLS stack. Downloads are checksummed either way.
    if os.name == "nt" and (curl := shutil.which("curl.exe")):
        result = subprocess.run(
            [curl, "-fsSL", "--retry", "3", url], stdout=out, check=False
        )
        if result.returncode:
            sys.exit(f"Download failed: {url}")
        return
    with urllib.request.urlopen(url, timeout=120) as response:
        shutil.copyfileobj(response, out)


def bundle_audio(cache, dest):
    cache.mkdir(parents=True, exist_ok=True)
    dest.mkdir()
    for name, (url, expected, member) in AUDIO_TOOLS.items():
        package = cache / url.rsplit("/", 1)[1]
        if not package.exists():
            with tempfile.TemporaryFile() as temp:
                download(url, temp)
                temp.seek(0)
                if hashlib.file_digest(temp, "sha256").hexdigest() != expected:
                    raise ValueError(f"Invalid download checksum for {name}")
                temp.seek(0)
                with package.open("wb") as out:
                    shutil.copyfileobj(temp, out)
        with package.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError(f"Invalid cached checksum for {package}")
            with (
                zipfile.ZipFile(source) as archive,
                archive.open(member) as binary,
                (dest / f"{name}.exe").open("wb") as output,
            ):
                shutil.copyfileobj(binary, output)


# Files the portable build cannot start without
RUNTIME_FILES = (
    "python.exe",
    "python3.dll",
    "python313.dll",
    "vcruntime140.dll",
    "DLLs/_sqlite3.pyd",
    "DLLs/_tkinter.pyd",
    "Lib/encodings/__init__.py",
    "tcl/tcl8.6/init.tcl",
)
PACKAGE_FILES = (
    "musicdup/__main__.py",
    "musicdup/index.html",
    "musicdup/tools/ffmpeg.exe",
    "musicdup/tools/fpcalc.exe",
)


def missing(folder, names):
    return [name for name in names if not (folder / name).is_file()]


def check_archive(path):
    """Refuse to ship a package that lost files on the way into the archive."""
    with zipfile.ZipFile(path) as archive:
        present = set(archive.namelist())
    wanted = ["Musicdup/Musicdup.cmd"]
    wanted += [f"Musicdup/runtime/{n}" for n in RUNTIME_FILES]
    wanted += [f"Musicdup/runtime/Lib/site-packages/{n}" for n in PACKAGE_FILES]
    if lost := [n for n in wanted if n not in present]:
        sys.exit("Incomplete Windows package, missing: " + ", ".join(lost))


def windows(work):
    cache = Path(os.environ.get("MUSICDUP_RUNTIME_CACHE", work)).resolve()
    runtimes = cache / "python"
    runtime = runtimes / RUNTIME
    install = ["python", "install", "--no-bin", "--no-registry"]
    uv(*install, "--install-dir", runtimes, RUNTIME)
    if missing(runtime, RUNTIME_FILES):
        # uv accepts a damaged cached runtime as already installed.
        uv(*install, "--reinstall", "--install-dir", runtimes, RUNTIME)
    if lost := missing(runtime, RUNTIME_FILES):
        sys.exit(f"Incomplete Python runtime in {runtime}, missing: {', '.join(lost)}")
    req = work / "requirements.txt"
    uv("export", "--locked", "--no-dev", "--no-emit-project", "-o", req)
    deps = work / "dependencies"
    uv(
        "pip",
        "install",
        "--require-hashes",
        "--only-binary",
        ":all:",
        "--python-platform",
        "x86_64-pc-windows-msvc",
        "--python-version",
        "3.13",
        "--target",
        deps,
        "-r",
        req,
    )
    copy_app(deps / "musicdup")
    bundle_audio(cache / "audio", deps / "musicdup" / "tools")
    shutil.copytree(
        ROOT / "packaging/licenses", deps / "musicdup" / "tools" / "licenses"
    )
    dest = DIST / f"musicdup-{VERSION}-windows-x64.zip"
    draft = work / dest.name
    with zipfile.ZipFile(draft, "w", zipfile.ZIP_DEFLATED) as archive:
        for base, target, skip in [
            (
                runtime,
                "runtime",
                {"BUILD", "include", "libs", "Scripts", "Lib/site-packages"},
            ),
            (deps, "runtime/Lib/site-packages", {"bin", "Scripts", "share"}),
        ]:
            for path in sorted(base.rglob("*")):
                rel = path.relative_to(base)
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or "__pycache__" in rel.parts
                    or any(rel.is_relative_to(s) for s in skip)
                ):
                    continue
                archive.write(path, f"Musicdup/{target}/{rel.as_posix()}")
        archive.write(ROOT / "README.md", "Musicdup/README.md")
        launcher = (ROOT / "packaging/Musicdup.cmd").read_text().replace("\n", "\r\n")
        archive.writestr("Musicdup/Musicdup.cmd", launcher)
    check_archive(draft)
    shutil.move(draft, dest)
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "target", choices=["debian", "windows", "all"], default="all", nargs="?"
    )
    DIST.mkdir(exist_ok=True)
    target = parser.parse_args().target
    for build in (debian, windows):
        if target in ("all", build.__name__):
            with tempfile.TemporaryDirectory() as tmp:
                result = build(Path(tmp))
                digest = hashlib.sha256(result.read_bytes()).hexdigest()
                result.with_name(result.name + ".sha256").write_text(
                    f"{digest}  {result.name}\n"
                )
                print(result)
