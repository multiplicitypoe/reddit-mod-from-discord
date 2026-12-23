"""The pictures of a post, or stills from its video, for a model to look at."""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import re

import aiohttp
from PIL import Image

log = logging.getLogger(__name__)
MAX_PICTURES = 4
MAX_BYTES = 12_000_000
AS_BROWSER = {"User-Agent": "Mozilla/5.0", "Accept": "image/*"}  # otherwise Reddit can answer with a web page
STILLS = (0.08, 0.35, 0.62, 0.9)  # how far into the video each one is
HOSTED = re.compile(r"https://(?:(?:i|preview)\.redd\.it/[\w-]+\.(?:png|jpe?g|webp)(?:\?[^\s#]+)?|i\.imgur\.com/\w+\.(?:png|jpe?g)|i\.ibb\.co/\w+/[\w.-]+\.(?:png|jpe?g|webp))", re.I)
INLINE = re.compile(r"!\[img\]\((\w+)")
GIF = re.compile(r"https://i\.redd\.it/(\w+)\.gif", re.I)
REDDIT_VIDEO = re.compile(r"https://v\.redd\.it/(\w+)")
YOUTUBE = re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?(?:[^\s#]*&)?v=|shorts/|live/|embed/)|youtu\.be/)([\w-]{11})", re.I)
# A reason that's only about media the first read couldn't open.
GAP = re.compile(r"(?i)only read the text|\bunseen\b|text alone|title alone|(?:image|media|video|clip) (?:is|was) (?:unavailable|missing)|"
                 r"(?:open|check|inspect) the (?:media|image|video|clip)")


def pictures(raw):
    """Pictures from a gallery, a direct link or the text, without repeats."""
    body = raw.get("body") or ""
    found = [*(raw.get("gallery_urls") or []), raw.get("url"), *(m[0] for m in HOSTED.finditer(body))]
    found = [u.replace("&amp;", "&") for u in found if isinstance(u, str)]
    known = {u.partition("?")[0].rsplit("/", 1)[1].partition(".")[0]: u for u in found if HOSTED.fullmatch(u)}
    for key in INLINE.findall(body):
        known.setdefault(key, f"https://i.redd.it/{key}.png")
    return list(known.values())[:MAX_PICTURES]


def video(raw):
    """(kind, id) of a Reddit video, YouTube video or GIF, in the link or else in the text."""
    for text in (raw.get("url"), raw.get("body")):
        for site, pattern in (("reddit", REDDIT_VIDEO), ("youtube", YOUTUBE), ("gif", GIF)):
            if isinstance(text, str) and (found := pattern.search(text)):
                return site, found[1]
    return None


async def _still(url, at):
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "https,tls,tcp", "-ss", f"{at:.1f}", "-i", url,
        "-frames:v", "1", "-vf", "scale='min(960,iw)':-2", "-q:v", "4", "-f", "image2pipe", "-c:v", "mjpeg", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        data, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return "data:image/jpeg;base64," + base64.b64encode(data).decode() if data else None


async def _reddit_stills(session, key):
    base = f"https://v.redd.it/{key}/"
    async with session.get(base + "DASHPlaylist.mpd") as reply:
        reply.raise_for_status()
        playlist = await reply.text()
    length = re.search(r'mediaPresentationDuration="PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?"', playlist)
    hours, minutes, seconds = (float(part or 0) for part in length.groups()) if length else (0, 0, 0)
    seconds += 60 * minutes + 3600 * hours
    files = {int(m[2]): m[1] for m in re.finditer(r"<BaseURL>(\w+_(\d+)\.mp4)</BaseURL>", playlist) if "AUDIO" not in m[1].upper()}
    if not files:
        return []
    file = files[max((h for h in files if h <= 720), default=min(files))]
    return [s for s in await asyncio.gather(*(_still(base + file, seconds * part) for part in STILLS)) if s]


async def _youtube_stills(session, key):
    """YouTube makes these from the start, middle and end of each video."""
    async def check(url):
        async with session.head(url) as reply:
            return url if reply.status == 200 else None
    return [u for u in await asyncio.gather(*(check(f"https://i.ytimg.com/vi/{key}/hq{n}.jpg") for n in (1, 2, 3))) if u]


async def download(urls):
    """The same pictures as data, without the ones that don't load."""
    async def fetch(session, url):
        if url.startswith("data:"):
            return url
        try:
            async with session.get(url, headers=AS_BROWSER) as reply:
                kind = reply.content_type
                if reply.status == 200 and kind in ("image/png", "image/jpeg", "image/webp"):
                    data = await reply.read()
                    if len(data) <= MAX_BYTES:
                        return f"data:{kind};base64," + base64.b64encode(data).decode()
        except Exception as exc:
            log.warning("Could not download a picture (%s)", type(exc).__name__)
        return None

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
        return [data for data in await asyncio.gather(*(fetch(session, url) for url in urls)) if data]


def _frames(data):
    picture = Image.open(io.BytesIO(data))
    count = getattr(picture, "n_frames", 1)
    stills = []
    for index in sorted({int(count * part) for part in STILLS}):
        picture.seek(index)
        frame = picture.convert("RGB")
        frame.thumbnail((960, 960))
        out = io.BytesIO()
        frame.save(out, "JPEG", quality=85)
        stills.append("data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode())
    return stills


async def _gif_stills(session, key):
    async with session.get(f"https://i.redd.it/{key}.gif", headers=AS_BROWSER) as reply:
        reply.raise_for_status()
        return await asyncio.to_thread(_frames, await reply.read())


async def load(raw):
    """(images, whether they're stills from a video). Empty if there's nothing we can open."""
    if found := video(raw):
        site, key = found
        try:
            async with asyncio.timeout(15), aiohttp.ClientSession() as session:
                stills = await dict(reddit=_reddit_stills, youtube=_youtube_stills, gif=_gif_stills)[site](session, key)
            if stills:
                return stills, True
        except Exception as exc:
            log.warning("Could not get stills of the video in %s (%s)", raw.get("name"), type(exc).__name__)
    return pictures(raw), False
