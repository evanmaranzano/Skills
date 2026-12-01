#!/usr/bin/env python3
"""Video judging helper (single-page award ceremony).

Usage:
    python judge.py --input <folder> --output <dir> [--awards a,b,c]

First run discovers video files in the input folder and prints a JSON summary.
The caller (agent) understands each video, writes comments and award assignments
into videos.json in the output directory. Second run reads videos.json, assigns
every video to exactly one award (round-robin when no awardId is given), copies
the videos next to the generated site, and produces a single index.html. Winners
are revealed by flipping an award card; clicking a specific winner opens a modal
detail panel that plays the video (falling back to the embedded cover image).
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    from PIL import Image
except ImportError:  # optional: covers/logos are embedded as-is without it
    Image = None

VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv", ".avi", ".webm")

DEFAULT_AWARD_TITLES = ["驭AI大师奖", "创意造梦师奖", "未来探索家奖"]

DEFAULT_AWARDS = [
    {"id": "ai-master", "title": "驭AI大师奖", "icon": "robot", "theme": "purple"},
    {"id": "creative-dreamer", "title": "创意造梦师奖", "icon": "planet", "theme": "coral"},
    {"id": "future-explorer", "title": "未来探索家奖", "icon": "rocket", "theme": "teal"},
]

DEFAULT_EVENT_LABEL = "摩力AI亲子公益沙龙"


LOGO_DIR = os.environ.get("VIDEO_JUDGES_LOGO_DIR", "").strip()
LOGO_PATHS = [
    (Path(LOGO_DIR) / "透明底人工智能加速中心logo.png", "人工智能加速中心"),
    (Path(LOGO_DIR) / "摩力创境透明底logo.png", "摩力创境"),
] if LOGO_DIR else []

MUSIC_PATH = Path(__file__).resolve().parent.parent / "assets" / "award-music.mp3"

COVER_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")

MIME_BY_EXTENSION = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def find_cover(video_path: Path, output_dir: Path) -> Path | None:
    """Return a user-provided cover named <video stem>.cover.<ext> if one exists."""
    for base in (output_dir, video_path.parent):
        for ext in COVER_EXTENSIONS:
            candidate = base / f"{video_path.stem}.cover{ext}"
            if candidate.is_file():
                return candidate
    return None


def load_cover_data(path: Path, max_width: int = 960) -> str | None:
    """Load a cover image and return it as a base64 data URI.

    With Pillow the image is downscaled and re-encoded as JPEG; without it the
    file is embedded as-is (frame extraction already caps the width).
    """
    try:
        if Image is not None:
            img = Image.open(path).convert("RGB")
            w, h = img.size
            if w > max_width:
                ratio = max_width / w
                img = img.resize((max_width, int(h * ratio)), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=82)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:image/jpeg;base64,{b64}"
        mime = MIME_BY_EXTENSION.get(path.suffix.lower(), "image/jpeg")
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except Exception as exc:
        print(f"Warning: could not load cover {path}: {exc}", file=sys.stderr)
        return None


def image_size(path: Path) -> tuple[int, int] | None:
    """Return (width, height) of a JPEG/PNG, via Pillow or stdlib header parsing."""
    try:
        if Image is not None:
            with Image.open(path) as img:
                return img.size
        data = path.read_bytes()
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        if data[:2] == b"\xff\xd8":  # JPEG: scan segments for a start-of-frame marker
            pos = 2
            while pos + 9 < len(data):
                if data[pos] != 0xFF:
                    pos += 1
                    continue
                marker = data[pos + 1]
                if marker in (0xC0, 0xC1, 0xC2):
                    height = int.from_bytes(data[pos + 5:pos + 7], "big")
                    width = int.from_bytes(data[pos + 7:pos + 9], "big")
                    return width, height
                if marker == 0x01 or 0xD0 <= marker <= 0xD9:
                    pos += 2
                    continue
                pos += 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
    except Exception:
        pass
    return None


def load_music_data() -> str | None:
    """Return the award BGM as a base64 data URI, or None when the asset is missing."""
    if not MUSIC_PATH.is_file():
        return None
    try:
        b64 = base64.b64encode(MUSIC_PATH.read_bytes()).decode("ascii")
        return f"data:audio/mpeg;base64,{b64}"
    except Exception as exc:
        print(f"Warning: could not load music {MUSIC_PATH}: {exc}", file=sys.stderr)
        return None


def extract_cover_frame(video_path: Path, work_dir: Path) -> Path | None:
    """Grab a frame at 1s (falling back to the first frame) scaled to <=960px wide."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    out_path = work_dir / f"{video_path.stem}.cover.jpg"
    base_cmd = [
        ffmpeg, "-y", "-v", "error",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", "scale='min(960,iw)':-2",
        "-q:v", "4",
        str(out_path),
    ]
    for seek in (["-ss", "1"], []):
        cmd = base_cmd[:2] + seek + base_cmd[2:]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=60)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
        if out_path.is_file() and out_path.stat().st_size > 0:
            return out_path
    return None


