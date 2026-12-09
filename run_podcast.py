#!/usr/bin/env python3
"""End-to-end GitHub Actions runner: research -> LLM script -> TTS/MP4/YouTube -> email."""

from __future__ import annotations

import json
import os
import re
import smtplib
import subprocess
import sys
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
from openai import OpenAI

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "topics.json"
STATE_PATH = BASE_DIR / "state.json"
EPISODES_DIR = BASE_DIR / "episodes"
PARIS_TZ = ZoneInfo("Europe/Paris")

DEFAULT_FEEDS = {
    "cybersecurity": [
        "https://www.bleepingcomputer.com/feed/",
        "https://thehackernews.com/feeds/posts/default",
        "https://rss.arxiv.org/rss/cs.CR",
    ],
    "ai": [
        "https://rss.arxiv.org/rss/cs.AI",
        "https://rss.arxiv.org/rss/cs.CL",
        "https://huggingface.co/blog/feed.xml",
    ],
    "general": [
        "https://hnrss.org/frontpage",
    ],
}


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def fetch_tavily(query: str, max_results: int = 6) -> list[dict]:
    api_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not api_key:
        return []
    resp = requests.post(
        "https://api.tavily.com/search",
        json={
            "api_key": api_key,
            "query": query,
            "search_depth": "advanced",
            "max_results": max_results,
            "days": 1,
        },
        timeout=30,
    )
    resp.raise_for_status()
    return [
        {
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "snippet": r.get("content", "")[:600],
        }
        for r in resp.json().get("results", [])
    ]


def fetch_hn_algolia(query: str, since_ts: int, hits: int = 8) -> list[dict]:
    resp = requests.get(
        "https://hn.algolia.com/api/v1/search_by_date",
        params={
            "query": query,
            "tags": "story",
            "numericFilters": f"created_at_i>{since_ts}",
            "hitsPerPage": hits,
        },
        timeout=20,
    )
    if resp.status_code != 200:
        return []
    results = []
    for h in resp.json().get("hits", []):
        url = h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}"
        results.append(
            {
                "title": h.get("title", ""),
                "url": url,
                "snippet": f"HN points={h.get('points', 0)}, comments={h.get('num_comments', 0)}",
            }
        )
    return results


def fetch_rss_items(feed_urls: list[str], limit_per_feed: int = 6) -> list[dict]:
    items: list[dict] = []
    for url in feed_urls:
        try:
            parsed = feedparser.parse(url)
            for entry in parsed.entries[:limit_per_feed]:
                items.append(
                    {
                        "title": entry.get("title", ""),
                        "url": entry.get("link", ""),
                        "snippet": (entry.get("summary", "") or "")[:500],
                    }
                )
        except Exception as exc:
            print(f"[RSS] Warning for {url}: {exc}", file=sys.stderr)
    return items


def gather_research(cfg: dict, state: dict) -> dict[str, list[dict]]:
    now = datetime.now(PARIS_TZ)
    last_iso = state.get("last_run_iso")
    if last_iso:
        since_dt = datetime.fromisoformat(last_iso)
    else:
        since_dt = now - timedelta(hours=12)
    since_ts = int(since_dt.timestamp())

    seen_urls = {item.get("url") for item in state.get("recent_covered", []) if item.get("url")}
    research: dict[str, list[dict]] = {}

    rss_pool = (
        fetch_rss_items(DEFAULT_FEEDS["cybersecurity"])
        + fetch_rss_items(DEFAULT_FEEDS["ai"])
        + fetch_rss_items(DEFAULT_FEEDS["general"])
    )

    for topic in cfg.get("topics", []):
        if not topic.get("enabled", True):
            continue
        tid = topic.get("id", topic.get("name", "topic"))
        query = f"{topic.get('name', '')} {topic.get('focus', '')}"[:180]
        topic_feeds = topic.get("feeds") or []
        candidates = fetch_tavily(query) + fetch_rss_items(topic_feeds) + fetch_hn_algolia(topic.get("name", ""), since_ts)
        if not candidates:
            candidates = rss_pool

        filtered = []
        for item in candidates:
            u = item.get("url", "")
            if u and u in seen_urls:
                continue
            filtered.append(item)
            if u:
                seen_urls.add(u)
        research[tid] = filtered[:12]

    return research


