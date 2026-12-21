"""One-shot VOD recovery through a separate CLI connection and the real scheduler."""

import asyncio
from contextlib import closing
from pathlib import Path

import pytest
from helpers import ffmpeg_runs

from streamdl import recorder
from streamdl.cli import main
from streamdl.config import ConfigLoader, load_config
from streamdl.resolver import ResolverError, StreamURLs, VodInfo, VodStillLive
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
CLEAN_CONFIG = CONFIG.replace(
    "vod_limit: 3", "vod_limit: 3\n      vod_clean_filenames: true"
)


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


async def test_requested_recovery_waits_for_finished_archive(make_runtime, tmp_path):
    rt = make_runtime(vod_move_dir=str(tmp_path / "archive"))
    sched = setup(rt)
    Path(rt.settings.vod_out_dir).mkdir(exist_ok=True)
    Path(rt.settings.vod_move_dir).mkdir(exist_ok=True)
    vods = [VodInfo("v1", "New title")]
    rt.resolver.vod_lists = [vods, [], vods, []]
    rt.resolver.streams.insert(0, VodStillLive())
    with closing(database(rt)) as db:
        complete(db, "v1")
        assert request(rt) == 0
        await sched.run_round()
        assert not sched.recordings
        assert not db.redownload_requested("twitch.tv", "teampgp")
        assert db.status("v1") == "recovery_pending"
        await sched.run_round()
        await asyncio.gather(*sched.recordings)
        assert (tmp_path / "archive" / "teampgp_vod_v1_New title.mp4").is_file()
        assert not db.redownload_requested("twitch.tv", "teampgp")
    await sched.shutdown()


async def test_deferred_recovery_survives_restart_without_replaying_hooks(
    make_runtime, tmp_path, monkeypatch, ffmpeg_log
):
    rt = make_runtime()
    sched = setup(rt)
    (tmp_path / "dl").mkdir()
    (tmp_path / "out").mkdir()
    moved = []

    def move_away(self, script, path, *args, **kwargs):
        moved.append(Path(path).name)
        Path(path).rename(tmp_path / f"moved-{len(moved)}.mp4")

    monkeypatch.setattr(type(rt), "spawn_post_script", move_away)
    first, second = VodInfo("v1", "First"), VodInfo("v2", "Second")
    rt.resolver.vod_lists = [[first, second], []]
    rt.resolver.streams.insert(0, VodStillLive())
    with closing(database(rt)) as db:
        complete(db, "v1")
        complete(db, "v2")
        assert request(rt) == 0
        await sched.run_round()
        await asyncio.gather(*sched.recordings)
        await sched.shutdown()
        assert moved == ["teampgp_vod_v2_Second.mp4"]

        sched = setup(rt)
        rt.resolver.vod_lists = [[second], [], [first, second], []]
        await sched.run_round()
        await asyncio.gather(*sched.recordings)
        assert len(moved) == 1
        await sched.run_round()
        await asyncio.gather(*sched.recordings)
        assert moved == ["teampgp_vod_v2_Second.mp4", "teampgp_vod_v1_First.mp4"]
        assert len(ffmpeg_runs(ffmpeg_log)) == 2
    await sched.shutdown()


async def test_late_resolver_failure_cannot_undo_another_daemons_recovery(
    make_runtime, tmp_path, monkeypatch
):
    rt = make_runtime()
    sched = setup(rt)
    (tmp_path / "dl").mkdir()
    (tmp_path / "out").mkdir()
    listing = [VodInfo("v1", "First")]
    rt.resolver.vod_lists = [listing, []]
    other_rt = make_runtime()
    other = setup(other_rt)
    other_rt.resolver.vod_lists = [listing, []]

    async def late_failure(*args):
        await other.run_round()
        await asyncio.gather(*other.recordings)
        assert (tmp_path / "out" / "teampgp_vod_v1_First.mp4").is_file()
        raise ResolverError("late failure")

    monkeypatch.setattr(rt.resolver, "stream", late_failure)
    with closing(database(rt)) as db:
        complete(db, "v1")
        assert request(rt) == 0
        await sched.run_round()
        assert db.status("v1") == "completed"
        assert other_rt.resolver.stream_calls
    await sched.shutdown()
    await other.shutdown()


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
        await asyncio.gather(*sched.recordings)
        assert not db.redownload_requested("twitch.tv", "teampgp")
        assert len(rt.resolver.stream_calls) == 1
        assert len(ffmpeg_runs(ffmpeg_log)) == 1
    await sched.shutdown()


