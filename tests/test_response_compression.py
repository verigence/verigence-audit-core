"""Response compression: large JSON answers leave compressed for a caller that
accepts gzip; event streams, already-compressed files, small answers and
callers that do not accept gzip are left exactly as they were."""

import gzip
import json

from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

import audit_core.main as audit_core_main

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_ROWS = [
    {"task_id": f"task-{number}", "title": "Upload the delivery invoice again", "status": "OPEN"}
    for number in range(2000)
]
_FILE_BYTES = b"0123456789abcdef" * 4096


def _client(monkeypatch) -> TestClient:
    monkeypatch.setattr(audit_core_main, "configure_logging", lambda settings: None)
    monkeypatch.setattr(audit_core_main, "install_observability", lambda app: None)
    application = audit_core_main.create_app()

    async def big_list(request: Request) -> Response:
        return JSONResponse({"items": _ROWS})

    async def small_answer(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def live_events(request: Request) -> Response:
        async def events():
            for number in range(200):
                yield f"data: {json.dumps({'n': number, 'state': 'READING'})}\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    async def excel_file(request: Request) -> Response:
        return Response(_FILE_BYTES, media_type=_XLSX)

    async def pdf_file(request: Request) -> Response:
        return Response(_FILE_BYTES, media_type="application/pdf")

    # Plain routes: the check is of the application's middleware, not of any
    # one screen's read, so nothing here needs a signed-in caller or the database.
    application.add_route("/_test/big-list", big_list)
    application.add_route("/_test/small", small_answer)
    application.add_route("/_test/live", live_events)
    application.add_route("/_test/excel", excel_file)
    application.add_route("/_test/pdf", pdf_file)
    return TestClient(application)


def _raw(client: TestClient, path: str, accept: str | None) -> tuple[dict[str, str], bytes]:
    """The answer as it travels: headers and the bytes before any decoding."""
    headers = {"Accept-Encoding": accept} if accept is not None else {"Accept-Encoding": "identity"}
    with client.stream("GET", path, headers=headers) as response:
        assert response.status_code == 200
        body = b"".join(response.iter_raw())
        return {key.lower(): value for key, value in response.headers.items()}, body


def test_a_large_json_answer_leaves_compressed_and_reads_the_same(monkeypatch) -> None:
    client = _client(monkeypatch)
    plain = json.dumps({"items": _ROWS}, separators=(",", ":")).encode()

    headers, body = _raw(client, "/_test/big-list", "gzip")

    assert headers["content-encoding"] == "gzip"
    assert "accept-encoding" in headers["vary"].lower()
    assert len(body) < len(plain) / 5
    assert json.loads(gzip.decompress(body)) == {"items": _ROWS}
    # What a normal caller sees after its own decoding is unchanged.
    assert client.get("/_test/big-list").json() == {"items": _ROWS}


def test_a_caller_that_does_not_accept_gzip_gets_the_answer_as_before(monkeypatch) -> None:
    client = _client(monkeypatch)

    headers, body = _raw(client, "/_test/big-list", None)

    assert "content-encoding" not in headers
    assert json.loads(body) == {"items": _ROWS}


def test_a_small_answer_is_left_alone(monkeypatch) -> None:
    client = _client(monkeypatch)

    headers, body = _raw(client, "/_test/small", "gzip")

    assert "content-encoding" not in headers
    assert json.loads(body) == {"status": "ok"}


def test_the_live_event_stream_is_never_compressed(monkeypatch) -> None:
    client = _client(monkeypatch)

    headers, body = _raw(client, "/_test/live", "gzip")

    assert "content-encoding" not in headers
    assert headers["content-type"].startswith("text/event-stream")
    assert body.startswith(b"data: ")
    assert body.count(b"\n\n") == 200


def test_files_that_are_already_compressed_are_sent_as_they_are(monkeypatch) -> None:
    client = _client(monkeypatch)

    for path in ("/_test/excel", "/_test/pdf"):
        headers, body = _raw(client, path, "gzip")
        assert "content-encoding" not in headers, path
        assert body == _FILE_BYTES, path
        assert headers["content-length"] == str(len(_FILE_BYTES)), path