def generate_script(cfg: dict, state: dict, research: dict[str, list[dict]]) -> dict:
    api_key = (
        os.environ.get("LLM_API_KEY")
        or os.environ.get("NVIDIA_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
    )
    if not api_key:
        raise RuntimeError("Missing LLM_API_KEY (or NVIDIA_API_KEY / OPENAI_API_KEY) environment variable.")

    base_url = os.environ.get("LLM_BASE_URL", "https://integrate.api.nvidia.com/v1")
    model = os.environ.get("LLM_MODEL", "meta/llama-3.3-70b-instruct")
    target_mins = int(cfg.get("target_duration_minutes", 30))
    target_words = target_mins * 150

    enabled_topics = [t for t in cfg.get("topics", []) if t.get("enabled", True)]
    system_prompt = (
        "You are an expert technical podcast producer and host-script writer. "
        "Return ONLY valid JSON with keys: "
        '"title" (string), "description" (string), "summary_markdown" (string), '
        '"covered_items" (list of {"title": str, "url": str}), and '
        '"segments" (list of {"speaker": "host1"|"host2", "text": str}). '
        "No markdown fences around the JSON."
    )
    user_prompt = (
        f"Podcast Title: {cfg.get('podcast_title', 'Commute Tech & World Briefing')}\n"
        f"Current Time (Europe/Paris): {datetime.now(PARIS_TZ).isoformat()}\n"
        f"Previous Episode Time: {state.get('last_run_iso') or 'None (first run, cover last 12h)'}\n"
        f"Target Runtime: {target_mins} minutes (~{target_words} spoken words across 35-45 rich dialogue segments).\n\n"
        f"Topics & Weights/Depth:\n{json.dumps(enabled_topics, indent=2)}\n\n"
        f"Fresh Research Items:\n{json.dumps(research, indent=2)}\n\n"
        "Instructions:\n"
        "- For 'deep_dive' topics, go deep into technical architecture, CVEs, benchmarks, protocols, and agent harness details.\n"
        "- For 'overview' topics, provide crisp conceptual and strategic synthesis.\n"
        "- Avoid repeating anything already covered previously.\n"
        "- Make 'summary_markdown' a clean executive synthesis + bulleted links for email."
    )

    client = OpenAI(base_url=base_url, api_key=api_key)
    req_kwargs = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.4,
        "max_tokens": 16384,
    }
    try:
        resp = client.chat.completions.create(
            **req_kwargs,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
    except Exception:
        resp = client.chat.completions.create(**req_kwargs)
    choice = resp.choices[0]
    raw = (choice.message.content or "").strip()
    if not raw:
        reasoning = getattr(choice.message, "reasoning_content", "") or ""
        raise RuntimeError(
            f"Model {model} returned empty content (finish_reason={choice.finish_reason}, "
            f"reasoning_len={len(reasoning)}). Try increasing max_tokens or disabling thinking."
        )
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    start = raw.find("{")
    if start == -1:
        print(f"[LLM] finish_reason={choice.finish_reason} raw_preview={raw[:400]!r}", file=sys.stderr)
        raise RuntimeError(f"Model {model} output did not contain a JSON object.")
    try:
        parsed, _ = json.JSONDecoder().raw_decode(raw[start:])
        return parsed
    except json.JSONDecodeError as exc:
        print(f"[LLM] finish_reason={choice.finish_reason} raw_preview={raw[:400]!r}", file=sys.stderr)
        raise exc


def send_email(subject: str, summary_md: str, script_data: dict, youtube_url: str | None) -> None:
    sender = os.environ.get("EMAIL_ADDRESS", "").strip()
    app_pw = os.environ.get("EMAIL_APP_PASSWORD", "").strip()
    recipient = os.environ.get("EMAIL_TO", sender).strip()
    if not sender or not app_pw or not recipient:
        print("[Email] Skipping: EMAIL_ADDRESS or EMAIL_APP_PASSWORD not set.", file=sys.stderr)
        return

    transcript_lines = [
        f"{seg.get('speaker', 'host1').upper()}: {seg.get('text', '')}"
        for seg in script_data.get("segments", [])
    ]
    yt_block = f"YouTube (CarPlay): {youtube_url}\n\n" if youtube_url else ""
    body = f"{yt_block}## Summary\n{summary_md}\n\n## Full Transcript\n" + "\n\n".join(transcript_lines)

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(sender, app_pw)
        smtp.send_message(msg)
    print(f"[Email] Sent transcript & summary to {recipient}")


def main() -> None:
    cfg = load_json(CONFIG_PATH, {})
    state = load_json(STATE_PATH, {"last_run_iso": None, "episode_count": 0, "recent_covered": []})

    research = gather_research(cfg, state)
    script_data = generate_script(cfg, state, research)

    EPISODES_DIR.mkdir(parents=True, exist_ok=True)
    pending_script = EPISODES_DIR / "pending_script.json"
    pending_script.write_text(json.dumps(script_data, indent=2, ensure_ascii=False), encoding="utf-8")

    try:
        proc = subprocess.run(
            [sys.executable, str(BASE_DIR / "build_episode.py"), "--script", str(pending_script)],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        if exc.stdout:
            print(exc.stdout)
        if exc.stderr:
            print(exc.stderr, file=sys.stderr)
        raise
    print(proc.stdout)
    build_result = json.loads(proc.stdout)

    send_email(
        script_data.get("title", "Daily Commute Podcast"),
        script_data.get("summary_markdown", script_data.get("description", "")),
        script_data,
        build_result.get("youtube_url"),
    )


if __name__ == "__main__":
    main()
