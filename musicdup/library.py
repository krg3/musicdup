import csv
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .catalog import (
    AUDIO,
    DISC,
    EXTRA,
    better,
    counterparts,
    groups,
    pixels,
    read,
    songs,
    suffix,
    versions,
    why,
)


# Windows folders at a drive root that are not music and often deny access
SYSTEM = {"$recycle.bin", "system volume information"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def manifest(path):
    result = {}
    safe = True

    def visit(directory):
        nonlocal safe
        for f in directory.iterdir():
            if f.is_symlink():
                safe = False
            elif f.is_dir() and directory == path and DISC.fullmatch(f.name):
                visit(f)
            elif f.is_file():
                st = f.stat()
                result[str(f.relative_to(path))] = dict(
                    size=st.st_size, time=st.st_mtime_ns
                )
                if suffix(f) not in AUDIO | EXTRA and f.name != ".DS_Store":
                    safe = False
            else:
                safe = False

    visit(path)
    return result, safe


def stamp(files):
    return {name: dict(size=f["size"], time=f["time"]) for name, f in files.items()}


def own(a, files):
    """Limit a folder's files to those belonging to this copy."""
    return files if a["files"] is None else {n: files[n] for n in a["files"]}


def inspect_file(folder, name, meta):
    if suffix(name) in AUDIO:
        t = read(folder / name)
        if "error" not in t and (m := DISC.fullmatch(Path(name).parent.name)):
            t["disc"] = int(m[1])
        meta["track"] = t
    elif suffix(name) in {"jpg", "jpeg", "png", "webp"}:
        meta["art"] = pixels(folder / name)
    return meta


def audio_tool(name):
    bundled = Path(__file__).with_name("tools") / f"{name}.exe"
    if bundled.is_file():
        return str(bundled.resolve())
    return shutil.which(name)


def fingerprint(path):
    out = subprocess.check_output(
        [audio_tool("fpcalc"), "-raw", "-json", str(path)],
        timeout=180,
        stderr=subprocess.DEVNULL,
    )
    values = json.loads(out)["fingerprint"]
    require(values, "Empty fingerprint")
    return values


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").digest()


class Library:
    def __init__(self, root, state, workers):
        self.root = Path(root).resolve(strict=True)
        self.state = Path(state).resolve()
        require(
            self.root.is_dir()
            and not self.root.is_relative_to(self.state)
            and (
                not self.state.is_relative_to(self.root)
                or self.state.parent == self.root
            ),
            "Choose a state directory outside the library or directly inside it",
        )
        self.state.mkdir(parents=True, exist_ok=True)
        self.q = self.state / "quarantine"
        self.log_dir = self.state / "logs"
        self.report = None
        self.workers = workers
        self.db = sqlite3.connect(self.state / "index.sqlite", check_same_thread=False)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS config(root TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS albums(path TEXT PRIMARY KEY,data TEXT);
        CREATE TABLE IF NOT EXISTS decisions(id TEXT PRIMARY KEY,decision TEXT);
        CREATE TABLE IF NOT EXISTS moves(id TEXT PRIMARY KEY,path TEXT,files TEXT);
        CREATE TABLE IF NOT EXISTS partial(id TEXT PRIMARY KEY);
        """)
        with self.db:
            self.db.execute(
                "INSERT INTO config SELECT ? WHERE NOT EXISTS(SELECT 1 FROM config)",
                (str(self.root),),
            )
        require(
            self.db.execute("SELECT root FROM config").fetchone()[0] == str(self.root),
            "State directory belongs to another library",
        )
        self.progress = ""
        self.cache = {}
        self.dirty = {p for (p,) in self.db.execute("SELECT path FROM albums")}
        self.refresh()

    def get(self, path):
        row = self.db.execute(
            "SELECT data FROM albums WHERE path=?", (path,)
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def save(self, path, files):
        self.dirty.add(path)
        self.db.execute(
            "INSERT OR REPLACE INTO albums VALUES(?,?)",
            (path, json.dumps(files, sort_keys=True)),
        )

    def refresh(self):
        decisions = dict(self.db.execute("SELECT * FROM decisions"))

        # Only decode changed SQLite rows. Keep per-track tags and artwork off the hot path.
        for path in self.dirty:
            files = self.get(path)
            if not files:
                self.cache.pop(path, None)
                continue
            copies = versions(path, files)
            for a in copies:
                a["version"] = hashlib.sha256(
                    json.dumps(stamp(own(a, files)), sort_keys=True).encode()
                ).hexdigest()
            self.cache[path] = (
                copies,
                sum("track" in f for f in files.values()),
                sum("error" in f.get("track", {}) for f in files.values()),
            )
        self.dirty.clear()
        self.stats = dict(
            tracks=sum(v[1] for v in self.cache.values()),
            unreadable=sum(v[2] for v in self.cache.values()),
            folders=len(self.cache),
            excluded=sum(not v[0] for v in self.cache.values()),
        )
        albums = (a for p in sorted(self.cache) for a in self.cache[p][0])
        self.results = {}
        for copies, confidence in groups(albums):
            key = hashlib.sha256(
                json.dumps(
                    [
                        (a["path"], a["version"], *([a["files"]] if a["files"] else []))
                        for a in copies
                    ]
                ).encode()
            ).hexdigest()
            if key in decisions:
                continue
            savings = sum(a["size"] for a in copies[1:])
            if confidence == "Versions":
                savings = 0
                for a in copies[1:]:
                    files = self.get(a["path"])
                    names = self.replaced(a, copies[0]["songs"], files)
                    savings += (
                        a["size"]
                        if names is None
                        else sum(files[n]["size"] for n in names)
                    )
            best = copies[0]
            copies = [a.copy() for a in copies]
            for a in copies[1:]:
                a["why"] = why(best, a, confidence == "Versions")
            for a in copies:
                for field in ("rank", "positions", "version", "songs", "strict"):
                    del a[field]
            first = copies[0]
            self.results[key] = dict(
                id=key,
                artist=first["artist"],
                album=first["album"],
                confidence=confidence,
                savings=savings,
                copies=copies,
            )
        self.history = [
            dict(id=i, path=p, files=len(json.loads(files)) if part else 0)
            for i, p, files, part in self.db.execute(
                "SELECT m.id,path,files,p.id FROM moves m "
                "LEFT JOIN partial p ON p.id=m.id ORDER BY m.rowid DESC"
            )
            if (self.q / i / p).exists()
        ]
        self.hidden = len(decisions)
        self.logs = sorted((p.name for p in self.log_dir.glob("*.csv")), reverse=True)

    def scan(self):
        remaining = {p for (p,) in self.db.execute("SELECT path FROM albums")}
        count = 0

        def fail(exc):
            raise exc

        with ThreadPoolExecutor(self.workers) as pool, self.db:
            for base, dirs, names in os.walk(self.root, onerror=fail):
                folder = Path(base)
                if folder == self.root:
                    dirs[:] = [
                        d
                        for d in dirs
                        if folder / d != self.state and d.lower() not in SYSTEM
                    ]
                    continue
                discs = [d for d in dirs if DISC.fullmatch(d)]
                dirs[:] = [d for d in dirs if d not in discs]
                if not discs and not any(suffix(n) in AUDIO for n in names):
                    continue
                path = str(folder.relative_to(self.root))
                files, _ = manifest(folder)
                if not any(suffix(n) in AUDIO for n in files):
                    continue
                remaining.discard(path)
                old = self.get(path)
                before = stamp(old)
                if files != before:
                    tasks = {
                        n: pool.submit(inspect_file, folder, n, f)
                        for n, f in files.items()
                        if before.get(n) != f
                    }
                    self.save(
                        path,
                        {n: tasks[n].result() if n in tasks else old[n] for n in files},
                    )
                count += 1
                self.progress = f"Scanned {count:,} folders"
                if count % 250 == 0:
                    self.db.commit()
            self.dirty.update(remaining)
            self.db.executemany(
                "DELETE FROM albums WHERE path=?", [(p,) for p in remaining]
            )

    def checked(self, a, moving=False):
        path = a["path"]
        folder = self.root / path
        require(folder.resolve() == folder, "Symlink in album path")
        files = self.get(path)
        actual, safe = manifest(folder)
        require(files and actual == stamp(files), f"{path} changed. Scan again.")
        require(
            safe or not moving,
            f"{path} contains other directories, links or unknown files",
        )
        return files

    def replaced(self, a, kept, files):
        """Files whose song is in the kept copy, or None for the whole folder."""
        names = sorted(counterparts(songs(own(a, files)), kept))
        audio = sum("track" in f for f in files.values())
        return None if a["files"] is None and len(names) == audio else names

    def detail(self, key):
        g = self.results[key]
        extra = {}
        if g["confidence"] == "Versions":
            found = [songs(own(a, self.get(a["path"]))) for a in g["copies"]]
            # replaceable[keep][copy] lists the files that keeping one copy replaces
            extra["replaceable"] = [
                [sorted(counterparts(other, keep)) for other in found]
                for keep in found
            ]
        return {
            **g,
            **extra,
            "copies": [
                {
                    **a,
                    "tracks": sorted(
                        [
                            dict(f["track"], file=n)
                            for n, f in own(a, self.get(a["path"])).items()
                            if "track" in f
                        ],
                        key=lambda t: (t.get("disc", 0), t.get("n", 0)),
                    ),
                }
                for a in g["copies"]
            ],
        }

    def analyze(self, key, action):
        g = self.results[key]
        tool = audio_tool("ffmpeg" if action == "verify" else "fpcalc")
        require(tool, "Executable missing")
        require(
            action == "verify" or g["confidence"] != "High",
            "Fingerprinting is for ambiguous matches",
        )
        reference = {}
        for idx, a in enumerate(g["copies"]):
            files = self.checked(a)
            mine = own(a, files)
            pairs = {}
            if action == "fingerprint" and g["confidence"] == "Versions":
                if not idx:
                    first = songs(mine)
                else:
                    pairs = counterparts(songs(mine), first)
            for n, f in mine.items():
                t = f.get("track")
                if not t or "error" in t:
                    continue
                path = self.root / a["path"] / n
                self.progress = f"Checking {n}"
                if action == "verify":
                    t["verified"] = (
                        subprocess.run(
                            [
                                tool,
                                "-nostdin",
                                "-v",
                                "error",
                                "-xerror",
                                "-i",
                                str(path),
                                "-map",
                                "0:a:0",
                                "-f",
                                "null",
                                "-",
                            ],
                            check=False,
                            timeout=1800,
                            stderr=subprocess.DEVNULL,
                        ).returncode
                        == 0
                    )
                else:
                    k = t["disc"], t["n"]
                    if g["confidence"] == "Versions":
                        k = pairs.get(n) if idx else n
                    if not idx:
                        reference[k] = fingerprint(path)
                    elif k in reference:
                        x, y = reference[k], fingerprint(path)
                        t["similarity"] = round(
                            100
                            * (
                                1
                                - sum((i ^ j).bit_count() for i, j in zip(x, y))
                                / (32 * min(len(x), len(y)))
                            ),
                            1,
                        )
            self.checked(a)
            self.save(a["path"], files)

    def move(self, a):
        files = self.checked(a, True)
        path = a["path"]
        uid = uuid.uuid4().hex
        target = self.q / uid / path
        require(target.resolve() == target, "Unsafe quarantine path")
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.db:
            self.db.execute(
                "INSERT INTO moves VALUES(?,?,?)", (uid, path, json.dumps(files))
            )
        self.dirty.add(path)
        (self.root / path).rename(target)
        with self.db:
            self.db.execute("DELETE FROM albums WHERE path=?", (path,))

    def move_files(self, a, names):
        files = self.checked(a)
        path = a["path"]
        uid = uuid.uuid4().hex
        target = self.q / uid / path
        require(target.resolve() == target, "Unsafe quarantine path")
        with self.db:
            self.db.execute(
                "INSERT INTO moves VALUES(?,?,?)",
                (uid, path, json.dumps({n: files[n] for n in names})),
            )
            self.db.execute("INSERT INTO partial VALUES(?)", (uid,))
        try:
            for n in names:
                (target / n).parent.mkdir(parents=True, exist_ok=True)
                (self.root / path / n).rename(target / n)
                del files[n]
        finally:
            with self.db:
                self.save(path, files)

    def restore_files(self, uid, path, data):
        dest = self.root / path
        source = self.q / uid / path
        found, safe = manifest(source)
        # An interrupted move leaves some of the recorded files in the library.
        require(
            safe and found and all(stamp(data).get(n) == f for n, f in found.items()),
            "Quarantined files changed",
        )
        require(
            source.resolve() == source
            and all(
                (dest / n).resolve() == dest / n and not (dest / n).exists()
                for n in found
            ),
            "Restore path occupied or unsafe",
        )
        files = self.get(path)
        try:
            for n in found:
                (dest / n).parent.mkdir(parents=True, exist_ok=True)
                (source / n).rename(dest / n)
                files[n] = data[n]
        finally:
            with self.db:
                self.save(path, files)
        self.db.execute("DELETE FROM moves WHERE id=?", (uid,))
        self.db.execute("DELETE FROM partial WHERE id=?", (uid,))

    def restore(self, uid):
        path, data = self.db.execute(
            "SELECT path,files FROM moves WHERE id=?", (uid,)
        ).fetchone()
        if self.db.execute("SELECT 1 FROM partial WHERE id=?", (uid,)).fetchone():
            return self.restore_files(uid, path, json.loads(data))
        dest = self.root / path
        source = self.q / uid / path
        require(
            dest.resolve() == dest and source.resolve() == source and not dest.exists(),
            "Restore path occupied or unsafe",
        )
        require(
            manifest(source) == (stamp(json.loads(data)), True),
            "Quarantined files changed",
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        source.rename(dest)
        self.save(path, json.loads(data))
        self.db.execute("DELETE FROM moves WHERE id=?", (uid,))

    def plan(self):
        """Decide what quick cleanup moves, without touching any file."""
        steps, rows = [], []

        def row(g, a, name, result, reason, size="", kept=""):
            rows.append(
                dict(
                    result=result,
                    file=str(Path(a["path"]) / name),
                    size_bytes=size,
                    reason=reason,
                    kept_file=kept,
                    artist=g["artist"],
                    album=g["album"],
                    match=g["confidence"],
                )
            )
            return rows[-1]

        for g in self.results.values():
            keep, *others = g["copies"]
            for a in others:
                self.progress = f"Planning cleanup of {a['path']}"
                try:
                    require(not keep["bad"], "The suggested copy has known errors")
                    kept = own(keep, self.checked(keep))
                    files = self.checked(a)
                except (OSError, ValueError) as exc:
                    row(g, a, "", "left in place", str(exc))
                    continue
                mine = own(a, files)
                pairs = counterparts(songs(mine), songs(kept))
                if better(mine, kept, pairs):
                    row(
                        g,
                        a,
                        "",
                        "left in place",
                        f"Better quality than the suggested copy in {keep['path']}, "
                        f"but ranked below it because {a['why']}. Review by hand.",
                    )
                    continue
                whole = (
                    a["files"] is None
                    and len(pairs) == sum("track" in f for f in files.values())
                    and manifest(self.root / a["path"])[1]
                )
                planned = []
                for n, f in sorted(mine.items()):
                    if n in pairs:
                        reason = (
                            "Same song as the kept file. This copy ranked below the "
                            f"one in {keep['path']} because {a['why']}."
                        )
                        kept_file = str(Path(keep["path"]) / pairs[n])
                        planned.append(
                            row(g, a, n, "planned", reason, f["size"], kept_file)
                        )
                    elif whole:
                        reason = "Moves with its folder. Every track in it is replaced."
                        planned.append(row(g, a, n, "planned", reason, f["size"]))
                    elif "track" in f:
                        reason = "No matching song in the kept copy"
                        row(g, a, n, "left in place", reason, f["size"])
                if pairs:
                    steps.append((keep, a, pairs, whole, planned))
        return steps, rows

    def write_log(self, path, rows):
        # A kept file can itself lose to another version. Name the final survivor.
        final = {
            r["file"]: r["kept_file"]
            for r in rows
            if r["kept_file"] and not r["result"].startswith("failed")
        }
        for r in rows:
            while r["kept_file"] in final:
                r["kept_file"] = final[r["kept_file"]]
        self.log_dir.mkdir(exist_ok=True)
        draft = path.with_suffix(".tmp")
        # The byte order mark lets spreadsheets recognize UTF-8.
        with draft.open(
            "w", encoding="utf-8-sig", errors="backslashreplace", newline=""
        ) as f:
            out = csv.DictWriter(f, rows[0])
            out.writeheader()
            out.writerows(rows)
            f.flush()
            os.fsync(f.fileno())
        draft.replace(path)

    def cleanup(self):
        steps, rows = self.plan()
        if not rows:
            self.report = dict(moved=0, size=0, failed=0, review=0, unique=0, log="")
            return
        name = f"cleanup-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}.csv"
        log = self.log_dir / name
        done = []
        while True:
            self.write_log(log, done + rows)
            self.run_steps(steps, log, done + rows)
            # Songs left behind can still match another copy, so look again.
            if not steps or any(r["result"].startswith("failed") for r in rows):
                break
            done += rows
            self.refresh()
            steps, rows = self.plan()
            # Newer entries replace what earlier passes said about the same file.
            newer = {r["file"] for r in rows}
            done = [
                r
                for r in done
                if r["result"] == "quarantined" or r["file"] not in newer
            ]
        rows = done + rows
        moved = [r for r in rows if r["result"] == "quarantined"]
        left = [r for r in rows if r["result"] == "left in place"]
        self.report = dict(
            moved=len(moved),
            size=sum(r["size_bytes"] for r in moved),
            failed=sum(r["result"].startswith("failed") for r in rows),
            review=sum(r["size_bytes"] == "" for r in left),
            unique=sum(r["size_bytes"] != "" for r in left),
            log=name,
        )

    def run_steps(self, steps, log, rows):
        try:
            for keep, a, pairs, whole, planned in steps:
                self.progress = f"Quarantining {a['path']}"
                problem = "File is still in the library"
                try:
                    self.checked(keep)
                    require(
                        all(
                            (self.root / keep["path"] / n).is_file()
                            for n in pairs.values()
                        ),
                        "A kept file is missing",
                    )
                    if whole:
                        self.move(a)
                    else:
                        self.move_files(a, sorted(pairs))
                except (OSError, ValueError) as exc:
                    problem = str(exc)
                for r in planned:
                    r["result"] = (
                        f"failed: {problem}"
                        if (self.root / r["file"]).exists()
                        else "quarantined"
                    )
        finally:
            self.write_log(log, rows)

    def act(self, key, action, index=0):
        self.report = None
        with self.db:
            if action == "cleanup":
                return self.cleanup()
            if action == "restore":
                return self.restore(key)
            if action == "reset":
                return self.db.execute("DELETE FROM decisions")
            if action == "scan":
                return self.scan()
            if action == "auto":
                for g in list(self.results.values()):
                    if g["confidence"] != "High" or not all(
                        a["verified"] for a in g["copies"]
                    ):
                        continue

                    def hashes(a):
                        return {
                            n: digest(self.root / a["path"] / n)
                            for n in self.checked(a, True)
                        }

                    kept, *others = g["copies"]
                    baseline = hashes(kept)
                    for a in others:
                        if hashes(a) == baseline:
                            self.checked(kept)
                            self.move(a)
                return
            g = self.results[key]
            if action in ("ignore", "distinct"):
                return self.db.execute(
                    "INSERT INTO decisions VALUES(?,?)", (key, action)
                )
            if action in ("verify", "fingerprint"):
                return self.analyze(key, action)
            copies = g["copies"]
            keep = copies[index]
            others = [a for a in copies if a != keep]
            files = self.checked(keep)
            if g["confidence"] == "Versions":
                require(action == "quarantine", "Versions cannot be merged")
                require(not keep["bad"], "Keep a copy without known errors")
                kept = songs(own(keep, files))
                plan = [
                    (a, self.replaced(a, kept, self.checked(a))) for a in others
                ]
                for a, names in plan:
                    self.checked(a, names is None)
                for a, names in plan:
                    self.checked(keep)
                    if names is None:
                        self.move(a)
                    elif names:
                        self.move_files(a, names)
                return
            sources = [self.checked(a, action == "quarantine") for a in others]
            if action == "quarantine":
                require(
                    not keep["bad"]
                    and keep["count"] == max(a["count"] for a in copies),
                    "Keep a full-length copy without known errors",
                )
                for a in others:
                    self.checked(keep)
                    self.move(a)
            elif action == "merge":
                require(
                    not any(a["bad"] for a in copies),
                    "Resolve track errors before merging",
                )

                def positions(data):
                    return {
                        (f["track"]["disc"], f["track"]["n"]): n
                        for n, f in data.items()
                        if "track" in f
                    }

                present = set(positions(files))
                dest = self.root / keep["path"]
                for a, source in zip(others, sources):
                    for k, n in positions(source).items():
                        if k in present:
                            continue
                        target = dest / n
                        require(target.resolve() == target, "Unsafe merge path")
                        target.parent.mkdir(exist_ok=True)
                        with (
                            (self.root / a["path"] / n).open("rb") as src,
                            target.open("xb") as out,
                        ):
                            shutil.copyfileobj(src, out)
                        present.add(k)
                        files[n] = source[n] | {"time": target.stat().st_mtime_ns}
                        self.save(keep["path"], files)
            else:
                raise ValueError("Unknown action")
