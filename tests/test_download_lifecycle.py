"""No live storage: aborting an HTTP recipient releases its opened Drive body."""
import asyncio

import httpx
import pytest

from src.core.settings import GoogleDriveSettings
from src.dal.remote.google_drive import GoogleDriveClient
from src.presentation.routes.content_response import content_response


class TrackedBody(httpx.SyncByteStream):
    def __init__(self):
        self.closed = 0
        self.read = 0

    def __iter__(self):
        self.read += 1
        yield b"synthetic bytes"

    def close(self):
        self.closed += 1


def opened():
    body = TrackedBody()
    def handler(request):
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "fixture-token", "expires_in": 3600})
        return httpx.Response(200, stream=body)

    client = GoogleDriveClient(
        GoogleDriveSettings("fixture-id", "fixture-secret", "fixture-refresh"),
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return client.open_download("synthetic-file"), body


def test_unstarted_download_has_an_explicit_close_owner():
    stream, body = opened()
    stream.close()
    stream.close()
    assert body.closed == 1
    assert body.read == 0
    assert list(stream) == []


@pytest.mark.parametrize("outcome", ["complete", "disconnect", "send_failure"])
def test_http_response_always_closes_its_upstream(outcome):
    stream, body = opened()
    response = content_response(stream, "application/octet-stream", 15, {})

    async def scenario():
        sent = []
        wait = asyncio.Event()

        async def receive():
            if outcome == "disconnect":
                return {"type": "http.disconnect"}
            await wait.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if outcome == "send_failure":
                raise OSError("synthetic recipient gone")

        try:
            await response({"type": "http", "asgi": {"version": "3.0"}}, receive, send)
        except BaseException:
            if outcome != "send_failure":
                raise
        if outcome == "complete":
            assert any(m.get("body") == b"synthetic bytes" for m in sent)

    asyncio.run(scenario())
    assert body.closed == 1


def test_real_http_aborted_recipient_releases_stream_while_server_stays_live():
    import socket
    import threading
    import time

    import uvicorn
    from fastapi import FastAPI

    class LongBody(TrackedBody):
        def __iter__(self):
            for _ in range(4096):
                self.read += 1
                yield b"x" * 65536

    body = LongBody()
    app = FastAPI()

    @app.get("/synthetic-download")
    def download():
        from src.dal.remote.google_drive import DownloadStream
        return content_response(
            DownloadStream(httpx.Response(200, stream=body)),
            "application/octet-stream", 4096 * 65536, {},
        )

    @app.get("/health")
    def health():
        return {"status": "ok"}

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        until = time.monotonic() + 3
        while not server.started and time.monotonic() < until:
            time.sleep(.01)
        assert server.started
        with httpx.Client(timeout=3) as client:
            with client.stream("GET", f"http://127.0.0.1:{port}/synthetic-download") as recipient:
                assert recipient.status_code == 200
                # Deliberately stop after headers, before consuming body bytes.
            until = time.monotonic() + 3
            while body.closed == 0 and time.monotonic() < until:
                time.sleep(.01)
            assert body.closed == 1
            assert body.read < 4096
            assert client.get(f"http://127.0.0.1:{port}/health").status_code == 200
    finally:
        server.should_exit = True
        thread.join(timeout=3)
        listener.close()
        assert not thread.is_alive()
