#!/usr/bin/env python3
"""Download an authorized HLS video from a page or m3u8 URL.

This script fetches a video page, finds an HLS playlist URL, chooses a safe
output filename, and delegates the actual segment download/remuxing to ffmpeg.
"""

from __future__ import annotations

import argparse
import contextlib
import html
import importlib
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import Request, urlopen

from playwright_stealth import ALL_EVASIONS_DISABLED_KWARGS, Stealth

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/149.0.0.0 Safari/537.36"
)
DEFAULT_OUTPUT_DIR = Path.home() / "Downloads"
# Persistent Chromium profile so a solved Cloudflare clearance (cf_clearance)
# survives across navigations and across runs, avoiding a fresh challenge per
# episode.
DEFAULT_PROFILE_DIR = Path.home() / ".hls-downloader" / "chrome-profile"
DEFAULT_AUDIO_LANGUAGE = "hindi"

M3U8_RE = re.compile(
    r"(?P<url>(?:https?:)?//[^\s'\"<>\\]+?\.m3u8(?:\?[^\s'\"<>\\]*)?|[^\s'\"<>\\]+?\.m3u8(?:\?[^\s'\"<>\\]*)?)",
    re.IGNORECASE,
)
TITLE_PATTERNS = [
    re.compile(
        r'<meta\s+property=["\']og:title["\']\s+content=["\'](?P<title>.*?)["\']',
        re.I | re.S,
    ),
    re.compile(
        r'<meta\s+name=["\']twitter:title["\']\s+content=["\'](?P<title>.*?)["\']',
        re.I | re.S,
    ),
    re.compile(r"<title[^>]*>(?P<title>.*?)</title>", re.I | re.S),
]
QUOTED_URI_RE = re.compile(r'URI="(?P<uri>[^"]+)"')
HLS_ATTRIBUTE_RE = re.compile(r'(?P<key>[A-Z0-9-]+)=(?P<value>"[^"]*"|[^,]*)')


def hls_attributes(line: str) -> dict[str, str]:
    return {
        match.group("key"): match.group("value").strip('"')
        for match in HLS_ATTRIBUTE_RE.finditer(line)
    }


def set_hls_attribute(line: str, key: str, value: str) -> str:
    pattern = re.compile(rf'(?P<prefix>{re.escape(key)}=)("[^"]*"|[^,]*)')
    if pattern.search(line):
        return pattern.sub(rf"\g<prefix>{value}", line, count=1)
    return f"{line},{key}={value}"


def browser_like_headers(cookie: str | None) -> dict[str, str]:
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": DEFAULT_USER_AGENT,
    }

    if cookie:
        headers["Cookie"] = cookie

    return headers


def fetch_bytes(
    url: str,
    cookie: str | None,
    referer: str | None = None,
    extra_headers: dict[str, str] | None = None,
    range_header: str | None = None,
) -> tuple[bytes, str]:
    headers = browser_like_headers(cookie)
    headers["Accept"] = "*/*"
    if referer:
        headers["Referer"] = referer
    if extra_headers:
        headers.update(extra_headers)
    if range_header:
        headers["Range"] = range_header

    request = Request(url, headers=headers)
    with urlopen(request, timeout=30) as response:
        content_type = response.headers.get_content_type() or "application/octet-stream"
        return response.read(), content_type


def fetch_text(url: str, cookie: str | None) -> str:
    data, _ = fetch_bytes(url, cookie)
    return data.decode("utf-8", errors="replace")


