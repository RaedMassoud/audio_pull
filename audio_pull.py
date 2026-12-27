#!/usr/bin/env python3
"""
audio_pull — Bulk YouTube audio downloader with optional iPhone ringtone export.

Requires:
    pip install -r requirements.txt
    ffmpeg binary on PATH (https://ffmpeg.org/download.html)

Usage:
    python audio_pull.py URL [URL ...]
    python audio_pull.py --file urls.txt
    python audio_pull.py --ringtone --start 00:01:00 --duration 30 URL
"""

from __future__ import annotations

import argparse
import logging
import os
import queue
import shutil
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Optional

from tqdm import tqdm

from core import (
    RINGTONE_ALL_SEGMENTS,
    RINGTONE_MAX_SECONDS,
    audio_duration,
    Job,
    build_ydl_opts,
    classify_error,
    download_one,
    expand_urls,
    read_archive,
    remove_parts_dir,
    solver_problems,
    timestamp_to_seconds,
    to_ringtone,
)

# ──────────────────────────────────────────────────────────────
# Paths
# ──────────────────────────────────────────────────────────────

SCRIPT_DIR    = Path(__file__).parent
DOWNLOADS_DIR = SCRIPT_DIR / "downloads"
RINGTONES_DIR = DOWNLOADS_DIR / "ringtones"
ARCHIVE_FILE  = DOWNLOADS_DIR / ".yt_archive"  # tracks downloaded video IDs
FAILED_FILE   = DOWNLOADS_DIR / "failed_urls.txt"  # retry with --file
UNAVAILABLE_FILE = DOWNLOADS_DIR / ".yt_unavailable"  # removed/private videos, skipped on reruns

# Temporary errors (bot check, HTTP 403/429, network) are retried after these
# waits, and every worker pauses for COOLDOWN seconds so YouTube calms down.
RETRY_DELAYS = (20, 60)
COOLDOWN = 30

# ──────────────────────────────────────────────────────────────
# Logging
# ──────────────────────────────────────────────────────────────

logger = logging.getLogger("audio_pull")


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%H:%M:%S",
    )


# ──────────────────────────────────────────────────────────────
# Batch orchestration (CLI-specific — uses tqdm progress bars)
# ──────────────────────────────────────────────────────────────

TITLE_WIDTH = 38


def _fit(text: str, width: int = TITLE_WIDTH) -> str:
    """Pad/truncate a title so the worker bars line up."""
    text = " ".join(text.split())
    return text[: width - 1] + "…" if len(text) > width else text.ljust(width)


def _display_name(job: Job) -> str:
    return job.url if job.title == job.url else job.title