def probe_duration(video_path: Path) -> float | None:
    """Return the video duration in seconds via ffprobe, or None if unavailable."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        result = subprocess.run(
            [
                ffprobe, "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            check=True, capture_output=True, text=True, timeout=30,
        )
        return round(float(result.stdout.strip()), 1)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
        return None


def remove_white_background(img: "Image.Image") -> "Image.Image":
    """Make near-white pixels transparent; keeps saturated logos like orange text."""
    img = img.convert("RGBA")
    w, h = img.size
    out = Image.new("RGBA", (w, h))
    src = img.load()
    dst = out.load()
    threshold = 12000  # distance squared from white
    for y in range(h):
        for x in range(w):
            r, g, b, a = src[x, y]
            dist_sq = (255 - r) ** 2 + (255 - g) ** 2 + (255 - b) ** 2
            if dist_sq < threshold:
                dst[x, y] = (255, 255, 255, 0)
            else:
                dst[x, y] = (r, g, b, a)
    return out


def load_logo_data(path: Path, max_height: int = 120) -> str | None:
    """Load a logo image, resize it for display, and return a base64 data URI."""
    if not path.exists():
        return None
    try:
        if Image is None:
            mime = MIME_BY_EXTENSION.get(path.suffix.lower(), "image/png")
            b64 = base64.b64encode(path.read_bytes()).decode("ascii")
            return f"data:{mime};base64,{b64}"
        img = Image.open(path)
        had_alpha = img.mode in ("RGBA", "LA", "P")
        # Convert palette-with-transparency to RGBA without removing colors
        if img.mode == "P":
            img = img.convert("RGBA")
        elif img.mode not in ("RGBA", "LA"):
            img = img.convert("RGBA")

        # Resize first so background removal works on fewer pixels.
        w, h = img.size
        if h > max_height:
            ratio = max_height / h
            img = img.resize((int(w * ratio), max_height), Image.LANCZOS)

        # If the source had no alpha channel, it is likely a white-background
        # logo saved as RGB. Remove the white background so it blends in.
        if not had_alpha:
            img = remove_white_background(img)

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    except Exception as exc:
        print(f"Warning: could not load logo {path}: {exc}", file=sys.stderr)
        return None


def build_site_logos_html() -> str:
    """Build the top-left logo strip for the home page."""
    imgs = []
    for path, alt in LOGO_PATHS:
        data_uri = load_logo_data(path)
        if data_uri:
            imgs.append(f'<img src="{data_uri}" alt="{alt}" class="site-logo">')
    if not imgs:
        return ""
    return '<div class="site-logos">' + "".join(imgs) + '</div>'


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Judge a folder of videos and generate a single-page award HTML site."
    )
    parser.add_argument("--input", required=True, help="Folder containing video files (top level)")
    parser.add_argument("--output", required=True, help="Output directory for generated HTML files")
    parser.add_argument(
        "--awards",
        default=",".join(DEFAULT_AWARD_TITLES),
        help="Exactly three comma-separated award names",
    )
    parser.add_argument(
        "--event",
        default=DEFAULT_EVENT_LABEL,
        help="Event label shown in the badge at the top of the home page",
    )
    return parser.parse_args()


def discover_videos(input_dir: Path) -> list[dict[str, Any]]:
    """List top-level video files; each video is one participant."""
    videos: list[dict[str, Any]] = []
    entries = sorted(
        (e for e in input_dir.iterdir() if e.is_file() and e.suffix.lower() in VIDEO_EXTENSIONS),
        key=lambda e: e.name.lower(),
    )
    for i, entry in enumerate(entries):
        videos.append({
            "id": f"video-{i+1:03d}",
            "path": str(entry),
            "filename": entry.name,
            "title": entry.stem,
            "size": entry.stat().st_size,
            "duration": probe_duration(entry),
        })
    return videos


def print_discovery(videos: list[dict[str, Any]]) -> None:
    print("=== DISCOVERED VIDEOS ===")
    summary = []
    for v in videos:
        item: dict[str, Any] = {
            "id": v["id"],
            "file": v["filename"],
            "title": v["title"],
            "size_mb": round(v["size"] / (1024 * 1024), 1),
        }
        if v["duration"] is not None:
            item["duration_sec"] = v["duration"]
        summary.append(item)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def load_videos_json(output_dir: Path) -> dict[str, Any] | None:
    videos_path = output_dir / "videos.json"
    if not videos_path.exists():
        return None
    with open(videos_path, "r", encoding="utf-8") as f:
        return json.load(f)


def normalize_videos(
    data: dict[str, Any] | None,
    videos: list[dict[str, Any]],
    award_titles: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Merge videos.json entries with discovered videos and assign awards."""

    if data is None:
        data = {}

    entries_by_id: dict[str, dict[str, Any]] = {}
    raw_participants = data.get("participants", [])
    if isinstance(raw_participants, list):
        for entry in raw_participants:
            if isinstance(entry, dict) and entry.get("id"):
                entries_by_id[str(entry["id"])] = entry

    participants: list[dict[str, Any]] = []
    for video in videos:
        entry = entries_by_id.get(video["id"], {})
        participants.append({
            "id": video["id"],
            "path": video["path"],
            "filename": video["filename"],
            "title": str(entry.get("title") or video["title"]),
            "author": str(entry.get("author") or ""),
            "comment": str(entry.get("comment") or ""),
            "awardId": entry.get("awardId"),
        })

    input_awards: list[Any] = []
    raw_awards = data.get("awards", [])
    if isinstance(raw_awards, list):
        input_awards = raw_awards

    normalized_awards: list[dict[str, Any]] = []
    for i, title in enumerate(award_titles):
        base = DEFAULT_AWARDS[i % len(DEFAULT_AWARDS)].copy()
        user_award: dict[str, Any] = {}
        if i < len(input_awards) and isinstance(input_awards[i], dict):
            user_award = input_awards[i]
            base.update({k: v for k, v in user_award.items() if v is not None})
        if "title" not in user_award:
            base["title"] = title
        base.setdefault("id", f"award-{i+1:03d}")
        base.setdefault("icon", DEFAULT_AWARDS[i % len(DEFAULT_AWARDS)]["icon"])
        base.setdefault("theme", DEFAULT_AWARDS[i % len(DEFAULT_AWARDS)]["theme"])
        base["winnerIds"] = []
        normalized_awards.append(base)

    # Award references accept either the award id or its title.
    award_key_to_index: dict[str, int] = {}
    for i, award in enumerate(normalized_awards):
        award_key_to_index[str(award["id"])] = i
        award_key_to_index[str(award["title"])] = i

    claimed: set[str] = set()
    for participant in participants:
        ref = participant.get("awardId")
        if ref is None:
            continue
        index = award_key_to_index.get(str(ref))
        if index is None:
            print(
                f"Warning: unknown awardId {ref!r} for {participant['id']}, "
                "falling back to round-robin",
                file=sys.stderr,
            )
            continue
        normalized_awards[index]["winnerIds"].append(participant["id"])
        claimed.add(participant["id"])

    # Videos without a valid awardId are round-robined onto the least-filled award.
    for participant in participants:
        if participant["id"] in claimed:
            continue
        index = min(
            range(len(normalized_awards)),
            key=lambda i: (len(normalized_awards[i]["winnerIds"]), i),
        )
        normalized_awards[index]["winnerIds"].append(participant["id"])
        participant["awardId"] = normalized_awards[index]["id"]
        claimed.add(participant["id"])

    for participant in participants:
        ref = participant.get("awardId")
        index = award_key_to_index.get(str(ref)) if ref is not None else None
        if index is not None:
            participant["awardId"] = normalized_awards[index]["id"]

    return participants, normalized_awards


