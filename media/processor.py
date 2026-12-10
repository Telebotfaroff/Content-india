from __future__ import annotations

import asyncio
import json
import logging
import shutil
from io import BytesIO
from pathlib import Path

import aiohttp
from PIL import Image, ImageOps

from config import Settings

log = logging.getLogger(__name__)
TELEGRAM_THUMB_MAX_SIDE = 320
TELEGRAM_THUMB_MAX_BYTES = 200 * 1024


def format_bytes(n: int) -> str:
    value=float(n); units=("B","KB","MB","GB","TB"); i=0
    while value>=1024 and i<len(units)-1: value/=1024; i+=1
    return f"{value:.2f} {units[i]}"


def format_duration(n: float) -> str:
    n=max(0,int(n)); h,r=divmod(n,3600); m,s=divmod(r,60)
    return f"{h:02}:{m:02}:{s:02}" if h else f"{m:02}:{s:02}"


async def probe(path: Path) -> dict:
    proc=await asyncio.create_subprocess_exec(
        "ffprobe","-v","quiet","-print_format","json","-show_format","-show_streams",str(path),
        stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE
    )
    out,err=await proc.communicate()
    if proc.returncode: raise RuntimeError(f"ffprobe failed: {err.decode(errors='replace')[-500:]}")
    data=json.loads(out); streams=data.get("streams",[]); fmt=data.get("format",{})
    video=next((x for x in streams if x.get("codec_type")=="video"),{})
    audio=next((x for x in streams if x.get("codec_type")=="audio"),{})
    fps_raw=video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/1"
    try:
        a,b=fps_raw.split("/",1); fps=round(float(a)/float(b),2) if float(b) else 0
    except Exception: fps=0
    return {
        "duration":float(fmt.get("duration") or video.get("duration") or 0),
        "width":int(video.get("width") or 0),"height":int(video.get("height") or 0),
        "videoCodec":str(video.get("codec_name") or "unknown").upper(),
        "audioCodec":str(audio.get("codec_name") or "unknown").upper(),
        "fps":fps,"size":path.stat().st_size,
    }


def _save_telegram_thumbnail(image: Image.Image, target: Path, settings: Settings) -> Path | None:
    """Normalize source/generated artwork to Telegram's JPEG thumbnail limits."""
    try:
        image = ImageOps.exif_transpose(image).convert("RGB")
        max_side = min(TELEGRAM_THUMB_MAX_SIDE, max(1, settings.thumbnail_width))
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        quality = max(40, min(95, settings.thumbnail_quality))
        target.parent.mkdir(parents=True, exist_ok=True)

        # Reduce quality first, then dimensions, until the thumbnail is <200 KiB.
        while True:
            image.save(target, "JPEG", quality=quality, optimize=True, progressive=False)
            if target.stat().st_size < TELEGRAM_THUMB_MAX_BYTES:
                return target
            if quality > 45:
                quality -= 10
            elif max(image.size) > 160:
                image.thumbnail((max(160, max(image.size) - 40),) * 2, Image.Resampling.LANCZOS)
                quality = 70
            else:
                target.unlink(missing_ok=True)
                return None
    except Exception:
        log.debug("Could not normalize Telegram thumbnail", exc_info=True)
        return None


async def create_thumbnail(path: Path, settings: Settings, duration: float = 0) -> Path | None:
    """Create a representative frame from the video, rather than its opening frame."""
    if not shutil.which("ffmpeg"): return None
    target=settings.temp_dir/f"{path.stem}_thumb.jpg"
    max_side=min(TELEGRAM_THUMB_MAX_SIDE, max(1, settings.thumbnail_width))
    vf=(
        "thumbnail=100,"
        f"scale=w='min({max_side},iw)':h='min({max_side},ih)':"
        "force_original_aspect_ratio=decrease"
    )
    quality=max(2,min(31,round((100-settings.thumbnail_quality)/4)))
    seek = max(0.0, duration * 0.45) if duration > 0 else max(0, settings.thumbnail_timestamp)
    proc=await asyncio.create_subprocess_exec(
        "ffmpeg","-y","-ss",f"{seek:.2f}","-i",str(path),"-vf",vf,"-frames:v","1",
        "-q:v",str(quality),str(target),
        stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout=45)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        target.unlink(missing_ok=True)
        return None
    if proc.returncode == 0 and target.exists():
        try:
            with Image.open(target) as image:
                return _save_telegram_thumbnail(image, target, settings)
        except Exception:
            target.unlink(missing_ok=True)
    return None


async def download_post_thumbnail(url: str, job_id: str, settings: Settings) -> Path | None:
    """Prefer the website's poster; normalize it and reject oversized/invalid responses."""
    if not url: return None
    target=settings.temp_dir/f"{job_id}_post_thumb.jpg"
    try:
        timeout=aiohttp.ClientTimeout(total=12,connect=5)
        async with aiohttp.ClientSession(timeout=timeout,headers={"User-Agent":"Mozilla/5.0"}) as session:
            async with session.get(url) as response:
                response.raise_for_status()
                if response.content_length and response.content_length > 5 * 1024 * 1024:
                    return None
                raw=await response.content.read(5 * 1024 * 1024 + 1)
                if len(raw) > 5 * 1024 * 1024:
                    return None
        with Image.open(BytesIO(raw)) as image:
            image.load()
            return _save_telegram_thumbnail(image, target, settings)
    except Exception:
        log.debug("Source thumbnail unavailable; video-frame fallback will be used", exc_info=True)
        target.unlink(missing_ok=True)
        return None


async def prepare(path: Path, settings: Settings, job_id: str="", source_thumbnail_url: str="") -> tuple[dict,Path|None]:
    metadata=await probe(path)
    # Source poster is preferred. A representative video frame is the fallback.
    thumb=await download_post_thumbnail(source_thumbnail_url,job_id,settings) if source_thumbnail_url else None
    if thumb is None:
        thumb=await create_thumbnail(path,settings,metadata.get("duration", 0))
    return metadata,thumb


def cleanup_job_files(job_id: str, settings: Settings, file_path: Path | None = None,
                      thumbnail: Path | None = None) -> tuple[int, int]:
    """Remove one successfully uploaded job's local media and temporary artifacts.

    Returns (number_of_files_removed, bytes_freed). The caller must invoke this
    only after all configured upload destinations have completed successfully.
    """
    candidates: set[Path] = set()
    if file_path is not None:
        candidates.add(Path(file_path))
    if thumbnail is not None:
        candidates.add(Path(thumbnail))

    download_prefix = f"job_{job_id}"
    temp_prefixes = (f"job_{job_id}_", f"{job_id}_")
    for directory, prefixes in (
        (settings.download_dir, (download_prefix,)),
        (settings.temp_dir, temp_prefixes),
    ):
        try:
            for path in directory.iterdir():
                if path.is_file() and path.name.startswith(prefixes):
                    candidates.add(path)
        except OSError:
            continue

    removed = 0
    freed = 0
    protected_dirs = (settings.download_dir.resolve(), settings.temp_dir.resolve())
    for path in candidates:
        try:
            resolved = path.resolve()
            if not any(resolved == root or root in resolved.parents for root in protected_dirs):
                continue
            if not resolved.is_file():
                continue
            size = resolved.stat().st_size
            resolved.unlink()
            removed += 1
            freed += size
        except FileNotFoundError:
            continue
        except OSError:
            log.warning("Could not remove completed job artifact: %s", path, exc_info=True)

    log.info("Storage cleanup for job %s: removed %d files, freed %d bytes",
             job_id, removed, freed)
    return removed, freed
