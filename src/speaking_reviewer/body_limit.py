"""Refuse oversized request bodies before anything parses them (the multipart parser spools the whole body first)."""

from fastapi import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from speaking_reviewer.config import get_settings

FORM_OVERHEAD_BYTES = 64 * 1024  # the text fields and multipart framing that travel with the recording


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = get_settings().max_upload_bytes + FORM_OVERHEAD_BYTES
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > limit):
            await JSONResponse({"detail": "request body too large"}, 413)(scope, receive, send)
            return
        received = 0

        async def limited_receive() -> Message:  # covers chunked bodies, which declare no length
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(413, "request body too large")
            return message

        await self.app(scope, limited_receive, send)