class HLSProxy:
    def __init__(
        self,
        cookie: str | None,
        referer: str | None,
        preferred_audio: str | None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.cookie = cookie
        self.referer = referer
        self.preferred_audio = preferred_audio
        self.extra_headers = extra_headers
        self._url_by_id: dict[str, str] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if not self._server:
            raise RuntimeError("HLS proxy has not been started")
        port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}"

    def start(self) -> None:
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                proxy.handle_request(self)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        if self._thread:
            self._thread.join(timeout=5)

    def register(self, upstream_url: str, extension: str) -> str:
        item_id = uuid.uuid4().hex
        self._url_by_id[item_id] = upstream_url
        return f"{self.base_url}/{item_id}{extension}"

    def handle_request(self, handler: BaseHTTPRequestHandler) -> None:
        item_id = Path(urlparse(handler.path).path).stem
        upstream_url = self._url_by_id.get(item_id)
        if not upstream_url:
            handler.send_error(404, "Unknown proxied URL")
            return

        # Byte-range playlists (EXT-X-BYTERANGE) fetch each fragment with a
        # Range header; the upstream signed host refuses a full-body fetch, so
        # forward the client's Range request to the CDN.
        range_header = handler.headers.get("Range")

        try:
            data, content_type = fetch_bytes(
                upstream_url,
                self.cookie,
                self.referer,
                self.extra_headers,
                range_header=range_header,
            )
            if self.looks_like_playlist(upstream_url, data, content_type):
                data = self.rewrite_playlist(upstream_url, data)
                content_type = "application/vnd.apple.mpegurl"

            handler.send_response(200)
            handler.send_header("Content-Type", content_type)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
        except Exception as exc:
            handler.send_error(502, f"Failed to proxy upstream URL: {exc}")

    def looks_like_playlist(self, url: str, data: bytes, content_type: str) -> bool:
        first_bytes = data[:64].lstrip()
        return (
            ".m3u8" in urlparse(url).path.lower()
            or "mpegurl" in content_type.lower()
            or first_bytes.startswith(b"#EXTM3U")
        )

    def rewrite_playlist(self, playlist_url: str, data: bytes) -> bytes:
        text = data.decode("utf-8", errors="replace")
        lines = text.splitlines()
        preferred_audio_found = any(
            self.is_preferred_audio_media_line(line.strip(), playlist_url)
            for line in lines
        )
        rewritten_lines: list[str] = []
        expect_variant_playlist = False

        for line in lines:
            stripped = line.strip()

            if self.is_audio_media_line(stripped):
                if preferred_audio_found and not self.is_preferred_audio_media_line(
                    stripped, playlist_url
                ):
                    continue

                rewritten_line = self.rewrite_quoted_uri(line, playlist_url, stripped)
                if preferred_audio_found:
                    rewritten_line = set_hls_attribute(rewritten_line, "DEFAULT", "YES")
                    rewritten_line = set_hls_attribute(
                        rewritten_line, "AUTOSELECT", "YES"
                    )
                rewritten_lines.append(rewritten_line)
                continue

            if stripped.startswith("#EXT-X-STREAM-INF"):
                expect_variant_playlist = True
                rewritten_lines.append(line)
                continue

            if stripped.startswith("#") and 'URI="' in stripped:
                rewritten_lines.append(
                    self.rewrite_quoted_uri(line, playlist_url, stripped)
                )
                continue

            if not stripped or stripped.startswith("#"):
                rewritten_lines.append(line)
                continue

            upstream_url = urljoin(playlist_url, stripped)
            extension = (
                ".m3u8"
                if expect_variant_playlist or ".m3u8" in stripped.lower()
                else ".ts"
            )
            rewritten_lines.append(self.register(upstream_url, extension))
            expect_variant_playlist = False

        return ("\n".join(rewritten_lines) + "\n").encode("utf-8")

    def is_audio_media_line(self, stripped_line: str) -> bool:
        if not stripped_line.startswith("#EXT-X-MEDIA"):
            return False
        return hls_attributes(stripped_line).get("TYPE", "").upper() == "AUDIO"

    def is_preferred_audio_media_line(
        self, stripped_line: str, playlist_url: str
    ) -> bool:
        if not self.preferred_audio or not self.is_audio_media_line(stripped_line):
            return False

        attrs = hls_attributes(stripped_line)
        language = attrs.get("LANGUAGE", "").lower()
        preferred = self.preferred_audio.lower()
        aliases = self.audio_language_aliases(preferred)

        if language in aliases:
            return True

        searchable_parts = [
            attrs.get("NAME", ""),
            attrs.get("URI", ""),
            urljoin(playlist_url, attrs.get("URI", "")) if attrs.get("URI") else "",
        ]
        searchable = " ".join(searchable_parts).lower()
        return any(alias in searchable for alias in aliases if len(alias) > 2)

    def audio_language_aliases(self, preferred: str) -> set[str]:
        aliases = {preferred}
        if preferred in {"hindi", "hin", "hi"}:
            aliases.update({"hindi", "hin", "hi", "hi-in"})
        return aliases

    def rewrite_quoted_uri(
        self, line: str, playlist_url: str, stripped_line: str
    ) -> str:
        def replace(match: re.Match[str]) -> str:
            upstream_url = urljoin(playlist_url, match.group("uri"))
            extension = self.extension_for_quoted_uri(upstream_url, stripped_line)
            proxied_url = self.register(upstream_url, extension)
            return f'URI="{proxied_url}"'

        return QUOTED_URI_RE.sub(replace, line)

    def extension_for_quoted_uri(self, upstream_url: str, stripped_line: str) -> str:
        if stripped_line.startswith("#EXT-X-MEDIA"):
            return ".m3u8"
        if stripped_line.startswith("#EXT-X-KEY"):
            return ".key"
        if stripped_line.startswith("#EXT-X-MAP"):
            return ".ts"

        path = urlparse(upstream_url).path
        return Path(path).suffix or ".bin"


