"""Per-site providers: turn a known site's page URL into downloadable streams.

A provider registers how to read its own episode listing and follow its
redirect chain down to the actual player page. The shared browser-capture
machinery then picks up the signed stream URL (a direct file or an m3u8) and
downloads it. New sites register a ``Provider`` here and are auto-detected by
hostname, so no command-line flag is needed.
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

from hls_downloader import (
    browser_session,
    choose_playlist,
    fetch_text,
    playwright_cookies_to_header,
    run_direct_download,
    safe_filename,
    wait_past_cloudflare,
)

# Randomized delay (seconds) between episode downloads to avoid looking like a
# bot hammering the redirect/stream hosts.
PACING_DELAY_SECONDS = (2.0, 5.0)

# The player div on the final page carries an <iframe> whose src is the embed
# page that actually plays the stream.
EMBED_IFRAME_RE = re.compile(
    r'id=["\']videoPlayer["\'].*?<iframe[^>]*src=["\'](?P<src>[^"\']+)',
    re.IGNORECASE | re.DOTALL,
)

GROOVY_STREAM_RE = re.compile(r"/stream/", re.IGNORECASE)


@dataclass
class Episode:
    """One downloadable episode found on a provider's listing page."""

    title: str
    number: int | None
    provider_url: str
    embed_url: str | None = None


@dataclass
class Provider:
    """A site-specific episode resolver."""

    name: str
    hosts: tuple[str, ...]
    list_episodes: Callable[[str, str | None], list[Episode]]
    pick_stream_url: Callable[[list[str]], str | None]
    max_concurrent_fragments: int = 16

    def matches(self, page_url: str) -> bool:
        host = (urlparse(page_url).hostname or "").lower()
        return any(host == h or host.endswith("." + h) for h in self.hosts)


PROVIDERS: dict[str, Provider] = {}


def _register(provider: Provider) -> None:
    PROVIDERS[provider.name] = provider


def match_provider(page_url: str) -> Provider | None:
    """Return the registered Provider whose host matches ``page_url``."""
    for provider in PROVIDERS.values():
        if provider.matches(page_url):
            return provider
    return None


def _episode_number(text: str) -> int | None:
    match = re.search(r"Episode\s+(\d+)", text, re.IGNORECASE)
    return int(match.group(1)) if match else None


