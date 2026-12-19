import sys
from http.client import HTTPException

import pytest

from streamdl import status
from streamdl.cli import main
from streamdl.progress import DownloadKind, ProgressSample, ProgressStore
from streamdl.web import StatusRow


def _rows(store):
    return [StatusRow.model_validate(p, from_attributes=True) for p in store.snapshot()]


def test_live_and_vod_table():
    store = ProgressStore()
    store.start("a", channel="alice", kind=DownloadKind.LIVE)
    store.update("a", ProgressSample(size_bytes=2**20, duration=3670, speed=1))
    store.start(
        "b", channel="bob", kind=DownloadKind.VOD, vod_id="1234", total_duration=600
    )
    store.update("b", ProgressSample(size_bytes=1024, duration=150, speed=2.5))
    header, live, vod = status.render_status(_rows(store), 80).splitlines()
    assert "RECORDED" in header and "ETA" in header
    assert live.split() == ["LIVE", "alice", "1.0MiB", "1h01m10s", "1.00x", "-", "-"]
    assert vod.split() == [
        "VOD",
        "bob",
        "#1234",
        "1.0KiB",
        "2m30s",
        "2.50x",
        "[##--------]",
        "25%",
        "3m00s",
    ]
    assert len(header) == len(live) == len(vod) <= 80


@pytest.mark.parametrize("state", ["reconnecting", "retrying", "joining"])
def test_live_between_parts(state):
    store = ProgressStore()
    store.start("a", channel="alice", kind=DownloadKind.LIVE)
    store.update("a", ProgressSample(duration=5, speed=1))
    store.set_status("a", state)
    assert status.render_status(_rows(store)).splitlines()[1].split() == [
        "LIVE",
        "alice",
        "0B",
        "5s",
        "-",
        state,
        "-",
    ]


def test_unknown_vod_progress_and_long_channel():
    store = ProgressStore()
    store.start("a", channel="alice" * 15, kind=DownloadKind.VOD, vod_id="12345678")
    rows = _rows(store)
    line = status.render_status(rows, 80).splitlines()[1]
    assert len(line) <= 80
    assert "..." in line and "5678" in line
    assert line.split()[-3:] == ["-", "-", "-"]
    assert "alice" * 15 in status.render_status(rows)


def test_narrow_terminal_keeps_vod_progress_and_id_visible():
    store = ProgressStore()
    store.start(
        "a",
        channel="pine" * 12,
        kind=DownloadKind.VOD,
        vod_id="12345678",
        total_duration=600,
    )
    store.update("a", ProgressSample(size_bytes=1024, duration=150, speed=2.5))
    snapshot = status.render_status(_rows(store), 40)
    assert all(len(line) <= 40 for line in snapshot.splitlines())
    assert "pine" in snapshot and "5678" in snapshot
    assert "25%" in snapshot and "ETA 3m00s" in snapshot
    assert "1.0KiB" in snapshot and "2.50x" in snapshot


@pytest.mark.parametrize("tty,flags", [(True, ["--once"]), (False, [])])
def test_snapshot_bypasses_daemon_setup_and_writes_plain_text(
    tty, flags, monkeypatch, capsys
):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    monkeypatch.setattr(status, "_fetch_status", lambda: [])
    monkeypatch.setattr(
        status.time, "sleep", lambda _: pytest.fail("should not refresh")
    )
    assert main(["status", *flags], env={"LOG_DEST": "invalid"}) == 0
    output = capsys.readouterr()
    assert output.out == "No active downloads.\n"
    assert output.err == ""


def test_terminal_refreshes_until_interrupted(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    store = ProgressStore()
    monkeypatch.setattr(status, "_fetch_status", lambda: _rows(store))

    def sleep(seconds):
        assert seconds == 1
        if store.get("a"):
            raise KeyboardInterrupt
        store.start("a", channel="alice", kind=DownloadKind.LIVE)

    monkeypatch.setattr(status.time, "sleep", sleep)
    assert main(["status"]) == 0
    output = capsys.readouterr()
    assert output.out.count("\x1b[2J") == 2
    assert "No active downloads." in output.out and "alice" in output.out
    assert output.err == ""


@pytest.mark.parametrize(
    "error", [ConnectionRefusedError, TimeoutError, HTTPException, ValueError]
)
def test_status_errors_are_brief_and_private(error, monkeypatch, capsys):
    def fail():
        raise error("secret")

    monkeypatch.setattr(status, "_fetch_status", fail)
    assert main(["status", "--once"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "Cannot read StreamDL status" in output.err
    assert "secret" not in output.err and "Traceback" not in output.err
