import json
import logging
import re
from typing import Optional
from urllib.parse import parse_qs, quote, urlparse

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

_YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}


def extract_youtube_video_id(url: str) -> Optional[str]:
    """Extract the 11-char YouTube video ID from watch, short, live, embed, or youtu.be URLs."""
    try:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if host not in _YOUTUBE_HOSTS:
            return None

        if "youtu.be" in host:
            vid = parsed.path.lstrip("/").split("/")[0]
            return vid or None

        if parsed.path == "/watch":
            qs = parse_qs(parsed.query)
            vid = (qs.get("v") or [None])[0]
            return vid

        for prefix in ("/shorts/", "/live/", "/embed/", "/v/"):
            if parsed.path.startswith(prefix):
                vid = parsed.path[len(prefix) :].split("/")[0]
                return vid or None
    except Exception:
        return None
    return None


class YouTubeScraper:
    """Scrape YouTube video metadata and full spoken transcript without needing a YouTube API key."""

    def __init__(self, link: str, session=None):
        self.link = link
        self.session = session or requests.Session()

    def _fetch_oembed(self) -> tuple[str, str, list[str]]:
        title, author, images = "", "", []
        try:
            oembed_url = f"https://www.youtube.com/oembed?url={quote(self.link, safe='')}&format=json"
            resp = self.session.get(oembed_url, timeout=8)
            if resp.status_code == 200:
                data = resp.json()
                title = str(data.get("title") or "").strip()
                author = str(data.get("author_name") or "").strip()
                thumb = str(data.get("thumbnail_url") or "").strip()
                if thumb:
                    images.append(thumb)
        except Exception as exc:
            logger.debug(f"YouTube oEmbed failed for {self.link}: {exc}")
        return title, author, images

    def _fetch_description(self) -> tuple[str, str]:
        title, description = "", ""
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            }
            resp = self.session.get(self.link, headers=headers, timeout=10)
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.content, "lxml")
                og_title = soup.find("meta", property="og:title")
                og_desc = soup.find("meta", property="og:description")
                if og_title and og_title.get("content"):
                    title = str(og_title["content"]).strip()
                if og_desc and og_desc.get("content"):
                    description = str(og_desc["content"]).strip()
                if not description:
                    m = re.search(r'"shortDescription":"((?:[^"\\]|\\.)*)"', resp.text)
                    if m:
                        description = json.loads(f'"{m.group(1)}"')
        except Exception as exc:
            logger.debug(f"YouTube page metadata fetch skipped for {self.link}: {exc}")
        return title, description

    def _fetch_transcript(self, video_id: str) -> str:
        try:
            from youtube_transcript_api import YouTubeTranscriptApi

            api = YouTubeTranscriptApi()
            try:
                fetched = api.fetch(video_id, languages=["en", "en-US", "en-GB"])
            except Exception:
                transcript_list = api.list(video_id)
                first_transcript = next(iter(transcript_list), None)
                if first_transcript is None:
                    return ""
                fetched = first_transcript.fetch()

            lines = []
            for snippet in fetched:
                text = getattr(snippet, "text", None)
                if text is None and isinstance(snippet, dict):
                    text = snippet.get("text", "")
                clean = re.sub(r"\s+", " ", str(text or "")).strip()
                if clean:
                    lines.append(clean)
            return " ".join(lines)
        except Exception as exc:
            logger.info(f"YouTube transcript unavailable for {video_id}: {exc}")
            return ""

    def scrape(self) -> tuple[str, list[str], str]:
        video_id = extract_youtube_video_id(self.link)
        if not video_id:
            return "", [], ""

        title, author, images = self._fetch_oembed()
        page_title, description = self._fetch_description()
        title = title or page_title or f"YouTube Video ({video_id})"
        transcript = self._fetch_transcript(video_id)

        parts = [f"Video Title: {title}"]
        if author:
            parts.append(f"Channel: {author}")
        parts.append(f"URL: {self.link}")
        if description:
            parts.append(f"\nDescription:\n{description}")
        if transcript:
            parts.append(f"\nTranscript:\n{transcript}")

        content = "\n".join(parts).strip()
        if not transcript and len(content) < 100:
            return "", images, title
        return content, images, title
