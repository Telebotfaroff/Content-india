from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from core.models import DownloadJob, JobStatus
from core.queue import InMemoryJobQueue
from downloader.engine import DownloadEngine
from media.processor import prepare, format_bytes, format_duration, cleanup_job_files
from uploader.wzgram import WzgramUploader
from uploader.filenext import FileNextUploader, FileNextUploadInterrupted
from extractor.fetch import resolve_post_stream

log = logging.getLogger("velofetch.workers")


class WorkerManager:
    def __init__(self, settings, queue: InMemoryJobQueue, downloader: DownloadEngine,
                 uploader: WzgramUploader, notify, filenext_uploader: FileNextUploader | None = None):
        self.settings = settings
        self.queue = queue
        self.downloader = downloader
        self.uploader = uploader
        self.filenext_uploader = filenext_uploader
        self.notify = notify
        self.tasks = []
        self._pipeline_slots = asyncio.Semaphore(max(1, settings.upload_workers + 1))

    async def start(self):
        for i in range(self.settings.download_workers):
            self.tasks.append(asyncio.create_task(self._download_worker(i + 1)))
        for i in range(self.settings.upload_workers):
            self.tasks.append(asyncio.create_task(self._upload_worker(i + 1)))

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _download_worker(self, number):
        while True:
            job = await self.queue.download_queue.get()
            slot_owned = False
            try:
                if job.status == JobStatus.CANCELLED:
                    continue
                await self._pipeline_slots.acquire()
                slot_owned = True
                job.status = JobStatus.DOWNLOADING
                await self.notify(job, "⬇️ Download started")

                async def progress(percent, speed, eta):
                    job.download_progress = percent
                    job.progress = percent
                    await self.notify(job, f"⬇️ {percent:.1f}% · {speed} · ETA {eta}")

                download_url = job.url
                if job.source == "fetch":
                    resolved = await resolve_post_stream(job.url, job.quality)
                    download_url = resolved["downloadUrl"]
                    job.title = job.title or resolved.get("title")
                    if resolved.get("thumbnail"):
                        job.metadata["source_thumbnail_url"] = resolved["thumbnail"]

                job.file_path = await self.downloader.download(job.id, download_url, job.quality, progress)
                if job.status == JobStatus.CANCELLED:
                    continue
                job.status = JobStatus.PROCESSING
                metadata, thumb = await prepare(
                    job.file_path, self.settings, job.id,
                    job.metadata.get("thumbnail_url") or job.metadata.get("source_thumbnail_url", ""),
                )
                job.metadata.update(metadata)
                job.metadata["thumbnail"] = str(thumb) if thumb else ""
                job.status = JobStatus.READY
                await self.queue.upload_queue.put(job)
                slot_owned = False
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                job.status = JobStatus.FAILED
                job.error = str(exc)
                await self.notify(job, f"❌ Download failed: {exc}")
            finally:
                if slot_owned:
                    self._pipeline_slots.release()
                self.queue.download_queue.task_done()

    async def _upload_worker(self, number):
        while True:
            job = await self.queue.upload_queue.get()
            thumb = None
            try:
                if job.status == JobStatus.CANCELLED:
                    continue
                job.status = JobStatus.UPLOADING
                job.upload_progress = 0.0
                job.filenext_progress = 0.0
                thumb = Path(job.metadata["thumbnail"]) if job.metadata.get("thumbnail") else None
                title = job.title or job.metadata.get("title") or job.file_path.stem
                caption = f"🎬 {title}"
                filenext_enabled = bool(job.metadata.get("filenext_enabled"))
                if filenext_enabled and not self.filenext_uploader:
                    raise RuntimeError("FileNext selected, but FILENEXT_API_KEY is not configured.")
                await self.notify(job, "⬆️ Upload started")

                upload_started = time.monotonic()
                last_sample_time = upload_started
                last_sample_bytes = 0

                async def telegram_progress(current, total):
                    nonlocal last_sample_time, last_sample_bytes
                    if not total:
                        return
                    now = time.monotonic()
                    elapsed = max(0.001, now - last_sample_time)
                    speed = max(0, current - last_sample_bytes) / elapsed
                    average_speed = current / max(0.001, now - upload_started)
                    display_speed = speed if speed > 0 else average_speed
                    eta = (total - current) / display_speed if display_speed > 0 else 0
                    last_sample_time = now
                    last_sample_bytes = current
                    job.upload_progress = min(100.0, current / total * 100)
                    job.progress = job.upload_progress
                    await self.notify(
                        job,
                        f"⬆️ Telegram {job.upload_progress:.1f}% · "
                        f"{format_bytes(current)}/{format_bytes(total)} · "
                        f"{format_bytes(int(display_speed))}/s · ETA {format_duration(eta)}",
                    )

                fn_sample_time = upload_started
                fn_sample_bytes = 0

                async def filenext_progress(current, total):
                    nonlocal fn_sample_time, fn_sample_bytes
                    if not total:
                        return
                    now = time.monotonic()
                    elapsed = max(0.001, now - fn_sample_time)
                    speed = max(0, current - fn_sample_bytes) / elapsed
                    average_speed = current / max(0.001, now - upload_started)
                    display_speed = speed if speed > 0 else average_speed
                    eta = (total - current) / display_speed if display_speed > 0 else 0
                    fn_sample_time = now
                    fn_sample_bytes = current
                    job.filenext_progress = min(100.0, current / total * 100)
                    await self.notify(
                        job,
                        f"☁️ FileNext {job.filenext_progress:.1f}% · "
                        f"{format_bytes(current)}/{format_bytes(total)} · "
                        f"{format_bytes(int(display_speed))}/s · ETA {format_duration(eta)}",
                    )

                dest_mode = job.metadata.get("dest_mode", "chat")
                chat_destination = job.destination or job.metadata.get("telegram_chat_id")
                channel_destination = job.metadata.get("target_channel")

                async def telegram_delivery():
                    if dest_mode == "channel":
                        if not channel_destination:
                            raise RuntimeError("Channel Only was selected, but no upload channel is configured.")
                        return await self.uploader.upload(
                            channel_destination, job.file_path, caption, thumb, job.metadata, telegram_progress
                        )
                    sent_message = await self.uploader.upload(
                        chat_destination, job.file_path, caption, thumb, job.metadata, telegram_progress
                    )
                    if dest_mode == "both" and channel_destination:
                        try:
                            await self.uploader.copy_to(sent_message, channel_destination)
                        except Exception:
                            await self.uploader.upload(
                                channel_destination, job.file_path, caption,
                                thumb, job.metadata, telegram_progress
                            )
                    return sent_message

                async def filenext_delivery():
                    result = await self.filenext_uploader.upload(
                        job.file_path,
                        name=f"{title}{job.file_path.suffix or '.mp4'}",
                        progress=filenext_progress,
                        upload_id=job.metadata.get("filenext_upload_id"),
                    )
                    job.filenext_url = result["share_url"]
                    job.metadata["filenext_file_id"] = result.get("file_id")
                    job.metadata.pop("filenext_upload_id", None)

                    post_channel_path = self.settings.session_dir / "filenext_post_channel.txt"
                    post_channel = post_channel_path.read_text(encoding="utf-8").strip() if post_channel_path.exists() else ""
                    if post_channel:
                        post_title = str(title).replace("\\n", " ").replace("`", "'")[:700]\n                        post_caption = f"🎬 {post_title}\\n\\n🔗 {job.filenext_url}"
                        if thumb and thumb.exists():
                            await self.uploader.client.send_photo(
                                chat_id=post_channel,
                                photo=str(thumb),
                                caption=post_caption[:1024],
                            )
                        else:
                            await self.uploader.client.send_message(
                                chat_id=post_channel,
                                text=post_caption,
                                disable_web_page_preview=False,
                            )
                    return result

                tasks = []
                if dest_mode in ("chat", "channel", "both"):
                    tasks.append(("Telegram", telegram_delivery()))
                if filenext_enabled:
                    tasks.append(("FileNext", filenext_delivery()))
                if not tasks:
                    raise RuntimeError("No upload destination selected.")

                results = await asyncio.gather(*(task for _, task in tasks), return_exceptions=True)
                failures = []
                for (label, _), result in zip(tasks, results):
                    if isinstance(result, BaseException):
                        failures.append(f"{label}: {result}")
                        if label == "FileNext" and isinstance(result, FileNextUploadInterrupted):
                            job.metadata["filenext_upload_id"] = result.upload_id
                if failures:
                    raise RuntimeError(" | ".join(failures))

                job.status = JobStatus.COMPLETED
                detail = "✅ Upload completed"
                if job.filenext_url:
                    detail += f" · FileNext: {job.filenext_url}"
                await self.notify(job, detail)
                cleanup_job_files(job.id, self.settings, job.file_path, thumb)

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                job.status = JobStatus.FAILED
                job.error = str(exc)
                await self.notify(job, f"❌ Upload failed: {exc}")
            finally:
                self._pipeline_slots.release()
                self.queue.upload_queue.task_done()