def escape_html(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


COMMON_CSS = r"""
* { margin: 0; padding: 0; box-sizing: border-box; }
html, body { height: 100%; }
body {
  background-color: #F4EFE6;
  background-image:
    radial-gradient(circle at 50% 0%, rgba(115, 87, 255, 0.14) 0%, transparent 42%),
    radial-gradient(circle at 12% 86%, rgba(255, 128, 102, 0.12) 0%, transparent 46%),
    radial-gradient(circle at 88% 84%, rgba(46, 196, 182, 0.12) 0%, transparent 46%),
    radial-gradient(circle at 50% 48%, rgba(214, 168, 60, 0.10) 0%, transparent 58%),
    linear-gradient(180deg, #FBF7F0 0%, #EDE5D7 100%);
  color: #3A335A;
  font-family: "Microsoft YaHei", "PingFang SC", system-ui, -apple-system, sans-serif;
  -webkit-font-smoothing: antialiased;
  overflow-x: hidden;
}
#bg-particles {
  position: fixed; inset: 0; pointer-events: none; z-index: 0;
}

.stage {
  position: absolute; top: 0; left: 0; width: 100%; height: 100%;
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  opacity: 0; pointer-events: none; transform: scale(0.96);
  transition: opacity 0.6s cubic-bezier(0.22, 1, 0.36, 1), transform 0.6s cubic-bezier(0.22, 1, 0.36, 1);
  z-index: 1;
  padding: clamp(10px, 1.5vh, 18px) clamp(14px, 2.5vw, 32px);
}
.stage.active { opacity: 1; pointer-events: auto; transform: scale(1); }

.stage-header {
  text-align: center;
  z-index: 2;
  margin-bottom: clamp(6px, 1.2vh, 14px);
  flex-shrink: 0;
}
.site-logos {
  position: absolute;
  top: clamp(14px, 2.5vh, 28px);
  left: clamp(16px, 3vw, 40px);
  display: flex; align-items: center; gap: clamp(0.6rem, 1.2vw, 1rem);
  z-index: 10;
  pointer-events: none;
}
.site-logo {
  height: clamp(36px, 5.5vh, 56px);
  width: auto;
  max-width: 180px;
  object-fit: contain;
  filter: drop-shadow(0 2px 6px rgba(58,51,90,0.18));
}
/* 摩力创境是方形 logo，单独放大以与横向的加速中心 logo 视觉平衡（LOGO_PATHS 第二个） */
.site-logos img:nth-child(2) { height: clamp(56px, 8.5vh, 88px); }
.event-badge {
  display: inline-flex; align-items: center; gap: 0.4rem;
  color: #B8860B;
  font-size: clamp(0.75rem, 1.3vw, 0.9rem);
  font-weight: 600;
  margin-bottom: 0.35rem;
  background: rgba(200, 144, 26, 0.08);
  border: 1px solid rgba(200, 144, 26, 0.30);
  border-radius: 999px;
  padding: 0.25rem 0.7rem;
}
.home-title {
  font-size: clamp(1.6rem, 3.5vw, 2.4rem);
  font-weight: 800;
  line-height: 1.15;
  letter-spacing: 0.04em;
  background: linear-gradient(to right, #9A7416 0%, #C8901A 45%, #9A7416 100%);
  -webkit-background-clip: text;
  background-clip: text;
  -webkit-text-fill-color: transparent;
  filter: drop-shadow(0 2px 6px rgba(200, 144, 26, 0.18));
  animation: titleFadeIn 0.8s ease-out;
}
.home-subtitle {
  font-size: clamp(0.9rem, 1.5vw, 1.1rem);
  color: rgba(58, 51, 90, 0.65);
  margin-top: 0.25rem;
  animation: titleFadeIn 0.8s ease-out 0.1s both;
}
@keyframes titleFadeIn {
  0% { opacity: 0; transform: translateY(20px); }
  100% { opacity: 1; transform: translateY(0); }
}

.main-area {
  width: 100%;
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  position: relative;
  z-index: 2;
  min-height: 0;
  gap: clamp(16px, 3vh, 32px);
}

.cards-container {
  display: flex; flex-wrap: wrap;
  justify-content: center; align-items: center;
  gap: clamp(0.8rem, 2vw, 1.8rem);
  perspective: 1200px;
  margin-bottom: 0;
  width: 100%;
  max-width: 1400px;
}

.card-wrap {
  width: clamp(260px, 28vw, 360px);
  height: clamp(380px, 54vh, 540px);
  position: relative;
  cursor: pointer;
  transition: transform 0.25s ease, opacity 0.35s ease;
  flex-shrink: 0;
}
.card-wrap:hover { transform: translateY(-6px); }
.card-wrap.flipped:hover { transform: translateY(-6px); }
.card-inner {
  position: relative; width: 100%; height: 100%;
  transform-style: preserve-3d;
  transition: transform 0.75s cubic-bezier(0.34, 1.56, 0.64, 1);
}
.card-inner.flipped { transform: rotateY(180deg); }
.card-face {
  position: absolute; inset: 0;
  border-radius: clamp(20px, 3vw, 28px);
  backface-visibility: hidden;
  display: flex; flex-direction: column;
  align-items: center; justify-content: center;
  padding: clamp(1rem, 2.5vh, 1.5rem); text-align: center;
  overflow: hidden;
  border: 1.5px solid rgba(58, 51, 90, 0.10);
  background: linear-gradient(158deg, #FFFFFF 0%, #FBF7F2 44%, #F4EFF8 100%);
  box-shadow:
    inset 0 1px 0 rgba(255,255,255,0.9),
    0 26px 60px rgba(58, 51, 90, 0.16),
    0 8px 20px rgba(58, 51, 90, 0.10);
}
.card-back {
  color: #3A335A;
  background:
    radial-gradient(circle at 50% 50%, rgba(58,51,90,0.06) 0%, transparent 36%),
    repeating-radial-gradient(circle at 50% 50%, rgba(58,51,90,0.045) 0px, rgba(58,51,90,0.045) 1px, transparent 1px, transparent 9px),
    linear-gradient(158deg, #FFFFFF, #FBF7F2);
}
.card-back::before {
  content: ''; position: absolute; inset: 0;
  background: radial-gradient(circle at 50% 50%, rgba(58,51,90,0.05) 0%, transparent 55%);
  pointer-events: none;
}
.card-back::after {
  content: ''; position: absolute;
  inset: 9px;
  border: 1px solid rgba(200, 144, 26, 0.22);
  border-radius: 16px;
  pointer-events: none;
}
.card-front {
  transform: rotateY(180deg);
  color: #3A335A;
  background: linear-gradient(158deg, #FFFFFF 0%, #FBF7F2 46%, #F4EFF8 100%);
  justify-content: flex-start;
  gap: 0.4rem;
}
.card-front::after {
  content: ''; position: absolute;
  inset: 9px;
  border: 1px solid rgba(200, 144, 26, 0.22);
  border-radius: 16px;
  pointer-events: none;
}
.card-icon { width: clamp(56px, 8vh, 76px); height: clamp(56px, 8vh, 76px); margin-bottom: 0.8rem; color: #3A335A; filter: drop-shadow(0 4px 8px rgba(58,51,90,0.18)); }
.card-award-name {
  font-size: clamp(1.3rem, 2.4vw, 1.9rem); font-weight: 800;
  margin-bottom: 0.4rem;
  line-height: 1.2;
}
.card-front .card-icon {
  width: clamp(38px, 5vh, 48px);
  height: clamp(38px, 5vh, 48px);
  margin-bottom: 0.1rem;
}
.card-front .card-award-name {
  font-size: clamp(1.05rem, 1.9vw, 1.4rem);
  margin-bottom: 0.15rem;
}
.card-hint {
  position: absolute;
  bottom: clamp(0.7rem, 1.8vh, 1.1rem);
  left: 50%;
  transform: translateX(-50%);
  font-size: 0.78rem;
  opacity: 0.7;
  color: rgba(58,51,90,0.55);
  white-space: nowrap;
}

.card-wrap[data-theme="purple"] .card-face {
  border-color: rgba(123, 92, 255, 0.45);
  box-shadow:
    inset 0 1px 0 rgba(255,255,255,0.9),
    0 26px 60px rgba(58, 51, 90, 0.16),
    0 10px 30px rgba(115, 87, 255, 0.20);
}
.card-wrap[data-theme="purple"] .card-back,
.card-wrap[data-theme="purple"] .card-front {
  background:
    radial-gradient(circle at 50% 50%, rgba(115,87,255,0.14) 0%, transparent 46%),
    repeating-radial-gradient(circle at 50% 50%, rgba(115,87,255,0.07) 0px, rgba(115,87,255,0.07) 1px, transparent 1px, transparent 9px),
    linear-gradient(158deg, #FFFFFF, #F6F2FF);
}
.card-wrap[data-theme="purple"] .card-award-name { color: #6B4EFF; }
.card-wrap[data-theme="purple"] .card-icon { color: #7B5CFF; }
.card-wrap[data-theme="coral"] .card-face {
  border-color: rgba(230, 120, 90, 0.45);
  box-shadow:
    inset 0 1px 0 rgba(255,255,255,0.9),
    0 26px 60px rgba(58, 51, 90, 0.16),
    0 10px 30px rgba(255, 128, 102, 0.20);
}
.card-wrap[data-theme="coral"] .card-back,
.card-wrap[data-theme="coral"] .card-front {
  background:
    radial-gradient(circle at 50% 50%, rgba(255,128,102,0.14) 0%, transparent 46%),
    repeating-radial-gradient(circle at 50% 50%, rgba(255,128,102,0.07) 0px, rgba(255,128,102,0.07) 1px, transparent 1px, transparent 9px),
    linear-gradient(158deg, #FFFFFF, #FFF4F0);
}
.card-wrap[data-theme="coral"] .card-award-name { color: #E15A28; }
.card-wrap[data-theme="coral"] .card-icon { color: #FF8055; }
.card-wrap[data-theme="teal"] .card-face {
  border-color: rgba(30, 180, 158, 0.45);
  box-shadow:
    inset 0 1px 0 rgba(255,255,255,0.9),
    0 26px 60px rgba(58, 51, 90, 0.16),
    0 10px 30px rgba(46, 196, 182, 0.20);
}
.card-wrap[data-theme="teal"] .card-back,
.card-wrap[data-theme="teal"] .card-front {
  background:
    radial-gradient(circle at 50% 50%, rgba(46,196,182,0.14) 0%, transparent 46%),
    repeating-radial-gradient(circle at 50% 50%, rgba(46,196,182,0.07) 0px, rgba(46,196,182,0.07) 1px, transparent 1px, transparent 9px),
    linear-gradient(158deg, #FFFFFF, #EEFAF7);
}
.card-wrap[data-theme="teal"] .card-award-name { color: #118A75; }
.card-wrap[data-theme="teal"] .card-icon { color: #1FB39B; }

.winner-list {
  width: 100%;
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 0.3rem;
  margin-top: 0.15rem;
  overflow-y: auto;
  padding-right: 0.15rem;
}
.winner-item {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 0.55rem;
  border: 1px solid rgba(58, 51, 90, 0.12);
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.72);
  color: #3A335A;
  padding: 0.3rem 0.6rem;
  text-align: left;
  cursor: pointer;
  transition: background 0.2s ease, border-color 0.2s ease, transform 0.2s ease;
}
.winner-item:hover, .winner-item:focus-visible {
  background: rgba(200, 144, 26, 0.16);
  border-color: rgba(200, 144, 26, 0.50);
  transform: translateY(-1px);
  outline: none;
}
.winner-item-cover {
  width: 52px;
  height: 30px;
  border-radius: 6px;
  object-fit: cover;
  flex-shrink: 0;
  border: 1px solid rgba(58, 51, 90, 0.12);
  background: rgba(58, 51, 90, 0.06);
}
/* Portrait (9:16) covers get a tall thumbnail instead of a cropped wide one */
.winner-item-cover.portrait {
  width: 24px;
  height: 42px;
}
.winner-item-text { min-width: 0; flex: 1; }
.winner-item-name {
  display: block;
  font-size: 0.88rem;
  font-weight: 800;
  line-height: 1.2;
}
.winner-item-project {
  display: block;
  margin-top: 0.08rem;
  color: rgba(58, 51, 90, 0.60);
  font-size: 0.7rem;
  line-height: 1.15;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.winner-list-empty {
  color: rgba(58, 51, 90, 0.55);
  font-size: 0.9rem;
  padding: 0.8rem 0;
}
.card-hint-front { font-size: 0.72rem; opacity: 0.7; color: rgba(58,51,90,0.5); margin-top: auto; }

.confetti {
  position: fixed; width: 10px; height: 10px; pointer-events: none; z-index: 50;
  animation: confettiFall 2.4s ease-out forwards;
}
@keyframes confettiFall {
  0% { transform: translateY(-10vh) rotate(0deg); opacity: 1; }
  100% { transform: translateY(110vh) rotate(720deg); opacity: 0; }
}

/* ===== Detail modal: dimmed blurred backdrop + centered two-column panel ===== */
.detail-stage {
  position: fixed; inset: 0; z-index: 40;
  display: flex; align-items: center; justify-content: center;
  background: rgba(54, 48, 82, 0.45);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  opacity: 0; pointer-events: none;
  transition: opacity 0.35s ease;
  padding: clamp(12px, 2.5vw, 22px);
}
.detail-stage.active { opacity: 1; pointer-events: auto; }

.detail-panel {
  --ac: #6B4EFF;
  position: relative;
  display: flex; align-items: stretch;
  width: min(1120px, 96vw);
  max-height: 94vh;
  overflow: auto;
  background: linear-gradient(145deg, #FFFFFF, #FBF7F0);
  color: #3A335A;
  border-radius: 24px;
  border: 1px solid rgba(58, 51, 90, 0.10);
  box-shadow: 0 40px 90px rgba(30, 20, 50, 0.45);
}
.detail-stage.active .detail-panel { animation: panelPop 0.5s cubic-bezier(0.18, 0.9, 0.3, 1.15); }
@keyframes panelPop {
  from { transform: scale(0.9) translateY(20px); opacity: 0; }
  to { transform: scale(1) translateY(0); opacity: 1; }
}
@media (max-width: 820px) {
  .detail-panel { flex-direction: column; }
  .info-side { flex: none; }
}

/* Left column: award chip, winner name, divider, judge comment */
.info-side {
  flex: 0 0 400px;
  max-width: 100%;
  padding: 50px 34px 40px;
  position: relative;
  display: flex; flex-direction: column; justify-content: center;
}
.info-side::before {
  content: ''; position: absolute; top: 0; bottom: 0; right: 0; width: 1px;
  background: linear-gradient(180deg, transparent, rgba(58, 51, 90, 0.12), transparent);
}
@media (max-width: 820px) {
  .info-side::before { display: none; }
}
.award-chip {
  display: inline-flex; align-items: center; gap: 8px; align-self: flex-start;
  font-size: 0.88rem; font-weight: 700; color: var(--ac);
  background: #FFFFFF;
  border: 1px solid var(--ac);
  padding: 0.45rem 1rem; border-radius: 999px;
  box-shadow: 0 4px 12px rgba(58, 51, 90, 0.08);
  margin-bottom: 1.4rem;
}
.winner-label {
  font-size: 0.75rem; color: rgba(58, 51, 90, 0.55);
  letter-spacing: 4px; margin-bottom: 0.4rem;
}
.winner-name {
  font-size: clamp(1.5rem, 3vw, 2.2rem); font-weight: 800;
  line-height: 1.15; letter-spacing: 1px;
}
.winner-author {
  font-size: 0.95rem; font-weight: 700; color: var(--ac);
  margin-top: 0.6rem; letter-spacing: 1px;
}
.info-divider {
  height: 1px; margin: 1.4rem 0;
  background: linear-gradient(90deg, #C8901A, transparent);
}
.comment-title {
  font-size: 0.85rem; font-weight: 700; letter-spacing: 3px;
  margin-bottom: 0.7rem; color: #3A335A;
}
.comment-title i { font-style: normal; color: #C8901A; }
.comment-text { font-size: 0.92rem; line-height: 2; color: rgba(58, 51, 90, 0.78); }

/* Right column: dark media stage; media keeps its real aspect ratio */
.media-side {
  flex: 1 1 auto; min-width: 0;
  display: flex; align-items: center; justify-content: center;
  padding: 20px;
  background:
    radial-gradient(700px 500px at 50% 30%, rgba(255, 255, 255, 0.06), transparent 60%),
    #221D38;
}
.media-side video, .media-side img {
  display: block;
  border-radius: 12px;
  box-shadow: 0 18px 50px rgba(0, 0, 0, 0.5);
  max-width: 100%; max-height: 82vh;
  width: auto; height: auto;
  object-fit: contain;
  background: #000;
  outline: none;
}
/* hidden 属性会被上面的 display:block 覆盖，需显式恢复隐藏 */
.media-side video[hidden], .media-side img[hidden] { display: none; }

/* Back / close buttons floating over the panel */
.detail-back, .detail-close {
  position: absolute; top: 14px; z-index: 5; cursor: pointer;
  border: none; font-family: inherit;
  background: rgba(255, 255, 255, 0.65);
  color: #3A335A;
  opacity: 0.75;
  transition: opacity 0.2s, background 0.2s, transform 0.25s;
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
}
.detail-back {
  left: 14px;
  border-radius: 999px;
  padding: 0.5rem 1rem;
  font-size: 0.85rem; letter-spacing: 1px;
}
.detail-close {
  right: 14px;
  width: 38px; height: 38px; border-radius: 50%;
  font-size: 18px; line-height: 1;
}
.detail-back:hover, .detail-close:hover { opacity: 1; background: rgba(255, 255, 255, 0.95); }
.detail-close:hover { transform: rotate(90deg); }

@media (max-height: 820px) {
  .home-title { font-size: clamp(1.5rem, 3.2vw, 2.2rem); }
  .card-wrap { width: clamp(240px, 26vw, 320px); height: clamp(340px, 50vh, 460px); }
  .card-icon { width: clamp(48px, 7vh, 64px); height: clamp(48px, 7vh, 64px); }
  .winner-list { gap: 0.25rem; }
}

@media (max-height: 700px) {
  .card-wrap { width: clamp(220px, 24vw, 280px); height: clamp(300px, 46vh, 400px); }
  .card-icon { width: clamp(44px, 6.5vh, 56px); height: clamp(44px, 6.5vh, 56px); }
  .winner-list { gap: 0.2rem; }
}

@media (max-width: 700px) {
  html, body { overflow-y: auto; }
  .stage { position: relative; min-height: 100vh; height: auto; padding: 14px 16px; }
  .cards-container { flex-direction: column; gap: 1rem; }
  .card-wrap { width: min(100%, 420px); height: clamp(420px, 70vh, 560px); }
}
"""


COMMON_BG_JS = r"""
function initBackground() {
  const svgNS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(svgNS, 'svg');
  svg.id = 'bg-particles';
  svg.setAttribute('viewBox', '0 0 100 100');
  svg.setAttribute('preserveAspectRatio', 'xMidYMid slice');

  const defs = document.createElementNS(svgNS, 'defs');
  defs.innerHTML = `
    <filter id="particleGlow" x="-50%" y="-50%" width="200%" height="200%">
      <feGaussianBlur stdDeviation="0.5" result="blur"/>
      <feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>
    </filter>
    <radialGradient id="centerGlow" cx="50%" cy="50%" r="70%">
      <stop offset="0%" stop-color="#7357FF" stop-opacity="0.10"/>
      <stop offset="45%" stop-color="#FF8066" stop-opacity="0.05"/>
      <stop offset="100%" stop-color="#10142F" stop-opacity="0"/>
    </radialGradient>
  `;
  svg.appendChild(defs);

  const glowRect = document.createElementNS(svgNS, 'rect');
  glowRect.setAttribute('x', '0'); glowRect.setAttribute('y', '0');
  glowRect.setAttribute('width', '100'); glowRect.setAttribute('height', '100');
  glowRect.setAttribute('fill', 'url(#centerGlow)');
  svg.appendChild(glowRect);

  const colors = ['#FFD66B', '#FF8066', '#7357FF'];
  for (let i = 0; i < 20; i++) {
    const x = 2 + Math.random() * 96;
    const y = 5 + Math.random() * 90;
    const r = 0.15 + Math.random() * 0.6;
    const delay = Math.random() * 7;
    const duration = 8 + Math.random() * 6;
    const rise = 12 + Math.random() * 12;
    const color = colors[i % colors.length];
    const circle = document.createElementNS(svgNS, 'circle');
    circle.setAttribute('cx', x);
    circle.setAttribute('cy', y);
    circle.setAttribute('r', r);
    circle.setAttribute('fill', color);
    circle.setAttribute('opacity', '0');
    circle.setAttribute('filter', 'url(#particleGlow)');
    const animY = document.createElementNS(svgNS, 'animate');
    animY.setAttribute('attributeName', 'cy');
    animY.setAttribute('values', `${y};${Math.max(2, y - rise)};${y}`);
    animY.setAttribute('dur', `${duration}s`);
    animY.setAttribute('repeatCount', 'indefinite');
    animY.setAttribute('begin', `${delay}s`);
    const animOp = document.createElementNS(svgNS, 'animate');
    animOp.setAttribute('attributeName', 'opacity');
    animOp.setAttribute('values', '0;0.25;0');
    animOp.setAttribute('dur', `${duration}s`);
    animOp.setAttribute('repeatCount', 'indefinite');
    animOp.setAttribute('begin', `${delay}s`);
    circle.appendChild(animY);
    circle.appendChild(animOp);
    svg.appendChild(circle);
  }
  document.body.appendChild(svg);
}
initBackground();
"""


SINGLE_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>视频作品颁奖典礼</title>
<style>
{{COMMON_CSS}}
</style>
</head>
<body>
{{AUDIO_TAG}}
<div id="home" class="stage active">
  {{SITE_LOGOS}}
  <header class="stage-header">
    <div class="event-badge">
      <svg width="16" height="16" viewBox="0 0 64 64" style="vertical-align:-3px">
        <path d="M16 12 L48 12 L48 18 C48 30 40 38 32 38 C24 38 16 30 16 18 Z" fill="currentColor"/>
        <rect x="28" y="38" width="8" height="10" fill="currentColor"/>
        <rect x="22" y="48" width="20" height="4" rx="2" fill="currentColor"/>
      </svg>
      {{EVENT_LABEL}}
    </div>
    <h1 class="home-title">小小视频创作家</h1>
    <h2 class="home-subtitle">视频作品颁奖典礼</h2>
  </header>

  <main class="main-area">
    <div class="cards-container" id="cardsContainer"></div>
  </main>

</div>

<div id="detail" class="detail-stage">
  <div class="detail-panel" id="detailPanel">
    <button class="detail-back" id="backBtn">‹ 返回</button>
    <button class="detail-close" id="closeBtn" title="关闭">✕</button>

    <div class="info-side">
      <span class="award-chip" id="detailAwardChip">奖项</span>
      <div class="winner-label">获 奖 作 品</div>
      <div class="winner-name" id="detailTitle">视频</div>
      <div class="winner-author" id="detailAuthor" hidden></div>
      <div class="info-divider"></div>
      <div class="comment-title"><i>✦</i> 评委寄语 <i>✦</i></div>
      <p class="comment-text" id="detailComment"></p>
    </div>

    <div class="media-side">
      <video id="detailVideo" muted loop playsinline autoplay controls hidden></video>
      <img id="detailCover" alt="视频封面" hidden>
    </div>
  </div>
</div>

<script>
const AWARDS = {{AWARD_DATA}};

const THEME_COLORS = { purple: '#6B4EFF', coral: '#E15A28', teal: '#118A75' };

const cardsContainer = document.getElementById('cardsContainer');
const detailStage = document.getElementById('detail');
const detailPanel = document.getElementById('detailPanel');
let isRevealing = false;
let currentCardIndex = null;

// Award BGM: try autoplay immediately; if the browser blocks it, start on the
// first user interaction (e.g. the first card flip) and loop forever after.
(function initBgm() {
  const bgm = document.getElementById('bgm');
  if (!bgm) return;
  const tryPlay = () => {
    bgm.play().then(() => {
      document.removeEventListener('pointerdown', tryPlay);
      document.removeEventListener('keydown', tryPlay);
    }).catch(() => {});
  };
  tryPlay();
  document.addEventListener('pointerdown', tryPlay);
  document.addEventListener('keydown', tryPlay);
})();

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function createSvgSprite() {
  const svgNS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(svgNS, 'svg');
  svg.style.display = 'none';
  svg.innerHTML = `
    <symbol id="icon-robot" viewBox="0 0 64 64">
      <rect x="18" y="14" width="28" height="36" rx="6" fill="currentColor"/>
      <circle cx="26" cy="28" r="3" fill="#10142F"/>
      <circle cx="38" cy="28" r="3" fill="#10142F"/>
      <rect x="24" y="38" width="16" height="4" rx="2" fill="#10142F"/>
      <rect x="28" y="6" width="8" height="10" rx="2" fill="currentColor"/>
    </symbol>
    <symbol id="icon-planet" viewBox="0 0 64 64">
      <circle cx="32" cy="32" r="14" fill="currentColor"/>
      <ellipse cx="32" cy="32" rx="22" ry="8" fill="none" stroke="currentColor" stroke-width="3" transform="rotate(-20 32 32)"/>
    </symbol>
    <symbol id="icon-rocket" viewBox="0 0 64 64">
      <path d="M32 8 L42 36 L32 32 L22 36 Z" fill="currentColor"/>
      <circle cx="32" cy="26" r="4" fill="#10142F"/>
      <path d="M26 38 L22 50 L28 42 Z" fill="currentColor"/>
      <path d="M38 38 L42 50 L36 42 Z" fill="currentColor"/>
    </symbol>
  `;
  document.body.appendChild(svg);
}

function createConfetti() {
  const colors = ['#FFD66B', '#FF8066', '#7357FF', '#2EC4B6', '#F8F7FF'];
  for (let i = 0; i < 30; i++) {
    const c = document.createElement('div');
    c.className = 'confetti';
    c.style.left = (10 + Math.random() * 80) + 'vw';
    c.style.background = colors[Math.floor(Math.random() * colors.length)];
    c.style.animationDuration = (1.8 + Math.random() * 0.6) + 's';
    c.style.transform = `rotate(${Math.random() * 360}deg)`;
    document.body.appendChild(c);
    setTimeout(() => c.remove(), 2600);
  }
}

// Adapt the video element to its real aspect ratio: portrait stays uncropped.
function adaptVideo(video) {
  const vw = video.videoWidth, vh = video.videoHeight;
  if (!vw || !vh) return;
  video.style.aspectRatio = vw + ' / ' + vh;
}

function showDetail(awardIndex, winnerIndex) {
  const award = AWARDS[awardIndex];
  const data = award && award.winners ? award.winners[winnerIndex] : null;
  if (!award || !data) return;
  currentCardIndex = awardIndex;
  detailPanel.style.setProperty('--ac', THEME_COLORS[award.theme] || THEME_COLORS.purple);
  document.getElementById('detailAwardChip').textContent = award.award;
  document.getElementById('detailTitle').textContent = '《' + data.title + '》';
  const authorEl = document.getElementById('detailAuthor');
  if (data.author) {
    authorEl.textContent = '作者：' + data.author;
    authorEl.hidden = false;
  } else {
    authorEl.hidden = true;
  }
  document.getElementById('detailComment').textContent = data.comment || '这段视频给大家带来了惊喜！';

  const video = document.getElementById('detailVideo');
  const cover = document.getElementById('detailCover');
  const showCoverFallback = () => {
    video.pause();
    video.removeAttribute('src');
    video.load();
    video.hidden = true;
    if (data.cover) {
      cover.src = data.cover;
      cover.alt = data.title + ' 封面';
      cover.hidden = false;
    } else {
      cover.hidden = true;
    }
  };
  if (data.video) {
    cover.hidden = true;
    video.hidden = false;
    video.onloadedmetadata = () => adaptVideo(video);
    video.onerror = showCoverFallback;
    video.src = encodeURI(data.video);
    video.load();
    video.play().catch(() => {});
  } else {
    showCoverFallback();
  }

  detailStage.classList.add('active');
}

function hideDetail() {
  detailStage.classList.remove('active');
  const video = document.getElementById('detailVideo');
  video.pause();
  video.removeAttribute('src');
  video.load();
  if (currentCardIndex !== null) {
    const card = document.getElementById('card-' + currentCardIndex);
    if (card) card.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
}

function createCard(award, index) {
  const wrap = document.createElement('div');
  wrap.className = 'card-wrap';
  wrap.id = 'card-' + index;
  wrap.dataset.theme = award.theme;
  wrap.setAttribute('aria-label', award.award + '，点击揭晓获奖视频');
  wrap.innerHTML = `
    <div class="card-inner">
      <div class="card-face card-back">
        <svg class="card-icon"><use href="#icon-${escapeHtml(award.icon)}"></use></svg>
        <div class="card-award-name">${escapeHtml(award.award)}</div>
        <div class="card-hint">点击揭晓</div>
      </div>
      <div class="card-face card-front">
        <svg class="card-icon"><use href="#icon-${escapeHtml(award.icon)}"></use></svg>
        <div class="card-award-name">${escapeHtml(award.award)}</div>
        <div class="winner-list" aria-label="${escapeHtml(award.award)}获奖视频名单"></div>
        <div class="card-hint-front">点击具体视频查看详情</div>
      </div>
    </div>
  `;
  const winnerList = wrap.querySelector('.winner-list');
  if (!award.winners.length) {
    const empty = document.createElement('div');
    empty.className = 'winner-list-empty';
    empty.textContent = '暂无获奖视频';
    winnerList.appendChild(empty);
  } else {
    award.winners.forEach((winner, winnerIndex) => {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'winner-item';
      item.setAttribute('aria-label', winner.title + '，查看详情');
      const name = document.createElement('span');
      name.className = 'winner-item-name';
      name.textContent = '《' + winner.title + '》';
      const comment = document.createElement('span');
      comment.className = 'winner-item-project';
      comment.textContent = winner.comment || '';
      const text = document.createElement('span');
      text.className = 'winner-item-text';
      text.append(name, comment);
      if (winner.cover) {
        const thumb = document.createElement('img');
        thumb.className = 'winner-item-cover' + (winner.portrait ? ' portrait' : '');
        thumb.src = winner.cover;
        thumb.alt = '';
        item.append(thumb, text);
      } else {
        item.append(text);
      }
      item.addEventListener('click', event => {
        event.stopPropagation();
        showDetail(index, winnerIndex);
      });
      winnerList.appendChild(item);
    });
  }
  wrap.addEventListener('click', () => {
    if (isRevealing) return;
    const inner = wrap.querySelector('.card-inner');
    if (!wrap.classList.contains('flipped')) {
      isRevealing = true;
      wrap.classList.add('flipped');
      inner.classList.add('flipped');
      wrap.setAttribute('aria-label', award.award + '，已揭晓，点击获奖视频查看详情');
      createConfetti();
      setTimeout(() => { isRevealing = false; }, 800);
    }
  });
  return wrap;
}

document.getElementById('backBtn').addEventListener('click', hideDetail);
document.getElementById('closeBtn').addEventListener('click', hideDetail);
detailStage.addEventListener('click', (e) => {
  if (e.target === detailStage) hideDetail();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') hideDetail();
});
window.addEventListener('resize', () => {
  const video = document.getElementById('detailVideo');
  if (video && video.videoWidth) adaptVideo(video);
});

createSvgSprite();
AWARDS.forEach((award, i) => cardsContainer.appendChild(createCard(award, i)));

{{COMMON_BG_JS}}
</script>
</body>
</html>
"""


def generate_html(
    participants: list[dict[str, Any]],
    awards: list[dict[str, Any]],
    output_dir: Path,
    event_label: str = DEFAULT_EVENT_LABEL,
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)

    # Clean up old detail pages from previous versions
    for old in output_dir.glob("detail-*.html"):
        old.unlink(missing_ok=True)

    # Copy the videos next to index.html so the detail modal can play them via
    # relative paths; the embedded covers remain the offline fallback.
    video_file_by_id: dict[str, str] = {}
    for participant in participants:
        src = Path(participant["path"])
        if not src.is_file():
            continue
        dest = output_dir / src.name
        try:
            if not dest.exists() or dest.stat().st_size != src.stat().st_size:
                shutil.copy2(src, dest)
            video_file_by_id[participant["id"]] = src.name
        except OSError as exc:
            print(f"Warning: could not copy video {src}: {exc}", file=sys.stderr)

    # Resolve covers: user-provided <name>.cover.<ext> first, then an
    # ffmpeg-extracted frame; videos get no cover when neither works.
    # Cover orientation is recorded so the page can render 9:16 uncropped.
    cover_by_id: dict[str, str] = {}
    portrait_by_id: dict[str, bool] = {}
    work_dir = Path(tempfile.mkdtemp(prefix="video-judges-"))
    try:
        for participant in participants:
            video_path = Path(participant["path"])
            cover_path = find_cover(video_path, output_dir)
            if cover_path is None:
                cover_path = extract_cover_frame(video_path, work_dir)
            if cover_path is None:
                continue
            cover_uri = load_cover_data(cover_path)
            if cover_uri:
                cover_by_id[participant["id"]] = cover_uri
                size = image_size(cover_path)
                if size is not None:
                    portrait_by_id[participant["id"]] = size[1] > size[0]
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    participant_by_id = {participant["id"]: participant for participant in participants}
    award_data: list[dict[str, Any]] = []
    for award in awards:
        winners: list[dict[str, Any]] = []
        for winner_id in award.get("winnerIds", []):
            winner = participant_by_id.get(winner_id)
            if winner is None:
                continue
            winners.append({
                "id": winner["id"],
                "title": winner["title"],
                "author": winner["author"],
                "comment": winner["comment"],
                "video": video_file_by_id.get(winner["id"]),
                "cover": cover_by_id.get(winner["id"]),
                "portrait": portrait_by_id.get(winner["id"], False),
            })
        award_data.append({
            "award": award["title"],
            "icon": award.get("icon", "robot"),
            "theme": award.get("theme", "purple"),
            "winners": winners,
        })

    music_uri = load_music_data()
    audio_tag = (
        f'<audio id="bgm" loop preload="auto" src="{music_uri}"></audio>'
        if music_uri else ""
    )

    html = SINGLE_TEMPLATE
    html = html.replace("{{COMMON_CSS}}", COMMON_CSS)
    html = html.replace("{{AUDIO_TAG}}", audio_tag)
    html = html.replace("{{SITE_LOGOS}}", build_site_logos_html())
    html = html.replace("{{AWARD_DATA}}", json.dumps(award_data, ensure_ascii=False))
    html = html.replace("{{COMMON_BG_JS}}", COMMON_BG_JS)
    safe_label = event_label.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    html = html.replace("{{EVENT_LABEL}}", safe_label)
    (output_dir / "index.html").write_text(html, encoding="utf-8")

    # Write videos.json backup with normalized award assignments
    backup = {
        "version": 1,
        "participants": [
            {
                "id": p["id"],
                "title": p["title"],
                "author": p["author"],
                "comment": p["comment"],
                "awardId": p["awardId"],
            }
            for p in participants
        ],
        "awards": [
            {"id": a["id"], "title": a["title"], "icon": a["icon"], "theme": a["theme"]}
            for a in awards
        ],
    }
    (output_dir / "videos.json").write_text(
        json.dumps(backup, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return output_dir / "index.html"


def main() -> None:
    args = parse_args()
    input_path = Path(args.input).expanduser().resolve()
    output_dir = Path(args.output).expanduser().resolve()
    award_titles = [a.strip() for a in args.awards.split(",") if a.strip()]
    if len(award_titles) != 3:
        raise ValueError("--awards must contain exactly three award names")

    if not input_path.is_dir():
        raise FileNotFoundError(f"Input folder not found: {input_path}")

    if output_dir == input_path or input_path in output_dir.parents:
        raise ValueError("--output must not be the input folder or nested inside it")

    videos = discover_videos(input_path)
    if not videos:
        raise ValueError(
            "No video files found at the top level of the input folder. "
            f"Supported extensions: {', '.join(VIDEO_EXTENSIONS)}"
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    data = load_videos_json(output_dir)

    if data is None:
        print_discovery(videos)
        print("\n=== NEXT STEPS ===")
        print("Understand each video (understand-video-cloud skill, or the Qwen3.8-27B")
        print("frame-extraction fallback), write a short Chinese comment per video, and")
        print(f"save everything to: {output_dir / 'videos.json'}")
        example_participants = []
        example_award_ids = [a["id"] for a in DEFAULT_AWARDS]
        for i, v in enumerate(videos):
            example_participants.append({
                "id": v["id"],
                "title": v["title"],
                "author": "",
                "comment": "……这里写 2-4 句评价/颁奖词……",
                "awardId": example_award_ids[i % len(example_award_ids)],
            })
        print("\nExample videos.json:")
        print(json.dumps({
            "participants": example_participants,
            "awards": [
                {"id": "ai-master", "title": award_titles[0]},
                {"id": "creative-dreamer", "title": award_titles[1]},
                {"id": "future-explorer", "title": award_titles[2]},
            ],
        }, ensure_ascii=False, indent=2))
        print("\nawardId may be omitted: videos are then round-robined evenly across awards.")
        return

    participants, awards = normalize_videos(data, videos, award_titles)
    output_path = generate_html(participants, awards, output_dir, event_label=args.event)

    print(f"Generated award site: {output_dir}")
    print(f"Home page: {output_path}")
    print("\nAwards:")
    participants_by_id = {participant["id"]: participant for participant in participants}
    for award in awards:
        winners = [
            participants_by_id[wid]
            for wid in award.get("winnerIds", [])
            if wid in participants_by_id
        ]
        if winners:
            names = ", ".join(f"《{winner['title']}》" for winner in winners)
            print(f"  {award['title']}: {names}")
        else:
            print(f"  {award['title']}: 无获奖视频")


if __name__ == "__main__":
    main()