async def test_clean_filenames_reload_and_recognize_existing_vods(
    make_runtime, tmp_path
):
    rt = make_runtime()
    sched = setup(rt)
    title = "We're live"
    first = VodInfo("v1", title)
    second = VodInfo("v2", title)
    rt.resolver.vod_lists = [[first], [], [first, second], [], [first, second], []]
    await sched.run_round()
    await asyncio.gather(*sched.recordings)
    archive = tmp_path / "out"
    original = archive / "teampgp_vod_v1_We're live.mp4"
    assert original.is_file()

    rt.settings.config_path.write_text(CLEAN_CONFIG)
    assert request(rt) == 0
    await sched.run_round()
    await asyncio.gather(*sched.recordings)
    assert set(archive.iterdir()) == {
        original,
        archive / "teampgp_vod_v2_Were_live.mp4",
    }
    assert len(rt.resolver.stream_calls) == 2

    original.unlink()
    assert request(rt) == 0
    await sched.run_round()
    await asyncio.gather(*sched.recordings)
    assert (archive / "teampgp_vod_v1_Were_live.mp4").is_file()
    assert len(rt.resolver.stream_calls) == 3
    await sched.shutdown()


@pytest.mark.parametrize("initial_clean", [False, True])
async def test_failed_vod_retry_reuses_partial_across_filename_change(
    make_runtime, tmp_path, monkeypatch, initial_clean
):
    rt = make_runtime()
    sched = setup(rt)
    vod = VodInfo("v1", "We're live")
    rt.resolver.vod_lists = [[vod], [], [vod], [], [vod], []]
    monkeypatch.setenv("FAKE_FFMPEG_EXITS", "1,0,0")
    rt.settings.config_path.write_text(CLEAN_CONFIG if initial_clean else CONFIG)
    await sched.run_round()
    await asyncio.gather(*sched.recordings)
    partial = tmp_path / "dl"
    assert list(partial.iterdir()) == [partial / "teampgp_vod_v1.part.mp4"]
    assert not recorder.existing_vod_ids(rt.settings, "teampgp")
    unrelated = partial / "teampgp_vod_v10_We're live.mp4"
    unrelated.write_bytes(b"other VOD")

    rt.settings.config_path.write_text(CONFIG if initial_clean else CLEAN_CONFIG)
    await sched.run_round()
    await asyncio.gather(*sched.recordings)
    assert list(partial.iterdir()) == [unrelated]
    assert unrelated.read_bytes() == b"other VOD"
    name = "We're live" if initial_clean else "Were_live"
    completed = tmp_path / "out" / f"teampgp_vod_v1_{name}.mp4"
    completed.unlink()
    assert request(rt) == 0
    await sched.run_round()
    await asyncio.gather(*sched.recordings)
    assert completed.is_file()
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
        assert db.request_redownload("twitch.tv", "teampgp")
        assert db.queue_missing("twitch.tv", "teampgp", {"v1"})
        assert not db.claim("v1", "other", "twitch.tv", "", 600)
        assert not db.claim("v1", "teampgp", "other.tv", "", 600)
        assert db.status("v1") == "recovery_pending"
        assert db.claim("v1", "teampgp", "twitch.tv", "", 600)
        assert not db.claim("v1", "teampgp", "twitch.tv", "", 600)


async def test_aliases_and_non_file_entries_do_not_hide_missing_vod(
    make_runtime, tmp_path
):
    rt = make_runtime()
    sched = setup(rt)
    archive = tmp_path / "out"
    archive.mkdir()
    (tmp_path / "dl").mkdir()
    (archive / "teampgp_vod_v1_Directory.mp4").mkdir()
    (archive / "teampgp_vod_v1_Broken.mp4").symlink_to("absent")
    rt.resolver.vod_lists = [[VodInfo("v1", "First")], []]
    with closing(database(rt)) as db:
        complete(db, "v1", "TEAMPGP", " WWW.TWITCH.TV ")
        assert db.request_redownload("www.twitch.tv", "TEAMPGP")
        assert not db.request_redownload("twitch.tv", "teampgp")
        await sched.run_round()
        await asyncio.gather(*sched.recordings)
        assert (archive / "teampgp_vod_v1_First.mp4").is_file()
        assert not db.redownload_requested("www.twitch.tv", "TEAMPGP")
        assert db.status("v1") == "completed"
    await sched.shutdown()