def normalize_possible_js_string(value: str) -> str:
    """Undo common escaping found inside inline scripts/JSON."""
    value = html.unescape(value)
    value = value.replace("\\/", "/")

    # Some pages include URLs as unicode-escaped JSON strings.
    if "\\u" in value or "\\x" in value:
        try:
            value = bytes(value, "utf-8").decode("unicode_escape")
        except UnicodeDecodeError:
            pass

    return value


def extract_m3u8_urls(page_url: str, text: str) -> list[str]:
    normalized = normalize_possible_js_string(text)
    urls: list[str] = []

    for match in M3U8_RE.finditer(normalized):
        raw_url = match.group("url")
        url = unquote(raw_url)

        if url.startswith("//"):
            url = f"{urlparse(page_url).scheme}:{url}"
        else:
            url = urljoin(page_url, url)

        if url not in urls:
            urls.append(url)

    return urls


def choose_playlist(urls: Iterable[str]) -> str | None:
    urls = list(urls)
    if not urls:
        return None

    # Prefer a master playlist if present; otherwise use the first variant found.
    for url in urls:
        if "master" in url.lower():
            return url

    return urls[0]


def cookie_header_to_playwright_cookies(
    cookie: str, page_url: str
) -> list[dict[str, object]]:
    parsed = urlparse(page_url)
    domain = parsed.hostname or ""
    secure = parsed.scheme == "https"
    cookies: list[dict[str, object]] = []

    for chunk in cookie.split(";"):
        if "=" not in chunk:
            continue

        name, value = chunk.split("=", 1)
        name = name.strip()
        value = value.strip()

        if not name:
            continue

        cookies.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": "/",
                "secure": secure,
                "httpOnly": False,
                "sameSite": "Lax",
            }
        )

    return cookies


def playwright_cookies_to_header(cookies: list[dict[str, Any]]) -> str:
    """Turn Playwright ``context.cookies()`` into a ``Cookie:`` header string.

    The browser earns cookies like ``cf_clearance`` by solving Cloudflare's
    challenge; passing them to the yt-dlp/ffmpeg download path lets those tools
    reuse the same clearance instead of being challenged again per request.
    """
    return "; ".join(
        f"{cookie['name']}={cookie['value']}"
        for cookie in cookies
        if cookie.get("name")
    )


def extract_title(page_url: str, text: str) -> str:
    for pattern in TITLE_PATTERNS:
        match = pattern.search(text)
        if match:
            title = re.sub(r"\s+", " ", html.unescape(match.group("title"))).strip()
            if title:
                return title

    parsed = urlparse(page_url)
    fallback = Path(parsed.path.rstrip("/")).name or parsed.netloc or "video"
    return unquote(fallback)


