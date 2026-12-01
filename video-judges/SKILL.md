---
name: video-judges
description: 对一个文件夹里的视频（.mp4/.mov/.mkv 等）做内容理解并评奖：先用 understand-video-cloud skill 识别视频内容（失败回退 Qwen3.8-27B 抽帧识别），再为每个视频写中文评价/颁奖词并分配到驭AI大师奖、创意造梦师奖、未来探索家奖，最后生成单文件 3D 翻卡颁奖典礼 HTML（详情模态窗可直接播放视频）。无评分、无改进意见。
user-invocable: true
---

# Video Judges

## Overview

A reusable skill that judges a folder of videos and generates an animated HTML award site.

The input is a local folder whose **top-level video files** (`.mp4` / `.mov` / `.mkv` / `.avi` / `.webm`) are the entries — one video per participant. The calling agent understands each video's content, writes a short encouraging Chinese comment (评价/颁奖词) per video, and assigns each video to exactly one of three awards. The helper script then renders an interactive single-page site with three 3D award cards and a modal detail view that plays the actual video. An award may have multiple winners.

There are **no scores, no score labels, no improvement suggestions** — only comments and award assignments.

## When to Use

- You have a folder of videos (AI-generated clips, submissions, contest entries) that need to be judged and celebrated.
- The final deliverable is a browser-viewable HTML award ceremony.

## When Not to Use

