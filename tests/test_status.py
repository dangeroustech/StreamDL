import os
import sys
from http.client import HTTPException

import pytest

from streamdl import status
from streamdl.cli import main
from streamdl.progress import Activity, DownloadKind, ProgressSample, ProgressStore
from streamdl.web import StatusRow, StatusSnapshot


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


def test_vod_keeps_downloading_past_estimate():
    store = ProgressStore()
    store.start(
        "vod", channel="bob", kind=DownloadKind.VOD, vod_id="123", total_duration=60
    )
    store.update("vod", ProgressSample(duration=70, speed=1, size_bytes=2**20))
    rows = _rows(store)
    assert rows[0].percent is None and rows[0].eta is None
    frame = status.render_dashboard(rows, 100, color=False)
    assert "Downloading" in frame and "1.0MiB" in frame and "100%" not in frame
    assert status.render_status(rows).splitlines()[1].split()[-2:] == ["-", "-"]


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
    monkeypatch.setattr(status, "_fetch_status", lambda: StatusSnapshot(downloads=[]))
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
    monkeypatch.setattr(
        status, "_fetch_status", lambda: StatusSnapshot(downloads=_rows(store))
    )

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


@pytest.mark.parametrize("key", [b"r", b"R"])
def test_terminal_rechecks_without_enter_and_restores_input(key, monkeypatch, capsys):
    termios = pytest.importorskip("termios")
    master, slave = os.openpty()
    with os.fdopen(master, "wb", buffering=0) as keys, os.fdopen(slave) as terminal:
        monkeypatch.setattr(sys, "stdin", terminal)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        before = termios.tcgetattr(slave)
        requests = []
        frames = 0

        def fetch():
            nonlocal frames
            frames += 1
            if frames == 3:
                raise KeyboardInterrupt
            flags = termios.tcgetattr(slave)[3]
            assert not flags & (termios.ICANON | termios.ECHO)
            assert flags & termios.ISIG
            keys.write(key)
            return StatusSnapshot(downloads=[], recheck_pending=bool(requests))

        monkeypatch.setattr(status, "_fetch_status", fetch)
        monkeypatch.setattr(status, "_request_recheck", lambda: requests.append(1))
        assert main(["status"]) == 0
        assert termios.tcgetattr(slave) == before
        assert requests == [1]
        output = capsys.readouterr().out
        assert "[R] Recheck" in output and "Recheck queued" in output


