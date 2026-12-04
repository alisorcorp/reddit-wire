#!/usr/bin/env python3
"""Generate an RSS 2.0 podcast feed (output/feed.xml) from episodes in output/.

Scans for "Reddit Daily - <Month D, YYYY> - Final.mp3" (preferred) or the
unmixed fallback "Reddit Daily - <Month D, YYYY>.mp3", pairs each with its
matching `.txt` script for the episode description, and emits an
iTunes-compatible RSS feed suitable for Apple Podcasts.

Configuration via env vars (set in .env):
  PODCAST_TITLE            Show title            (default: "Reddit Wire")
  PODCAST_DESCRIPTION      Show description      (default: generic)
  PODCAST_AUTHOR           Show author           (default: "Reddit Wire")
  PODCAST_BASE_URL         Public base URL       (default: http://localhost:8080)
                           e.g. https://mac.your-tailnet.ts.net
  PODCAST_ARTWORK_URL      Full URL to cover art (default: {BASE_URL}/artwork.jpg)
  PODCAST_LANGUAGE         RFC 5646 tag          (default: en-us)
  PODCAST_CATEGORY         iTunes category       (default: Technology)
  PODCAST_GUID_BASE_URL    Base URL used to build episode GUIDs (default: PODCAST_BASE_URL).
                           Set it to the ORIGINAL host after moving the feed, so every
                           episode keeps its GUID and Podcasts doesn't see them as new.
  PODCAST_NEW_FEED_URL     If set, adds <itunes:new-feed-url> so Apple Podcasts moves
                           existing subscribers to that URL (set on the OLD host only).

Usage:
  python3 generate_feed.py
"""
import mimetypes
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape

from dotenv import load_dotenv

load_dotenv()

OUTPUT_DIR = Path(__file__).parent / "output"
EXTRAS_DIR = OUTPUT_DIR / "extras"
FEED_FILE = OUTPUT_DIR / "feed.xml"

# Audio extensions accepted as bonus/one-off episodes in output/extras/.
# AUDIO_MIME_OVERRIDES takes precedence over Python's mimetypes module —
# stdlib returns oddities like "audio/mp4a-latm" for .m4a which Apple
# Podcasts doesn't handle; we pin the values Podcasts actually accepts.
EXTRA_AUDIO_EXTS = {".mp3", ".m4a", ".m4b", ".aac", ".wav", ".flac", ".ogg", ".opus"}
AUDIO_MIME_OVERRIDES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".m4b": "audio/mp4",
    ".aac": "audio/aac",
    ".opus": "audio/ogg",
}

SHOW_TITLE = os.getenv("PODCAST_TITLE", "Reddit Wire")
SHOW_DESCRIPTION = os.getenv(
    "PODCAST_DESCRIPTION",
    "Your daily Reddit briefing, summarized and read aloud.",
)
SHOW_AUTHOR = os.getenv("PODCAST_AUTHOR", "Reddit Wire")
BASE_URL = os.getenv("PODCAST_BASE_URL", "http://localhost:8080").rstrip("/")
ARTWORK_URL = os.getenv("PODCAST_ARTWORK_URL", f"{BASE_URL}/artwork.jpg")
LANGUAGE = os.getenv("PODCAST_LANGUAGE", "en-us")
CATEGORY = os.getenv("PODCAST_CATEGORY", "Technology")
# GUIDs were historically the enclosure URL. Moving hosts would change them all, so
# they are built from this base instead, which stays the original host forever.
GUID_BASE_URL = (os.getenv("PODCAST_GUID_BASE_URL") or BASE_URL).rstrip("/")
NEW_FEED_URL = (os.getenv("PODCAST_NEW_FEED_URL") or "").strip()

EPISODE_RE = re.compile(
    r"^Reddit (?P<prefix>\w+)"
    r"(?: - (?P<tod>Afternoon|Evening|Late Night))?"
    r" - (?P<date>[A-Za-z]+ \d{1,2}, \d{4})"
    r"(?P<final> - Final)?\.mp3$"
)


def parse_episode_date(date_str: str) -> datetime:
    """Parse 'April 10, 2026' into a timezone-aware datetime.

    Used only as the dedup key for `(date, variant)` in `find_episodes`.
    The actual RSS pubDate comes from the mp3 file's mtime so that multiple
    episodes on the same calendar day (morning + late night, for example)
    sort and display correctly in podcast apps.
    """
    return datetime.strptime(date_str, "%B %d, %Y").replace(
        hour=12, tzinfo=timezone.utc
    )


