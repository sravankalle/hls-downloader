"""Interactive batch downloading of a whole series.

The user pastes one episode URL; we derive the series slug and a URL template,
then ask which seasons and episodes to fetch. Each episode is loaded in a
single reused browser; missing episodes are auto-skipped, and a summary is
printed at the end. One-off single downloads still live in ``hls_downloader``.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from pathlib import Path

from hls_downloader import (
    browser_session,
    capture_playlist_on_page,
    run_downloader,
)
from urls import (
    build_episode_url,
    episode_output_path,
    parse_episode_url,
    parse_range_spec,
    title_from_slug,
)

# Upper bound used when the user asks for "all" seasons. Absent seasons simply
# produce skips, so an over-estimate is harmless.
ALL_SEASONS_LIMIT = 50

# Randomized delay (seconds) between episode navigations to avoid looking like
# a bot hammering the site, which makes Cloudflare escalate its challenge.
PACING_DELAY_SECONDS = (2.0, 5.0)


@dataclass
class BatchPlan:
    """Everything needed to run a batch: what to fetch and how to download it."""

    template: str
    series_slug: str
    seasons: list[int]
    episodes: list[int]

    output_dir: Path
    ext: str
    cookie: str | None
    ffmpeg_path: str
    yt_dlp_path: str
    engine: str
    concurrent_fragments: int
    preferred_audio: str | None
    headless: bool
    browser_timeout: int
    profile_dir: Path | None = None

    def episode_count(self) -> int:
        return len(self.seasons) * len(self.episodes)


@dataclass
class BatchResult:
    """Tally of outcomes, collected as the batch runs.

    ``failed`` holds ``(label, page_url)`` pairs so the unsuccessful episodes can
    be written out for a later manual retry.
    """

    downloaded: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    already_present: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


def _label(season: int, episode: int) -> str:
    return f"S{season:02d}E{episode:02d}"


def _ask_range(prompt: str) -> list[int]:
    """Prompt until the user gives a parseable, non-empty range spec."""
    while True:
        text = input(prompt).strip()
        if text.lower() == "all":
            return list(range(1, ALL_SEASONS_LIMIT + 1))
        try:
            values = parse_range_spec(text)
        except ValueError:
            print("  Please enter numbers like '5', '1-9', or '1-9,12-15'.")
            continue
        if values:
            return values
        print("  Please enter at least one number.")


def prompt_batch_plan(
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
    profile_dir: Path | None = None,
) -> BatchPlan | None:
    """Interactively build a BatchPlan. Returns None if the user cancels."""
    while True:
        url = input("Paste an episode URL: ").strip()
        try:
            template, slug, _, _ = parse_episode_url(url)
            break
        except ValueError as exc:
            print(f"  {exc}")

    print(f"Detected series: {title_from_slug(slug)} ({slug})")
    seasons = _ask_range("Which seasons? (e.g. 1-9,12-15, or 'all'): ")
    episodes = _ask_range("Episodes per season? (e.g. 1-26): ")

    plan = BatchPlan(
        template=template,
        series_slug=slug,
        seasons=seasons,
        episodes=episodes,
        output_dir=output_dir,
        ext=ext,
        cookie=cookie,
        ffmpeg_path=ffmpeg_path,
        yt_dlp_path=yt_dlp_path,
        engine=engine,
        concurrent_fragments=concurrent_fragments,
        preferred_audio=preferred_audio,
        headless=headless,
        browser_timeout=browser_timeout,
        profile_dir=profile_dir,
    )

    print(f"\nQueuing {plan.episode_count()} episodes. Missing ones auto-skip.")
    answer = input("Start? [Y/n] ").strip().lower()
    if answer in {"n", "no"}:
        print("Cancelled.")
        return None
    return plan


def _download_one(capture: object, plan: BatchPlan, season: int, episode: int) -> str:
    """Fetch and download a single episode using the reused browser tab.

    Returns an outcome category: "downloaded", "skipped", "already", or
    "failed". Callers map these into the BatchResult tallies.
    """
    label = _label(season, episode)
    page_url = build_episode_url(plan.template, season, episode)
    output_path = episode_output_path(
        plan.output_dir, plan.series_slug, season, episode, plan.ext
    )

    if output_path.exists() and output_path.stat().st_size > 0:
        print(f"[{label}] already downloaded, skipping: {output_path}")
        return "already"

    print(f"\n[{label}] {page_url}")
    try:
        playlist_url, _, browser_cookie = capture_playlist_on_page(
            capture, page_url, plan.browser_timeout
        )
    except Exception as exc:
        # A page navigation/load error for one episode must not abort the batch.
        print(f"[{label}] could not load page: {exc}")
        return "failed"

    if not playlist_url:
        print(f"[{label}] no playlist found (missing or needs interaction) — skipped")
        return "skipped"

    # Reuse the browser's cookies (incl. any Cloudflare clearance) for the
    # download so the segment fetches aren't challenged again.
    download_cookie = browser_cookie or plan.cookie

    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        run_downloader(
            playlist_url=playlist_url,
            output_path=output_path,
            referer=page_url,
            cookie=download_cookie,
            ffmpeg_path=plan.ffmpeg_path,
            yt_dlp_path=plan.yt_dlp_path,
            engine=plan.engine,
            concurrent_fragments=plan.concurrent_fragments,
            preferred_audio=plan.preferred_audio,
        )
    except Exception as exc:
        # Keep the batch going past any single failure (network, ffmpeg, etc.).
        print(f"[{label}] download failed: {exc}")
        return "failed"

    return "downloaded"


def _run_episodes(
    capture: object,
    plan: BatchPlan,
    episodes: list[tuple[int, int]],
    result: BatchResult,
) -> list[tuple[int, int]]:
    """Download a list of (season, episode) pairs into ``result``.

    Returns the pairs that failed (capture/download errors), so the caller can
    retry them. Genuinely-missing episodes are recorded as skipped and not
    returned for retry.
    """
    failed_pairs: list[tuple[int, int]] = []
    navigated = False  # whether the previous episode actually hit the network

    for season, episode in episodes:
        # Pace navigations a little so rapid sequential hits don't look robotic.
        if navigated:
            time.sleep(random.uniform(*PACING_DELAY_SECONDS))

        outcome = _download_one(capture, plan, season, episode)
        navigated = outcome != "already"
        label = _label(season, episode)

        if outcome == "downloaded":
            result.downloaded.append(label)
        elif outcome == "skipped":
            result.skipped.append(label)
        elif outcome == "already":
            result.already_present.append(label)
        else:
            failed_pairs.append((season, episode))

    return failed_pairs


def run_batch(plan: BatchPlan) -> BatchResult:
    """Download every queued episode, retry failures once, then save any leftovers.

    A first pass downloads everything; episodes that error (e.g. an empty
    captured playlist) are retried once, since these are often transient. URLs
    still failing after the retry are written to a file for manual retry later.
    """
    result = BatchResult()
    all_episodes = [
        (season, episode) for season in plan.seasons for episode in plan.episodes
    ]

    with browser_session(
        plan.headless, plan.cookie, profile_dir=plan.profile_dir
    ) as capture:
        failed_pairs = _run_episodes(capture, plan, all_episodes, result)

        if failed_pairs:
            print(f"\nRetrying {len(failed_pairs)} failed episode(s) once...")
            failed_pairs = _run_episodes(capture, plan, failed_pairs, result)

    # Record the still-failing episodes (label + URL) on the result.
    for season, episode in failed_pairs:
        result.failed.append(
            (_label(season, episode), build_episode_url(plan.template, season, episode))
        )

    if result.failed:
        _write_failed_urls(plan, result.failed)

    _print_summary(result)
    return result


def _write_failed_urls(plan: BatchPlan, failed: list[tuple[str, str]]) -> None:
    """Save the URLs of episodes that failed even after retry, for manual runs."""
    series_dir = plan.output_dir / title_from_slug(plan.series_slug)
    series_dir.mkdir(parents=True, exist_ok=True)
    path = series_dir / "failed-episodes.txt"
    lines = [f"{label}\t{url}" for label, url in failed]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nSaved {len(failed)} failed episode URL(s) to: {path}")


def _print_summary(result: BatchResult) -> None:
    print("\n" + "=" * 48)
    print("Batch complete")
    print(f"  Downloaded:      {len(result.downloaded)}")
    print(f"  Already present: {len(result.already_present)}")
    print(f"  Skipped:         {len(result.skipped)}")
    print(f"  Failed:          {len(result.failed)}")
    if result.skipped:
        print(f"  Skipped: {', '.join(result.skipped)}")
    if result.failed:
        print(f"  Failed:  {', '.join(label for label, _ in result.failed)}")
