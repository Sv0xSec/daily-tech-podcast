# Daily Commute Podcast (GitHub Actions)

Fully automated twice-daily (~30-minute) podcast pipeline running on **GitHub Actions** at **7:00 AM and 5:00 PM `Europe/Paris`** — no local computer or VPS required.

## Architecture
1. **Topics & Depth (`topics.json`):** Granularly configure `enabled`, `depth` (`"deep_dive"` vs `"overview"`), `weight`, and `focus`.
2. **Research (`run_podcast.py`):** Fetches fresh news since `state.json` (`last_run_iso`) via Tavily (optional) + Hacker News Algolia + arXiv/security/AI RSS feeds, skipping already-covered URLs.
3. **Script Generation (`run_podcast.py`):** Calls NVIDIA NIM Build (`https://integrate.api.nvidia.com/v1`, or any OpenAI-compatible endpoint) to write a ~4,500-word two-host dialogue.
4. **Audio & Video (`build_episode.py`):** Synthesizes multi-speaker neural speech (`edge-tts`), encodes `episode.mp3` + 1280×720 `episode.mp4` (`ffmpeg`), and uploads as **Unlisted** to YouTube for Apple CarPlay playback via YouTube Music / YouTube Premium.
5. **Email Delivery (`run_podcast.py`):** Emails the executive summary, YouTube link, and full spoken transcript via Gmail SMTP.

## Required GitHub Repository Secrets
- `LLM_API_KEY`: Your NVIDIA NIM Build API key (or OpenAI/compatible key).
- `YOUTUBE_TOKEN_JSON`: Contents of `youtube_token.json` generated once locally via `.venv/bin/python youtube_auth.py`.
- `EMAIL_ADDRESS`: Your Gmail address (e.g. `sv0xsec@gmail.com`).
- `EMAIL_APP_PASSWORD`: A Google 16-character App Password for Gmail SMTP.
- `TAVILY_API_KEY` *(optional)*: Improves web search coverage for custom topics beyond RSS/Hacker News/arXiv.

### Optional GitHub Repository Variables (`vars`)
- `LLM_BASE_URL` (default: `https://integrate.api.nvidia.com/v1`)
- `LLM_MODEL` (default: `meta/llama-3.3-70b-instruct`)
