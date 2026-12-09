"""Cloud backup retention: the last complete sessions archive is kept past the count.

The gateway's sessions export leaves out what it cannot carry, and a chat image is
not UTF-8 text, so an install that has shown one leaves files out of every run. The
sweep keeps its count as usual and ONE archive more: the newest archive that left
nothing out, when every archive the count keeps left something out. An archive with
no recorded count was built by the app's own walk, which carried every regular file,
so it is complete.

Part of the retention suite; ``test_aws_control_backup_retention.py`` says which AWS layer
each kind of test fakes, and no test reaches a network, a profile or a bucket.
"""

from __future__ import annotations

import json

import aws_control_backup_retention_helpers
from aws_control_backup_retention_helpers import (
    ACCOUNT,
    INSTALL,
    _archives,
    _key_of,
    _prune,
    _write_account,
)

from backend import backup

# The shared fixtures, bound here by name so pytest registers them for this module.
audit = aws_control_backup_retention_helpers.audit
drive = aws_control_backup_retention_helpers.drive
state = aws_control_backup_retention_helpers.state


def _sessions(drive, count: int = 4) -> list[str]:
    """*count* sessions archives on the drive, oldest first; their keys."""
    drive.rows = _archives(backup.KIND_SESSIONS, [f"{day:02d}" for day in range(1, count + 1)])
    return [_key_of(row) for row in drive.rows]


def _left_out(counts: dict[str, int]) -> None:
    """Record each archive's left-out count, as a run that uploaded it would have."""
    _write_account({backup.UPLOAD_LEFT_OUT_STATE_KEY: counts})


class TestTheNewestCompleteArchiveIsKept:
    def test_an_older_complete_archive_is_kept_beside_the_newest(self, state, drive, audit):
        # The old walk carried the images; the three runs since left them out. With
        # keep=1 the count keeps the newest, and the complete one stays as well, so
        # the drive holds N+1 and the only off-host copy of the images survives.
        state(1)
        oldest, second, third, newest = _sessions(drive)
        _left_out({second: 2, third: 1, newest: 3})

        out = _prune(drive, kind=backup.KIND_SESSIONS)

        assert sorted(drive.deleted_keys) == sorted([second, third])
        assert oldest not in drive.deleted_keys and newest not in drive.deleted_keys
        assert out["retired"] == 2
        assert out["kept"] == backup.RETENTION_KEPT_COMPLETE
        last = backup.retention_last_sweep(ACCOUNT)[backup.KIND_SESSIONS]
        assert last["result"] == "successful"
        assert last["kept"] == backup.RETENTION_KEPT_COMPLETE
        assert "keptComplete=1" in audit[0]["resources"]

    def test_nothing_extra_is_kept_when_no_archive_is_complete(self, state, drive, audit):
        # Nothing complete to protect: the count alone decides, and the pile stays at N.
        state(1)
        keys = _sessions(drive)
        _left_out({key: 1 for key in keys})

        out = _prune(drive, kind=backup.KIND_SESSIONS)

        assert sorted(drive.deleted_keys) == sorted(keys[:-1])
        assert out["kept"] == ""
        assert "kept" not in backup.retention_last_sweep(ACCOUNT)[backup.KIND_SESSIONS]
        assert "keptComplete=0" in audit[0]["resources"]

    def test_nothing_extra_is_kept_when_the_newest_is_complete(self, state, drive):
        # The newest archive left nothing out, so the count already keeps a complete
        # copy and every older archive goes as before, the complete one included.
        state(1)
        oldest, second, third, newest = _sessions(drive)
        _left_out({second: 2, third: 1, newest: 0})

        out = _prune(drive, kind=backup.KIND_SESSIONS)

        assert sorted(drive.deleted_keys) == sorted([oldest, second, third])
        assert out["kept"] == ""

    def test_a_complete_archive_inside_the_count_needs_nothing_extra(self, state, drive):
        # keep=2 already keeps a complete archive (the second newest), so nothing past
        # the count is kept even though an older complete one exists.
        state(2)
        oldest, second, third, newest = _sessions(drive)
        _left_out({second: 1, third: 0, newest: 4})

        out = _prune(drive, kind=backup.KIND_SESSIONS)

        assert sorted(drive.deleted_keys) == sorted([oldest, second])
        assert out["kept"] == ""

    def test_the_newest_complete_one_is_kept_not_every_complete_one(self, state, drive):
        # Two older archives are complete; only the newer of them stays past the count,
        # and the incomplete one between it and the newest goes as usual.
        state(1)
        oldest, second, third, newest = _sessions(drive)
        _left_out({third: 2, newest: 2})

        _prune(drive, kind=backup.KIND_SESSIONS)

        assert sorted(drive.deleted_keys) == sorted([oldest, third])

    def test_a_snapshot_sweep_keeps_nothing_extra(self, state, drive):
        # Only the sessions archive leaves files out; the snapshot count is unchanged.
        state(1)
        drive.rows = _archives(backup.KIND_SNAPSHOT, ["01", "02", "03"])
        keys = [_key_of(row) for row in drive.rows]

        out = _prune(drive)

        assert sorted(drive.deleted_keys) == sorted(keys[:-1])
        assert out["kept"] == ""


