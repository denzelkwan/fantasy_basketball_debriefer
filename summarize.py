import argparse
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from google import genai
from google.genai import errors, types

STATE_FILE = "seen_videos.json"
DEFAULT_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]


def load_dotenv(path: str = ".env") -> None:
    """Load key=value pairs from a local .env file without overriding existing env vars."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def require_env(name: str) -> str:
    """Return a required environment variable or raise a clear error."""
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def load_channels() -> list[tuple[str, str]]:
    """Load (channel_id, webhook_url) pairs from env vars (primary + _2, _3, ...)."""
    channels = [
        (require_env("YOUTUBE_CHANNEL_ID"), require_env("DISCORD_WEBHOOK_URL"))
    ]
    index = 2
    while True:
        channel_id = os.environ.get(f"YOUTUBE_CHANNEL_ID_{index}", "").strip()
        if not channel_id:
            break
        webhook_url = require_env(f"DISCORD_WEBHOOK_URL_{index}")
        channels.append((channel_id, webhook_url))
        index += 1
    return channels


def load_seen_videos(primary_channel_id: str | None = None) -> dict[str, list[str]]:
    """Load per-channel processed video IDs, migrating legacy list format if needed."""
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        if not primary_channel_id:
            return {}
        return {primary_channel_id: data}
    if isinstance(data, dict):
        return {str(k): list(v) for k, v in data.items()}
    return {}


def save_seen_videos(seen_by_channel: dict[str, list[str]]) -> None:
    """Persist the most recent 100 processed video IDs per channel to disk."""
    trimmed = {cid: ids[-100:] for cid, ids in seen_by_channel.items()}
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, indent=2)


def fetch_rss_entries(
    channel_id: str, max_attempts: int = 3, base_delay: float = 5.0
) -> list[dict[str, str]]:
    """Fetch and parse YouTube channel RSS feed entries, oldest first."""
    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
    xml_data: bytes | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                xml_data = response.read()
            break
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == max_attempts:
                raise
            delay = base_delay * attempt
            print(
                f"[RSS] HTTP {exc.code} on attempt {attempt}/{max_attempts}; "
                f"retrying in {delay:.0f}s..."
            )
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == max_attempts:
                raise
            delay = base_delay * attempt
            print(
                f"[RSS] Network error ({exc}) on attempt {attempt}/{max_attempts}; "
                f"retrying in {delay:.0f}s..."
            )
            time.sleep(delay)

    assert xml_data is not None

    root = ET.fromstring(xml_data)
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
    }

    entries = []
    for entry in root.findall("atom:entry", ns):
        video_id_el = entry.find("yt:videoId", ns)
        title_el = entry.find("atom:title", ns)
        if video_id_el is None or not video_id_el.text or title_el is None:
            continue
        video_id = video_id_el.text
        title = title_el.text or "Untitled Video"
        link = f"https://www.youtube.com/watch?v={video_id}"
        entries.append({"id": video_id, "title": title, "url": link})

    # Process oldest unseen videos first
    return list(reversed(entries))


def summarize_video(
    video_url: str, api_key: str, model: str | None = None
) -> str:
    """Generate a condensed video summary using Gemini, with fallback on 503/server errors."""
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=180_000,  # 3 min per model attempt (milliseconds)
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    prompt = (
        "You are an NBA fantasy basketball assistant summarizing this video for a 9-cat, 12-team "
        "league manager making add, drop, hold, and streaming decisions.\n\n"
        "Rules:\n"
        "- Cover the ENTIRE video through to the very end—do not stop halfway or fill up on early games.\n"
        "- Report ONLY players, teams, injuries, trades, schedule notes, and recommendations explicitly "
        "stated in the video. Never guess team names or injured teammates from outside memory.\n"
        "- Measure the speaker's actual intent: ONLY assign ADD, STREAM, HOLD, BUY LOW, SELL HIGH, DROP, "
        "IGNORE, or WATCH when the speaker explicitly recommends or clearly signals that action.\n"
        "- Your [VERDICT] MUST match your reason (e.g., never tag [ADD] if you write 'don't chase', "
        "never tag [WATCH] if you write 'ignore').\n"
        "- Use HOLD ONLY for borderline/slumping players where the speaker actively argues against dropping "
        "them. Do NOT list obvious must-roster stars having routine games.\n"
        "- Use WATCH only if he tells viewers to monitor/wait-and-see on a player (e.g., minutes or role trend). "
        "If he is just reading out stat lines with no action or trend indicated, OMIT that player completely.\n"
        "- Prioritize 9-cat value (categories, efficiency, minutes/usage) and 12-team relevance. "
        "Omit `(12T)` by default; only add `(10T)`, `(14T)`, or `(10T/12T/14T)` when the creator "
        "specifies another league size.\n"
        "- Ignore intros, sponsor reads, and non-fantasy banter.\n"
        "- Use Discord-friendly markdown (`###` headings, bold text, and bullet points only; NO markdown tables).\n"
        "- Be ultra-concise—use short fragments (<=12 words per bullet), not full paragraphs.\n\n"
        "Format your response using these exact sections (omit any empty section):\n\n"
        "### 📅 Big Picture & Schedule\n"
        "- Key team schedules (e.g., high-volume game weeks or schedule traps) and multi-player injury/trade ripples.\n\n"
        "### 🏀 Pickups & Streams\n"
        "- 🟢 **[ADD] Player Name** — *Reason in <=12 words*\n"
        "- 🔵 **[STREAM] Player Name** — *Reason in <=12 words*\n\n"
        "### ⚖️ Hold / Watch & Trade\n"
        "- 👀 **[WATCH] Player Name** — *Reason in <=12 words*\n"
        "- 🟡 **[HOLD] Player Name** — *Reason in <=12 words*\n"
        "- 🟡 **[BUY LOW] Player Name** — *Reason in <=12 words*\n"
        "- 🟠 **[SELL HIGH] Player Name** — *Reason in <=12 words*\n\n"
        "### 🗑️ Drops & Flukes\n"
        "- 🔴 **[DROP] Player Name** — *Reason in <=12 words*\n"
        "- ⚪ **[IGNORE] Player Name** — *Reason in <=12 words*"
    )

    models_to_try = [model] if model else DEFAULT_MODELS
    last_error: Exception | None = None

    for candidate in models_to_try:
        attempt_start = time.perf_counter()
        try:
            response = client.models.generate_content(
                model=candidate,
                contents=[
                    types.Part.from_uri(file_uri=video_url, mime_type="video/mp4"),
                    prompt,
                ],
                config=types.GenerateContentConfig(
                    media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
                    thinking_config=types.ThinkingConfig(
                        thinking_level=types.ThinkingLevel.LOW,
                    ),
                ),
            )
            if not response.text:
                raise RuntimeError("Gemini returned an empty summary.")
            attempt_elapsed = time.perf_counter() - attempt_start
            print(f"[Model] Succeeded with {candidate} in {attempt_elapsed:.2f}s")
            return response.text
        except errors.APIError as exc:
            attempt_elapsed = time.perf_counter() - attempt_start
            if exc.code not in (404, 429, 500, 502, 503, 504):
                raise
            last_error = exc
            print(
                f"[Model] {candidate} failed ({exc.code}) after {attempt_elapsed:.2f}s; "
                "trying fallback..."
            )

    raise last_error or RuntimeError("All Gemini models failed.")


def split_for_discord(text: str, max_len: int = 3900) -> list[str]:
    """Split text into chunks at newline boundaries within Discord's embed limit."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(line) > max_len:
            if current:
                chunks.append(current.rstrip())
                current = ""
            for i in range(0, len(line), max_len):
                chunks.append(line[i : i + max_len].rstrip())
            continue

        if current and len(current) + len(line) > max_len:
            chunks.append(current.rstrip())
            current = line
        else:
            current += line

    if current.strip():
        chunks.append(current.rstrip())
    return chunks