def safe_filename(name: str, default: str = "video") -> str:
    name = html.unescape(name).strip()
    name = re.sub(r"[\\/:*?\"<>|]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:180] or default


def ffmpeg_headers(referer: str | None, cookie: str | None) -> str:
    headers = [
        "Accept: */*",
        "Accept-Language: en-US,en;q=0.9",
        f"User-Agent: {DEFAULT_USER_AGENT}",
    ]

    if referer:
        headers.append(f"Referer: {referer}")
    if cookie:
        headers.append(f"Cookie: {cookie}")

    return "\r\n".join(headers) + "\r\n"


def resolve_executable(executable: str, install_hint: str) -> str:
    resolved = shutil.which(executable) or executable
    if not Path(resolved).exists() and not shutil.which(resolved):
        raise RuntimeError(install_hint)
    return resolved


def resolve_optional_executable(executable: str) -> str | None:
    resolved = shutil.which(executable)
    if resolved:
        return resolved

    path = Path(executable)
    if path.exists():
        return str(path)

    return None


def run_ffmpeg(
    input_url: str,
    output_path: Path,
    referer: str | None,
    cookie: str | None,
    ffmpeg_path: str,
) -> None:
    resolved_ffmpeg = resolve_executable(
        ffmpeg_path,
        "ffmpeg was not found. Add it to PATH or pass --ffmpeg with the "
        "full path to ffmpeg.exe.",
    )

    command = [
        resolved_ffmpeg,
        "-hide_banner",
        "-y",
        "-http_persistent",
        "0",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "5",
        "-headers",
        ffmpeg_headers(referer, cookie),
        "-protocol_whitelist",
        "file,http,https,tcp,tls,crypto,data",
        "-allowed_extensions",
        "ALL",
        "-f",
        "hls",
        "-i",
        input_url,
        "-c",
        "copy",
        str(output_path),
    ]

    print("Running ffmpeg with HLS allowed_extensions=ALL")
    _ = subprocess.run(command, check=True)


def ytdlp_command_prefix(yt_dlp_path: str) -> list[str] | None:
    resolved_ytdlp = shutil.which(yt_dlp_path)
    if resolved_ytdlp:
        return [resolved_ytdlp]

    try:
        importlib.import_module("yt_dlp")
    except ImportError:
        return None

    return [sys.executable, "-m", "yt_dlp"]


def run_ytdlp(
    input_url: str,
    output_path: Path,
    yt_dlp_path: str,
    ffmpeg_path: str,
    concurrent_fragments: int,
) -> None:
    command_prefix = ytdlp_command_prefix(yt_dlp_path)
    if not command_prefix:
        raise RuntimeError(
            "yt-dlp was not found. Install it with 'python -m pip install yt-dlp' "
            "or use --engine ffmpeg."
        )

    output_format = output_path.suffix.lstrip(".") or "mp4"
    command = [
        *command_prefix,
        # "--no-part", this option causes yt-dlp to not use tmp folder
        # Pick the highest-resolution video plus best audio, falling back to
        # the best single combined stream when separate tracks are unavailable.
        "-f",
        "bv*+ba/b",
        "--concurrent-fragments",
        str(concurrent_fragments),
        "--hls-use-mpegts",
        "--merge-output-format",
        output_format,
        "--remux-video",
        output_format,
        "-o",
        str(output_path),
    ]

    resolved_ffmpeg = resolve_optional_executable(ffmpeg_path)
    if resolved_ffmpeg:
        command.extend(["--ffmpeg-location", resolved_ffmpeg])
    else:
        print(
            "Warning: ffmpeg was not found by the script. yt-dlp can download "
            "separate audio/video files, but muxing requires ffmpeg. Pass "
            "--ffmpeg with the full path to ffmpeg.exe if merging fails."
        )

    command.append(input_url)

    print(f"Running yt-dlp with {concurrent_fragments} concurrent fragments")
    _ = subprocess.run(command, check=True)


def run_downloader(
    playlist_url: str,
    output_path: Path,
    referer: str | None,
    cookie: str | None,
    ffmpeg_path: str,
    yt_dlp_path: str,
    engine: str,
    concurrent_fragments: int,
    preferred_audio: str | None,
    extra_headers: dict[str, str] | None = None,
) -> None:
    proxy = HLSProxy(
        cookie=cookie,
        referer=referer,
        preferred_audio=preferred_audio,
        extra_headers=extra_headers,
    )
    proxy.start()
    input_url = proxy.register(playlist_url, ".m3u8")

    try:
        selected_engine = engine
        if selected_engine == "auto":
            selected_engine = (
                "yt-dlp" if ytdlp_command_prefix(yt_dlp_path) else "ffmpeg"
            )

        print(f"Downloading to: {output_path}")
        print(f"Using local HLS proxy: {input_url}")
        print(f"Downloader engine: {selected_engine}")
        if preferred_audio:
            print(f"Preferred audio language: {preferred_audio}")

        if selected_engine == "yt-dlp":
            run_ytdlp(
                input_url, output_path, yt_dlp_path, ffmpeg_path, concurrent_fragments
            )
        else:
            run_ffmpeg(input_url, output_path, referer, cookie, ffmpeg_path)
    finally:
        proxy.stop()


def stream_download_headers(referer: str | None, cookie: str | None) -> dict[str, str]:
    """Headers a browser sends for a signed direct-file stream request.

    Providers such as the codedew.com/groovy.monster chain accept the download
    only when the request carries the same Origin, sec-ch-ua, and sec-fetch
    headers a real player tab would send.
    """
    origin = ""
    if referer:
        parsed = urlparse(referer)
        origin = f"{parsed.scheme}://{parsed.netloc}"

    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": origin,
        "Referer": f"{origin}/" if origin else referer or "",
        "sec-ch-ua": '"Not=A?Brand";v="99", "Google Chrome";v="151", "Chromium";v="151"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "cross-site",
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


def run_direct_download(
    stream_url: str,
    output_path: Path,
    *,
    referer: str | None,
    cookie: str | None,
    ffmpeg_path: str,
    yt_dlp_path: str,
    engine: str,
    concurrent_fragments: int,
    preferred_audio: str | None,
) -> None:
    """Stream a direct (non-HLS) video URL to ``output_path``.

    Some providers hand out a signed direct file URL (captured from the
    player's network traffic) rather than an m3u8 playlist. We replay that
    request with browser-style headers. If the response turns out to be an HLS
    playlist after all, we delegate to the usual HLS downloader.
    """
    request = Request(stream_url, headers=stream_download_headers(referer, cookie))
    with urlopen(request, timeout=120) as response:
        content_type = response.headers.get_content_type()
        first_chunk = response.read(65536)

        if first_chunk.lstrip().startswith(b"#EXTM3U") or "mpegurl" in content_type:
            run_downloader(
                playlist_url=stream_url,
                output_path=output_path,
                referer=referer,
                cookie=cookie,
                ffmpeg_path=ffmpeg_path,
                yt_dlp_path=yt_dlp_path,
                engine=engine,
                concurrent_fragments=concurrent_fragments,
                preferred_audio=preferred_audio,
                extra_headers=stream_download_headers(referer, cookie),
            )
            return

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "wb") as out:
            out.write(first_chunk)
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                out.write(chunk)
    print(f"Saved: {output_path}")