- Entries are not video files (for children's game/code projects use `children-game-judges`).
- You need numeric scoring or a spreadsheet of results.
- You need real-time voting or audience interaction.

## Arguments

| Argument | Required | Default | Description |
|---|---|---|---|
| `--input` | Yes | — | Folder containing video files (only the top level is scanned) |
| `--output` | Yes | — | Output directory where the HTML site will be written |
| `--awards` | No | `驭AI大师奖,创意造梦师奖,未来探索家奖` | Exactly three comma-separated award names |
| `--event` | No | `摩力AI亲子公益沙龙` | Event label shown in the badge at the top of the home page |

## Workflow

### 1. Discovery

Run the helper script in discovery mode:

```bash
python scripts/judge.py --input <video_folder> --output <dir>
```

The script prints a JSON summary of every discovered video (stable id `video-001…` by filename order, filename, size, duration via ffprobe when available) plus an example `videos.json`.

### 2. Video understanding: Gemini only

Use the **understand-video-cloud** skill (`~/.agents/skills/understand-video-cloud/SKILL.md`), but restrict it to Gemini so the bailian/agnes polling queue is never entered:

```bash
python "~/.agents/skills/understand-video-cloud/scripts/understand_video.py" <视频...> --models "[福利]gemini-3.7-flash" --export <dir>
```

Produce one text description per video. If Gemini fails (the script exits with an error and writes `.err.txt`), go straight to step 3 — do **not** retry with the full rotation queue.

### 3. Fallback: Qwen3.8-27B via new-api

When Gemini fails in step 2, fall back directly to the self-hosted new-api gateway:

- Extract frames with ffmpeg: 1 frame/second, at most 10 frames, scaled to 768 px wide JPEG.
- Send frames as base64 `image_url` entries to `https://api.edward2025.site/v1/chat/completions` with `model=Qwen3.8-27B` and `max_tokens` ≥ 8192 (it is a reasoning model).
- Reference implementation: `~/.kimi-work/recognize_videos.py` (reuse or adapt directly).

**Never hardcode the API key in this skill or any committed file.** Get the key from the new-api section of the latest `~/DeskBox/文档/服务器与运维/服务器信息整理*.md` (pick the file with the largest date in its name), or ask the user to provide it.

### 4. Comments and award assignment

Read each video's understanding text and, for every video:

- Write a 2–4 sentence Chinese 评价/颁奖词 — encouraging and descriptive, based on what actually happens in the video. No scores, no improvement suggestions.
- Assign the video to exactly one award via `awardId` (`ai-master` / `creative-dreamer` / `future-explorer`, or the award title). Each award may hold multiple videos; every video gets exactly one award.

### 5. Generate the site

Write `videos.json` into the output directory (structure below) and re-run the same command. The script copies the videos into the output directory and generates `index.html`.

### 6. Verify

Open `index.html` in a browser to check the card flips, winner lists, background music, and the detail modal (video playback, layout, close/back buttons).

## videos.json

```json
{
  "participants": [
    {"id": "video-001", "title": "1", "author": "", "comment": "……评价/颁奖词……", "awardId": "ai-master"}
  ],
  "awards": [
    {"id": "ai-master", "title": "驭AI大师奖"},
    {"id": "creative-dreamer", "title": "创意造梦师奖"},
    {"id": "future-explorer", "title": "未来探索家奖"}
  ]
}
```

- `id` must match the discovery output (`video-001`…). `title` defaults to the video filename without extension; `author` may be empty or omitted.
- `comment` is filled in by the agent.
- `awardId` accepts an award id or title. If **no** participant has an `awardId`, the script round-robins the videos in list order onto the least-filled award, so every video gets exactly one award and the three awards stay as equal in size as possible. Partially specified `awardId`s are honored first; the rest are round-robined.
- The `awards` array is optional; without it the three `--awards` names are used with the default ids/icons/themes.

## Output Site

The output directory contains:

- `index.html` — the award ceremony page (all data, styles, covers, and music embedded; opens offline).
- `<视频文件名>` — every discovered video, copied next to `index.html` under its original filename.
- `videos.json` — structured data backup with participants, comments, and normalized award assignments.

Old `detail-*.html` files from previous versions are automatically removed when regenerating.

The home page includes:

- Three award cards, initially face-down, showing the award name on the back.
- **First click** on a card flips it with a 3D animation and confetti, revealing that award's complete winner list (video title + comment excerpt + cover thumbnail).
- Clicking a specific winner in the list opens a **modal detail panel** (dimmed, blurred backdrop; pop-in animation). Close it with the ✕ button, the ‹ 返回 button, the Escape key, or by clicking the backdrop; ‹ 返回 also scrolls back to the originating award card.

The detail panel has two columns (stacked vertically below 820 px):

- **Left, info side** — award chip badge in the award's theme color, 「获 奖 作 品」label + video title, an optional 作者 line (only when `author` is non-empty), a gold divider, and the full comment under 「✦ 评委寄语 ✦」.
- **Right, dark media stage** — plays the real video (`muted loop playsinline autoplay controls`, relative path to the copied file, aspect ratio adapted from `videoWidth`/`videoHeight` so portrait videos are neither stretched nor letterboxed, `max-height: 82vh`). If the video file is missing or fails to load, the stage falls back to the embedded base64 cover image.

This means `index.html` copied away on its own still shows covers and all text; the complete output directory additionally plays the videos.

## Cover Images

Cover resolution for each video, in order:

1. A user-provided image named `<视频名>.cover.jpg` (or `.jpeg` / `.png` / `.webp`) in the **output** directory or next to the video in the **input** directory.
2. Otherwise, if `ffmpeg` is on PATH, the script extracts the frame at 1s (falling back to the first frame), scaled to at most 960 px wide.
3. Otherwise the video renders without a cover.

Covers are base64-encoded into the page and used in two places: a small thumbnail in the award card's winner list, and as the fallback media in the detail modal when the video file is unavailable. Everything stays self-contained and works offline.

**Portrait (9:16) videos are first-class.** The script reads each cover's real dimensions (via Pillow, or stdlib JPEG/PNG header parsing) and flags portrait covers in the embedded data: winner-list thumbnails switch to a tall 24×42 px shape. In the detail modal, portrait media (video or cover) is centered and contained within the dark stage with a height cap, never cropped or stretched.

## Background Music

If `assets/award-music.mp3` exists inside this skill directory, it is base64-embedded into `index.html` as a looping `<audio>` element (about 1.33× the file size in the final HTML). Playback starts automatically when the page loads; if the browser blocks autoplay, the first user interaction (clicking a card, pressing a key) starts it, and it loops forever after that. When the mp3 is missing the page is generated silently without music — no error, no placeholder.

## Event Logos

Set `VIDEO_JUDGES_LOGO_DIR` to a folder containing the following files; when it is set and the files exist, they are embedded in the top-left corner of the home page, horizontally aligned:

- `透明底人工智能加速中心logo.png`
- `摩力创境透明底logo.png`

Logos are base64-encoded so the generated `index.html` remains self-contained and works offline. With Pillow installed they are resized, and white-background RGB logos get near-white pixels removed so they blend into the stage background; without Pillow they are embedded as-is (CSS still constrains their display height).

## Example

```bash
python scripts/judge.py --input "<USER_HOME>\\Desktop\\视频测试" --output "<USER_HOME>\\Desktop\\视频测试-评奖输出"
```

After writing `videos.json` and re-running, open:

```bash
start "<USER_HOME>\\Desktop\\视频测试-评奖输出\\index.html"
```

Or double-click `index.html` in the output folder.

## Notes

- Put the `--output` directory outside the `--input` folder; the script refuses to run with an output directory equal to or nested inside `--input`.
- Only the top level of `--input` is scanned; helper sub-directories such as `_out` or `_frames` are never picked up, and nothing is recursed into.
- The script itself never calls any LLM API. Video understanding is done by the calling agent via the understand-video-cloud skill (or the Qwen3.8-27B fallback) before writing `videos.json`.
- `index.html` embeds all data and styles, so it works offline when opened directly — no local server or CDN required. Video playback needs the copied video files next to it; without them the embedded covers are shown instead.
- Video titles, authors, and comments are HTML-escaped before rendering.
- `judge.py` uses only the Python standard library; Pillow, ffmpeg, and ffprobe are optional enhancements detected at runtime.
