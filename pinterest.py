"""Resolve Pinterest links and extract downloadable media (images, videos, GIFs, carousels, idea pins)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Matches pin links on any Pinterest TLD/subdomain and pin.it short links.
URL_RE = re.compile(
    r"https?://(?:[\w-]+\.)*(?:pinterest\.[a-z.]{2,6}/pin/[^\s]+|pin\.it/[\w-]+)",
    re.IGNORECASE,
)
PIN_ID_RE = re.compile(r"/pin/([^/?#\s]+)", re.IGNORECASE)
MP4_IN_HTML_RE = re.compile(r"https://v\d*\.pinimg\.com/videos/mc/(?:720p|expMp4)/[\w/]+\.mp4")

TELEGRAM_UPLOAD_LIMIT = 50 * 1024 * 1024  # Bot API limit for uploads


class PinterestError(Exception):
    """User-facing extraction error."""


@dataclass
class Media:
    kind: str  # "photo" | "video" | "animation"
    urls: list[str]  # candidates, best quality first
    width: int | None = None
    height: int | None = None
    duration: int | None = None  # seconds
    hls_url: str | None = None  # fallback stream if no MP4 works


@dataclass
class Pin:
    id: str
    url: str
    title: str = ""
    media: list[Media] = field(default_factory=list)


def find_urls(text: str) -> list[str]:
    seen: list[str] = []
    for m in URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(").,!?>]'\"")
        if url not in seen:
            seen.append(url)
    return seen


def _pin_id_from_url(url: str) -> str | None:
    m = PIN_ID_RE.search(url)
    if not m:
        return None
    pid = m.group(1)
    # Newer URLs look like /pin/some-title--1234567890/
    if "--" in pid:
        pid = pid.rsplit("--", 1)[1]
    return pid or None


# ---------------------------------------------------------------- media pickers


def _best_image(images: dict | None) -> tuple[str, int | None, int | None] | None:
    if not images:
        return None
    for key in ("orig", "originals"):
        img = images.get(key)
        if isinstance(img, dict) and img.get("url"):
            return img["url"], img.get("width"), img.get("height")
    candidates = [v for v in images.values() if isinstance(v, dict) and v.get("url")]
    if not candidates:
        return None
    best = max(candidates, key=lambda v: v.get("width") or 0)
    return best["url"], best.get("width"), best.get("height")


def _hls_to_mp4(url: str) -> str | None:
    # .../videos/{iht,mc}/hls/ab/cd/ef/<hash>.m3u8  ->  .../videos/mc/720p/ab/cd/ef/<hash>.mp4
    m = re.match(r"(https://v\d*\.pinimg\.com/videos/)(?:iht/|mc/)?hls/(.+?)(?:_\w+)?\.m3u8", url)
    if not m:
        return None
    return f"{m.group(1)}mc/720p/{m.group(2)}.mp4"


def _video_media(video_list: dict | None) -> Media | None:
    if not video_list:
        return None
    entries = [v for v in video_list.values() if isinstance(v, dict) and v.get("url")]
    if not entries:
        return None
    mp4s = sorted(
        (v for v in entries if ".mp4" in v["url"]),
        key=lambda v: v.get("height") or 0,
        reverse=True,
    )
    hls = next((v for v in entries if ".m3u8" in v["url"]), None)

    urls = [v["url"] for v in mp4s]
    if hls and (derived := _hls_to_mp4(hls["url"])) and derived not in urls:
        urls.append(derived)

    ref = mp4s[0] if mp4s else entries[0]
    dur_ms = ref.get("duration")
    return Media(
        kind="video",
        urls=urls,
        width=ref.get("width"),
        height=ref.get("height"),
        duration=round(dur_ms / 1000) if dur_ms else None,
        hls_url=hls["url"] if hls else None,
    )


def _image_media(images: dict | None) -> Media | None:
    best = _best_image(images)
    if not best:
        return None
    url, w, h = best
    kind = "animation" if url.lower().endswith(".gif") else "photo"
    return Media(kind=kind, urls=[url], width=w, height=h)


def _extract_media(pin: dict) -> list[Media]:
    # 1. Regular video pin
    if (v := _video_media((pin.get("videos") or {}).get("video_list"))):
        return [v]

    # 2. Idea / story pin (multiple pages, each with an image or video block)
    story = pin.get("story_pin_data") or {}
    out: list[Media] = []
    for page in story.get("pages") or []:
        for block in page.get("blocks") or []:
            m = None
            if block.get("video"):
                m = _video_media(block["video"].get("video_list"))
            elif block.get("image"):
                m = _image_media(block["image"].get("images"))
            if m:
                out.append(m)
    if out:
        return out

    # 3. Carousel pin
    carousel = pin.get("carousel_data") or {}
    for slot in carousel.get("carousel_slots") or []:
        if (m := _image_media(slot.get("images"))):
            out.append(m)
    if out:
        return out

    # 4. Plain image / GIF pin
    if (m := _image_media(pin.get("images"))):
        return [m]
    return []


# ---------------------------------------------------------------- client


class PinterestClient:
    def __init__(self) -> None:
        self.http = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            follow_redirects=True,
            timeout=httpx.Timeout(30.0, connect=10.0),
        )

    async def close(self) -> None:
        await self.http.aclose()

    async def resolve_pin_id(self, url: str) -> str:
        if (pid := _pin_id_from_url(url)):
            return pid
        # Short link (pin.it/...) -> follow redirects to the real pin URL
        try:
            r = await self.http.get(url)
        except httpx.HTTPError as e:
            raise PinterestError("Couldn't open that link.") from e
        for candidate in [str(r.url), *(str(h.headers.get("location", "")) for h in r.history)]:
            if (pid := _pin_id_from_url(candidate)):
                return pid
        raise PinterestError("That link doesn't point to a pin.")

    async def _api_pin(self, pin_id: str) -> dict | None:
        data = {"options": {"field_set_key": "unauth_react_main_pin", "id": pin_id}, "context": {}}
        try:
            r = await self.http.get(
                "https://www.pinterest.com/resource/PinResource/get/",
                params={"data": json.dumps(data, separators=(",", ":"))},
                headers={
                    "Accept": "application/json",
                    "X-Requested-With": "XMLHttpRequest",
                    "X-Pinterest-PWS-Handler": "www/pin/[id].js",
                },
            )
            if r.status_code != 200:
                log.warning("PinResource %s -> HTTP %s", pin_id, r.status_code)
                return None
            return (r.json().get("resource_response") or {}).get("data")
        except (httpx.HTTPError, ValueError) as e:
            log.warning("PinResource %s failed: %s", pin_id, e)
            return None

    async def _html_fallback(self, pin_id: str) -> list[Media]:
        """Scrape the pin page when the JSON API fails."""
        try:
            r = await self.http.get(f"https://www.pinterest.com/pin/{pin_id}/")
        except httpx.HTTPError:
            return []
        html = r.text
        if (m := MP4_IN_HTML_RE.search(html)):
            return [Media(kind="video", urls=[m.group(0)])]
        if (m := re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html)):
            url = re.sub(r"/\d+x/", "/originals/", m.group(1))
            return [Media(kind="photo", urls=[url, m.group(1)])]
        return []

    async def get_pin(self, url: str) -> Pin:
        pin_id = await self.resolve_pin_id(url)
        canonical = f"https://www.pinterest.com/pin/{pin_id}/"
        data = await self._api_pin(pin_id)
        if data:
            title = (data.get("title") or data.get("grid_title") or "").strip()
            media = _extract_media(data)
        else:
            title, media = "", []
        if not media:
            media = await self._html_fallback(pin_id)
        if not media:
            raise PinterestError("Couldn't find any media in that pin (it may be private or deleted).")
        return Pin(id=pin_id, url=canonical, title=title, media=media)

    # ------------------------------------------------------------ downloading

    async def download(self, media: Media, dest: Path) -> Path:
        """Download the best working candidate to `dest` (suffix is set automatically)."""
        last_err: Exception | None = None
        for url in media.urls:
            # Original images sometimes 403/404; also derived MP4s may not exist.
            try:
                path = dest.with_suffix(Path(url.split("?")[0]).suffix or ".bin")
                async with self.http.stream("GET", url, headers={"Referer": "https://www.pinterest.com/"}) as r:
                    if r.status_code != 200:
                        last_err = PinterestError(f"HTTP {r.status_code}")
                        continue
                    size = 0
                    with path.open("wb") as f:
                        async for chunk in r.aiter_bytes(256 * 1024):
                            size += len(chunk)
                            if size > TELEGRAM_UPLOAD_LIMIT:
                                raise PinterestError("too_large")
                            f.write(chunk)
                return path
            except PinterestError as e:
                if str(e) == "too_large":
                    raise
                last_err = e
            except httpx.HTTPError as e:
                last_err = e

        if media.kind == "video" and media.hls_url:
            return await self._download_hls(media.hls_url, dest.with_suffix(".mp4"))
        raise PinterestError(f"Download failed ({last_err}).")

    async def _download_hls(self, url: str, path: Path) -> Path:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-loglevel", "error",
            "-user_agent", USER_AGENT,
            "-i", url,
            "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart",
            str(path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=300)
        except TimeoutError:
            proc.kill()
            raise PinterestError("Video download timed out.")
        if proc.returncode != 0 or not path.exists():
            log.warning("ffmpeg failed: %s", err.decode(errors="replace")[-500:])
            raise PinterestError("Couldn't download that video stream.")
        if path.stat().st_size > TELEGRAM_UPLOAD_LIMIT:
            raise PinterestError("too_large")
        return path