def _import_playwright() -> Any:
    try:
        return importlib.import_module("playwright.sync_api")
    except ImportError as exc:
        message = (
            "Playwright is required for browser capture. Install it with: "
            "pip install playwright && python -m playwright install chromium"
        )
        raise RuntimeError(message) from exc


class CapturePage:
    """A single reused browser tab plus the .m3u8 URLs it has observed.

    The site's Cloudflare re-challenges on every fresh top-level ``page.goto``,
    but navigating from *within* an already-cleared document (via
    ``location.assign``) does not. So we do a real ``goto`` only for the first
    episode (where the user solves the challenge once), then reach every later
    episode with in-page navigation — turning a per-episode challenge into a
    once-per-run one. Network listeners are attached once; the found-URL list is
    cleared per navigation so captures don't bleed between episodes.
    """

    def __init__(self, context: Any) -> None:
        self.context = context
        # A persistent context opens with a blank page already; reuse it instead
        # of leaving an extra empty tab around.
        self.page = context.pages[0] if context.pages else context.new_page()
        self.found_urls: list[str] = []
        self.all_urls: list[str] = []
        self._navigated_once = False

        self.page.on("request", lambda request: self._remember(request.url))
        self.page.on("response", lambda response: self._remember(response.url))

    def _remember(self, url: str) -> None:
        if url not in self.all_urls:
            self.all_urls.append(url)
        if ".m3u8" in url.lower() and url not in self.found_urls:
            self.found_urls.append(url)

    def reset(self) -> None:
        self.found_urls.clear()
        self.all_urls.clear()

    def navigate(self, url: str, timeout_ms: int) -> None:
        """Go to ``url``: a real load the first time, in-page navigation after.

        The first navigation uses ``page.goto`` (the user solves Cloudflare's
        challenge once). Every later navigation uses ``location.assign`` from the
        cleared document, which the site does not re-challenge.
        """
        if not self._navigated_once:
            self.page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            self._navigated_once = True
            return

        self.page.evaluate("(u) => window.location.assign(u)", url)
        with contextlib.suppress(Exception):
            self.page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)


