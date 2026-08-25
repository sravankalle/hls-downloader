"""Pure helpers for episode URLs, season/episode ranges, and output paths.

These functions do no network or disk I/O. They turn a single pasted episode
URL into a reusable template, parse human-friendly range specs like
``1-9,12-15``, and build tidy season-subfolder output paths. Keeping all the
string/path logic here makes it easy to read and reason about in isolation.
"""

from __future__ import annotations

import re
from pathlib import Path

from hls_downloader import safe_filename

# Matches the trailing "<slug>-<season>x<episode>" token in an episode URL path,
# e.g. "shinchan-5x1" -> slug="shinchan", season=5, episode=1.
EPISODE_SLUG_RE = re.compile(
    r"(?P<slug>.+?)-(?P<season>\d+)x(?P<episode>\d+)$",
)

# Placeholder token used inside a URL template so we can rebuild any episode.
SEASON_TOKEN = "{s}"
EPISODE_TOKEN = "{e}"


def parse_episode_url(url: str) -> tuple[str, str, int, int]:
    """Split an episode URL into (template, series_slug, season, episode).

    The template keeps everything around the season/episode numbers, replacing
    them with ``{s}`` and ``{e}`` so ``build_episode_url`` can reconstruct any
    other episode of the same series. Example::

        https://watchanimeworld.net/episode/shinchan-5x1/
        -> template "https://watchanimeworld.net/episode/shinchan-{s}x{e}/"
           slug "shinchan", season 5, episode 1
    """
    # Separate a trailing slash so we can restore it in the template.
    trailing_slash = "/" if url.endswith("/") else ""
    head, _, last_segment = url.rstrip("/").rpartition("/")

    match = EPISODE_SLUG_RE.match(last_segment)
    if not match:
        raise ValueError(
            f"Could not find a '<name>-<season>x<episode>' pattern in URL: {url}"
        )

    slug = match.group("slug")
    season = int(match.group("season"))
    episode = int(match.group("episode"))

    templated_segment = f"{slug}-{SEASON_TOKEN}x{EPISODE_TOKEN}"
    template = f"{head}/{templated_segment}{trailing_slash}"
    return template, slug, season, episode


def build_episode_url(template: str, season: int, episode: int) -> str:
    """Fill a template from ``parse_episode_url`` with a season and episode."""
    return template.replace(SEASON_TOKEN, str(season)).replace(
        EPISODE_TOKEN, str(episode)
    )


def parse_range_spec(text: str) -> list[int]:
    """Parse a spec like ``1-9,12-15`` or ``5`` into an ordered, unique list.

    Whitespace is ignored. Ranges are inclusive. The result is sorted and
    de-duplicated so overlapping pieces (e.g. ``1-5,3-7``) behave sensibly.
    """
    numbers: set[int] = set()

    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue

        if "-" in chunk:
            start_text, _, end_text = chunk.partition("-")
            start, end = int(start_text), int(end_text)
            if start > end:
                start, end = end, start
            numbers.update(range(start, end + 1))
        else:
            numbers.add(int(chunk))

    return sorted(numbers)


def title_from_slug(slug: str) -> str:
    """Turn a URL slug into a display title, e.g. ``shinchan`` -> ``Shinchan``."""
    words = re.split(r"[-_]+", slug.strip())
    title = " ".join(word.capitalize() for word in words if word)
    return safe_filename(title, default=slug or "Series")


def episode_output_path(
    output_dir: Path,
    series_slug: str,
    season: int,
    episode: int,
    ext: str,
) -> Path:
    """Build ``<output_dir>/<Title>/Season NN/<Title> SNNENN.<ext>``.

    Returns the path only; creating directories is the caller's job.
    """
    title = title_from_slug(series_slug)
    ext = ext.lstrip(".") or "mp4"
    filename = f"{title} S{season:02d}E{episode:02d}.{ext}"
    return output_dir / title / f"Season {season:02d}" / filename