def probe_duration_seconds(audio_path: Path) -> int:
    """Return audio duration in whole seconds via ffprobe. Zero on failure."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        return int(float(result.stdout.strip()))
    except (subprocess.CalledProcessError, ValueError, subprocess.TimeoutExpired):
        return 0


def format_duration(seconds: int) -> str:
    """Format seconds as H:MM:SS for itunes:duration."""
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def episode_variant(prefix: str, tod: str | None) -> str:
    """Map a parsed (prefix, tod) pair to a canonical dedup/sort variant.

    - New format "Reddit Wire - <date>" → prefix="Wire", tod=None → "Daily"
    - New format "Reddit Wire - Afternoon - <date>" → prefix="Wire", tod="Afternoon" → "Afternoon"
    - Legacy "Reddit Daily - <date>" → prefix="Daily", tod=None → "Daily"
    - Legacy "Reddit Afternoon - <date>" → prefix="Afternoon", tod=None → "Afternoon"
    """
    if tod:
        return tod
    if prefix in ("Wire", "Daily"):
        return "Daily"
    return prefix  # legacy non-morning variant


def find_episodes() -> list[tuple[datetime, Path, Path | None, Path | None]]:
    """Return [(pub_date, mp3_path, txt_path|None, description_path|None), ...] newest first.

    When both "- Final.mp3" and the plain fallback exist for a given
    (date, variant), the Final mix wins. Multiple variants per date
    (morning + afternoon + evening + late night) coexist as separate
    episodes and are ordered chronologically within the day (latest first).
    """
    by_key: dict[tuple[datetime, str], tuple[Path, bool]] = {}
    for p in OUTPUT_DIR.glob("Reddit *.mp3"):
        m = EPISODE_RE.match(p.name)
        if not m:
            continue
        try:
            date = parse_episode_date(m.group("date"))
        except ValueError:
            continue
        variant = episode_variant(m.group("prefix"), m.group("tod"))
        is_final = m.group("final") is not None
        key = (date, variant)
        existing = by_key.get(key)
        if existing is None or (is_final and not existing[1]):
            by_key[key] = (p, is_final)

    # Sort by the mp3 file's mtime (newest first). mtime is set by ffmpeg
    # when it writes the Final mix, so it reflects the actual "episode
    # produced at" moment. This makes "14h ago" / "2m ago" labels in podcast
    # apps accurate and keeps multiple episodes on the same calendar day
    # in their real chronological order (a 22:15 Late Night run sorts above
    # the 06:00 Morning run on the same date, because its mtime is later).
    episodes: list[tuple[datetime, Path, Path | None, Path | None]] = []
    for (date, _variant), (mp3_path, _) in sorted(
        by_key.items(),
        key=lambda kv: kv[1][0].stat().st_mtime,
        reverse=True,
    ):
        # Script file has no " - Final" suffix
        base = re.sub(r" - Final$", "", mp3_path.stem)
        txt_path = OUTPUT_DIR / f"{base}.txt"
        desc_path = OUTPUT_DIR / f"{base}.description.txt"
        episodes.append(
            (
                date,
                mp3_path,
                txt_path if txt_path.exists() else None,
                desc_path if desc_path.exists() else None,
            )
        )
    return episodes


def find_extra_episodes() -> list[tuple[Path, Path | None]]:
    """Return [(audio_path, description_path|None), ...] for files in output/extras/.

    Any audio file dropped in output/extras/ becomes a bonus episode.
    Title is derived from the filename stem (underscores → spaces). A
    sidecar ``<stem>.description.txt`` next to the audio is used for the
    episode notes when present.
    """
    if not EXTRAS_DIR.is_dir():
        return []
    items: list[tuple[Path, Path | None]] = []
    for p in EXTRAS_DIR.iterdir():
        if not p.is_file() or p.suffix.lower() not in EXTRA_AUDIO_EXTS:
            continue
        desc_path = p.with_suffix(".description.txt")
        items.append((p, desc_path if desc_path.exists() else None))
    return items


def audio_mime_type(audio_path: Path) -> str:
    """MIME type for an audio file, preferring podcast-app-friendly values."""
    ext = audio_path.suffix.lower()
    if ext in AUDIO_MIME_OVERRIDES:
        return AUDIO_MIME_OVERRIDES[ext]
    mime, _ = mimetypes.guess_type(audio_path.name)
    return mime or "audio/mpeg"


def episode_description(
    description_path: Path | None,
    txt_path: Path | None,
    fallback: str,
) -> str:
    """Prefer a Gemini-written description file; fall back to a truncated script intro."""
    if description_path is not None:
        try:
            text = description_path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text
        except OSError:
            pass

    if txt_path is None:
        return fallback
    try:
        text = txt_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return fallback
    if not text:
        return fallback
    if len(text) > 600:
        text = text[:600].rsplit(" ", 1)[0].rstrip(".,;:") + "..."
    return text


def render_item(
    title: str,
    description: str,
    audio_path: Path,
    enclosure_url: str,
    mime_type: str,
    explicit: bool = False,
    guid: str | None = None,
) -> tuple[float, str]:
    """Build one <item> XML block. Returns (mtime, xml) so callers can sort."""
    guid = guid or enclosure_url
    stat = audio_path.stat()
    pub_datetime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    pub_date = format_datetime(pub_datetime)
    duration = probe_duration_seconds(audio_path)
    xml = (
        f"    <item>\n"
        f"      <title>{escape(title)}</title>\n"
        f"      <description><![CDATA[{description}]]></description>\n"
        f"      <pubDate>{pub_date}</pubDate>\n"
        f"      <enclosure url=\"{escape(enclosure_url)}\" length=\"{stat.st_size}\" type=\"{escape(mime_type)}\"/>\n"
        f"      <guid isPermaLink=\"false\">{escape(guid)}</guid>\n"
        f"      <itunes:duration>{format_duration(duration)}</itunes:duration>\n"
        f"      <itunes:explicit>{'true' if explicit else 'false'}</itunes:explicit>\n"
        f"    </item>"
    )
    return stat.st_mtime, xml


def build_feed() -> int:
    if not OUTPUT_DIR.exists():
        print(f"Error: {OUTPUT_DIR} does not exist", file=sys.stderr)
        return 1

    episodes = find_episodes()
    extras = find_extra_episodes()
    if not episodes and not extras:
        print("Warning: no episodes found in output/", file=sys.stderr)

    now = format_datetime(datetime.now(timezone.utc))
    rendered: list[tuple[float, str]] = []
    any_explicit = False

    for date, mp3_path, txt_path, desc_path in episodes:
        # Build a clean display title: "Reddit Wire - <date>" for morning
        # episodes, "Reddit Wire - <date> (Afternoon|Evening|Late Night)" for
        # others. Normalizes legacy "Reddit Daily" / "Reddit Afternoon" files
        # to the same format without renaming them on disk (which would
        # change GUIDs and force re-download).
        m = EPISODE_RE.match(mp3_path.name)
        variant = (
            episode_variant(m.group("prefix"), m.group("tod")) if m else "Daily"
        )
        title = f"Reddit Wire - {date.strftime('%B %d, %Y')}"
        if variant != "Daily":
            title = f"{title} ({variant})"
        description = episode_description(
            desc_path,
            txt_path,
            f"Reddit Wire briefing for {date.strftime('%B %d, %Y')}.",
        )
        enclosure_url = f"{BASE_URL}/{quote(mp3_path.name)}"
        guid = f"{GUID_BASE_URL}/{quote(mp3_path.name)}"
        # run_daily.sh drops a "<base>.explicit" marker next to stand-up
        # episodes, whose rewrite is allowed to swear.
        base = re.sub(r" - Final$", "", mp3_path.stem)
        explicit = (OUTPUT_DIR / f"{base}.explicit").exists()
        any_explicit = any_explicit or explicit
        rendered.append(
            render_item(
                title, description, mp3_path, enclosure_url, "audio/mpeg", explicit, guid
            )
        )

    for audio_path, desc_path in extras:
        title = audio_path.stem.replace("_", " ").strip()
        description = episode_description(desc_path, None, title)
        # Files in output/extras/ are served under /extras/<name>.
        enclosure_url = f"{BASE_URL}/extras/{quote(audio_path.name)}"
        rendered.append(
            render_item(
                title,
                description,
                audio_path,
                enclosure_url,
                audio_mime_type(audio_path),
                audio_path.with_suffix(".explicit").exists(),
                f"{GUID_BASE_URL}/extras/{quote(audio_path.name)}",
            )
        )

    # Sort all items together by mtime (newest first) so bonus episodes
    # interleave correctly with the daily run.
    rendered.sort(key=lambda item: item[0], reverse=True)
    items_xml = "\n".join(xml for _, xml in rendered)
    new_feed_xml = (
        f"    <itunes:new-feed-url>{escape(NEW_FEED_URL)}</itunes:new-feed-url>\n"
        if NEW_FEED_URL
        else ""
    )
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>{escape(SHOW_TITLE)}</title>
    <link>{escape(BASE_URL)}</link>
    <description>{escape(SHOW_DESCRIPTION)}</description>
    <language>{escape(LANGUAGE)}</language>
    <lastBuildDate>{now}</lastBuildDate>
    <generator>Reddit Wire</generator>
{new_feed_xml}    <itunes:author>{escape(SHOW_AUTHOR)}</itunes:author>
    <itunes:summary>{escape(SHOW_DESCRIPTION)}</itunes:summary>
    <itunes:category text="{escape(CATEGORY)}"/>
    <itunes:explicit>{'true' if any_explicit else 'false'}</itunes:explicit>
    <itunes:image href="{escape(ARTWORK_URL)}"/>
    <itunes:owner>
      <itunes:name>{escape(SHOW_AUTHOR)}</itunes:name>
    </itunes:owner>
{items_xml}
  </channel>
</rss>
"""
    FEED_FILE.write_text(feed, encoding="utf-8")
    total = len(episodes) + len(extras)
    extras_note = f", {len(extras)} bonus" if extras else ""
    print(
        f"Feed written: {FEED_FILE} "
        f"({total} episode{'s' if total != 1 else ''}{extras_note})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(build_feed())