class TestTheCountReachesTheSweep:
    def test_an_upload_records_its_archives_count(self, state):
        key = f"{backup.KIND_SUBPATHS[backup.KIND_SESSIONS]}/{INSTALL}/sessions-a.tar.gz"
        record = backup._record_run(
            ACCOUNT, backup.KIND_SESSIONS, key, 1, "fp", "v", tree="t", left_out=3
        )

        assert record["left_out"] == 3
        assert backup.uploaded_left_out(ACCOUNT) == {key: 3}

    def test_a_snapshot_run_records_no_count(self, state):
        record = backup._record_run(ACCOUNT, backup.KIND_SNAPSHOT, "snapshots/a.tar.gz", 1)

        assert "left_out" not in record
        assert backup.uploaded_left_out(ACCOUNT) == {}

    def test_a_run_whose_state_write_failed_still_counts(self, state, drive):
        # The newest run's record is held in memory only. Read without the overlay, its
        # archive would have no count, read as complete, and the older complete archive
        # would be retired.
        state(1)
        oldest, second, newest = _sessions(drive, 3)
        _left_out({second: 1})
        backup._remember_unpersisted(
            ACCOUNT,
            backup.KIND_SESSIONS,
            {
                "key": newest,
                "bytes": 10,
                "at": "2030-01-01T00:00:00.000000+00:00",
                "fingerprint": "fp-held",
                "version": "",
                "uploaded": True,
                "left_out": 4,
            },
        )

        _prune(drive, kind=backup.KIND_SESSIONS)

        assert drive.deleted_keys == [second]

    def test_a_held_count_is_written_with_the_next_state_write(self, state):
        held = f"{backup.KIND_SUBPATHS[backup.KIND_SESSIONS]}/{INSTALL}/sessions-held.tar.gz"
        backup._remember_unpersisted(
            ACCOUNT,
            backup.KIND_SESSIONS,
            {
                "key": held,
                "bytes": 11,
                "at": "2030-01-01T00:00:00.000000+00:00",
                "fingerprint": "fp-held",
                "version": "v-held",
                "uploaded": True,
                "left_out": 2,
            },
        )
        # Any successful write drains the recovery overlay through `_merge_pending`.
        backup._record_run(ACCOUNT, backup.KIND_SNAPSHOT, "snapshots/other.tar.gz", 5, "fp", "v")

        doc = json.loads(backup._state_path().read_text(encoding="utf-8"))
        assert doc["accounts"][ACCOUNT][backup.UPLOAD_LEFT_OUT_STATE_KEY] == {held: 2}

    def test_a_count_ends_when_the_listing_proves_its_archive_gone(self, state):
        # Ended beside the version records, by the same proof: a count whose archive
        # the listing no longer shows is dropped, one still listed stays, and one for a
        # push the listing could not have seen yet (not in `eligible`) stays too.
        prefix = f"{backup.KIND_SUBPATHS[backup.KIND_SESSIONS]}/{INSTALL}"
        gone, live, racing = (f"{prefix}/sessions-{tag}.tar.gz" for tag in ("a", "b", "c"))
        _left_out({gone: 2, live: 3, racing: 1})

        backup._prune_recorded_versions(
            ACCOUNT, backup.KIND_SESSIONS, INSTALL, {live}, eligible={gone, live}
        )

        assert backup.uploaded_left_out(ACCOUNT) == {live: 3, racing: 1}

    def test_a_count_that_is_not_a_count_reads_as_complete(self, state):
        # A hand-edited document cannot make the sweep keep less: anything that is not a
        # non-negative integer is dropped, which reads as complete and so can only keep.
        _left_out({"a": -1, "b": "3", "c": True, "d": 2})

        assert backup.uploaded_left_out(ACCOUNT) == {"d": 2}
