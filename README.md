# audio_pull

Bulk YouTube audio downloader. Downloads audio from one or many YouTube URLs, names each file after the video title, and saves everything to a local `downloads/` folder. Supports playlists, concurrent downloads, and built-in duplicate detection.

Includes a `--ringtone` mode that exports iPhone-ready `.m4r` clips.

---

## Requirements

| Dependency | Purpose |
|---|---|
| Python 3.10+ | Runtime |
| `yt-dlp` | YouTube extraction engine |
| `tqdm` | Progress bars |
| **ffmpeg** (system binary) | Audio conversion & ringtone export |
| **Deno or Node.js** (system binary) | Solves YouTube's JavaScript challenges — without it most downloads fail with HTTP 403 / "not a bot" |

### Install ffmpeg

- **Windows:** Download from [ffmpeg.org](https://ffmpeg.org/download.html) and add to PATH, or via `winget install ffmpeg`
- **macOS:** `brew install ffmpeg`
- **Linux:** `sudo apt install ffmpeg` / `sudo dnf install ffmpeg`

### Install a JavaScript runtime

YouTube makes downloaders solve a JavaScript challenge. yt-dlp does this with the `yt-dlp-ejs`
package (installed by `requirements.txt`) plus a JavaScript runtime. audio_pull uses whichever of
**Deno**, **Node.js** or **Bun** is on your PATH, and warns at startup if none is found.

- **Windows:** `winget install DenoLand.Deno` (or Node.js from [nodejs.org](https://nodejs.org))
- **macOS:** `brew install deno`
- **Linux:** see [deno.com](https://deno.com)

---

## Setup

```bash
# 1. Clone / navigate to the project
cd audio_pull

# 2. (Optional but recommended) create a virtual environment
python -m venv .venv
source .venv/bin/activate        # macOS / Linux
.venv\Scripts\activate           # Windows

# 3. Install Python dependencies
pip install -r requirements.txt
```

---

## Usage

### Download a single video

```bash
python audio_pull.py https://youtu.be/dQw4w9WgXcQ
```

### Download multiple videos at once

```bash
python audio_pull.py https://youtu.be/XXX https://youtu.be/YYY https://youtu.be/ZZZ
```

### Download from a text file

Create a `urls.txt` file with one URL per line:

```
# My playlist
https://youtu.be/XXX
https://youtu.be/YYY

# Lines starting with # are ignored
https://youtu.be/ZZZ
```

```bash
python audio_pull.py --file urls.txt
```

### Download a full YouTube playlist

```bash
python audio_pull.py "https://www.youtube.com/playlist?list=PLXXXXXXXXXX"
```

The playlist is read first (titles only, a few seconds even for 1000+ tracks), then every track is
spread across the workers. You get live progress the whole time:

```
Overall                               :  23%|██▎       | 42/182 [03:10<10:35, ok=41, failed=1]
Song One (Official Video)             :  61%|██████    | 2.30M/3.76M [00:02<00:01, 1.1MB/s]
converting: Song Two                  : 100%|██████████| 3.44M/3.44M [00:03<00:00, 990kB/s]
Song Three                            :  12%|█▏        | 410k/3.50M [00:00<00:04, 700kB/s]
idle                                  : 0.00B [00:00, ?B/s]
  ✓  Song Zero
  ✗  https://www.youtube.com/watch?v=... — Video unavailable
```

- One failed track doesn't stop the rest. Temporary errors (YouTube's bot check, HTTP 403/429, network
  hiccups) are retried automatically after 20s and 60s, and all workers pause briefly so YouTube calms down.
- Videos that are gone for good (removed, private, account terminated, blocked) are shown with `–`,
  remembered in `downloads/.yt_unavailable` and skipped on later runs. Delete that file to check them again.
- Anything that still failed is saved to `downloads/failed_urls.txt`. Usually just rerunning the same
  command later is enough; to retry only those, use `python audio_pull.py --file downloads/failed_urls.txt`.
- Tracks already in `.yt_archive` are skipped before the run starts, so re-running a big playlist only
  fetches the new ones.
- Press **Ctrl+C** to stop cleanly. Finished tracks are kept, and the next run picks up where you left off.
- Channel URLs (`https://www.youtube.com/@name/videos`) work the same way.

### Choose audio format

```bash
# MP3 (maximum compatibility)
python audio_pull.py --format mp3 https://youtu.be/XXX

# Opus (best quality at low bitrates)
python audio_pull.py --format opus https://youtu.be/XXX

# M4A (default - YouTube's native codec, no re-encoding loss)
python audio_pull.py --format m4a https://youtu.be/XXX
```

### Speed up with more parallel workers

```bash
python audio_pull.py --workers 8 "https://www.youtube.com/playlist?list=PLXXXXXXXXXX"
```

The default is 4. Around 4–8 is the sweet spot: much higher and YouTube may start throttling or
asking for a bot check.

---

## iPhone Ringtone Mode

The `--ringtone` flag downloads the audio **and** exports a trimmed `.m4r` file to `downloads/ringtones/`. The `.m4r` format is what iOS uses for ringtones - it's just AAC audio in an MP4 container.

### Export a ringtone (first 30 seconds)

```bash
python audio_pull.py --ringtone https://youtu.be/XXX
```

### Choose which part of the song to use

Use `--start` (timestamp) and `--duration` (seconds) to clip the best part - usually the chorus or hook:

```bash
# Start at 1 minute, use 30 seconds
python audio_pull.py --ringtone --start 00:01:00 --duration 30 https://youtu.be/XXX

# Start at 45 seconds, use 25 seconds  
python audio_pull.py --ringtone --start 00:00:45 --duration 25 https://youtu.be/XXX
```

> **Limits:** iPhone ringtones max out at **40 seconds**. Alert tones and alarm tones max out at **30 seconds**.

### Export 3 ringtones per track - intro, mid, outro

Use `--ringtone-all` to automatically generate three clips from each track:

| Clip | Starts at | Label in filename |
|---|---|---|
| Intro | 0:00 | `[intro]` |
| Mid | 0:45 | `[mid]` |
| Outro | 1:30 | `[outro]` |

The gap pattern is: **30s clip → skip 15s → 30s clip → skip 15s → 30s clip**.

```bash
python audio_pull.py --ringtone-all https://youtu.be/XXX
```

Output in `downloads/ringtones/`:
```
Song Title [intro].m4r
Song Title [mid].m4r
Song Title [outro].m4r
```

Also works with `--ringtone-only` for already-downloaded files:

```bash
python audio_pull.py --ringtone-only "Song Title.m4a" --ringtone-all
```

### Already downloaded a track and want to make it a ringtone?

Use `--ringtone-only` to convert any existing file in `downloads/` - no re-downloading:

```bash
# Filename only - the script looks in downloads/ automatically
python audio_pull.py --ringtone-only "Song Title.m4a"

# With a custom clip (start at 45 seconds, 30 seconds long)
python audio_pull.py --ringtone-only "Song Title.m4a" --start 00:00:45 --duration 30

# Or pass a full path to a file anywhere on your system
python audio_pull.py --ringtone-only "/path/to/any/audio.m4a" --start 00:01:00
```

The `.m4r` is saved to `downloads/ringtones/` as usual.

### Install the ringtone on your iPhone

**Easiest - AirDrop (iOS 14+):**

1. AirDrop the `.m4r` file from your Mac or PC to your iPhone
2. On iPhone, tap **Accept**
3. Go to **Settings → Sounds & Haptics → Ringtone**
4. Your new ringtone appears at the top of the list

**Via iTunes (Windows):**

1. Open iTunes and connect your iPhone via USB
2. Drag the `.m4r` file into the **Tones** section in the iTunes sidebar
3. Sync your iPhone

**Via Finder (Mac, macOS Catalina+):**

1. Double-click the `.m4r` file - it imports into the Music app automatically
2. Connect your iPhone and sync Tones

---

## All Options

```
usage: audio_pull [-h] [--file FILE] [--format {m4a,mp3,opus}] [--workers N]
                  [--cookies FILE] [--cookies-from-browser BROWSER]
                  [--no-metadata] [--ringtone]
                  [--ringtone-only FILE] [--ringtone-all] [--start HH:MM:SS]
                  [--duration SECONDS] [--verbose]
                  [URL ...]

positional arguments:
  URL                       One or more YouTube URLs (videos, playlists or channels)

options:
  -h, --help                Show this help message and exit
  --file FILE, -f FILE      Text file with one URL per line
  --format {m4a,mp3,opus}   Output audio format (default: m4a)
  --workers N, -w N         Parallel downloads (default: 4)
  --cookies FILE            cookies.txt exported from your browser, if YouTube asks you to
                            confirm you're not a bot
  --cookies-from-browser B  Use your browser's YouTube login instead, e.g. firefox
                            (Chrome/Edge on Windows usually can't be read: export cookies.txt)
  --no-metadata             Skip embedding metadata tags into audio files
  --ringtone                Export a single .m4r ringtone (uses --start and --duration)
  --ringtone-all            Export 3 ringtones per track: [intro], [mid], [outro]
  --ringtone-only FILE      Convert an already-downloaded file to .m4r (no re-download)
  --start HH:MM:SS          Ringtone clip start time (default: 00:00:00)
  --duration SECONDS        Ringtone clip length in seconds, max 40 (default: 30)
  --verbose, -v             Enable debug-level logging
```

Exit code is `0` when everything that's still on YouTube downloaded, `1` if any track failed,
`130` if you pressed Ctrl+C.

If two different videos have the same title, the second is saved as `Title (2).m4a` instead of
overwriting the first.

---

## Output

```
audio_pull/
├── audio_pull.py
├── requirements.txt
├── README.md
├── .gitignore
└── downloads/               ← gitignored
    ├── .yt_archive          ← tracks downloaded video IDs (prevents re-downloads)
    ├── .yt_unavailable      ← removed/private videos, skipped on reruns
    ├── failed_urls.txt      ← only if something failed; retry with --file
    ├── Song Title Here.m4a
    ├── Another Track.m4a
    └── ringtones/           ← only created when --ringtone is used
        ├── Song Title Here.m4r
        └── Another Track.m4r
```

The `.yt_archive` file means re-running the same URL list will skip already-downloaded videos automatically.

---

## Format Comparison

| Format | Quality | File Size | Compatibility | Notes |
|---|---|---|---|---|
| **M4A** (default) | Best | Medium | Excellent | YouTube's native codec - no re-encoding |
| **MP3** | Good | Medium | Universal | Requires transcoding; best for old devices |
| **Opus** | Excellent at low bitrates | Small | Modern apps | Best if file size matters |
