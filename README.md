# Musicdup

Find albums with several versions of the same tracks in a local music library, whether the versions share a folder or sit in separate ones. Scanning reads tags and stores an index. Moving albums and copying missing tracks require separate actions. There is no permanent delete command.

## Debian 13

Download the architecture-independent Debian package. From its download directory, install it with apt to pull in Python and library dependencies. Run Musicdup as the user who owns your music files.

```sh
sudo apt install ./musicdup_0.1.0-2_all.deb
musicdup "/media/Music/Library"
```

Apt installs FFmpeg, Chromaprint and Tk alongside the Python dependencies. On a graphical desktop, `musicdup --choose` prompts for a folder and opens your browser. Remove the app with `sudo apt remove musicdup`.

## Windows x64

Extract **musicdup-0.1.0-windows-x64.zip** to a short path outside your music library. Open **Musicdup.cmd**, select a folder below the drive root, and leave the console open while using the browser. Python and the application dependencies are bundled. This is an unsigned portable build. Remove it by deleting the extracted application folder after shutdown.

To run from PowerShell with an explicit folder or custom port, use the following command from the extracted Musicdup folder.

```powershell
.\Musicdup.cmd "D:\Music Library" --port 8765
```

FFmpeg and Chromaprint are included. Both audio checks work without installing tools or editing PATH. The application uses the executables in `runtime\Lib\site-packages\musicdup\tools`. Keep the whole extracted directory together. License notices are in the adjacent `licenses` folder.

