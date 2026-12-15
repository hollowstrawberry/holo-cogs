import io
import struct
import asyncio
import aiohttp
import discord
import mutagen
from io import BytesIO
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit
from expiringdict import ExpiringDict
from PIL import Image, ImageDraw, UnidentifiedImageError

from .string_utils import undo_xml, get_filename
from .component_utils import walk_components, component_media, media_kind
from agent.types import HasLength, ImageSource, ImageEntry
from agent.constants import (
    IMAGE_DOWNLOAD_MAXSIZE,
    IMAGE_DOWNLOAD_TIMEOUT,
    IMAGE_EXTENSIONS,
    MEDIA_HEADERS,
    URL_PATTERN,
    CACHE_SIZE,
    VIDEO_FRAME_RESOLUTION,
    VIDEO_FRAME_TIMEOUT,
)

VIDEO_FRAMES: dict[int | str, ImageEntry] = ExpiringDict(CACHE_SIZE, 5 * 60)
VIDEO_DECODERS = asyncio.Semaphore(2)


def image_sources(message: discord.Message) -> list[ImageSource]:
    """Collect images in display order, retaining original and proxy URLs."""
    candidates = [
        ImageSource(att.url, message.id, att, i, att.proxy_url)
        for i, att in enumerate(message.attachments)
        if att.content_type and att.content_type.startswith("image/")
    ]

    for embed in message.embeds:
        embed_media = embed.image if embed.image.url else embed.thumbnail
        if embed_media.url:
            candidates.append(ImageSource(embed_media.url, message.id, proxy_url=embed_media.proxy_url))

    components = sorted(walk_components(message.components), key=lambda item: isinstance(item, discord.ThumbnailComponent))
    for component in components:
        for media, _ in component_media(component):
            if (kind := media_kind(media)) in ("image", "video"):
                it = (
                    (i, att)
                    for i, att in enumerate(message.attachments)
                    if att.id == media.attachment_id or media.url == f"attachment://{att.filename}"
                )
                attachment = next(it, None)
                if attachment:
                    index, att = attachment
                    candidates.append(ImageSource(att.url, message.id, att, index, att.proxy_url, kind == "video"))
                else:
                    candidates.append(ImageSource(media.url, message.id, proxy_url=media.proxy_url, is_video=kind == "video"))

    for match in URL_PATTERN.findall(message.content or ""):
        url: str = match.rstrip(">)]|")
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        formats = parse_qs(parsed.query).get("format", [])
        if parsed.path.lower().endswith(IMAGE_EXTENSIONS) or any(f".{fmt.lower()}" in IMAGE_EXTENSIONS for fmt in formats):
            candidates.append(ImageSource(url, message.id))

    result: list[ImageSource] = []
    seen: set[str] = set()
    for source in candidates:
        urls = {url for url in (source.url, source.proxy_url) if url}
        if not urls & seen:
            result.append(source)
        seen.update(urls)
    return result


def find_image_source(reference: str, messages: list[discord.Message], consumed: list[ImageSource]) -> ImageSource | None:
    reference = undo_xml(reference).strip().strip("<>")
    if URL_PATTERN.match(reference):
        return ImageSource(reference, 0)
    used = {url for source in consumed for url in (source.url, source.proxy_url) if url}
    sources = [
        source for message in messages for source in image_sources(message) if used.isdisjoint((source.url, source.proxy_url))
    ]
    for source in sources:
        if reference in (source.url, source.proxy_url):
            if reference == source.proxy_url and not source.attachment:
                return replace(source, url=reference, proxy_url=source.url)
            return source
    for source in sources:
        filename = source.attachment.filename if source.attachment else get_filename(source.url or "")
        if reference == filename:
            return source
    return None


async def resolve_image_source(
    source: ImageSource, session: aiohttp.ClientSession, max_bytes: int = IMAGE_DOWNLOAD_MAXSIZE
) -> bytes:
    """Returns an image or a still frame from a video."""
    if not source.is_video:
        return await fetch_media_source(source, session, max_bytes)
    entry = VIDEO_FRAMES.setdefault(source.key, ImageEntry())
    async with entry.lock:
        if entry.image_full is None:
            try:
                async with VIDEO_DECODERS:
                    data = await fetch_media_source(source, session, max_bytes)
                    entry.image_full = await video_frame(data)
            except Exception:
                entry.image_full = b""  # Avoid retrying an unavailable video on every turn.
                raise
        if not entry.image_full:
            raise ValueError("Video preview unavailable")
        return entry.image_full


