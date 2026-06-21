# HLS Downloader

Python CLI for downloading an authorized HLS video by fetching a video page,
extracting a `.m3u8` playlist, and using `ffmpeg` to save the full video.

> Use this only for content you own or have permission to download. This does
> not bypass DRM.

## Requirements

- Python 3.10+
- `ffmpeg` installed and available on `PATH`, or pass its full path with `--ffmpeg`
The default downloader uses only Python's standard library.

Install browser capture and the faster parallel fragment downloader:

```sh
pip install -r requirements.txt
python -m playwright install chromium
```

## Basic usage

Pass only the video page URL:

```sh
python hls_downloader.py "https://example.com/video/page"
```

The script will:

1. Open the page in visible Chromium.
2. Watch network traffic for the initial `.m3u8` playlist URL.
3. Prefer the Hindi audio track when the playlist exposes alternate audio.
4. Use the page title as a safe filename.
5. Save the final `.mp4` into `C:\Users\srava\Downloads`.
6. Use `yt-dlp` for parallel segment downloads when installed, otherwise fall back to `ffmpeg`.

Example:

```sh
python hls_downloader.py "https://play.zephyrflick.top/video/5e9fb672ee46be628a141b594d7c6f3e"
```

Use `--headless` if you want to hide the browser window:

```sh
python hls_downloader.py "https://example.com/video/page" --headless
```

Hindi is the default audio priority. To override it:

```sh
python hls_downloader.py "https://example.com/video/page" --audio-language english
```

By default, `--engine auto` uses `yt-dlp` if installed. It downloads HLS fragments in parallel:

```sh
python hls_downloader.py "https://example.com/video/page" --concurrent-fragments 32
```

Use fewer fragments if the CDN throttles you:

```sh
python hls_downloader.py "https://example.com/video/page" --concurrent-fragments 8
```

Force the old sequential ffmpeg path if needed:

```sh
python hls_downloader.py "https://example.com/video/page" --engine ffmpeg
```

Increase the wait time if the player loads slowly:

```sh
python hls_downloader.py "https://example.com/video/page" --browser-timeout 30000
```

If audio/video are downloaded separately, muxing requires `ffmpeg`. If `ffmpeg` is installed but not on PATH, pass the full path to `ffmpeg.exe`:

```sh
python hls_downloader.py \
  "https://example.com/video/page" \
  --ffmpeg "C:\\ffmpeg\\bin\\ffmpeg.exe"
```

## If the page does not expose the playlist in HTML

If browser capture still cannot see the playlist, copy the `.m3u8` URL from
your browser's Network tab and pass it explicitly:

```sh
python hls_downloader.py \
  "https://play.zephyrflick.top/video/5e9fb672ee46be628a141b594d7c6f3e" \
  --m3u8 "https://play.zephyrflick.top/cdn/hls/8ce43618bc2386f8a86e9a4b015263f9/master.m3u8?md5=...&expires=..." \
  --name "My Video"
```

## Debugging extraction

Save the fetched page HTML and inspect it:

```sh
python hls_downloader.py "https://example.com/video/page" --dump-html --output-dir debug
```

If you see ffmpeg messages like `Cannot reuse HTTP connection for different host`,
the script already passes `-http_persistent 0`, which avoids reusing the same HTTP
connection across multiple CDN hosts.

If segments are disguised as `.js`, `.html`, `.woff`, etc., the script passes
`-allowed_extensions ALL` so ffmpeg will not reject them just because of their
file extension.
