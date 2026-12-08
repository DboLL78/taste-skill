---
name: reel-collage
description: Turn a batch of uploaded photos and video clips into a finished vertical recap reel (MP4) with music, beat-synced cuts, slow photo zooms, transitions and an optional title — like a CapCut template. Use when the user uploads several photos/videos and asks for a reel, recap, montage, collage, slideshow, TikTok, Instagram Reel, YouTube Short, or "edit these into a video", especially family, vacation and travel recaps.
---

# Reel Collage

Make a social-ready recap video from the user's own photos and clips with one
script: `scripts/make_reel.py`. It needs `ffmpeg` and `ffprobe`; Pillow and
numpy are used when present (photo rotation/dates, beat detection).

## Workflow

1. **Find the files.** In the Claude app, uploads are usually in
   `/mnt/user-data/uploads/`. List them. Photos and clips are the content; an
   audio file (mp3, m4a, wav...) is the song. If there are under 3 media files,
   ask for more before rendering.
2. **Fill in the brief from the message, ask only if it is missing and matters.**
   Defaults are fine for everything; don't interrogate. Infer:
   - `--title` / `--subtitle`: from the place and time they mention ("Bora Bora",
     "Summer 2026"). No title if they gave no hint.
   - `--preset`: `chill` (default, warm family/travel recap, ~3 s per photo),
     `upbeat` (fast, hype, kids' parties, spring break), `cinematic` (slow,
     moody, landscapes, anniversaries).
   - `--aspect`: `9:16` (default: Reels, TikTok, Shorts), `4:5` (Instagram feed),
     `1:1`, `16:9` (YouTube, TV).
   - `--clip-audio`: add when clips have sound worth keeping (kids talking,
     cheering, waves). Music ducks under it automatically.
   - `--max-duration`: they named a length, or keep the preset default (chill 45 s,
     upbeat 30 s, cinematic 60 s).
   - `--order given`: if they said "in this order"; otherwise date taken.
3. **Plan first:** run with `--dry-run` and read the JSON (bpm, length, each
   item's time on screen). Fix obvious problems (a 2-minute clip only getting
   1 s, total far from what they asked) by changing flags.
4. **Render** to `/mnt/user-data/outputs/<short-name>.mp4` (or the working
   directory outside the Claude app), then present the file.
5. **Report in 2-3 lines:** length, song tempo, what you chose (preset, title),
   and offer one or two concrete tweaks ("want it faster, or the beach clip
   first?"). Re-render on request; it takes well under a minute for ~20 items.

```bash
python3 scripts/make_reel.py /mnt/user-data/uploads \
  --title "Bora Bora" --subtitle "Summer 2026" --end-text "Until next time" \
  --preset chill --out /mnt/user-data/outputs/bora-bora-reel.mp4
```

Pass a folder or individual files. If the song is in the folder it is picked
up; or pass `--music song.mp3`, with `--music-start 42` to begin at the chorus.

## What the script does

- Photos: EXIF rotation, slow zoom in/out with a slight drift.
- Clips: skips the shaky first 15%, trims to the slot.
- Anything that doesn't fit the frame gets a blurred, darkened copy behind it
  instead of black bars.
- With music: detects tempo, snaps every cut to the beat, starts on a downbeat,
  fades music in/out. Without numpy it uses steady pacing.
- Transitions and a light color grade per preset; title over the first ~3 s,
  end text over the last ~2 s, fade to black at the end.
- Output: H.264/AAC MP4, 30 fps, `+faststart` (plays and posts everywhere).

## Things to tell the user when they come up

- **Music rights:** a commercial song baked into the file can get the post
  muted or limited. For Reels/TikTok, the reliable move is to render with no
  song (or a royalty-free one) and add the trending sound in the app.
- **iPhone HEIC photos** may not open. If a photo is skipped as unreadable,
  ask them to share it as JPEG (iPhone: Settings → Camera → Formats → Most
  Compatible, or share via "Options → Most Compatible").
- **Big videos:** upload limits apply per file. Long 4K clips should be
  trimmed in the Photos app first; the reel only uses a few seconds of each.
- **Order** is by date taken when the files carry it; otherwise upload order.

## Troubleshooting

- `ffmpeg is not installed`: try `apt-get install -y ffmpeg` or
  `pip install imageio-ffmpeg` and put its binary on PATH; if neither works,
  say so plainly.
- Slow environment: lower `--max-duration` or use fewer items.
- `--keep-temp` keeps the per-item segments for debugging.