def send_discord_message(title: str, url: str, summary: str, webhook_url: str) -> None:
    """Post the video summary to Discord as one or more embeds without truncating."""
    chunks = split_for_discord(summary)
    total = len(chunks)

    for idx, chunk in enumerate(chunks, start=1):
        suffix = f" (Part {idx}/{total})" if total > 1 else ""
        embed_title = title[: 256 - len(suffix)] + suffix
        payload = {
            "embeds": [
                {
                    "title": embed_title,
                    "url": url,
                    "description": chunk,
                    "color": 16711680,  # YouTube red
                }
            ],
        }

        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as response:
            if response.status not in (200, 204):
                raise RuntimeError(f"Discord returned status {response.status}")


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for local testing vs. normal pipeline execution."""
    parser = argparse.ArgumentParser(description="Automated YouTube Summary Pipeline")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--test-url",
        help="Summarize a single YouTube URL without modifying seen_videos.json.",
    )
    mode.add_argument(
        "--latest",
        action="store_true",
        help="Summarize the newest video from YOUTUBE_CHANNEL_ID without modifying seen_videos.json.",
    )
    parser.add_argument(
        "--send-discord",
        action="store_true",
        help="Also post the test summary to DISCORD_WEBHOOK_URL (only with --test-url or --latest).",
    )
    parser.add_argument(
        "--model",
        help="Override the Gemini model (e.g. gemini-3.6-flash).",
    )
    args = parser.parse_args()
    if args.send_discord and not (args.test_url or args.latest):
        parser.error("--send-discord requires --test-url or --latest")
    return args


def fetch_video_title(video_url: str) -> str:
    """Fetch a YouTube video's title via oEmbed, falling back to a generic label."""
    oembed_url = (
        "https://www.youtube.com/oembed?"
        + urllib.parse.urlencode({"url": video_url, "format": "json"})
    )
    req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
            return data.get("title") or "Test Video Summary"
    except Exception:
        return "Test Video Summary"