On either platform, open [the local interface](http://127.0.0.1:8765) if it does not open automatically. Select **Scan library**. Wait for any file operations to finish before pressing Ctrl+C in the console. Closing a browser tab leaves the server running. Removing or upgrading the app preserves the separate state and quarantine directories.

## Run from source

Use Python 3.11 or newer and uv. From this checkout, replace the example path with the directory containing your album or artist folders.

```sh
uv sync --locked
uv run python -m musicdup "/Volumes/Music/Library" --workers 4
```

Open [Musicdup](http://127.0.0.1:8765) and select **Scan library**. Use **Scan library** again after changing files. File size and modification time determine which tracks need new metadata. A scan also removes missing folders from the index. The app listens on loopback by default and has no login. Run one instance per library and avoid editing files during operations.

To reach the app from another machine, pass `--host` with an address to listen on, for example `--host 192.168.1.20`. Browsers can then use that address. To listen on all interfaces, use `--host 0.0.0.0` and name every hostname or address browsers will use with a repeated `--allow-host`, for example `--allow-host 192.168.1.20 --allow-host nas.local`. Requests with any other `Host` header are rejected to block DNS rebinding. `--allow-host '*'` turns that check off. Anyone who can reach the port can move albums and copy tracks, so only bind to trusted networks or put an authenticating proxy in front.

By default, a library named `Library` has a sibling directory named `.Library.musicdup` for SQLite and quarantine. A library at the root of a drive or network share, such as `Z:\` or `\\server\music`, keeps that directory inside it as `.musicdup`, and scans skip it. Use `--state /path/to/state` to set another writable directory **on the same filesystem**, either outside the library or directly inside it. Keep this directory with the library for restores. Use `--port` to change the local port.

For optional audio checks, put FFmpeg and Chromaprint's `fpcalc` on PATH before starting the server. On macOS with Homebrew, use `brew install ffmpeg chromaprint`.

## Library layout

Album folders must sit below the library root. A folder can hold one album copy or several versions mixed together. Numbered subfolders such as `CD1`, `Disc 2`, `12 Vinyl 01` and `Digital Media 02` are treated as discs of the parent album. Files directly in the library root are skipped. Matches across different album titles are outside the current scope.

The scanner uses Mutagen, with tag mappings for common ID3, Vorbis and MP4 fields. It skips tracks without a usable artist, album and title. Tag support varies by format. An unreadable file is counted as an error. A folder with inconsistent album-level tags, repeated track numbers or missing track numbers can only match as **Versions**.

## Review

- **Versions** groups hold different releases or encodings of the same album. Tracks pair by title and performer with durations within ten seconds. Case, punctuation, featured-artist notes, track numbers, years and release IDs can differ. Separate folders must share at least two songs and 60% of the smaller copy. Folder names that mark a live, remix, mono, stereo or compilation copy keep it apart from others.
- Versions sharing a folder are separated by release ID, then codec, release details and resolution. If none of those tell them apart, the best file of each song forms the suggested copy.
- **High**, **Review** and **Incomplete** groups hold copies of one release in separate folders, under the stricter rules below. An album with both kinds appears as two groups.
- Artist and album comparisons ignore case and repeated spaces. Edition text stays in the title. Conflicting release IDs, years, labels, catalogue numbers, disc totals, declared track totals, edition tags and selected directory cues separate releases. Missing information can hide differences between releases.
- Shared positions must have matching titles, compatible performers and durations within three seconds. The aggregate duration difference across shared tracks must be within one second per track, with a five-second minimum tolerance.
- **Incomplete** includes gaps and strict subsets covering at least two tracks and 60% of the larger copy. **High** requires a common MusicBrainz release ID, matching positions, no detected gaps and no known errors. Other groups require **Review**. Undeclared missing final tracks can go undetected.
- For **Versions**, the suggestion puts sound quality first: fewest errors, fully lossless, then resolution (lossless) or bitrate in steps of about 32 kbps (lossy). Gaps, track count and the remaining measures below break ties. A FLAC copy with fewer songs therefore beats a longer MP3 copy, whose extra songs stay in place.
- For other groups, the suggestion compares copies in this order, and the first difference decides: no gaps, readable track count, fewest errors, fully lossless, average resolution (lossless) or bitrate (lossy), fewest mixed formats, tag count, artwork pixel count and extras. Each other copy shows why it ranked lower. Codec metadata cannot establish whether lossless audio came from a lossy source.
- **Verify with FFmpeg** decodes each track in the group. **Compare fingerprints** runs only on request for ambiguous groups. It displays raw bit agreement against the first copy at corresponding positions. Timing offsets can lower agreement. This score never authorizes a move.
- **Ignore group** and **Mark distinct releases** save different decisions and hide that group. Changed files or membership can bring it back. **Reset decisions** clears both kinds across the library.

## File operations and recovery

**Quick cleanup** keeps the suggested copy in every undecided group, including groups hidden by the filter, and quarantines the duplicates. Before moving anything it writes a CSV log to `logs/` in the state directory with each file, the reason and the file kept in its place. Afterward the log records the result of each move. If the log cannot be written, nothing moves. A track moves only when the kept copy has the same song. It repeats until nothing more matches, so songs left from one copy can still pair with another. If the matched files in another copy still sound clearly better than the suggested ones, as can happen with mixed formats, that copy stays in place for review. Suggested copies with known errors and folders changed since the last scan are also skipped. Download logs from the **Quarantine** window.

For **Versions**, **Quarantine others** moves only tracks whose song is in the kept version. Other tracks stay in place and are marked before you confirm. A separate folder moves whole when all its tracks are replaced. Any version without known errors can be kept, including a shorter one. Merging is unavailable.

For other groups, **Quarantine others** moves entire rejected folders including artwork and extras to `quarantine/<operation-id>/<original-relative-path>` within the state directory. Review the paths first. The selected copy must have the largest track count and no known errors. The app checks file sizes and timestamps again and blocks moves of folders containing links, unrecognized files or unrelated subdirectories.

**Quarantine exact copies** processes all visible and filtered-out undecided groups in the index. Only high-confidence groups already verified with FFmpeg qualify. Every relative filename and SHA-256 file digest must match the suggested copy, including extras. The estimate shown before review sums logical sizes of all candidate folders except suggestions. Hard links, filesystem compression and changed choices affect actual savings. Quarantine itself frees no space.

Use **Quarantine → Restore** to return an unchanged folder, or the tracks moved out of one, to the original location. Occupied destinations block restoration. Moves are recorded individually before rename. If interrupted, check quarantine and rescan. A batch can finish partially. Even without the database, the directory beneath each operation ID retains the original relative path.

**Merge missing tracks** copies missing disc and track positions to the selected folder using source filenames. This can mix formats. Existing files are never overwritten. Originals remain in place. The merge has no automatic undo. Rescan after an interrupted copy. Keep an independent backup.

## Development

```sh
uv run python -m pytest -q
uv run ruff check musicdup tests
```

Tests create temporary tagged audio. Encoding and decode tests require FFmpeg. Fingerprint tests use a stand-in for fpcalc. Large-library performance has not been benchmarked.

## Build packages

With Python 3.11+ and a recent uv, run `python3 packaging/build.py` to create both packages and SHA-256 sidecars in `dist/`. Pass `debian` or `windows` to build just one. The Debian builder needs only the Python standard library. Windows builds download standalone CPython and hash-checked Windows wheels from the lockfile. The builder also downloads and verifies pinned x64 FFmpeg and fpcalc archives using SHA-256. Set `MUSICDUP_RUNTIME_CACHE` to a directory to reuse the runtime and audio downloads between builds.

The GitHub Actions workflow builds both archives, installs the Debian package in a Debian 13 container, and launches the extracted Windows package on a Windows runner. Each smoke test checks the web interface, library path, SQLite initialization, decoding and fingerprint comparison in a temporary directory.
