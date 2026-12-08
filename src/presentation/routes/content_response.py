from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional
from urllib.parse import quote

from fastapi.responses import FileResponse, StreamingResponse
from starlette.responses import Response

from src.dal.local.storage_adapter import BlobContent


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
    return StreamingResponse(content, media_type=media_type, headers=headers)