async def video_frame(data: bytes) -> bytes:
    """Decode a still frame from a video."""
    with TemporaryDirectory(prefix="agent-video-") as directory:  # ffmpeg only takes local files
        path = Path(directory) / "video"
        await asyncio.to_thread(path.write_bytes, data)
        process = await asyncio.create_subprocess_exec(
            *("ffmpeg", "-nostdin", "-v", "error", "-threads", "1"),
            *("-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,webm"),
            *("-i", f"file:{path}", "-threads", "1", "-frames:v", "1", "-an", "-sn", "-vf"),
            f"scale='min({VIDEO_FRAME_RESOLUTION},iw)':'min({VIDEO_FRAME_RESOLUTION},ih)':force_original_aspect_ratio=decrease",
            *("-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3", "pipe:1"),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            frame, _ = await asyncio.wait_for(process.communicate(), timeout=VIDEO_FRAME_TIMEOUT)
            if process.returncode or not frame:
                raise ValueError("Could not decode a video preview")
            return frame
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


async def fetch_media_source(source: ImageSource, session: aiohttp.ClientSession, max_bytes: int) -> bytes:
    data: bytes | bytearray
    if source.attachment:
        if source.attachment.size > max_bytes:
            raise ValueError("Image exceeds the download limit")
        data = await source.attachment.read()
    elif source.url:
        timeout = aiohttp.ClientTimeout(IMAGE_DOWNLOAD_TIMEOUT)
        async with session.get(source.url, headers=MEDIA_HEADERS, timeout=timeout) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise ValueError("Image exceeds the download limit")
    else:
        raise ValueError("Image has no downloadable source")
    if len(data) > max_bytes:
        raise ValueError("Image exceeds the download limit")
    return bytes(data)


def find_nearest_resolution(current: tuple[int, int], targets: list[tuple[int, int]]) -> tuple[int, int]:
    ratio = current[0] / current[1]
    best_match = min(targets, key=lambda res: abs((res[0] / res[1]) - ratio))
    return best_match


def scale_to_size(width: int, height: int, pixels: int) -> tuple[int, int]:
    scale = (pixels / (width * height)) ** 0.5
    return int(width * scale), int(height * scale)


def normalize_image(b: bytes | BytesIO, max_pixels: int | None = None, thumbnail_size: int | None = None) -> bytes | None:
    b = b if isinstance(b, BytesIO) else BytesIO(b)
    b.seek(0)
    try:
        image = Image.open(b)
    except (UnidentifiedImageError, OSError):
        return None
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        image_rgba = image.convert("RGBA")
        background = Image.new("RGB", image.size, (0, 0, 0))
        background.paste(image_rgba, (0, 0), image_rgba.getchannel("A"))
        image = background
    else:
        image = image.convert("RGB")
    format = "PNG"
    if max_pixels and image.width * image.height > max_pixels:
        width, height = scale_to_size(image.width, image.height, max_pixels)
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    if thumbnail_size:
        format = "JPEG"
        image.thumbnail((thumbnail_size, thumbnail_size), Image.Resampling.LANCZOS)
    fp = BytesIO()
    image.save(fp, format, quality=90)
    return fp.getvalue()


def crop_circle(image_bytes: bytes) -> bytes:
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, *img.size), fill=255)
    img.putalpha(mask)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def generate_waveform(audio_bytes: bytes, max_points=256, sample_rate=8000) -> tuple[str, float]:
    audio = mutagen.File(BytesIO(audio_bytes))
    if not audio or not audio.info or not isinstance(audio.info, HasLength) or not isinstance(audio.info.length, (int, float)):
        raise ValueError("Could not read audio metadata")

    proc = await asyncio.create_subprocess_exec(
        *("ffmpeg", "-i", "-", "-f", "s16le", "-ac", "1", "-ar", f"{sample_rate}", "-loglevel", "quiet", "-"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    raw, _ = await proc.communicate(input=audio_bytes)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed with code {proc.returncode}")

    num_samples = len(raw) // 2
    samples = struct.unpack(f"<{num_samples}h", raw[: num_samples * 2])
    abs_samples = [abs(s) for s in samples]

    point_count = max(1, min(int(audio.info.length * 10), max_points))
    points_per_bucket = max(1, len(abs_samples) // point_count)

    buckets = []
    total, count = 0, 0
    for i, v in enumerate(abs_samples):
        total += v
        count += 1
        if (i + 1) % points_per_bucket == 0:
            buckets.append(total // count)
            total, count = 0, 0
    if count:
        buckets.append(total // count)

    highest = max(buckets) if buckets else 1
    mult = 255 / highest if highest else 0
    waveform_bytes = bytes(min(255, int(b * mult)) for b in buckets)

    return b64encode(waveform_bytes).decode(), audio.info.length
