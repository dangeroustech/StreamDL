import asyncio
import logging
import signal
import socket

from fastapi.testclient import TestClient

from streamdl.progress import Activity, DownloadKind, ProgressSample, ProgressStore
from streamdl.web import WebServer, create_app


def test_health():
    response = TestClient(create_app()).get("/health")
    assert response.status_code == 200
    assert response.text == "OK"


def test_docs_are_disabled():
    assert TestClient(create_app()).get("/docs").status_code == 404


def test_uvicorn_installs_no_log_handlers_of_its_own():
    WebServer(create_app(), host="127.0.0.1", port=0)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        assert logging.getLogger(name).handlers == []
    assert logging.getLogger("uvicorn.error").propagate


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_server_serves_and_stops_without_touching_signals():
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    port = _free_port()
    server = WebServer(create_app(), host="127.0.0.1", port=port)
    task = asyncio.create_task(server.serve())
    for _ in range(250):
        if server.started:
            break
        await asyncio.sleep(0.02)
    assert {sig: signal.getsignal(sig) for sig in before} == before

    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"GET /health HTTP/1.1\r\nHost: test\r\nConnection: close\r\n\r\n")
    await writer.drain()
    body = await reader.read()
    writer.close()
    assert b" 200 OK" in body
    assert body.endswith(b"OK")

    server.should_exit = True
    await asyncio.wait_for(task, 5)


def test_health_answers_head():
    response = TestClient(create_app()).head("/health")
    assert response.status_code == 200
    assert response.content == b""


def test_status_only_accepts_direct_local_requests(monkeypatch):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    app = create_app(ProgressStore())
    assert WebServer(app).config.proxy_headers is False
    base = "http://127.0.0.1:8080"
    remote = TestClient(app, base_url=base, client=("192.0.2.1", 1234))
    assert remote.get("/health").text == "OK"
    assert remote.get("/status").status_code == 404
    assert (
        remote.get("/status", headers={"X-Forwarded-For": "127.0.0.1"}).status_code
        == 404
    )

    local = TestClient(app, base_url=base, client=("127.0.0.1", 1234))
    assert local.get("/status", headers={"Host": "example.org"}).status_code == 404
    assert (
        local.get("/status", headers={"X-Forwarded-For": "192.0.2.1"}).status_code
        == 404
    )
    assert local.post("/status").status_code == 405
    assert local.get("/status").json() == []


def test_recheck_only_accepts_explicit_local_posts():
    event = asyncio.Event()
    app = create_app(ProgressStore(), recheck=event)
    base = "http://127.0.0.1:8080"
    local = TestClient(app, base_url=base, client=("127.0.0.1", 1234))
    remote = TestClient(app, base_url=base, client=("192.0.2.1", 1234))
    action = {"X-StreamDL-Action": "recheck"}
    assert local.get("/recheck", headers=action).status_code == 405
    assert remote.post("/recheck", headers=action).status_code == 404
    assert local.post("/recheck").status_code == 404
    for header in [
        {"Origin": "https://example.org"},
        {"Host": "example.org"},
        {"Forwarded": "for=127.0.0.1"},
        {"X-Forwarded-For": "127.0.0.1"},
    ]:
        assert local.post("/recheck", headers=action | header).status_code == 404
    assert not event.is_set()
    assert local.post("/recheck", headers=action).status_code == 202
    assert event.is_set()
    assert local.get("/status?activity=true").json()["recheck_pending"] is True
    assert local.get("/status").json() == []


def test_status_returns_only_current_display_fields():
    store = ProgressStore()
    client = TestClient(
        create_app(store), base_url="http://127.0.0.1:8080", client=("127.0.0.1", 1234)
    )
    store.start(
        "private-key",
        channel="alice",
        kind=DownloadKind.VOD,
        vod_id="123",
        title="Secret title https://example.org/?token=secret",
        total_duration=100,
    )
    store.update("private-key", ProgressSample(size_bytes=1024, duration=20, speed=2))
    response = client.get("/status")
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == [
        dict(
            kind="vod",
            channel="alice",
            vod_id="123",
            size_bytes=1024,
            duration=20,
            speed=2,
            percent=20,
            eta=40,
            status="",
        )
    ]
    store.end("private-key")
    assert client.get("/status").json() == []

    store.start(
        "unsafe",
        channel="https://example.org/?token=secret",
        kind=DownloadKind.VOD,
        vod_id="evil\x1b[2J",
    )
    row = client.get("/status").json()[0]
    assert row["channel"] == row["vod_id"] == "?"


async def test_scheduler_activity_is_opt_in_and_sanitized():
    store = ProgressStore()
    client = TestClient(
        create_app(store), base_url="http://127.0.0.1:8080", client=("127.0.0.1", 1234)
    )
    url = "/status?activity=true"
    with store.checking(
        Activity("queued", "https://example.org/?token=secret", "bad\x1b[2J")
    ):
        assert client.get("/status").json() == []
        response = client.get(url)
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {
            "downloads": [],
            "activity": {"phase": "queued", "channel": "?", "vod_id": "?"},
            "next_check_seconds": None,
            "recheck_pending": False,
        }
        assert (
            client.get(url, headers={"Forwarded": "for=127.0.0.1"}).status_code == 404
        )

    store.start("key", channel="alice", kind=DownloadKind.LIVE, title="secret")
    store.next_check_at = asyncio.get_running_loop().time() + 30
    snapshot = client.get(url).json()
    assert snapshot["activity"] is None
    assert 0 < snapshot["next_check_seconds"] <= 30
    assert snapshot["downloads"] == client.get("/status").json()
    assert "secret" not in str(snapshot)
