# RESUME — Rare Animes provider for HLS Downloader

Status/resume notes for the work on registering `https://www.rareanimes.mov/`
as a provider in this repo. Written so a fresh agent (or a later session) can
pick up exactly where things stand.

## Task summary

Register a provider for `rareanimes.mov` that, given a series page URL
(e.g. `https://www.rareanimes.mov/hindi/luckyman-hindi-dubbed-episodes-download-hd/`),
downloads every listed episode.

Scraping algorithm the provider implements:
1. On the series page, find `<p>` tags whose text contains `Episode`.
2. Take the **next** `<p>`; inside it there is an `<a>` (sibling of a `<span>`)
   linking to a video provider (`https://codedew.com/zipper/?url=...`).
3. Follow all redirects from that link. It 302s to
   `https://codedew.com/multiquality/?url=...`, whose HTML contains
   `<div id="videoPlayer"><iframe src="..."></iframe></div>`.
4. Take the iframe `src` (e.g. `https://argon.razorshell.space/embed/<id>`).
5. That embed page runs JS (`_juicycodes(...)`) which builds a signed request to
   a random `*.groovy.monster/stream/...` host — an HLS `.m3u8` (byte-range
   fragmented MP4). Open it in the browser, capture the signed m3u8 URL from
   network traffic, then download it with the file named after the episode.

## Files

- `providers.py` (NEW) — provider registry + rareanimes provider.
  - `Provider` / `Episode` dataclasses; `PROVIDERS` dict; `match_provider(url)`.
  - `rareanimes_list_episodes(page_url, cookie)` — static `<p>` parsing
    (stdlib `html.parser.HTMLParser`, no BeautifulSoup).
  - `resolve_embed_url(provider_url, cookie)` — follows zipper redirect (urllib
    auto-follows), regex for `id="videoPlayer"` → iframe src.
  - `rareanimes_pick_stream_url(all_urls)` — picks the `*.groovy.monster/stream/`
    URL from captured traffic (falls back to `.m3u8`).
  - `run_provider(...)` — the episode loop: resolve embed → browser capture →
    download, with 2–5s pacing, skip-if-exists, and a summary. Auto-detected by
    hostname from `hls_downloader.run_single`.
- `hls_downloader.py` (MODIFIED):
  - `CapturePage` now records **all** request/response URLs into `all_urls`
    (reset per navigation); `found_urls` stays the `.m3u8`-only list.
  - `fetch_bytes(..., extra_headers=None, range_header=None)`.
  - `HLSProxy` accepts `extra_headers`; `handle_request` forwards the client's
    `Range` header upstream (critical — see gotchas).
  - `run_downloader(..., extra_headers=None)`.
  - NEW `stream_download_headers(referer, cookie)` and
    `run_direct_download(stream_url, output_path, *, referer, cookie, ...)`.
    `run_direct_download` streams bytes directly; if the response is an m3u8 it
    delegates to `run_downloader` with the browser headers.
  - `run_single` auto-detects a provider and calls `providers.run_provider`.

## Verified end-to-end

A single-episode run through the full provider loop succeeded:
- `Downloaded: 1, Skipped: 0, Failed: 0`
- Output: `Episode 01 – Lucky Alien Mantis!.mp4` = 56,644,776 bytes (identical
  to the pre-existing `test.mp4` in the repo root, which was a manually captured
  download of that same episode).

## Gotchas (critical for resuming — do not "simplify" these away)

1. **Range header**: the m3u8 is byte-range fragmented MP4 (`#EXT-X-BYTERANGE`).
   yt-dlp/ffmpeg fetch each fragment with a `Range:` header. The HLS proxy MUST
   forward the incoming `Range` header upstream. Without it, the signed CDN host
   returns the whole (large) resource, which hangs/closes → 502/timeouts.
2. **Browser-style headers**: the signed host rejects plain requests.
   `stream_download_headers()` sends `Origin: https://argon.razorshell.space`,
   `Referer`, `sec-ch-ua`, `sec-fetch-*`, `accept-encoding: identity`, plus
   cookies (incl. cf_clearance). These are threaded into the HLS proxy via
   `extra_headers`, so **both** the yt-dlp and ffmpeg engines work (they only
   ever talk to the local proxy).
3. **Concurrency = 1**: the CDN throttles concurrent fragment connections.
   - `--concurrent-fragments 16` (default): fails almost immediately.
   - `8`: fails ~halfway. `2`: reaches ~97% then fails on the last fragments.
   - `1`: reliable (verified twice, exact byte count).
   The rareanimes `Provider` sets `max_concurrent_fragments=1`, and
   `run_provider` clamps `min(concurrent_fragments, provider.max_concurrent_fragments)`.
   If a future CDN change allows more, raise this value (test first).
4. **Signed URLs expire** (~2–3 min). Sequential download at ~180–320 KiB/s stays
   inside the window; anything slower/parallel can outlive tokens (502s).
   yt-dlp's 10x retries recover transient errors.
5. `test.ps1` (repo root) contains a captured signed stream request that is now
   expired (403) — kept as a reference for the exact headers the CDN expects.
6. The embed page may hit a Cloudflare interstitial; the user solves it once.
   The persistent profile at `~/.hls-downloader/chrome-profile` reuses
   `cf_clearance` across episodes/runs.

## Current background run

A full 25-episode run was launched (download-all behavior, auto-detected by URL):

- Command:
  `python hls_downloader.py "https://www.rareanimes.mov/hindi/luckyman-hindi-dubbed-episodes-download-hd/"`
- PID file: `C:\Users\srava\AppData\Local\Temp\opencode\rareanimes_full.pid`
- Stdout log: `C:\Users\srava\AppData\Local\Temp\opencode\rareanimes_full.log`
- Stderr log: `C:\Users\srava\AppData\Local\Temp\opencode\rareanimes_full.err.log`
- Output dir: `C:\Users\srava\Downloads\rareanimes\` (folder per provider name)
- Last observed state: episode 1 at ~96–97% (fragment ~133/137). Roughly
  3–5 min per episode → expect ~1.5–2h for all 25.

How to monitor/resume it:
- `Get-Content C:\Users\srava\AppData\Local\Temp\opencode\rareanimes_full.log -Wait`
- Check alive: `Get-Process -Id (Get-Content C:\Users\srava\AppData\Local\Temp\opencode\rareanimes_full.pid)`
- Check outputs: `Get-ChildItem -Recurse C:\Users\srava\Downloads\rareanimes`
- In-progress files appear as `.mp4.part` + `.mp4.ytdl`; completed are `.mp4`.

## Remaining / optional tasks

- Let the background run finish; confirm all 25 episodes land as non-empty `.mp4`.
- Decide whether to keep `test.ps1` (expired manual capture) and `test.mp4`
  (a downloaded episode) in the repo, or remove them.
- Optional: add a short "Providers" section to `README.md` (not done yet).
- Optional: if the CDN relaxes, bump `max_concurrent_fragments` (re-test with
  `2` before going higher).

## Verification commands

- Compile check:
  `python -m py_compile hls_downloader.py providers.py urls.py batch.py`
- Static extraction (no browser):
  ```
  python -c "import providers; eps = providers.rareanimes_list_episodes('https://www.rareanimes.mov/hindi/luckyman-hindi-dubbed-episodes-download-hd/', None); print(len(eps), eps[0])"
  ```
- Registration check:
  `python -c "import providers; print(providers.match_provider('https://www.rareanimes.mov/x/').name)"`