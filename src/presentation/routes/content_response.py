from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional
from urllib.parse import quote

import anyio
from starlette.concurrency import run_in_threadpool

from fastapi.responses import FileResponse, StreamingResponse
from starlette.responses import Response

from src.dal.local.storage_adapter import BlobContent


class ClosingStreamingResponse(StreamingResponse):
    """Close upstream bytes on completion, disconnect or failed HTTP send."""

    def __init__(self, content, **kwargs):
        self._owned_content = content
        super().__init__(content, **kwargs)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self._owned_content, "close", None)
            if close is not None:
                with anyio.CancelScope(shield=True):
                    await run_in_threadpool(close)


def _content_disposition(filename: str) -> str:
    # Same header as FileResponse, so a consumer sees no difference between
    # a local file and a Google Drive file.
    quoted = quote(filename)
    if quoted != filename:
        return f"attachment; filename*=utf-8''{quoted}"
    return f'attachment; filename="{filename}"'


def content_response(
    content: BlobContent,
    media_type: str,
    size_bytes: int,
    headers: Dict[str, str],
    filename: Optional[str] = None,
) -> Response:
    if isinstance(content, Path):
        return FileResponse(content, media_type=media_type, filename=filename, headers=headers)
    headers = {**headers, "Content-Length": str(size_bytes)}
    if filename is not None:
        headers["Content-Disposition"] = _content_disposition(filename)
    return ClosingStreamingResponse(content, media_type=media_type, headers=headers)
