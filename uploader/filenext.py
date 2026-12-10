from __future__ import annotations

import asyncio
import logging
import mimetypes
from pathlib import Path
from typing import Awaitable, Callable

import aiohttp

log = logging.getLogger("velofetch.filenext")
API = "https://openfile.one/api/v1"


class FileNextUploadInterrupted(RuntimeError):
    def __init__(self, upload_id: str, cause: Exception):
        super().__init__(f"FileNext upload {upload_id} interrupted: {cause}")
        self.upload_id = upload_id


class FileNextUploader:
    """FileNext v1 uploader using signed, resumable chunk uploads."""

    def __init__(self, api_key: str, concurrency: int = 1, timeout: int = 900):
        self.api_key = api_key.strip()
        self.semaphore = asyncio.Semaphore(max(1, concurrency))
        self.timeout = aiohttp.ClientTimeout(total=timeout, connect=30, sock_read=timeout)

    def _headers(self):
        return {"Authorization": f"Bearer {self.api_key}"}

    async def _json_request(self, session, method, path, *, json=None):
        for attempt in range(5):
            async with session.request(
                method, f"{API}{path}", headers=self._headers(), json=json
            ) as response:
                payload = await response.json(content_type=None)
                if response.status < 400:
                    return payload
                message = payload.get("error") or payload.get("message") or str(payload)
                if response.status < 500 and response.status != 429:
                    raise RuntimeError(f"FileNext API {response.status}: {message}")
                if attempt == 4:
                    raise RuntimeError(f"FileNext API {response.status}: {message}")
                retry_after = response.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt
            await asyncio.sleep(min(30, max(1, delay)))

    async def upload(
        self,
        path: Path,
        name: str | None = None,
        progress: Callable[[int, int], Awaitable[None]] | None = None,
        upload_id: str | None = None,
    ) -> dict:
        path = Path(path)
        if not self.api_key:
            raise RuntimeError("FileNext is enabled but FILENEXT_API_KEY is not configured.")
        if not path.is_file() or path.stat().st_size <= 0:
            raise FileNotFoundError(f"FileNext source file missing or empty: {path}")

        size = path.stat().st_size
        raw_name = name or path.name
        filename = "".join("_" if ch == "/" or ch == chr(92) or ord(ch) < 32 or ord(ch) == 127 else ch for ch in raw_name).strip()[:255] or path.name
        connector = aiohttp.TCPConnector(limit=8, limit_per_host=8, ttl_dns_cache=300)
        async with self.semaphore, aiohttp.ClientSession(
            timeout=self.timeout, connector=connector
        ) as session:
            if upload_id:
                up = await self._json_request(session, "GET", f"/uploads/{upload_id}")
                stored = {int(p["part_number"]) for p in up.get("uploaded_parts", [])}
            else:
                up = await self._json_request(
                    session, "POST", "/uploads",
                    json={"name": filename, "size": size, "mime": mimetypes.guess_type(filename)[0] or "application/octet-stream"},
                )
                stored = set()

            current_id = up["upload_id"]
            part_size = int(up["part_size"])
            part_count = int(up["part_count"])
            if part_size <= 0 or part_count <= 0:
                raise RuntimeError("FileNext returned invalid chunk metadata.")

            urls = {
                int(part["part_number"]): part["url"]
                for part in up.get("parts", [])
            }
            completed_bytes = sum(
                min(part_size, size - (number - 1) * part_size)
                for number in stored
            )
            if progress:
                await progress(min(size, completed_bytes), size)

            try:
                with path.open("rb") as source:
                    for number in range(1, part_count + 1):
                        if number in stored:
                            continue
                        source.seek((number - 1) * part_size)
                        chunk = source.read(part_size)
                        if not chunk:
                            raise RuntimeError(f"Could not read FileNext part {number}.")

                        for attempt in range(5):
                            try:
                                if number not in urls:
                                    wanted = list(range(number, min(number + 20, part_count + 1)))
                                    more = await self._json_request(
                                        session, "POST", f"/uploads/{current_id}/parts",
                                        json={"part_numbers": wanted},
                                    )
                                    urls.update({
                                        int(part["part_number"]): part["url"]
                                        for part in more.get("parts", [])
                                    })
                                async with session.put(urls[number], data=chunk) as response:
                                    if response.status >= 300:
                                        body = await response.text()
                                        raise RuntimeError(
                                            f"FileNext part {number}: HTTP {response.status} {body[:200]}"
                                        )
                                completed_bytes += len(chunk)
                                if progress:
                                    await progress(min(size, completed_bytes), size)
                                break
                            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError):
                                urls.pop(number, None)
                                if attempt == 4:
                                    raise
                                await asyncio.sleep(2 * (attempt + 1))

                result = await self._json_request(
                    session, "POST", f"/uploads/{current_id}/complete"
                )
                if not result.get("share_url"):
                    raise RuntimeError("FileNext completed the upload without returning share_url.")
                return result
            except Exception as exc:
                raise FileNextUploadInterrupted(current_id, exc) from exc
