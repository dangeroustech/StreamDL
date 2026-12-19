"""One-shot VOD recovery through a separate CLI connection and the real scheduler."""

import asyncio
from contextlib import closing
from pathlib import Path

import pytest
from helpers import ffmpeg_runs

from streamdl.cli import main
from streamdl.config import ConfigLoader, load_config
from streamdl.resolver import ResolverError, StreamURLs, VodInfo
from streamdl.scheduler import Scheduler
from streamdl.vod_db import VodDB

CONFIG = """- site: twitch.tv
  channels:
    - name: teampgp
      live: true
      vod: true
      vod_limit: 3
    - name: live_only
    - name: other
      vod: true
"""


def request(rt, channel="teampgp"):
    return main(
        [
            "-data",
            rt.settings.data_dir,
            "-config",
            str(rt.settings.config_path),
            "redownload",
            channel,
        ],
        env={"LOG_DEST": "invalid"},
    )


def database(rt):
    return VodDB(str(Path(rt.settings.data_dir) / "streamdl.db"))


def complete(db, vod_id, channel="teampgp", site="twitch.tv"):
    assert db.claim(vod_id, channel, site, "Old title", 600)
    db.mark_completed(vod_id)


def setup(rt):
    path = rt.settings.config_path
    path.write_text(CONFIG)
    rt.active.add("teampgp")
    rt.active.add("live_only")
    rt.resolver.streams = [StreamURLs("https://example.test/recording")]
    return Scheduler(rt, ConfigLoader(path, load_config(path)))


@pytest.mark.parametrize("subfolder", [False, True])
async def test_retry_only_missing_vods_once(
    make_runtime, tmp_path, ffmpeg_log, capsys, subfolder
):
    rt = make_runtime(subfolder=subfolder, vod_move_dir=str(tmp_path / "archive"))
    sched = setup(rt)
    vods = [VodInfo("v1", "New title"), VodInfo("v2", "B"), VodInfo("v3", "C")]
    rt.resolver.vod_lists = [vods, [], vods, []]
    with closing(database(rt)) as db:
        for vod in vods:
            complete(db, vod.id)
        complete(db, "v4")  # outside this listing
        complete(db, "v5", "other")
        assert db.claim("v6", "teampgp", "twitch.tv", "In progress", 600)
        sub = "teampgp" if subfolder else ""
        archive = tmp_path / "archive" / sub
        partial = tmp_path / "dl" / sub
        archive.mkdir(parents=True)
        partial.mkdir(parents=True)
        kept = archive / "teampgp_vod_v2_Old title.mp4"
        kept.write_bytes(b"keep")
        (archive / "teampgp_vod_v10.mp4").touch()
        (partial / "teampgp_vod_v3_C.mp4").touch()

        assert request(rt, "TEAMPGP") == 0
        assert "next" in capsys.readouterr().out.lower()
        assert request(rt) == 0
        assert "already" in capsys.readouterr().out.lower()
        assert db.status("v1") == "completed"
        await sched.run_round()
        await asyncio.gather(*sched.recordings)
        assert rt.resolver.vod_calls[0] == ("twitch.tv", "teampgp", 3)
        assert rt.resolver.stream_calls == [("twitch.tv", "videos/1", "")]
        assert kept.read_bytes() == b"keep"
        restored = archive / "teampgp_vod_v1_New title.mp4"
        assert restored.is_file()
        assert all(db.status(f"v{i}") == "completed" for i in range(1, 6))
        assert db.status("v6") == "downloading"
        restored.unlink()
        await sched.run_round()
        assert len(ffmpeg_runs(ffmpeg_log)) == 1
    await sched.shutdown()


async def test_request_survives_listing_error_and_restart(make_runtime):
    rt = make_runtime()
    sched = setup(rt)
    Path(rt.settings.vod_move_dir).mkdir()
    Path(rt.settings.vod_out_dir).mkdir()
    with closing(database(rt)) as db:
        complete(db, "v1")
    assert request(rt) == 0
    rt.resolver.vod_lists = [ResolverError("offline"), []]
    await sched.run_round()
    await sched.shutdown()
    assert not rt.resolver.stream_calls
    sched = setup(rt)
    rt.resolver.vod_lists = [[VodInfo("v1", "First")], []]
    await sched.run_round()
    await asyncio.gather(*sched.recordings)
    assert rt.resolver.stream_calls == [("twitch.tv", "videos/1", "")]
    await sched.shutdown()


@pytest.mark.parametrize(
    "channel", ["live_only", "absent", "../other", "", "teampgp' OR 1=1"]
)
def test_refuse_unknown_or_unconfigured_channels(make_runtime, channel, capsys):
    rt = make_runtime()
    setup(rt)
    with closing(database(rt)) as db:
        complete(db, "v1")
        assert request(rt, channel) == 1
        assert capsys.readouterr().err
        assert db.status("v1") == "completed"


def test_no_database_created_by_command(make_runtime, tmp_path, capsys):
    rt = make_runtime()
    setup(rt)
    assert request(rt) == 1
    assert "database" in capsys.readouterr().err.lower()
    assert not (tmp_path / "data").exists()


async def test_unavailable_download_folder_defers_request(make_runtime):
    rt = make_runtime()
    sched = setup(rt)
    rt.resolver.vod_lists = [[VodInfo("v1", "First")], []]
    with closing(database(rt)) as db:
        complete(db, "v1")
        assert request(rt) == 0
        await sched.run_round()
        assert db.redownload_requested("twitch.tv", "teampgp")
        assert db.status("v1") == "completed"
        assert not rt.resolver.stream_calls
    await sched.shutdown()


def test_cannot_reclaim_another_channel_or_active_vod(make_runtime):
    rt = make_runtime()
    with closing(database(rt)) as db:
        complete(db, "v1")
        assert not db.claim("v1", "other", "twitch.tv", "", 600, redownload=True)
        assert not db.claim("v1", "teampgp", "other.tv", "", 600, redownload=True)
        assert db.status("v1") == "completed"
        assert db.claim("v1", "teampgp", "twitch.tv", "", 600, redownload=True)
        assert not db.claim("v1", "teampgp", "twitch.tv", "", 600, redownload=True)