def run_downloads(
    jobs: list[Job],
    audio_format: str,
    workers: int,
    embed_metadata: bool,
    cookies_file: Optional[Path] = None,
    cookies_from_browser: Optional[str] = None,
) -> tuple[list[tuple[str, bool, str, Optional[Path]]], bool]:
    """Download all jobs concurrently with live progress.

    Shows one overall bar (tracks done / total) plus one bar per worker with
    the current track's bytes, speed and ETA. Temporary errors are retried
    with backoff (see RETRY_DELAYS). Returns (results, cancelled), where each
    result is (url, ok, title_or_error, path).
    Ctrl+C stops cleanly: in-flight downloads abort, queued ones are dropped.
    """
    ydl_opts = build_ydl_opts(DOWNLOADS_DIR, audio_format, embed_metadata, ARCHIVE_FILE,
                              cookies_file, cookies_from_browser)
    results: list[tuple[str, bool, str, Optional[Path]]] = []
    workers = max(1, min(workers, len(jobs)))

    cancel = threading.Event()
    lock = threading.Lock()  # guards all tqdm updates from worker threads
    pause = {"until": 0.0}   # shared cooldown after YouTube pushes back
    free_slots: queue.SimpleQueue[int] = queue.SimpleQueue()
    for i in range(workers):
        free_slots.put(i)

    overall = tqdm(total=len(jobs), desc=_fit("Overall"), unit="track",
                   position=0, dynamic_ncols=True)
    slot_bars = [
        tqdm(total=None, desc=_fit("idle"), unit="B", unit_scale=True, unit_divisor=1024,
             position=i + 1, leave=False, dynamic_ncols=True)
        for i in range(workers)
    ]

    def wait_on_bar(bar, until: float, label: str) -> None:
        """Sleep until `until`, counting down on the worker's bar; Ctrl+C aborts."""
        while not cancel.is_set():
            left = until - time.time()
            if left <= 0:
                return
            with lock:
                bar.set_description_str(_fit(f"{label} {left:.0f}s"))
            cancel.wait(min(1.0, left))

    def task(job: Job) -> tuple[str, bool, str, Optional[Path]]:
        if cancel.is_set():
            return job.url, False, "cancelled", None
        slot = free_slots.get()
        bar = slot_bars[slot]
        title = {"v": job.title if job.title != job.url else ""}

        def on_progress(kind: str, d: dict) -> None:
            with lock:
                if not title["v"]:
                    title["v"] = (d.get("info_dict") or {}).get("title") or ""
                if kind == "convert":
                    bar.set_description_str(_fit("converting: " + (title["v"] or job.url)))
                    bar.refresh()
                    return
                if d.get("status") != "downloading":
                    return
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                if total and bar.total != int(total):
                    bar.total = int(total)
                done = int(d.get("downloaded_bytes") or 0)
                bar.set_description_str(_fit(title["v"] or job.url), refresh=False)
                if done >= bar.n:
                    bar.update(done - bar.n)
                else:
                    bar.n = done
                    bar.refresh()

        try:
            attempts = len(RETRY_DELAYS) + 1
            for attempt in range(attempts):
                wait_on_bar(bar, pause["until"], "paused (YouTube rate limit)")
                if cancel.is_set():
                    return job.url, False, "cancelled", None
                with lock:
                    bar.reset()
                    bar.total = None
                    retry_note = f" (try {attempt + 1}/{attempts})" if attempt else ""
                    bar.set_description_str(_fit((title["v"] or "starting…") + retry_note))

                url, ok, msg, path = download_one(job.url, ydl_opts, on_progress, cancel)
                if ok:
                    if path is None and job.title != job.url:
                        msg = f"{job.title} (already downloaded)"
                    return url, ok, msg, path
                if classify_error(msg) != "retry" or attempt == attempts - 1:
                    return url, ok, msg, path

                # YouTube is pushing back: pause everyone, then retry this one
                with lock:
                    pause["until"] = max(pause["until"], time.time() + COOLDOWN)
                wait_on_bar(bar, time.time() + RETRY_DELAYS[attempt], "retrying in")
            return job.url, False, "cancelled", None  # unreachable; keeps type checkers happy
        finally:
            with lock:
                bar.reset()
                bar.total = None
                bar.set_description_str(_fit("idle"))
            free_slots.put(slot)

    counts = {"ok": 0, "unavailable": 0, "failed": 0}

    def record(future, job: Job) -> None:
        url, ok, msg, path = future.result()
        results.append((url, ok, msg, path))
        kind = "ok" if ok else classify_error(msg)
        if kind == "cancelled":
            return  # reported in the summary, not as a failure
        counts["ok" if ok else "unavailable" if kind == "gone" else "failed"] += 1
        if ok:
            line = f"  ✓  {msg}"
        elif kind == "gone":
            line = f"  –  {_display_name(job)} — {msg} (skipped)"
        else:
            line = f"  ✗  {_display_name(job)} — {msg}"
        with lock:
            tqdm.write(line)
            overall.set_postfix(counts, refresh=False)
            overall.update(1)

    cancelled = False
    pool = ThreadPoolExecutor(max_workers=workers)
    pending = {pool.submit(task, job): job for job in jobs}
    job_of = dict(pending)
    try:
        while pending:
            # short timeout keeps Ctrl+C responsive on Windows
            done, rest = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            for future in done:
                record(future, job_of[future])
            pending = {f: job_of[f] for f in rest}
    except KeyboardInterrupt:
        cancelled = True
        cancel.set()
        with lock:
            tqdm.write("  Stopping — finishing the current step of active downloads "
                       "(Ctrl+C again to quit immediately) …")
        try:
            pool.shutdown(wait=True, cancel_futures=True)
        except KeyboardInterrupt:
            os._exit(130)  # second Ctrl+C: don't wait for worker threads
        # Count downloads that finished (or aborted) while we were shutting down
        for future in pending:
            if future.done() and not future.cancelled():
                record(future, job_of[future])
    finally:
        pool.shutdown(wait=True)
        for bar in slot_bars:
            bar.close()
        overall.close()
        remove_parts_dir(DOWNLOADS_DIR)

    return results, cancelled