def run_test_mode(args: argparse.Namespace) -> None:
    """Run a single-video dry run without updating seen_videos.json."""
    api_key = require_env("GEMINI_API_KEY")

    if args.test_url:
        url = args.test_url
        title = fetch_video_title(url)
    else:
        channel_id = require_env("YOUTUBE_CHANNEL_ID")
        entries = fetch_rss_entries(channel_id)
        if not entries:
            print("No videos found in RSS feed.")
            return
        latest = entries[-1]
        title = latest["title"]
        url = latest["url"]

    print(f"Summarizing (dry run): {title} ({url})\n")
    start = time.perf_counter()
    summary = summarize_video(url, api_key, model=args.model)
    elapsed = time.perf_counter() - start
    print(f"=== {title} ===\n{url}\n\n{summary}\n\n[Summary generated in {elapsed:.2f}s]")

    if args.send_discord:
        webhook_url = require_env("DISCORD_WEBHOOK_URL")
        send_discord_message(title, url, summary, webhook_url)
        print("\nPosted test summary to Discord.")


def main() -> None:
    """Check for new videos, summarize them, notify Discord, and update state."""
    load_dotenv()
    args = parse_args()

    if args.test_url or args.latest:
        run_test_mode(args)
        return

    channels = load_channels()
    api_key = require_env("GEMINI_API_KEY")
    primary_channel_id = channels[0][0]
    seen_by_channel = load_seen_videos(primary_channel_id)

    for channel_id, webhook_url in channels:
        print(f"Checking channel: {channel_id}")
        try:
            entries = fetch_rss_entries(channel_id)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            print(
                f"Failed to fetch RSS feed for {channel_id} after retries: {exc}. "
                "Will retry next run."
            )
            continue

        seen = seen_by_channel.setdefault(channel_id, [])

        # Seed existing videos on a channel's first run without triggering summaries
        if not seen and entries:
            print(
                f"First run detected for {channel_id}. "
                "Seeding existing videos without summarizing."
            )
            seen_by_channel[channel_id] = [e["id"] for e in entries]
            save_seen_videos(seen_by_channel)
            continue

        new_entries = [e for e in entries if e["id"] not in seen]
        if not new_entries:
            print(f"No new videos found for {channel_id}.")
            continue

        for video in new_entries:
            print(f"Summarizing: {video['title']} ({video['url']})")
            try:
                summary = summarize_video(video["url"], api_key, model=args.model)
                send_discord_message(
                    video["title"], video["url"], summary, webhook_url
                )
                seen.append(video["id"])
                save_seen_videos(seen_by_channel)
            except Exception as e:
                print(f"Failed to process {video['id']}: {e}")


if __name__ == "__main__":
    main()
