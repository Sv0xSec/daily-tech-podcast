#!/usr/bin/env python3
"""Build a podcast MP3 + MP4 from a structured script JSON and optionally upload to YouTube."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import edge_tts
from PIL import Image, ImageDraw, ImageFont

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "topics.json"
STATE_PATH = BASE_DIR / "state.json"
EPISODES_DIR = BASE_DIR / "episodes"
TOKEN_PATH = BASE_DIR / "youtube_token.json"
CLIENT_SECRETS_PATH = BASE_DIR / "client_secrets.json"

PARIS_TZ = ZoneInfo("Europe/Paris")
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube"]


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


async def _synth_one(text: str, voice: str, out_path: Path, sem: asyncio.Semaphore) -> Path:
    async with sem:
        for attempt in range(4):
            try:
                comm = edge_tts.Communicate(text, voice)
                await comm.save(str(out_path))
                return out_path
            except Exception as exc:
                if attempt == 3:
                    raise
                await asyncio.sleep(2 ** attempt)
                print(f"[TTS] Retrying {out_path.name} after error: {exc}", file=sys.stderr)
    return out_path


async def synthesize_segments(
    segments: list[dict],
    voices: dict[str, str],
    seg_dir: Path,
) -> list[Path]:
    """Synthesize each dialogue segment to an MP3 file using edge-tts."""
    seg_dir.mkdir(parents=True, exist_ok=True)
    default_voice = voices.get("host1", "en-US-AndrewMultilingualNeural")
    sem = asyncio.Semaphore(4)
    tasks = []

    for idx, seg in enumerate(segments):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        speaker = seg.get("speaker", "host1")
        voice = voices.get(speaker, default_voice)
        out_path = seg_dir / f"seg_{idx:04d}.mp3"
        tasks.append(_synth_one(text, voice, out_path, sem))

    return list(await asyncio.gather(*tasks))


def concat_mp3(segment_paths: list[Path], out_mp3: Path) -> None:
    """Concatenate segment MP3s into a single episode MP3."""
    if not segment_paths:
        raise ValueError("No audio segments were generated.")
    concat_file = out_mp3.parent / "concat.txt"
    concat_lines = [f"file '{p.resolve()}'" for p in segment_paths]
    concat_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-c:a",
            "libmp3lame",
            "-q:a",
            "2",
            str(out_mp3),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def render_cover(podcast_title: str, episode_title: str, timestamp_label: str, out_png: Path) -> None:
    """Render a clean 1280x720 cover image for YouTube playback."""
    img = Image.new("RGB", (1280, 720), color=(15, 23, 42))
    draw = ImageDraw.Draw(img)

    # Subtle accent bar
    draw.rectangle([(64, 64), (76, 656)], fill=(56, 189, 248))

    try:
        font_lg = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 52)
        font_md = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 34)
        font_sm = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 26)
    except OSError:
        font_lg = ImageFont.load_default()
        font_md = font_lg
        font_sm = font_lg

    draw.text((112, 96), podcast_title, fill=(56, 189, 248), font=font_md)
    draw.text((112, 160), timestamp_label, fill=(148, 163, 184), font=font_sm)

    # Simple word wrap for episode title
    words = episode_title.split()
    lines: list[str] = []
    current = ""
    for w in words:
        candidate = f"{current} {w}".strip()
        if len(candidate) > 34 and current:
            lines.append(current)
            current = w
        else:
            current = candidate
    if current:
        lines.append(current)

    y = 260
    for line in lines[:5]:
        draw.text((112, y), line, fill=(248, 250, 252), font=font_lg)
        y += 68

    img.save(out_png)


def render_mp4(cover_png: Path, audio_mp3: Path, out_mp4: Path) -> None:
    """Combine cover image and MP3 audio into a YouTube-ready MP4."""
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loop",
            "1",
            "-i",
            str(cover_png),
            "-i",
            str(audio_mp3),
            "-c:v",
            "libx264",
            "-tune",
            "stillimage",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-pix_fmt",
            "yuv420p",
            "-shortest",
            "-r",
            "1",
            str(out_mp4),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def upload_to_youtube(
    video_path: Path,
    title: str,
    description: str,
    youtube_cfg: dict,
) -> str | None:
    """Upload MP4 to YouTube via YouTube Data API v3. Returns video URL or None."""
    if not TOKEN_PATH.exists():
        print(
            f"[YouTube] Skipping upload: {TOKEN_PATH} not found. "
            "Run youtube_auth.py once to authorize your YouTube channel.",
            file=sys.stderr,
        )
        return None

    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), YOUTUBE_SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")

    youtube = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "categoryId": youtube_cfg.get("category_id", "28"),
        },
        "status": {
            "privacyStatus": youtube_cfg.get("privacy_status", "unlisted"),
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(str(video_path), chunksize=-1, resumable=True, mimetype="video/mp4")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        _, response = request.next_chunk()

    video_id = response["id"]
    playlist_id = (youtube_cfg.get("playlist_id") or "").strip()
    if playlist_id:
        youtube.playlistItems().insert(
            part="snippet",
            body={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        ).execute()

    return f"https://www.youtube.com/watch?v={video_id}"


def update_state(now_iso: str, covered_items: list[dict]) -> None:
    state = load_json(STATE_PATH, {"last_run_iso": None, "episode_count": 0, "recent_covered": []})
    state["last_run_iso"] = now_iso
    state["episode_count"] = int(state.get("episode_count", 0)) + 1
    recent = list(state.get("recent_covered", []))
    recent.extend(covered_items)
    state["recent_covered"] = recent[-100:]
    save_json(STATE_PATH, state)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build podcast audio/video and upload to YouTube.")
    parser.add_argument("--script", required=True, help="Path to structured episode script JSON.")
    parser.add_argument("--no-upload", action="store_true", help="Skip YouTube upload even if enabled.")
    args = parser.parse_args()

    cfg = load_json(CONFIG_PATH, {})
    script_data = load_json(Path(args.script), {})
    now = datetime.now(PARIS_TZ)
    slug = now.strftime("%Y-%m-%d_%H-%M")
    ep_dir = EPISODES_DIR / slug
    ep_dir.mkdir(parents=True, exist_ok=True)

    title = script_data.get("title") or f"{cfg.get('podcast_title', 'Tech Briefing')} — {slug}"
    description = script_data.get("description", "")
    segments = script_data.get("segments", [])
    covered_items = script_data.get("covered_items", [])

    # Save a copy of the script alongside the episode
    save_json(ep_dir / "script.json", script_data)

    seg_paths = asyncio.run(synthesize_segments(segments, cfg.get("voices", {}), ep_dir / "segments"))
    out_mp3 = ep_dir / "episode.mp3"
    concat_mp3(seg_paths, out_mp3)

    cover_png = ep_dir / "cover.png"
    render_cover(
        cfg.get("podcast_title", "Commute Tech & World Briefing"),
        title,
        now.strftime("%Y-%m-%d %H:%M %Z"),
        cover_png,
    )

    out_mp4 = ep_dir / "episode.mp4"
    render_mp4(cover_png, out_mp3, out_mp4)

    youtube_url = None
    youtube_cfg = cfg.get("youtube", {})
    if not args.no_upload and youtube_cfg.get("enabled", False):
        youtube_url = upload_to_youtube(out_mp4, title, description, youtube_cfg)

    update_state(now.isoformat(), covered_items)

    result = {
        "episode_dir": str(ep_dir),
        "mp3": str(out_mp3),
        "mp4": str(out_mp4),
        "youtube_url": youtube_url,
        "last_run_iso": now.isoformat(),
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
