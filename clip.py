#!/usr/bin/env python3
"""
A Windows-friendly starter clipper for footage you own or are explicitly
authorized to use in a clipping campaign.

Creates vertical MP4 clips and matching SRT subtitle files.
Requires: yt-dlp, faster-whisper, ffmpeg and ffprobe on PATH.
"""

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path


def run(cmd):
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-4000:] or "Command failed")
    return result.stdout.strip()


def check_tools():
    missing = [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]
    if missing:
        raise RuntimeError("Missing executable(s): " + ", ".join(missing) +
                           ". Install FFmpeg and reopen PowerShell.")


def get_video(source, workdir):
    path = Path(source)
    if path.is_file():
        return path.resolve()

    # URL source: download best available video/audio using yt-dlp.
    output = workdir / "source.%(ext)s"
    run([
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "-f", "bv*+ba/b",
        "--merge-output-format", "mp4",
        "-o", str(output),
        source,
    ])
    matches = sorted(workdir.glob("source.*"), key=lambda p: p.stat().st_size, reverse=True)
    matches = [p for p in matches if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}]
    if not matches:
        raise RuntimeError("yt-dlp finished, but no video file was found.")
    return matches[0]


def duration_seconds(video):
    value = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(video)
    ])
    return float(value)


def parse_time(value):
    if value is None:
        return None
    parts = value.split(":")
    try:
        nums = [float(x) for x in parts]
    except ValueError:
        raise argparse.ArgumentTypeError("Use seconds or HH:MM:SS, e.g. 3600 or 1:00:00")
    total = 0.0
    for number in nums:
        total = total * 60 + number
    return total


def transcribe(video, model_name, language):
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise RuntimeError("faster-whisper is not installed. Run: pip install faster-whisper")

    print(f"Loading Whisper model '{model_name}' (first run may download model files)...")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    kwargs = {}
    if language:
        kwargs["language"] = language
    segments, _ = model.transcribe(str(video), **kwargs, vad_filter=True)
    result = []
    for seg in segments:
        text = (seg.text or "").strip()
        if text:
            result.append((float(seg.start), float(seg.end), text))
    return result


def choose_windows(segments, start, end, clip_len, count):
    """Choose windows around the densest speech, spaced to avoid duplicates."""
    candidates = []
    step = max(1.0, clip_len / 4)
    t = start
    while t + clip_len <= end + 0.01:
        finish = t + clip_len
        words = sum(
            len(re.findall(r"\w+", text))
            for a, b, text in segments
            if b > t and a < finish
        )
        # A modest preference for windows with actual transcript content.
        candidates.append((words, t))
        t += step

    candidates.sort(reverse=True)
    selected = []
    min_gap = clip_len * 0.75
    for score, t in candidates:
        if score == 0 and selected:
            continue
        if all(abs(t - old) >= min_gap for old in selected):
            selected.append(t)
        if len(selected) >= count:
            break

    if len(selected) < count:
        t = start
        while t + clip_len <= end + 0.01 and len(selected) < count:
            if all(abs(t - old) >= min_gap for old in selected):
                selected.append(t)
            t += clip_len
    return sorted(selected[:count])


def srt_time(seconds):
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(path, segments, clip_start, clip_end, hinglish=False):
    rows = []
    index = 1
    for a, b, text in segments:
        left, right = max(a, clip_start), min(b, clip_end)
        if right <= left:
            continue
        # Whisper normally returns the spoken language's script. --hinglish
        # keeps the transcript as returned; it does not translate Hindi to Roman.
        rows.extend([
            str(index),
            f"{srt_time(left - clip_start)} --> {srt_time(right - clip_start)}",
            text,
            ""
        ])
        index += 1
    path.write_text("\n".join(rows), encoding="utf-8-sig")


