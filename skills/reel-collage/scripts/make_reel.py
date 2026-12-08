#!/usr/bin/env python3
"""Turn a pile of photos and video clips into a vertical social-media recap reel.

Every photo gets a slow zoom, every clip is trimmed to a good slice, items that
do not fit the frame get a blurred fill behind them, cuts land on the beat of
the music (when a song is given and numpy is available), and an optional title
and end card are drawn on top.

Needs ffmpeg + ffprobe. Pillow (EXIF rotation, photo dates) and numpy (beat
detection) are used when present and skipped when not.

Examples:
  python3 make_reel.py uploads/ --music song.mp3 --title "Bora Bora" --out reel.mp4
  python3 make_reel.py a.jpg b.mp4 c.jpg --preset upbeat --max-duration 30
  python3 make_reel.py uploads/ --dry-run      # print the plan, render nothing
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".3gp"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"}

ASPECTS = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "16:9": (1920, 1080)}
FPS = 30

# Each preset: seconds per photo/clip when there is no music, beats per cut when
# there is, how strong the photo zoom is, transitions, and a light color grade.
PRESETS = {
    "chill": dict(
        photo_s=3.0, video_s=4.5, zoom=0.10,
        trans=["fade", "dissolve", "smoothleft", "fade"], trans_s=0.6,
        grade="eq=saturation=1.08:contrast=1.03", default_max=45,
    ),
    "upbeat": dict(
        photo_s=1.6, video_s=2.8, zoom=0.14,
        trans=["slideleft", "smoothup", "fadeblack", "slideright", "zoomin", "smoothdown"], trans_s=0.25,
        grade="eq=saturation=1.18:contrast=1.06", default_max=30,
    ),
    "cinematic": dict(
        photo_s=3.6, video_s=5.0, zoom=0.08,
        trans=["fadeblack", "fade", "dissolve"], trans_s=0.9,
        grade="eq=saturation=0.92:contrast=1.08:gamma=0.97,vignette=PI/5", default_max=60,
    ),
}


@dataclass
class Item:
    path: str
    kind: str  # "photo" | "video"
    width: int = 0
    height: int = 0
    duration: float = 0.0  # videos only
    taken: datetime | None = None
    slot: float = 0.0  # seconds this item is on screen (between cuts)
    start: float = 0.0  # where in the clip to start
    render_path: str = ""
    notes: list = field(default_factory=list)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run(cmd: list[str], quiet: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        tail = "\n".join(res.stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"Command failed: {' '.join(cmd[:6])} ...\n{tail}")
    return res


def ffprobe(path: str) -> dict:
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        return {}
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}


def parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y:%m:%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s.strip(), fmt)
            return dt.replace(tzinfo=None)
        except ValueError:
            continue
    return None


# --------------------------------------------------------------------------- inputs

def collect(paths: list[str]) -> tuple[list[str], list[str]]:
    media, audio = [], []
    for p in paths:
        if os.path.isdir(p):
            for name in sorted(os.listdir(p)):
                if name.startswith("."):
                    continue
                full = os.path.join(p, name)
                if os.path.isfile(full):
                    ext = os.path.splitext(name)[1].lower()
                    if ext in PHOTO_EXT or ext in VIDEO_EXT:
                        media.append(full)
                    elif ext in AUDIO_EXT:
                        audio.append(full)
        elif os.path.isfile(p):
            ext = os.path.splitext(p)[1].lower()
            (audio if ext in AUDIO_EXT else media).append(p)
        else:
            log(f"warning: not found, skipped: {p}")
    return media, audio


def prepare_photo(path: str, workdir: str, idx: int) -> tuple[str, list[str]]:
    """Apply EXIF rotation and convert HEIC/odd formats to PNG when Pillow can."""
    notes = []
    ext = os.path.splitext(path)[1].lower()
    try:
        from PIL import Image, ImageOps  # type: ignore
        if ext in (".heic", ".heif"):
            try:
                import pillow_heif  # type: ignore
                pillow_heif.register_heif_opener()
            except ImportError:
                pass
        with Image.open(path) as im:
            fixed = ImageOps.exif_transpose(im)
            needs_write = fixed is not im or ext in (".heic", ".heif", ".webp", ".tif", ".tiff", ".bmp")
            if needs_write:
                out = os.path.join(workdir, f"photo_{idx:03d}.png")
                fixed.convert("RGB").save(out)
                notes.append("rotated/converted")
                return out, notes
    except ImportError:
        pass
    except Exception as e:  # unreadable by Pillow: let ffmpeg try
        notes.append(f"pillow could not open ({e.__class__.__name__})")
    return path, notes


def photo_date(path: str) -> datetime | None:
    try:
        from PIL import Image  # type: ignore
        with Image.open(path) as im:
            exif = im.getexif()
            raw = exif.get_ifd(0x8769).get(36867) or exif.get(306)  # DateTimeOriginal, DateTime
            return parse_time(raw)
    except Exception:
        return None


def probe_items(paths: list[str], workdir: str) -> list[Item]:
    items = []
    for i, p in enumerate(paths):
        ext = os.path.splitext(p)[1].lower()
        if ext in PHOTO_EXT:
            src, notes = prepare_photo(p, workdir, i)
            info = ffprobe(src)
            v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
            if not v:
                log(f"warning: cannot read photo, skipped: {os.path.basename(p)}"
                    + (" (HEIC: export as JPEG/'Most Compatible' and retry)" if ext in (".heic", ".heif") else ""))
                continue
            it = Item(path=src, kind="photo", width=int(v["width"]), height=int(v["height"]), notes=notes)
            it.taken = photo_date(p)
        else:
            info = ffprobe(p)
            v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
            if not v:
                log(f"warning: no video stream, skipped: {os.path.basename(p)}")
                continue
            w, h = int(v["width"]), int(v["height"])
            rot = 0
            for sd in v.get("side_data_list", []) or []:
                if "rotation" in sd:
                    rot = int(float(sd["rotation"]))
            rot = rot or int(float((v.get("tags") or {}).get("rotate", 0)))
            if abs(rot) % 180 == 90:
                w, h = h, w
            dur = float(info.get("format", {}).get("duration") or v.get("duration") or 0)
            if dur < 0.5:
                log(f"warning: clip too short, skipped: {os.path.basename(p)}")
                continue
            it = Item(path=p, kind="video", width=w, height=h, duration=dur)
            tags = info.get("format", {}).get("tags", {}) or {}
            it.taken = parse_time(tags.get("com.apple.quicktime.creationdate") or tags.get("creation_time"))
        if it.taken is None:
            it.taken = datetime.fromtimestamp(os.path.getmtime(p))
        it.notes.append(os.path.basename(p))
        items.append(it)
    return items


# --------------------------------------------------------------------------- music

def detect_beats(music: str, offset: float = 0.0) -> tuple[float, float] | None:
    """Return (beat_seconds, first_beat_time) or None. Simple onset autocorrelation."""
    try:
        import numpy as np  # type: ignore
    except ImportError:
        log("note: numpy not available, using steady pacing instead of beat sync")
        return None
    sr = 11025
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", str(offset), "-t", "90", "-i", music,
         "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
        capture_output=True,
    )
    if res.returncode != 0 or len(res.stdout) < sr * 4:
        return None
    x = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    hop, win = 256, 1024
    n = 1 + (len(x) - win) // hop
    if n < 200:
        return None
    frames = np.lib.stride_tricks.as_strided(x, shape=(n, win), strides=(x.strides[0] * hop, x.strides[0]))
    spec = np.abs(np.fft.rfft(frames * np.hanning(win), axis=1))
    spec = np.log1p(spec * 10)
    flux = np.maximum(0, np.diff(spec, axis=0)).sum(axis=1)
    flux = flux - np.convolve(flux, np.ones(16) / 16, mode="same")
    flux = np.maximum(flux, 0)
    if flux.std() == 0:
        return None
    fps = sr / hop
    ac = np.correlate(flux, flux, mode="full")[len(flux) - 1:]
    lo, hi = int(fps * 60 / 180), int(fps * 60 / 70)  # 70..180 bpm
    lags = np.arange(lo, hi)
    # Weight toward ~110 bpm so we pick the felt beat, not a half/double.
    bpm = 60 * fps / lags
    weight = np.exp(-0.5 * (np.log2(bpm / 110) / 0.9) ** 2)
    best = int(lags[np.argmax(ac[lo:hi] * weight)])
    # Refine: one frame is ~23 ms, too coarse. Find the peak near 8 beats out and
    # divide, with parabolic interpolation, for a tempo good to well under 1%.
    beat = best / fps
    for mult in (8, 4, 2):
        c = best * mult
        if c + best // 2 + 2 < len(ac):
            w0, w1 = c - best // 4, c + best // 4
            k = w0 + int(np.argmax(ac[w0:w1]))
            if 0 < k < len(ac) - 1:
                y0, y1, y2 = ac[k - 1], ac[k], ac[k + 1]
                den = y0 - 2 * y1 + y2
                frac = 0.5 * (y0 - y2) / den if den != 0 else 0.0
                beat = (k + frac) / mult / fps
            break
    # Phase: which offset within one beat has the most onset energy.
    # Phase on a finer grid (~6 ms): fold the rise in loudness modulo one beat.
    h2, w2 = 64, 512
    m = 1 + (len(x) - w2) // h2
    fr = np.lib.stride_tricks.as_strided(x, shape=(m, w2), strides=(x.strides[0] * h2, x.strides[0]))
    env = np.sqrt((fr ** 2).mean(axis=1) + 1e-12)
    rise = np.maximum(0, np.diff(np.log(env)))
    t = (np.arange(1, m) * h2 + w2) / sr  # a rise shows once the hit has filled the window
    bins = 96
    ph = ((t % beat) / beat * bins).astype(int) % bins
    hist = np.bincount(ph, weights=rise, minlength=bins)
    hist = np.convolve(np.r_[hist[-2:], hist, hist[:2]], np.ones(5) / 5, mode="same")[2:-2]
    first = (int(np.argmax(hist)) + 0.5) / bins * beat - 0.012
    first = first % beat
    return beat, first


# --------------------------------------------------------------------------- plan

def plan(items: list[Item], preset: dict, beat: tuple[float, float] | None, max_dur: float) -> None:
    """Set item.slot so the total fits max_dur and, with a beat, every cut lands on a beat."""
    base = [preset["photo_s"] if it.kind == "photo" else preset["video_s"] for it in items]
    for it, s in zip(items, base):
        if it.kind == "video":
            s = min(s, max(0.8, it.duration - 0.2))
        it.slot = s
    total = sum(it.slot for it in items)
    if total > max_dur:
        scale = max_dur / total
        for it in items:
            it.slot = max(0.9, it.slot * scale)
    if beat:
        b, _ = beat
        for it in items:
            beats = max(1, round(it.slot / b))
            # Prefer even beat counts (cuts on the strong beat).
            if beats > 2 and beats % 2:
                beats += 1 if (it.slot / b) > beats else -1
            s = beats * b
            if it.kind == "video" and s > it.duration - 0.1:
                s = max(b, math.floor((it.duration - 0.1) / b) * b)
            it.slot = s
    # Pick where each clip starts: skip the shaky first 15% when there is room.
    for it in items:
        if it.kind == "video":
            spare = it.duration - it.slot - 0.1
            it.start = max(0.0, min(spare, it.duration * 0.15)) if spare > 0 else 0.0


# --------------------------------------------------------------------------- render

def render_item(it: Item, idx: int, length: float, W: int, H: int, preset: dict,
                workdir: str, clip_audio: bool) -> str:
    out = os.path.join(workdir, f"seg_{idx:03d}.mp4")
    ar_item = it.width / it.height
    ar_frame = W / H
    cover = abs(ar_item / ar_frame - 1) < 0.18  # close enough: fill the frame
    zoom = preset["zoom"]

    if cover:
        base = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1"
        comp = f"[0:v]{base}[c]"
    else:
        comp = (
            f"[0:v]split[a][b];"
            f"[a]scale={W//4}:{H//4}:force_original_aspect_ratio=increase,crop={W//4}:{H//4},"
            f"boxblur=12:3,scale={W}:{H},eq=brightness=-0.10:saturation=1.1,setsar=1[bg];"
            f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease,setsar=1[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2[c]"
        )

    silence = ["-f", "lavfi", "-t", f"{length:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
    if it.kind == "photo":
        zin = idx % 2 == 0  # alternate zoom in / zoom out
        z = f"(1+{zoom}*t/{length:.3f})" if zin else f"(1+{zoom}-{zoom}*t/{length:.3f})"
        # Slight drift sideways too, alternating direction.
        L = f"{length:.3f}"
        dx = f"0.5+0.25*t/{L}" if idx % 4 < 2 else f"0.5-0.25*t/{L}"
        motion = (
            f"[c]scale=w='trunc({W}*{z}/2)*2':h='trunc({H}*{z}/2)*2':eval=frame,"
            f"crop={W}:{H}:x='(iw-{W})*({dx})':y='(ih-{H})/2'[m]"
        )
        filt = f"{comp};{motion};[m]{preset['grade']},fps={FPS},format=yuv420p[v]"
        inputs = ["-loop", "1", "-framerate", str(FPS), "-t", L, "-i", it.path]
        maps = ["-map", "[v]"]
        if clip_audio:
            inputs += silence
            maps += ["-map", "1:a", "-c:a", "pcm_s16le"]
    else:
        # Clone the last frame if the clip is shorter than its slot, so timing never drifts.
        filt = (f"{comp};[c]{preset['grade']},fps={FPS},"
                f"tpad=stop_mode=clone:stop_duration={length:.3f},format=yuv420p[v]")
        inputs = ["-ss", f"{it.start:.3f}", "-t", f"{length:.3f}", "-i", it.path]
        maps = ["-map", "[v]"]
        if clip_audio:
            has_audio = any(s.get("codec_type") == "audio" for s in ffprobe(it.path).get("streams", []))
            if has_audio:
                maps += ["-map", "0:a:0", "-af", f"aresample=48000,aformat=channel_layouts=stereo,"
                         f"apad,atrim=0:{length:.3f}", "-c:a", "pcm_s16le"]
            else:
                inputs += silence
                maps += ["-map", "1:a", "-c:a", "pcm_s16le"]
    cmd = ["ffmpeg", "-y", "-v", "error"] + inputs + ["-filter_complex", filt] + maps
    cmd += ["-t", f"{length:.3f}", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "14",
            "-r", str(FPS), "-video_track_timescale", "15360"]
    if clip_audio:
        cmd += ["-ar", "48000", "-ac", "2"]
    cmd += [out]
    run(cmd)
    return out


def find_font(bold: bool = True) -> str | None:
    candidates = [
        "/usr/share/fonts/opentype/inter/Inter-Bold.otf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "/Library/Fonts/Arial Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    if shutil.which("fc-match"):
        res = subprocess.run(["fc-match", "-f", "%{file}", "sans:bold"], capture_output=True, text=True)
        if res.returncode == 0 and os.path.exists(res.stdout.strip()):
            return res.stdout.strip()
    return None


def esc_text(s: str) -> str:
    return s.replace("\\", "\\\\").replace(":", "\\:").replace("'", "’").replace("%", "\\%")


def text_filters(title: str | None, subtitle: str | None, end_text: str | None,
                 total: float, W: int, H: int) -> list[str]:
    font = find_font()
    if not font or not (title or subtitle or end_text):
        if (title or subtitle or end_text) and not font:
            log("warning: no font found, text skipped")
        return []
    f = []
    big, small = int(W * 0.095), int(W * 0.045)
    shadow = "shadowcolor=black@0.55:shadowx=3:shadowy=3"

    def alpha(t0: float, t1: float, fade: float = 0.4) -> str:
        return (f"if(lt(t,{t0}),0,if(lt(t,{t0 + fade}),(t-{t0})/{fade},"
                f"if(lt(t,{t1 - fade}),1,if(lt(t,{t1}),({t1}-t)/{fade},0))))")

    t_end = min(3.0, total * 0.35)
    if title:
        f.append(f"drawtext=fontfile='{font}':text='{esc_text(title)}':fontsize={big}:fontcolor=white:"
                 f"{shadow}:x=(w-text_w)/2:y=h*0.40-text_h:alpha='{alpha(0.15, t_end)}'")
    if subtitle:
        f.append(f"drawtext=fontfile='{font}':text='{esc_text(subtitle)}':fontsize={small}:fontcolor=white:"
                 f"{shadow}:x=(w-text_w)/2:y=h*0.40+{int(big * 0.35)}:alpha='{alpha(0.35, t_end)}'")
    if end_text:
        s = max(0.0, total - 2.4)
        f.append(f"drawtext=fontfile='{font}':text='{esc_text(end_text)}':fontsize={int(big * 0.8)}:"
                 f"fontcolor=white:{shadow}:x=(w-text_w)/2:y=(h-text_h)/2:alpha='{alpha(s, total + 1)}'")
    return f


def assemble(items: list[Item], segs: list[str], lengths: list[float], preset: dict, W: int, H: int,
             music: str | None, music_start: float, volume: float, clip_audio: bool, clip_volume: float,
             title: str | None, subtitle: str | None, end_text: str | None, out: str,
             end_time: float, T: float) -> None:
    n = len(segs)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    for s in segs:
        cmd += ["-i", s]
    music_idx = None
    if music:
        music_idx = n
        cmd += ["-stream_loop", "-1", "-ss", f"{music_start:.3f}", "-i", music]

    parts = []
    trans = preset["trans"]
    if n == 1:
        parts.append("[0:v]null[vx]")
    else:
        prev, acc = "[0:v]", lengths[0]
        for k in range(1, n):
            offset = acc - T
            name = f"[x{k}]" if k < n - 1 else "[vx]"
            parts.append(f"{prev}[{k}:v]xfade=transition={trans[(k - 1) % len(trans)]}:"
                         f"duration={T:.3f}:offset={offset:.3f}{name}")
            prev = name
            acc = acc + lengths[k] - T
    total = end_time
    vf = ["fade=t=out:st={:.3f}:d=0.6".format(max(0, total - 0.6))]
    vf += text_filters(title, subtitle, end_text, total, W, H)
    parts.append(f"[vx]{','.join(vf)},format=yuv420p[v]")

    audio_label = None
    if clip_audio:
        if n == 1:
            parts.append("[0:a]anull[ca]")
        else:
            prev = "[0:a]"
            for k in range(1, n):
                name = f"[a{k}]" if k < n - 1 else "[ca]"
                parts.append(f"{prev}[{k}:a]acrossfade=d={T:.3f}{name}")
                prev = name
        parts.append(f"[ca]volume={clip_volume}[cav]")
        audio_label = "[cav]"
    if music_idx is not None:
        parts.append(f"[{music_idx}:a]atrim=0:{total:.3f},asetpts=PTS-STARTPTS,aresample=48000,"
                     f"aformat=channel_layouts=stereo,volume={volume},afade=t=in:d=0.4,"
                     f"afade=t=out:st={max(0, total - 2.0):.3f}:d=2.0[ma]")
        if audio_label:
            # Duck the music under clip sound so voices come through.
            parts.append(f"{audio_label}asplit=2[key][cmix]")
            parts.append("[ma][key]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=400[mduck]")
            parts.append("[mduck][cmix]amix=inputs=2:duration=first:normalize=0[aout]")
        else:
            parts.append("[ma]anull[aout]")
        audio_label = "[aout]"

    cmd += ["-filter_complex", ";".join(parts), "-map", "[v]"]
    if audio_label:
        cmd += ["-map", audio_label, "-c:a", "aac", "-b:a", "192k"]
    cmd += ["-t", f"{total:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-r", str(FPS), "-movflags", "+faststart", out]
    run(cmd)


# --------------------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", help="photos, clips, a folder of them, and optionally a song")
    ap.add_argument("--music", help="song file (mp3/m4a/wav...). A song among the inputs is used if omitted")
    ap.add_argument("--music-start", type=float, default=0.0, help="seconds into the song to start")
    ap.add_argument("--volume", type=float, default=0.9, help="music volume 0..1.5 (default 0.9)")
    ap.add_argument("--preset", choices=sorted(PRESETS), default="chill")
    ap.add_argument("--aspect", choices=sorted(ASPECTS), default="9:16")
    ap.add_argument("--max-duration", type=float, help="cap the reel length in seconds")
    ap.add_argument("--order", choices=["date", "given", "name"], default="date",
                    help="date taken (default), the order given, or file name")
    ap.add_argument("--title", help="big text over the opening")
    ap.add_argument("--subtitle", help="smaller line under the title, e.g. 'Summer 2026'")
    ap.add_argument("--end-text", help="text on the final seconds, e.g. 'See you next year'")
    ap.add_argument("--clip-audio", action="store_true",
                    help="keep the clips' own sound (voices, waves) mixed under the music")
    ap.add_argument("--clip-volume", type=float, default=1.0)
    ap.add_argument("--out", default="reel.mp4")
    ap.add_argument("--dry-run", action="store_true", help="print the plan as JSON and stop")
    ap.add_argument("--keep-temp", action="store_true")
    args = ap.parse_args()

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            log(f"error: {tool} is not installed")
            return 2

    media, songs = collect(args.inputs)
    music = args.music or (songs[0] if songs else None)
    if not media:
        log("error: no photos or videos found")
        return 2

    preset = PRESETS[args.preset]
    W, H = ASPECTS[args.aspect]
    max_dur = args.max_duration or preset["default_max"]
    workdir = tempfile.mkdtemp(prefix="reel_")
    try:
        items = probe_items(media, workdir)
        if not items:
            log("error: none of the files could be read")
            return 2
        if args.order == "date":
            items.sort(key=lambda it: it.taken or datetime.min)
        elif args.order == "name":
            items.sort(key=lambda it: it.notes[-1].lower())

        beat = detect_beats(music, args.music_start) if music else None
        if beat:
            log(f"music: ~{60 / beat[0]:.0f} bpm, cutting on the beat")
        plan(items, preset, beat, max_dur)

        T = preset["trans_s"]
        if beat:  # keep transitions to under half a beat on fast songs
            T = min(T, beat[0] * 0.75)
        music_start = args.music_start + (beat[1] if beat else 0.0)

        # Cut times: first item on screen from 0, each later cut at the running sum of slots.
        cuts, t = [], 0.0
        for it in items:
            cuts.append(t)
            t += it.slot
        end_time = t
        n = len(items)
        lengths = []
        for i in range(n):
            if n == 1:
                lengths.append(end_time)
            elif i < n - 1:
                lengths.append(items[i].slot + T)
            else:
                lengths.append(items[i].slot)

        summary = {
            "preset": args.preset, "aspect": args.aspect, "music": os.path.basename(music) if music else None,
            "bpm": round(60 / beat[0], 1) if beat else None, "duration_s": round(end_time, 2),
            "items": [{"file": it.notes[-1], "kind": it.kind, "on_screen_s": round(it.slot, 2),
                       "clip_start_s": round(it.start, 2) if it.kind == "video" else None,
                       "taken": it.taken.isoformat(timespec="minutes") if it.taken else None} for it in items],
        }
        if args.dry_run:
            print(json.dumps(summary, indent=2))
            return 0

        segs = []
        for i, it in enumerate(items):
            log(f"[{i + 1}/{n}] {it.kind} {it.notes[-1]} ({lengths[i]:.1f}s)")
            # Videos need T extra seconds of material for the overlap; clamp to what exists.
            L = lengths[i]
            if it.kind == "video" and it.start + L > it.duration:
                it.start = max(0.0, it.duration - L)
            segs.append(render_item(it, i, L, W, H, preset, workdir, args.clip_audio))

        log("assembling...")
        out = os.path.abspath(args.out)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        assemble(items, segs, lengths, preset, W, H, music, music_start, args.volume, args.clip_audio,
                 args.clip_volume, args.title, args.subtitle, args.end_text, out, end_time, T)
        summary["output"] = out
        summary["size_mb"] = round(os.path.getsize(out) / 1e6, 1)
        print(json.dumps(summary, indent=2))
        return 0
    finally:
        if args.keep_temp:
            log(f"temp files kept in {workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