@pytest.mark.parametrize(
    "when", ["resolving", "downloading", "publishing", "old_name", "replaced"]
)
async def test_recovery_preserves_concurrent_restore(
    make_runtime, tmp_path, monkeypatch, ffmpeg_log, when
):
    rt = make_runtime()
    sched = setup(rt)
    (tmp_path / "dl").mkdir()
    (tmp_path / "out").mkdir()
    original = tmp_path / "out" / "teampgp_vod_v1_First.mp4"
    restored = original
    rt.resolver.vod_lists = [[VodInfo("v1", "First")], []]
    hooks = []
    monkeypatch.setattr(type(rt), "spawn_post_script", lambda *a, **kw: hooks.append(a))
    if when == "resolving":
        restored = tmp_path / "dl" / "teampgp_vod_v1_First.mp4"
        stream = rt.resolver.stream

        async def resolve(*args):
            restored.write_bytes(b"restored")
            return await stream(*args)

        monkeypatch.setattr(rt.resolver, "stream", resolve)
    elif when == "downloading":
        restored = tmp_path / "out" / "teampgp_vod_v1_Original title.mp4"
        ffmpeg = recorder.run_ffmpeg

        async def download(*args):
            restored.write_bytes(b"restored")
            return await ffmpeg(*args)

        monkeypatch.setattr(recorder, "run_ffmpeg", download)
    else:
        if when == "old_name":
            rt.settings.config_path.write_text(CLEAN_CONFIG)
            rt.resolver.vod_lists = [[VodInfo("v1", "We're live")], []]
            restored = tmp_path / "out" / "teampgp_vod_v1_We're live.mp4"
        link = recorder.os.link

        def publish(source, destination):
            if when == "replaced":
                link(source, destination)
                restored.unlink()
                restored.write_bytes(b"restored")
                return
            restored.write_bytes(b"restored")
            link(source, destination)

        monkeypatch.setattr(recorder.os, "link", publish)

    with closing(database(rt)) as db:
        complete(db, "v1")
        assert request(rt) == 0
        await sched.run_round()
        await asyncio.gather(*sched.recordings)
        assert restored.read_bytes() == b"restored"
        assert list(tmp_path.rglob("*.mp4")) == [restored]
        assert not list(tmp_path.rglob(".streamdl-*"))
        assert db.status("v1") == "completed"
        assert len(ffmpeg_runs(ffmpeg_log)) == (0 if when == "resolving" else 1)
        assert not hooks
    await sched.shutdown()


@pytest.mark.parametrize("failed", [True, False])
async def test_failed_or_stale_recovery_still_protects_restored_file(
    make_runtime, tmp_path, ffmpeg_log, failed
):
    rt = make_runtime()
    (tmp_path / "dl").mkdir()
    (tmp_path / "out").mkdir()
    restored = tmp_path / "out" / "teampgp_vod_v1_First.mp4"
    with closing(database(rt)) as db:
        complete(db, "v1")
        assert db.request_redownload("twitch.tv", "teampgp")
        assert db.queue_missing("twitch.tv", "teampgp", {"v1"})
        assert db.claim("v1", "teampgp", "twitch.tv", "First", 600)
        if failed:
            db.mark_failed("v1")
    with closing(database(rt)) as db:
        restored.write_bytes(b"restored")
        assert db.claim("v1", "teampgp", "twitch.tv", "First", 0)
        await recorder.record_vod(
            rt, "teampgp", "twitch.tv", VodInfo("v1", "First"), "url", "", db
        )
        assert restored.read_bytes() == b"restored"
        assert db.status("v1") == "completed"
        assert not ffmpeg_runs(ffmpeg_log)