def run_ringtone_pass(
    results: list[tuple[str, bool, str, Optional[Path]]],
    start: str,
    duration: int,
    all_segments: bool = False,
) -> None:
    """Convert successfully downloaded files to .m4r ringtones.

    When `all_segments` is True, generates three clips per track using
    RINGTONE_ALL_SEGMENTS instead of a single clip from `start`.
    """
    convertible = [
        (title, path)
        for _, ok, title, path in results
        if ok and path and path.exists()
    ]
    if not convertible:
        logger.warning("No downloaded files found to convert to ringtones.")
        return

    segments = RINGTONE_ALL_SEGMENTS if all_segments else [(None, start)]
    clip_count = len(convertible) * len(segments)
    logger.info("Converting %d clip(s) across %d file(s) …", clip_count, len(convertible))

    for title, source in tqdm(convertible, desc="Ringtones", unit="track", leave=True):
        file_dur = audio_duration(source)
        for label, seg_start in segments:
            start_secs = timestamp_to_seconds(seg_start)
            if start_secs >= file_dur:
                tqdm.write(
                    f"  ⚠  {title} [{label}]: skipped "
                    f"(track is {file_dur:.0f}s, segment starts at {start_secs:.0f}s)"
                )
                continue
            try:
                out = to_ringtone(source, RINGTONES_DIR, seg_start, duration, label)
                tqdm.write(f"  ✓  {out.name}")
            except RuntimeError as exc:
                tqdm.write(f"  ✗  {title} [{label}]: {exc}")

    logger.info("Ringtones saved → %s", RINGTONES_DIR)
    logger.info(
        "To install: AirDrop the .m4r to your iPhone → accept → "
        "Settings → Sounds & Haptics → Ringtone"
    )


# ──────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────

def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return n


