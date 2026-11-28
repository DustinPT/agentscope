# -*- coding: utf-8 -*-
"""Attachment download router."""

import os
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from ..deps import (
    get_attachment_store,
    get_storage,
)
from .._service import AttachmentStore
from ..storage import StorageBase

attachment_router = APIRouter(
    prefix="/attachments",
    tags=["attachments"],
    responses={404: {"description": "Not found"}},
)


async def get_attachment_request_user_id(
    x_user_id: str | None = Header(default=None, alias="X-User-ID"),
    user_id: str | None = Query(default=None),
) -> str:
    """Return caller identity for attachment fetches.

    Browser-native attachment loads (e.g. ``<img src>`` / ``<a href>``)
    cannot attach the custom ``X-User-ID`` header. For these routes we
    therefore allow the same temporary identity to be supplied via the
    ``user_id`` query parameter as a fallback.
    """
    resolved = x_user_id or user_id
    if not resolved:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-User-ID header or user_id query parameter is required.",
        )
    return resolved


async def _stream_attachment_file(
    attachment_store: AttachmentStore,
    path: str,
):
    """Yield one attachment from local app storage."""
    async for chunk in attachment_store._stream_local_file(path):
        yield chunk


@attachment_router.get(
    "/{session_id}/{message_id}/{attachment_name}",
    name="download_attachment",
    summary="Download one message attachment",
)
async def download_attachment(
    session_id: str,
    message_id: str,
    attachment_name: str,
    user_id: str = Depends(get_attachment_request_user_id),
    storage: StorageBase = Depends(get_storage),
    attachment_store: AttachmentStore = Depends(get_attachment_store),
) -> StreamingResponse:
    """Proxy one attachment from app storage to the client."""
    session = await storage.get_session_meta(user_id, session_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session '{session_id}' not found.",
        )

    try:
        path = await attachment_store.resolve_attachment_path(
            session_id=session_id,
            message_id=message_id,
            attachment_name=attachment_name,
        )
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Attachment not found.",
        ) from exc
    if not os.path.isfile(path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Attachment not found.",
        )

    filename = attachment_name
    headers = {
        "Content-Disposition": (
            f"inline; filename*=UTF-8''{quote(filename)}"
        ),
    }
    return StreamingResponse(
        _stream_attachment_file(attachment_store, path),
        media_type=attachment_store.guess_media_type(filename),
        headers=headers,
    )