class _ParagraphExtractor(HTMLParser):
    """Split an HTML document into paragraph token lists.

    Each paragraph is a list of ``("text", str)`` / ``("link", href)`` tokens
    so both the visible text and any anchor inside the paragraph are kept.
    """

    def __init__(self) -> None:
        super().__init__()
        self.paragraphs: list[list[tuple[str, str | None]]] = []
        self._current: list[tuple[str, str | None]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "p":
            self._current = []
        elif self._current is not None and tag == "a":
            self._current.append(("link", dict(attrs).get("href")))

    def handle_endtag(self, tag: str) -> None:
        if tag == "p" and self._current is not None:
            self.paragraphs.append(self._current)
            self._current = None

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current.append(("text", data))


def _paragraph_text(tokens: list[tuple[str, str | None]]) -> str:
    return "".join(token for kind, token in tokens if kind == "text")


def _paragraph_links(tokens: list[tuple[str, str | None]]) -> list[str]:
    return [href for kind, href in tokens if kind == "link" and href]


def _extract_paragraphs(html_text: str) -> list[list[tuple[str, str | None]]]:
    parser = _ParagraphExtractor()
    parser.feed(html_text)
    return parser.paragraphs


def rareanimes_list_episodes(page_url: str, cookie: str | None) -> list[Episode]:
    """Read every episode from a Rare Animes India series page.

    Each episode is a ``<p>`` whose text contains "Episode"; the provider link
    for that episode lives in the very next ``<p>`` as an anchor.
    """
    text = fetch_text(page_url, cookie)
    paragraphs = _extract_paragraphs(text)
    episodes: list[Episode] = []

    for index, tokens in enumerate(paragraphs[:-1]):
        episode_text = _paragraph_text(tokens)
        if "episode" not in episode_text.lower():
            continue

        links = _paragraph_links(paragraphs[index + 1])
        if not links:
            continue

        title = re.sub(r"\s+", " ", episode_text).strip()
        episodes.append(
            Episode(
                title=title,
                number=_episode_number(episode_text),
                provider_url=urljoin(page_url, links[0]),
            )
        )

    return episodes


def resolve_embed_url(provider_url: str, cookie: str | None) -> str | None:
    """Follow a provider link's redirects to the player page and return its iframe src."""
    text = fetch_text(provider_url, cookie)
    match = EMBED_IFRAME_RE.search(text)
    if not match:
        return None
    return urljoin(provider_url, match.group("src"))


def rareanimes_pick_stream_url(all_urls: list[str]) -> str | None:
    """Pick the signed stream URL from the captured network traffic.

    The embed player requests the video from a random ``*.groovy.monster``
    host under ``/stream/``; fall back to a classic ``.m3u8`` playlist if the
    player ever switches back to HLS.
    """
    for url in all_urls:
        host = (urlparse(url).hostname or "").lower()
        if host.endswith(".groovy.monster") and GROOVY_STREAM_RE.search(
            urlparse(url).path
        ):
            return url
    return choose_playlist([url for url in all_urls if ".m3u8" in url.lower()])


def _episode_output_path(
    provider: Provider, episode: Episode, output_dir: Path, ext: str
) -> Path:
    ext = ext.lstrip(".") or "mp4"
    filename = f"{safe_filename(episode.title)}.{ext}"
    return output_dir / provider.name / filename


def _capture_stream(
    capture: object,
    episode: Episode,
    provider: Provider,
    timeout_ms: int,
) -> tuple[str | None, str]:
    """Navigate the reused tab to the episode's embed page and capture the stream URL."""
    assert episode.embed_url
    capture.reset()
    capture.navigate(episode.embed_url, timeout_ms)
    wait_past_cloudflare(capture.page, timeout_ms)

    deadline = time.monotonic() + timeout_ms / 1000
    stream_url = None
    while time.monotonic() < deadline:
        stream_url = provider.pick_stream_url(capture.all_urls)
        if stream_url:
            break
        capture.page.wait_for_timeout(500)

    cookie_header = playwright_cookies_to_header(capture.context.cookies())
    return stream_url, cookie_header


def run_provider(
    provider: Provider,
    page_url: str,
    *,
    output_dir: Path,
    ext: str,
    cookie: str | None,
    ffmpeg_path: str,
    yt_dlp_path: str,
    engine: str,
    concurrent_fragments: int,
    preferred_audio: str | None,
    headless: bool,
    browser_timeout: int,
    profile_dir: Path | None,
) -> int:
    """Download every episode listed on a provider's page. Returns 0 on full success."""
    print(f"Provider: {provider.name} ({page_url})")
    episodes = provider.list_episodes(page_url, cookie)
    if not episodes:
        raise RuntimeError("No episodes found on this page.")

    print(f"Found {len(episodes)} episode(s).")
    downloaded = 0
    skipped = 0
    failed = 0

    with browser_session(
        headless, cookie, cookie_url=page_url, profile_dir=profile_dir
    ) as capture:
        for index, episode in enumerate(episodes):
            if index:
                time.sleep(random.uniform(*PACING_DELAY_SECONDS))

            label = episode.title or f"Episode {episode.number or '?'}"
            output_path = _episode_output_path(provider, episode, output_dir, ext)

            if output_path.exists() and output_path.stat().st_size > 0:
                print(f"[{label}] already downloaded, skipping: {output_path}")
                skipped += 1
                continue

            print(f"\n[{label}]")
            try:
                episode.embed_url = resolve_embed_url(episode.provider_url, cookie)
            except Exception as exc:
                print(f"  could not resolve player link: {exc}")
                failed += 1
                continue

            if not episode.embed_url:
                print("  no player found on the link — skipped")
                skipped += 1
                continue

            try:
                stream_url, browser_cookie = _capture_stream(
                    capture, episode, provider, browser_timeout
                )
            except Exception as exc:
                print(f"  could not capture the stream URL: {exc}")
                failed += 1
                continue

            download_cookie = browser_cookie or cookie
            if not stream_url:
                print("  no stream URL captured — skipped")
                skipped += 1
                continue

            print(f"  stream: {stream_url}")
            output_path.parent.mkdir(parents=True, exist_ok=True)
            concurrency = min(
                max(1, concurrent_fragments), provider.max_concurrent_fragments
            )
            try:
                run_direct_download(
                    stream_url=stream_url,
                    output_path=output_path,
                    referer=episode.embed_url,
                    cookie=download_cookie,
                    ffmpeg_path=ffmpeg_path,
                    yt_dlp_path=yt_dlp_path,
                    engine=engine,
                    concurrent_fragments=concurrency,
                    preferred_audio=preferred_audio,
                )
                downloaded += 1
            except Exception as exc:
                print(f"  download failed: {exc}")
                failed += 1

    print("\n" + "=" * 48)
    print("Provider download complete")
    print(f"  Downloaded: {downloaded}")
    print(f"  Skipped:    {skipped}")
    print(f"  Failed:     {failed}")
    return 0 if not failed else 1


_register(
    Provider(
        name="rareanimes",
        hosts=("rareanimes.mov",),
        list_episodes=rareanimes_list_episodes,
        pick_stream_url=rareanimes_pick_stream_url,
        max_concurrent_fragments=1,
    )
)