def _timestamp(value: str) -> str:
    try:
        timestamp_to_seconds(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a time like 00:01:30, 1:30 or 90")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audio_pull",
        description=(
            "Bulk YouTube audio downloader. "
            "Saves M4A/MP3/Opus files named after the video title. "
            "Pass --ringtone to also export iPhone-ready .m4r clips."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  # Download a single video as M4A
  python audio_pull.py https://youtu.be/XXX

  # Download multiple videos
  python audio_pull.py https://youtu.be/XXX https://youtu.be/YYY

  # Download from a text file of URLs
  python audio_pull.py --file urls.txt

  # Download as MP3 with 5 parallel workers
  python audio_pull.py --format mp3 --workers 5 https://youtu.be/XXX

  # Download and export iPhone ringtone starting at 1:00 for 30 seconds
  python audio_pull.py --ringtone --start 00:01:00 --duration 30 https://youtu.be/XXX

  # Convert an already-downloaded file to a ringtone (no re-download)
  python audio_pull.py --ringtone-only "Song Title.m4a"
  python audio_pull.py --ringtone-only "Song Title.m4a" --start 00:01:00 --duration 30

  # Download a full playlist
  python audio_pull.py https://www.youtube.com/playlist?list=PLXXX
        """,
    )

    parser.add_argument("urls", nargs="*", metavar="URL", help="One or more YouTube URLs (videos or playlists)")
    parser.add_argument("--file", "-f", metavar="FILE", help="Text file with one URL per line (lines starting with # are ignored)")
    parser.add_argument("--format", default="m4a", choices=["m4a", "mp3", "opus"], help="Output audio format (default: m4a — YouTube's native codec, no quality loss)")
    parser.add_argument("--workers", "-w", type=_positive_int, default=4, metavar="N", help="Parallel downloads — playlist tracks are spread across workers (default: 4)")
    parser.add_argument("--cookies", metavar="FILE", help="Netscape-format cookies.txt (exported from your browser) — use if YouTube asks to confirm you're not a bot")
    parser.add_argument("--cookies-from-browser", metavar="BROWSER", help="Use your browser's YouTube login, e.g. firefox (Chrome/Edge on Windows usually can't be read — export a cookies.txt instead)")
    parser.add_argument("--no-metadata", action="store_true", help="Skip embedding title/artist/uploader metadata tags into the audio file")
    parser.add_argument("--ringtone", action="store_true", help="Export trimmed .m4r iPhone ringtone files to downloads/ringtones/")
    parser.add_argument("--ringtone-only", metavar="FILE", help="Convert an already-downloaded file to a ringtone without re-downloading. Accepts a filename (looked up in downloads/) or a full path.")
    parser.add_argument("--ringtone-all", action="store_true", help="Generate 3 ringtones per track: intro (0:00), mid (0:45), outro (1:30).")
    parser.add_argument("--start", type=_timestamp, default="00:00:00", metavar="HH:MM:SS", help="Start time for the ringtone clip (default: 00:00:00)")
    parser.add_argument("--duration", type=_positive_int, default=30, metavar="SECONDS", help="Ringtone clip length in seconds, max 40 (default: 30)")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug-level logging")
    return parser


def _collect_urls(args: argparse.Namespace) -> list[str]:
    """Merge inline URLs with those read from --file."""
    urls = list(args.urls)
    if args.file:
        fp = Path(args.file)
        if not fp.exists():
            logger.error("URL file not found: %s", args.file)
            sys.exit(1)
        # utf-8-sig: Notepad may save a BOM that would corrupt the first URL
        lines = fp.read_text(encoding="utf-8-sig").splitlines()
        urls += [s for s in (line.strip() for line in lines) if s and not s.startswith("#")]
    return urls


# ──────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────

def main() -> None:
    # Never crash on a title the console encoding can't show (e.g. piped output)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    parser = _build_parser()
    args = parser.parse_args()
    setup_logging(args.verbose)

    if not shutil.which("ffmpeg"):
        logger.error(
            "ffmpeg not found on PATH. "
            "Install it (e.g. 'winget install Gyan.FFmpeg' on Windows, "
            "'brew install ffmpeg' on macOS) then restart your terminal."
        )
        sys.exit(1)

    # --ringtone-only: convert an existing file, skip any downloading
    if args.ringtone_only:
        source = Path(args.ringtone_only)
        if not source.is_absolute():
            source = DOWNLOADS_DIR / source
        if not source.exists():
            logger.error("File not found: %s", source)
            sys.exit(1)
        if args.duration > RINGTONE_MAX_SECONDS:
            logger.warning(
                "--duration %d exceeds the iPhone 40-second limit; clamping to %d.",
                args.duration, RINGTONE_MAX_SECONDS,
            )
            args.duration = RINGTONE_MAX_SECONDS
        segments = RINGTONE_ALL_SEGMENTS if args.ringtone_all else [(None, args.start)]
        file_dur = audio_duration(source)
        for label, seg_start in segments:
            start_secs = timestamp_to_seconds(seg_start)
            if start_secs >= file_dur:
                logger.warning(
                    "Skipping [%s]: track is %.0fs, segment starts at %.0fs",
                    label or "clip", file_dur, start_secs,
                )
                continue
            try:
                out = to_ringtone(source, RINGTONES_DIR, seg_start, args.duration, label)
                logger.info("Ringtone saved → %s", out)
            except RuntimeError as exc:
                logger.error("Conversion failed [%s]: %s", label or "clip", exc)
                sys.exit(1)
        logger.info(
            "To install: AirDrop the .m4r to your iPhone → accept → "
            "Settings → Sounds & Haptics → Ringtone"
        )
        return

    urls = _collect_urls(args)
    if not urls:
        parser.print_help()
        sys.exit(1)

    if (args.ringtone or args.ringtone_all) and args.duration > RINGTONE_MAX_SECONDS:
        logger.warning(
            "--duration %d exceeds the iPhone 40-second limit; clamping to %d.",
            args.duration, RINGTONE_MAX_SECONDS,
        )
        args.duration = RINGTONE_MAX_SECONDS

    cookies = Path(args.cookies) if args.cookies else None
    if cookies and not cookies.exists():
        logger.error("Cookies file not found: %s", cookies)
        sys.exit(1)
    browser = args.cookies_from_browser

    for problem in solver_problems():
        logger.warning("YouTube challenge solver unavailable: %s. "
                       "Expect HTTP 403 / bot-check failures until this is fixed.", problem)

    DOWNLOADS_DIR.mkdir(exist_ok=True)
    ARCHIVE_FILE.touch()  # create if missing; yt-dlp appends to it on each run

    logger.info("Reading %d URL(s) — playlists are expanded into individual tracks …", len(urls))
    jobs, expand_errors = expand_urls(urls, cookies, browser)
    for url, err in expand_errors:
        logger.error("  Could not read %s — %s", url, err)

    archived = read_archive(ARCHIVE_FILE)
    known_gone = read_archive(UNAVAILABLE_FILE)
    unavailable = [j for j in jobs if j.unavailable or (j.archive_id and j.archive_id in known_gone)]
    skip = {id(j) for j in unavailable}
    already = [j for j in jobs if id(j) not in skip and j.archive_id in archived]
    todo = [j for j in jobs if id(j) not in skip and j.archive_id not in archived]

    logger.info(
        "Found %d track(s): %d already downloaded, %d unavailable on YouTube, %d to download  "
        "(format=%s  workers=%d  metadata=%s)",
        len(jobs), len(already), len(unavailable), len(todo),
        args.format, args.workers, not args.no_metadata,
    )
    if not todo:
        logger.info("Nothing to download.")
        if already and (args.ringtone or args.ringtone_all):
            logger.info("For ringtones from files you already have, use --ringtone-only \"Song Title.m4a\".")
        sys.exit(1 if expand_errors else 0)

    results, cancelled = run_downloads(
        jobs=todo,
        audio_format=args.format,
        workers=args.workers,
        embed_metadata=not args.no_metadata,
        cookies_file=cookies,
        cookies_from_browser=browser,
    )

    job_by_url = {j.url: j for j in todo}
    kinds = {url: ("ok" if ok else classify_error(msg)) for url, ok, msg, _ in results}
    succeeded = [r for r in results if r[1]]
    gone      = [r for r in results if kinds[r[0]] == "gone"]
    stopped   = [r for r in results if kinds[r[0]] == "cancelled"]
    failed    = [r for r in results if not r[1] and kinds[r[0]] in ("retry", "other")]
    not_started = len(todo) - len(results)

    parts = [f"{len(succeeded)} downloaded"]
    if gone:
        parts.append(f"{len(gone)} unavailable on YouTube (removed/private/blocked)")
    if failed:
        parts.append(f"{len(failed)} failed")
    if stopped or not_started:
        parts.append(f"{len(stopped) + not_started} not downloaded yet")
    logger.info("%s: %s", "Stopped" if cancelled else "Done", ", ".join(parts))

    # Remember permanently unavailable videos so reruns don't hit YouTube for them
    new_gone = [job_by_url[url].archive_id for url, *_ in gone if job_by_url[url].archive_id]
    if new_gone:
        with UNAVAILABLE_FILE.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(new_gone) + "\n")

    retry_later = failed + stopped
    if retry_later:
        FAILED_FILE.write_text("\n".join(url for url, *_ in retry_later) + "\n", encoding="utf-8")
        logger.info("%d URL(s) to retry saved → %s", len(retry_later), FAILED_FILE)
    elif not cancelled and FAILED_FILE.exists():
        FAILED_FILE.unlink()  # stale list from a previous run

    if any("not a bot" in msg.lower() for _, _, msg, _ in failed):
        logger.warning(
            "YouTube asked to confirm you're not a bot. Wait a few minutes and rerun the "
            "same command (finished tracks are skipped), use fewer --workers, or sign in "
            "with --cookies-from-browser firefox / --cookies cookies.txt."
        )
    if cancelled or not_started:
        logger.info("Run the same command again to continue — finished tracks are skipped.")

    if args.ringtone or args.ringtone_all:
        run_ringtone_pass(succeeded, args.start, args.duration, all_segments=args.ringtone_all)

    if cancelled:
        sys.exit(130)
    if failed or expand_errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
