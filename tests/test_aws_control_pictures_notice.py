"""The owner is told once when the nightly backup goes without the chat pictures.

The gateway leaves the pictures out while their permission waits for the owner. The first
NIGHTLY sessions run that misses a chat's picture for that is recorded, and the next wake
sends one note. A backup started by hand sends none, and a run the gateway gives the
pictures to ends the wait, so a permission withdrawn later is told again.

The archive is the pinned Kiro Crew's own, and the pictures are stored and named by its own
chat writer (``chat_attachments.persist_inline_images``).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock

import pytest
from aws_control_backup_helpers import ACCOUNT
from harness import SESSIONS_DIR_NAME, host_data_granted, session_trees

from backend import backup, hooks, notify
from kiro_crew import chat_attachments, snapshot_components
from kiro_crew.apps import host_data_grants

_PICTURES = host_data_grants.EXPORT_SESSIONS_ATTACHMENTS
_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\x00\x01"
_SLOT = backup.NIGHTLY_PICTURES_STATE_KEY

pinned = pytest.mark.skipif(
    not backup._CAN_PIN_TRAVERSAL,
    reason="the sessions backup refuses where the walk cannot be pinned to descriptors",
)


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "_state_path", lambda: tmp_path / "backup.json")
    session_trees(monkeypatch, tmp_path, tmp_path / "no-kiro-cli-sessions")
    # Every run uploads, so each night is the same run; one test covers the skip.
    monkeypatch.setattr(backup, "_unchanged_baseline", lambda *a, **k: None)


@pytest.fixture
def pushed(monkeypatch) -> AsyncMock:
    push = AsyncMock(return_value=True)
    monkeypatch.setattr(notify, "_push", push)
    return push


def _chat(home: Path, *, picture: bool = True, mode: str = "persistent") -> None:
    """One chat, whose message shows a picture stored the way the gateway stores it."""
    crew = home / SESSIONS_DIR_NAME
    crew.mkdir(parents=True, exist_ok=True)
    said = "hello"
    if picture:
        shot = home / "shot.png"
        shot.write_bytes(_PNG)
        said = chat_attachments.persist_inline_images(
            f"look ![shot]({shot})", sessions_dir=crew, stem="dashboard_one"
        )
        assert "dashboard_one.attachments/" in said
    lines = [{"_type": "metadata", "memory_mode": mode}, {"role": "assistant", "content": said}]
    (crew / "dashboard_one.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )


def _back_up(caller: str) -> dict[str, Any]:
    with (
        mock.patch.object(backup, "_authorize_upload"),
        mock.patch.object(backup.storage, "put_file", return_value="v1"),
        mock.patch.object(backup, "_prune_remote_archives"),
    ):
        return backup.run_sessions_backup(ACCOUNT, "p", "us-west-2", "bkt", caller=caller)


def _wake() -> None:
    with mock.patch.object(hooks, "_wake", AsyncMock(return_value=None)):
        asyncio.run(hooks._run_once(mock.Mock()))


def _night() -> dict[str, Any]:
    """One nightly run, then the two wakes after it."""
    record = _back_up(backup.CALLER_SCHEDULED)
    _wake()
    _wake()
    return record


@pinned
class TestOneNotePerWait:
    def test_three_nights_without_the_pictures_send_one_note(self, tmp_path, pushed):
        _chat(tmp_path)
        with host_data_granted(held={_PICTURES}):
            for _ in range(3):
                assert _night()["pictures_held"] is True
        ((note,),) = [call.args for call in pushed.await_args_list]
        assert note["channel"] == "backup"
        assert note["url"] == "/apps/detail/aws-control"
        assert note["group_key"] != "nightly-backup-off"
        assert "without the pictures shared in your chats" in note["body"]
        assert "The rest of the backup was made as usual." in note["body"]
        assert "priority" not in note
        assert backup.nightly_skip(_SLOT)["consecutive"] == 3
        assert backup.nightly_skip() is None, "the nightly itself is not off"

    def test_a_night_that_finds_nothing_new_to_upload_is_told_too(
        self, tmp_path, pushed, monkeypatch
    ):
        _chat(tmp_path)
        with host_data_granted(held={_PICTURES}):
            _back_up(backup.CALLER_OWNER)
            baseline = backup.last_runs(ACCOUNT)[backup.KIND_SESSIONS]
            monkeypatch.setattr(backup, "_unchanged_baseline", lambda *a, **k: baseline)
            assert _night()["uploaded"] is False
        assert pushed.await_count == 1

    def test_allowed_and_withdrawn_again_is_told_again(self, tmp_path, pushed):
        _chat(tmp_path)
        with host_data_granted(held={_PICTURES}):
            _night()
        assert "pictures_held" not in _night()
        assert backup.nightly_skip(_SLOT) is None
        with host_data_granted(held={_PICTURES}):
            _night()
        assert pushed.await_count == 2

    def test_a_backup_started_by_hand_tells_nothing_but_ends_the_wait(self, tmp_path, pushed):
        _chat(tmp_path)
        with host_data_granted(held={_PICTURES}):
            assert _back_up(backup.CALLER_OWNER)["pictures_held"] is True
            _wake()
            pushed.assert_not_awaited()
            _night()
        _back_up(backup.CALLER_OWNER)
        assert backup.nightly_skip(_SLOT) is None
        assert pushed.await_count == 1


@pinned
class TestOnlyWhenAChatHasAPicture:
    @pytest.mark.parametrize("mode", ["incognito", "temporary"])
    def test_a_private_chats_picture_does_not_count(self, tmp_path, pushed, mode):
        # The permission would not send this picture either.
        _chat(tmp_path, mode=mode)
        with host_data_granted(held={_PICTURES}):
            assert _night()["left_out"] == 1
        pushed.assert_not_awaited()

    def test_another_entry_left_out_is_not_a_picture(self, tmp_path, pushed):
        # The gateway counts it in the same number, and the page's line reads that number.
        _chat(tmp_path, picture=False)
        crew = tmp_path / SESSIONS_DIR_NAME
        (crew / "other.jsonl").write_text(
            '{"_type": "metadata"}\n{"content": "see /x/gone.attachments/a.png"}\n',
            encoding="utf-8",
        )
        (crew / "blob.bin").write_bytes(b"\xff\xfe\x00")
        with host_data_granted(held={_PICTURES}):
            assert _night()["left_out"] == 1
        pushed.assert_not_awaited()

    def test_no_picture_at_all(self, tmp_path, pushed):
        _chat(tmp_path, picture=False)
        with host_data_granted(held={_PICTURES}):
            assert _night()["left_out"] == 0
        pushed.assert_not_awaited()


@pinned
class TestTheBackupIsNeverAffected:
    @pytest.mark.parametrize("failure", [False, RuntimeError("no gateway")])
    def test_a_note_that_did_not_get_through_is_tried_again(self, tmp_path, pushed, failure):
        _chat(tmp_path)
        pushed.side_effect = [failure, True]
        with host_data_granted(held={_PICTURES}):
            assert _night()["uploaded"] is True
            _wake()
        assert pushed.await_count == 2

    @pytest.mark.parametrize("fault", [OSError("disk full"), ValueError("bad document")])
    def test_a_record_that_cannot_be_written_leaves_the_run_as_it_is(
        self, tmp_path, pushed, fault
    ):
        _chat(tmp_path)
        with (
            host_data_granted(held={_PICTURES}),
            mock.patch.object(backup, "record_nightly_skip", side_effect=fault),
        ):
            assert _night()["uploaded"] is True
        assert backup.last_runs(ACCOUNT)[backup.KIND_SESSIONS]["uploaded"] is True
        pushed.assert_not_awaited()

    def test_an_archive_that_cannot_be_read_names_no_picture(self, tmp_path):
        torn = tmp_path / "torn.tar.gz"
        torn.write_bytes(b"\x1f\x8b\x08\x00torn")
        with torn.open("rb") as handle:
            assert backup._chats_name_pictures(handle.fileno()) is False


def test_the_command_the_page_names_takes_the_data_of_the_apps():
    # The Memory & workspace row says so (``backup_app_data``).
    default = snapshot_components.resolve_components(None, snapshot_components.Purpose.BACKUP)
    assert snapshot_components.APP_DATA in default