def render_clip(video, output, start, length, layout):
    if layout == "blur":
        vf = (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,boxblur=25:10[background];"
            "[fg]scale=1080:1920:force_original_aspect_ratio=decrease[foreground];"
            "[background][foreground]overlay=(W-w)/2:(H-h)/2,setsar=1[v]"
        )
        cmd = ["ffmpeg", "-y", "-ss", str(start), "-i", str(video),
               "-t", str(length), "-filter_complex", vf, "-map", "[v]",
               "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast",
               "-crf", "23", "-c:a", "aac", "-b:a", "128k", str(output)]
    elif layout == "fill":
        vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"
        cmd = ["ffmpeg", "-y", "-ss", str(start), "-i", str(video),
               "-t", str(length), "-vf", vf, "-c:v", "libx264",
               "-preset", "veryfast", "-crf", "23", "-c:a", "aac",
               "-b:a", "128k", str(output)]
    else:  # zoom / center crop
        vf = "crop='min(iw,ih*9/16)':'min(ih,iw*16/9)',scale=1080:1920,setsar=1"
        cmd = ["ffmpeg", "-y", "-ss", str(start), "-i", str(video),
               "-t", str(length), "-vf", vf, "-c:v", "libx264",
               "-preset", "veryfast", "-crf", "23", "-c:a", "aac",
               "-b:a", "128k", str(output)]
    run(cmd)


def main():
    parser = argparse.ArgumentParser(
        description="Create vertical clips from your own or campaign-authorized footage."
    )
    parser.add_argument("source", help="Local video path or authorized video URL")
    parser.add_argument("--clips", type=int, default=5)
    parser.add_argument("--length", type=int, default=30)
    parser.add_argument("--captions", action="store_true", help="Create matching SRT subtitle files")
    parser.add_argument("--hinglish", action="store_true", help="Keep transcript for Hinglish workflow (no translation)")
    parser.add_argument("--lang", default=None, help="Whisper language code, e.g. en or hi")
    parser.add_argument("--whisper-model", default="small", choices=["tiny", "base", "small", "medium"])
    parser.add_argument("--hook", default=None, help="Optional hook text (saved in a text file for editing)")
    parser.add_argument("--out", default="out/clips")
    parser.add_argument("--start", type=parse_time, default=None)
    parser.add_argument("--end", type=parse_time, default=None)
    parser.add_argument("--skip-edges", type=int, default=0)
    parser.add_argument("--layout", choices=["zoom", "blur", "fill"], default="blur")
    args = parser.parse_args()

    if args.clips < 1 or args.length < 5:
        parser.error("--clips must be at least 1 and --length must be at least 5 seconds")

    check_tools()
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    workdir = outdir / "_work"
    workdir.mkdir(exist_ok=True)

    print("Loading source footage...")
    video = get_video(args.source, workdir)
    total = duration_seconds(video)
    start = max(float(args.start or 0), float(args.skip_edges))
    end = min(float(args.end or total), total - float(args.skip_edges))
    if end - start < args.length:
        raise RuntimeError("Selected source range is shorter than one requested clip.")

    segments = []
    if args.captions:
        print("Transcribing audio...")
        segments = transcribe(video, args.whisper_model, args.lang)

    windows = choose_windows(segments, start, end, args.length, args.clips)
    if not windows:
        raise RuntimeError("Could not find clip windows in the selected time range.")

    for number, clip_start in enumerate(windows, 1):
        clip_end = clip_start + args.length
        mp4 = outdir / f"clip_{number:02}.mp4"
        print(f"Rendering {mp4.name} ({clip_start:.1f}s–{clip_end:.1f}s)...")
        render_clip(video, mp4, clip_start, args.length, args.layout)

        if args.captions:
            srt = outdir / f"clip_{number:02}.srt"
            write_srt(srt, segments, clip_start, clip_end, args.hinglish)

        if args.hook:
            (outdir / f"clip_{number:02}_hook.txt").write_text(
                args.hook.strip() + "\n", encoding="utf-8"
            )

    print(f"\nDone. Created {len(windows)} clip(s) in: {outdir.resolve()}")
    if args.captions:
        print("SRT subtitle files were created beside the MP4 files.")
        print("Note: subtitles are separate files; add/burn them in your editor before posting.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(130)
    except Exception as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        sys.exit(1)