@contextlib.contextmanager
def browser_session(
    headless: bool,
    cookie: str | None,
    cookie_url: str | None = None,
    profile_dir: Path | None = None,
) -> Iterator[CapturePage]:
    """Open one persistent Chromium tab and yield a reusable ``CapturePage``.

    The browser uses an on-disk profile (``profile_dir``) so a solved Cloudflare
    clearance persists across navigations and across runs — once verified, later
    episodes reuse the clearance instead of being challenged again. Reusing a
    single context/tab also avoids relaunching the browser per episode. Cookies
    (if given) are added once for the host derived from ``cookie_url``.
    """
    playwright_sync_api = _import_playwright()
    stealth = Stealth(init_scripts_only=True)
    profile_dir = profile_dir or DEFAULT_PROFILE_DIR
    profile_dir.mkdir(parents=True, exist_ok=True)

    with playwright_sync_api.sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(profile_dir),
            headless=headless,
            user_agent=DEFAULT_USER_AGENT,
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        stealth.apply_stealth_sync(context)

        if cookie and cookie_url:
            context.add_cookies(
                cookie_header_to_playwright_cookies(cookie, cookie_url)
            )

        try:
            yield CapturePage(context)
        finally:
            context.close()


# Markers that indicate we're still looking at a Cloudflare challenge page
# rather than the real video page.
CLOUDFLARE_MARKERS = (
    "just a moment",
    "checking your browser",
    "cf-challenge",
    "challenge-platform",
    "verify you are human",
)


def looks_like_cloudflare_challenge(title: str, html_text: str) -> bool:
    haystack = f"{title}\n{html_text[:4000]}".lower()
    return any(marker in haystack for marker in CLOUDFLARE_MARKERS)


def safe_page_title(page: Any) -> str:
    """Read page.title(), tolerating a page that is mid-navigation."""
    try:
        return page.title()
    except Exception:
        return ""


def safe_page_content(page: Any) -> str:
    """Read page.content(), tolerating a page that is mid-navigation.

    Players and ad frames on these sites trigger redirects/reloads, and
    Playwright raises if we read while the DOM is being swapped. Returning an
    empty string lets the caller fall back to network-captured URLs instead of
    crashing the whole batch.
    """
    try:
        return page.content()
    except Exception:
        return ""


# Markers that indicate a missing/unavailable episode page rather than a player.
NOT_FOUND_MARKERS = (
    "page not found",
    "404 not found",
    "nothing was found",
    "error 404",
)


def page_is_not_found(title: str, html_text: str) -> bool:
    haystack = f"{title}\n{html_text[:4000]}".lower()
    return any(marker in haystack for marker in NOT_FOUND_MARKERS)