def test_recheck_error_keeps_dashboard_running(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(status, "_fetch_status", lambda: StatusSnapshot(downloads=[]))
    keys = iter([True, False])

    def wait(_):
        if next(keys):
            return True
        raise KeyboardInterrupt

    def fail():
        raise HTTPException("secret")

    monkeypatch.setattr(status, "_wait_for_key", wait)
    monkeypatch.setattr(status, "_request_recheck", fail)
    assert main(["status"]) == 0
    output = capsys.readouterr().out
    assert "Recheck failed" in output and "secret" not in output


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


def _sample_downloads():
    store = ProgressStore()
    store.start("a", channel="alice", kind=DownloadKind.LIVE)
    store.update("a", ProgressSample(size_bytes=2**20, duration=60, speed=1))
    store.start(
        "b", channel="bob", kind=DownloadKind.VOD, vod_id="23", total_duration=100
    )
    store.update("b", ProgressSample(size_bytes=2**20, duration=53, speed=2))
    return store


def test_dashboard_summary_matches_active_jobs():
    store = _sample_downloads()
    frame = status.render_dashboard(_rows(store), 80, color=False)
    assert "2 active" in frame and "1 live" in frame and "1 VOD" in frame
    assert "2.0MiB" in frame and "Recording" in frame and "53%" in frame
    assert "ETA" in frame and "24s" in frame
    assert "\x1b" not in frame
    store.end("a")
    frame = status.render_dashboard(_rows(store), 80, color=False)
    assert "1 active" in frame and "0 live" in frame and "1.0MiB" in frame
    assert "alice" not in frame
    store.end("b")
    assert "No active downloads." in status.render_dashboard(_rows(store), 80)


@pytest.mark.parametrize("columns", [40, 80, 120])
def test_colors_do_not_change_layout(columns):
    import re

    store = _sample_downloads()
    store.set_status("a", "reconnecting")
    rows = _rows(store)
    plain = status.render_dashboard(rows, columns, color=False)
    colored = status.render_dashboard(rows, columns, color=True)
    assert "\x1b[" in colored
    assert re.sub(r"\x1b\[[0-9;]+m", "", colored) == plain
    assert "Reconnecting" in plain and "bob #23" in plain
    assert max(map(len, plain.splitlines())) <= columns


@pytest.mark.parametrize("state", ["reconnecting", "retrying", "joining"])
def test_dashboard_displays_recording_state(state):
    store = _sample_downloads()
    store.set_status("a", state)
    assert state.title() in status.render_dashboard(_rows(store), 80)


def test_progress_bar_uses_partial_cells_and_clamps():
    assert status._bar(0, 10) == "░" * 10
    assert status._bar(25, 10) == "██▌" + "░" * 7
    assert status._bar(100, 10) == "█" * 10
    assert status._bar(120, 10) == "█" * 10
    assert status._bar(-10, 10) == "░" * 10
    assert status._bar(99.99, 10) != status._bar(100, 10)


def test_no_color_and_plain_snapshots(monkeypatch, capsys):
    rows = _rows(_sample_downloads())
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(status, "_fetch_status", lambda: StatusSnapshot(downloads=rows))

    def stop(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(status.time, "sleep", stop)
    assert main(["status"]) == 0
    frame = capsys.readouterr().out
    assert "2 active" in frame and "\x1b[0m" not in frame
    monkeypatch.delenv("NO_COLOR")
    assert main(["status", "--once"]) == 0
    snapshot = capsys.readouterr().out
    assert "\x1b" not in snapshot and "53%" in snapshot
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["status"]) == 0
    assert capsys.readouterr().out == snapshot


@pytest.mark.parametrize("width", [40, 72, 80])
def test_long_wide_names_keep_alignment_and_vod_suffix(width):
    store = ProgressStore()
    store.start("v", channel="東京" * 24, kind=DownloadKind.VOD, vod_id="12345678")
    frame = status.render_dashboard(_rows(store), width, color=False)
    assert "5678" in frame
    assert all(status._cells(line) <= width for line in frame.splitlines())


def test_ascii_terminal_falls_back_to_readable_progress(monkeypatch):
    import io

    out = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(out, "isatty", lambda: True)
    monkeypatch.setattr(
        status,
        "_fetch_status",
        lambda: StatusSnapshot(downloads=_rows(_sample_downloads())),
    )

    def stop(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(status.time, "sleep", stop)
    assert main(["status"]) == 0
    assert b"53%" in out.buffer.getvalue()


@pytest.mark.parametrize(
    "activity,expected",
    [
        (Activity("checking", "teampgp"), "Checking channels  teampgp"),
        (Activity("fetching", "teampgp"), "Fetching VODs  teampgp"),
        (Activity("queued", "teampgp", "v123"), "Queued  teampgp #v123"),
    ],
)
def test_activity_before_and_during_downloads(activity, expected):
    frame = status.render_dashboard([], 80, color=False, activity=activity)
    assert (
        expected in frame and "0 active" in frame and "No active downloads" not in frame
    )
    assert status.render_status([], activity=activity) == expected

    rows = _rows(_sample_downloads())
    frame = status.render_dashboard(rows, 80, color=False, activity=activity)
    assert expected in frame and "2 active" in frame and "1 VOD" in frame
    assert "53%" in frame and "Recording" in frame
    plain = status.render_status(rows, activity=activity)
    assert expected in plain and "53%" in plain and "\x1b" not in plain


def test_countdown_between_rounds():
    frame = status.render_dashboard([], 40, color=False, next_check_seconds=23)
    assert "Next check in 23s" in frame
    assert "No active downloads." not in frame


def test_queued_activity_keeps_id_visible_in_narrow_terminal():
    activity = Activity("queued", "東京" * 30, "v12345678")
    frame = status.render_dashboard([], 32, color=False, activity=activity)
    assert "Queued" in frame and "5678" in frame
    assert all(status._cells(line) <= 32 for line in frame.splitlines())
