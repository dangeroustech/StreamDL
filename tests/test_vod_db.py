import sqlite3

import pytest

from streamdl.vod_db import VodDB

STALE = 600.0


@pytest.fixture
def db(tmp_path):
    database = VodDB(str(tmp_path / "test.db"))
    yield database
    database.close()


def test_init_creates_file_and_parents(tmp_path):
    path = tmp_path / "sub" / "test.db"
    VodDB(str(path)).close()
    assert path.exists()


def test_connection_restricts_schema_features(db):
    assert db._conn.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE)
    assert not db._conn.getconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA)
    assert not db._conn.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER)
    assert not db._conn.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW)


def test_reopening_database_ignores_existing_triggers(tmp_path):
    path = str(tmp_path / "streamdl.db")
    VodDB(path).close()
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TRIGGER auto_complete AFTER INSERT ON downloaded_vods BEGIN "
        "UPDATE downloaded_vods SET status='completed' WHERE vod_id=NEW.vod_id; END"
    )
    conn.close()

    db = VodDB(path)
    try:
        assert db.claim("1", "u", "twitch.tv", "Title", STALE)
        assert db.status("1") == "downloading"
    finally:
        db.close()


def test_full_lifecycle(db):
    assert db.can_claim("12345", "testuser", "twitch.tv", STALE)
    assert db.status("12345") is None
    assert db.claim("12345", "testuser", "twitch.tv", "Title", STALE)
    assert not db.can_claim("12345", "testuser", "twitch.tv", STALE)
    assert not db.claim("12345", "testuser", "twitch.tv", "Title", STALE)
    db.mark_completed("12345")
    assert not db.can_claim("12345", "testuser", "twitch.tv", STALE)
    assert not db.claim("12345", "testuser", "twitch.tv", "Title", STALE)
    assert db.status("12345") == "completed"


def test_only_one_scan_can_queue_matching_completed_vods(db):
    for vid, user in (("v1", "alice"), ("v2", "bob"), ("v3", "alice")):
        assert db.claim(vid, user, "twitch.tv", "", STALE)
        if vid != "v3":
            db.mark_completed(vid)
    assert db.request_redownload("twitch.tv", "alice")
    assert db.queue_missing("www.twitch.tv", "ALICE", {"v1", "v2", "v3"})
    assert db.status("v1") == "recovery_pending"
    assert db.status("v2") == "completed"
    assert db.status("v3") == "downloading"
    assert db.claim("v1", "alice", "twitch.tv", "", STALE)
    db.mark_completed("v1")
    assert not db.queue_missing("twitch.tv", "alice", {"v1"})
    assert db.status("v1") == "completed"


def test_failed_queue_update_keeps_the_scan_request(db):
    assert db.claim("v1", "alice", "twitch.tv", "", STALE)
    db.mark_completed("v1")
    assert db.request_redownload("twitch.tv", "alice")

    def deny_update(action, *args):
        return (
            sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_UPDATE
            else sqlite3.SQLITE_OK
        )

    db._conn.set_authorizer(deny_update)
    with pytest.raises(sqlite3.DatabaseError):
        db.queue_missing("twitch.tv", "alice", {"v1"})
    assert db.redownload_requested("twitch.tv", "alice")
    assert db.status("v1") == "completed"


def test_failed_vod_is_retried(db):
    assert db.claim("12345", "u", "twitch.tv", "Title", STALE)
    db.mark_failed("12345")
    assert db.can_claim("12345", "u", "twitch.tv", STALE)
    assert db.claim("12345", "u", "twitch.tv", "Title", STALE)


def test_stale_download_is_retried(db):
    assert db.claim("12345", "u", "twitch.tv", "Title", STALE)
    assert db.can_claim("12345", "u", "twitch.tv", 0)
    assert db.claim("12345", "u", "twitch.tv", "Title", 0)


def test_different_vods_are_independent(db):
    for vod_id in ("111", "222"):
        assert db.claim(vod_id, "u", "twitch.tv", "T", STALE)
        db.mark_completed(vod_id)
    assert not db.claim("111", "u", "twitch.tv", "T", STALE)
    assert not db.claim("222", "u", "twitch.tv", "T", STALE)
    assert db.claim("333", "u", "twitch.tv", "T", STALE)


def test_marking_an_unknown_vod_raises(db):
    with pytest.raises(LookupError):
        db.mark_completed("nope")
    with pytest.raises(LookupError):
        db.mark_failed("nope")


def test_status(db):
    assert db.status("1") is None
    db.claim("1", "u", "twitch.tv", "T", STALE)
    assert db.status("1") == "downloading"
    db.mark_completed("1")
    assert db.status("1") == "completed"


def test_opens_a_v3_database(tmp_path):
    path = tmp_path / "streamdl.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE downloaded_vods (vod_id TEXT PRIMARY KEY, user TEXT NOT NULL, "
        "site TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'downloading', "
        "started_at TEXT NOT NULL, completed_at TEXT)"
    )
    conn.execute(
        "INSERT INTO downloaded_vods VALUES ('v9', 'u', 'twitch.tv', 'Old', 'completed', "
        "'2026-01-01T00:00:00Z', '2026-01-01T01:00:00Z')"
    )
    conn.commit()
    conn.close()
    db = VodDB(str(path))
    assert not db.claim("v9", "u", "twitch.tv", "Old", STALE)
    db.close()