def wait_past_cloudflare(page: Any, timeout_ms: int) -> None:
    """Give a Cloudflare interstitial time to clear before we read the page.

    Cloudflare serves a challenge page first and only swaps in the real content
    (and sets ``cf_clearance``) once its JS finishes. We poll until the page no
    longer looks like a challenge, then let the network settle.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if not looks_like_cloudflare_challenge(
            safe_page_title(page), safe_page_content(page)
        ):
            break
        page.wait_for_timeout(500)

    # Let late XHRs (the player fetching its .m3u8) settle once cleared.
    with contextlib.suppress(Exception):
        page.wait_for_load_state("networkidle", timeout=timeout_ms)


def capture_playlist_on_page(
    capture: CapturePage, page_url: str, timeout_ms: int
) -> tuple[str | None, str | None, str]:
    """Navigate the reused tab to ``page_url`` and capture its HLS playlist.

    Waits past any Cloudflare challenge, then polls for the player's ``.m3u8``
    across the full timeout window (the player often requests it a few seconds
    after the page settles). Returns ``(playlist_url, title, cookie_header)`` and
    never raises on a missing ``.m3u8`` (returns ``None``), so batch mode can
    skip and continue.
    """
    page = capture.page
    capture.reset()

    # First episode does a real load (user solves Cloudflare once); later
    # episodes navigate in-page, which the site does not re-challenge.
    capture.navigate(page_url, timeout_ms)
    wait_past_cloudflare(page, timeout_ms)

    # A genuinely missing episode shows a "not found" page; skip fast instead of
    # polling the full timeout for a .m3u8 that will never appear. (In-page
    # navigation gives no HTTP status, so we detect it from the page itself.)
    if page_is_not_found(safe_page_title(page), safe_page_content(page)):
        return None, None, ""

    # The player frequently requests the .m3u8 only after the page settles.
    # The network listeners on CapturePage record it whenever it arrives, so we
    # poll the captured list across the full window instead of relying on a
    # single wait that might start after the request already fired.
    deadline = time.monotonic() + timeout_ms / 1000
    while not capture.found_urls and time.monotonic() < deadline:
        page.wait_for_timeout(500)

    title = (
        safe_page_title(page)
        or Path(urlparse(page_url).path.rstrip("/")).name
        or "video"
    )
    page_html = safe_page_content(page)
    cookie_header = playwright_cookies_to_header(capture.context.cookies())

    playlist_url = choose_playlist(capture.found_urls) or choose_playlist(
        extract_m3u8_urls(page_url, page_html)
    )
    return playlist_url, title, cookie_header


def resolve_playlist_with_browser(
    page_url: str,
    cookie: str | None,
    timeout_ms: int,
    headless: bool,
    profile_dir: Path | None = None,
) -> tuple[str, str, str]:
    """Single-page browser capture: open a browser, capture, raise if missing.

    Thin wrapper over ``browser_session`` + ``capture_playlist_on_page`` that
    preserves the original raise-on-failure behavior for one-off downloads.
    Returns ``(playlist_url, title, cookie_header)`` where the cookie header
    carries the browser session (including any Cloudflare clearance).
    """
    with browser_session(
        headless, cookie, cookie_url=page_url, profile_dir=profile_dir
    ) as capture:
        playlist_url, title, cookie_header = capture_playlist_on_page(
            capture, page_url, timeout_ms
        )

    if not playlist_url:
        message = (
            "No .m3u8 URL was captured from the browser session. The video may "
            "need user interaction, a fresher cookie, or DRM-protected playback."
        )
        raise RuntimeError(message)

    return playlist_url, title or "video", cookie_header


def resolve_playlist_from_page(page_url: str, cookie: str | None) -> tuple[str, str]:
    page_text = fetch_text(page_url, cookie)

    playlist_url = choose_playlist(extract_m3u8_urls(page_url, page_text))
    if not playlist_url:
        message = (
            "No .m3u8 URL was found in the page HTML. The site may generate it "
            "after JavaScript runs; pass --m3u8 with the playlist URL copied "
            "from the browser network tab, or use --dump-html to inspect the page."
        )
        raise RuntimeError(message)

    title = extract_title(page_url, page_text)
    return playlist_url, title


def dump_html(page_url: str, cookie: str | None, output_dir: Path) -> Path:
    page_text = fetch_text(page_url, cookie)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "page.html"
    _ = path.write_text(page_text, encoding="utf-8")
    return path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Find an HLS playlist from a video page and download it with ffmpeg.",
    )
    parser.add_argument(
        "url",
        nargs="?",
        help=(
            "Video page URL for a single download. If --m3u8 is used, this is the "
            "Referer. Omit it to enter interactive batch mode for a whole series."
        ),
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Force interactive batch mode even if a URL is given.",
    )
    parser.add_argument(
        "--m3u8",
        help="Known HLS playlist URL. Use this when the page builds the stream with JavaScript.",
    )
    parser.add_argument(
        "--cookie",
        help="Cookie header value, for example: 'fireplayer_player=abc123'.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Directory where the video will be saved. Default: {DEFAULT_OUTPUT_DIR}",
    )
    parser.add_argument(
        "--name",
        help="Output filename without extension. Defaults to the page title.",
    )
    parser.add_argument(
        "--ext",
        default="mp4",
        help="Output container extension. Default: mp4",
    )
    parser.add_argument(
        "--ffmpeg",
        default="ffmpeg",
        help="ffmpeg executable or full path to ffmpeg.exe. Default: ffmpeg",
    )
    parser.add_argument(
        "--yt-dlp",
        default="yt-dlp",
        help="yt-dlp executable or full path. Default: yt-dlp",
    )
    parser.add_argument(
        "--engine",
        choices=["auto", "yt-dlp", "ffmpeg"],
        default="auto",
        help="Download engine. auto uses yt-dlp if installed, otherwise ffmpeg.",
    )
    parser.add_argument(
        "--concurrent-fragments",
        type=int,
        default=16,
        help="Number of HLS fragments to download in parallel with yt-dlp. Default: 16",
    )
    parser.add_argument(
        "--audio-language",
        default=DEFAULT_AUDIO_LANGUAGE,
        help="Preferred audio language for HLS alternate audio. Default: hindi",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Use browser capture. This is already the default unless --html-only is set.",
    )
    parser.add_argument(
        "--html-only",
        action="store_true",
        help="Skip browser capture and search only the initial page HTML.",
    )
    parser.add_argument(
        "--browser-timeout",
        type=int,
        default=30000,
        help=(
            "Browser capture timeout in milliseconds, applied to both the "
            "Cloudflare wait and the playlist poll. Default: 30000"
        ),
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Chromium in headless mode. By default, the browser is visible.",
    )
    parser.add_argument(
        "--profile-dir",
        default=str(DEFAULT_PROFILE_DIR),
        help=(
            "Persistent Chromium profile directory. A solved Cloudflare "
            f"clearance is reused from here across runs. Default: {DEFAULT_PROFILE_DIR}"
        ),
    )
    parser.add_argument(
        "--dump-html",
        action="store_true",
        help="Save the fetched page HTML to output-dir/page.html and exit.",
    )
    return parser.parse_args()


def run_single(args: argparse.Namespace, output_dir: Path) -> int:
    """Resolve and download one video — the original single-URL behavior."""
    if args.dump_html:
        path = dump_html(args.url, args.cookie, output_dir)
        print(f"Saved HTML to: {path}")
        return 0

    # A registered provider (matched by hostname) knows how to read its own
    # listing page, so hand the whole episode list to it before falling back to
    # the generic page-scrape resolution below.
    import providers

    provider = providers.match_provider(args.url)
    if provider:
        return providers.run_provider(
            provider,
            args.url,
            output_dir=output_dir,
            ext=args.ext,
            cookie=args.cookie,
            ffmpeg_path=args.ffmpeg,
            yt_dlp_path=args.yt_dlp,
            engine=args.engine,
            concurrent_fragments=args.concurrent_fragments,
            preferred_audio=args.audio_language,
            headless=args.headless,
            browser_timeout=args.browser_timeout,
            profile_dir=Path(args.profile_dir),
        )

    # Cookies for the download path: prefer cookies the browser earned (e.g.
    # Cloudflare clearance), falling back to any user-supplied --cookie.
    download_cookie = args.cookie

    if args.m3u8:
        playlist_url = args.m3u8
        title = args.name or Path(urlparse(args.url).path.rstrip("/")).name or "video"
    elif args.html_only:
        playlist_url, title = resolve_playlist_from_page(args.url, args.cookie)
    else:
        playlist_url, title, browser_cookie = resolve_playlist_with_browser(
            args.url,
            args.cookie,
            args.browser_timeout,
            args.headless,
            profile_dir=Path(args.profile_dir),
        )
        download_cookie = browser_cookie or args.cookie

    output_dir.mkdir(parents=True, exist_ok=True)
    filename = safe_filename(args.name or title)
    output_path = output_dir / f"{filename}.{args.ext.lstrip('.')}"

    print(f"HLS playlist: {playlist_url}")
    run_downloader(
        playlist_url=playlist_url,
        output_path=output_path,
        referer=args.url,
        cookie=download_cookie,
        ffmpeg_path=args.ffmpeg,
        yt_dlp_path=args.yt_dlp,
        engine=args.engine,
        concurrent_fragments=args.concurrent_fragments,
        preferred_audio=args.audio_language,
    )
    return 0


def run_interactive_batch(args: argparse.Namespace, output_dir: Path) -> int:
    """Prompt for a series plan and download it. Imported lazily to avoid a
    circular import (batch imports from this module)."""
    import batch

    plan = batch.prompt_batch_plan(
        output_dir=output_dir,
        ext=args.ext,
        cookie=args.cookie,
        ffmpeg_path=args.ffmpeg,
        yt_dlp_path=args.yt_dlp,
        engine=args.engine,
        concurrent_fragments=args.concurrent_fragments,
        preferred_audio=args.audio_language,
        headless=args.headless,
        browser_timeout=args.browser_timeout,
        profile_dir=Path(args.profile_dir),
    )
    if plan is None:
        return 0

    result = batch.run_batch(plan)
    # Success if anything was downloaded or already present; pure failure -> 1.
    succeeded = result.downloaded or result.already_present
    return 0 if succeeded or not result.failed else 1


def main() -> int:
    args = parse_args()
    output_dir = Path(args.output_dir)
    try:
        if args.batch or not args.url:
            return run_interactive_batch(args, output_dir)
        return run_single(args, output_dir)
    except HTTPError as exc:
        print(f"HTTP error: {exc}", file=sys.stderr)
    except subprocess.CalledProcessError as exc:
        print(
            f"download command failed with exit code {exc.returncode}", file=sys.stderr
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
