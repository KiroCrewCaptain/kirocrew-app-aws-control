"""What the gateway's sessions export leaves out is counted, said and recorded.

The gateway's walk leaves out what it cannot carry: a link, a hard link, a FIFO, a
file over its size limit, a file that is neither text nor an image, the pictures of a
chat whose header does not let them travel, a name its redactor would change, a folder
it could not read (what it carries of the chat pictures is pinned in
``test_aws_control_backup_pictures.py``). Its answer counts them (``leftOut``), and the
run records that count on its run record (``left_out``) and on the archive's own entry
for the retention sweep, and says it in a warning. An answer
whose count is not a non-negative integer, or whose conversation outcome is not one the
gateway codes, fails the run with nothing sent.

The gateway is the pinned Kiro Crew's own ``HostExportsSDK`` (``harness.HostExports``).
Where the gateway's pinned walk cannot run (Windows), a by-name stand-in replaces the
walk so the run's own handling of the answer is checked there too.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

import pytest
from aws_control_backup_helpers import ACCOUNT, back_up_sessions_folder
from harness import SESSIONS_DIR_NAME, exports_left

from backend import backup

#: A chat image's first bytes. The transcript beside it (:func:`_transcript`) has no
#: header that lets a chat's pictures travel, so the gateway's walk leaves it out even
#: though the pictures are asked for and approved.
_IMAGE = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


@pytest.fixture(autouse=True)
def _a_walk_on_every_platform(monkeypatch):
    """The gateway's pinned walk where it runs, and a by-name stand-in where it cannot."""
    if backup._CAN_PIN_TRAVERSAL:
        return
    from kiro_crew import pinned_fs
    from kiro_crew.apps import host_exports_sdk

    def by_name(tar, root, prefix, counts, *, chat: bool = False, attachments: bool = False):
        # No test this stand-in runs for plants a pictures folder, so *chat* and
        # *attachments* change nothing the real walk would archive here.
        if not root.is_dir():
            return
        for entry in sorted(root.rglob("*")):
            if entry.is_file():
                tar.add(str(entry), arcname=f"{prefix}/{entry.relative_to(root).as_posix()}")
                counts.files += 1

    monkeypatch.setattr(backup, "_CAN_PIN_TRAVERSAL", True)
    monkeypatch.setattr(pinned_fs, "supports_pinned_tree_walk", lambda: True)
    monkeypatch.setattr(host_exports_sdk, "_add_tree", by_name)


def _transcript(data_home: Path) -> Path:
    crew = data_home / SESSIONS_DIR_NAME
    crew.mkdir(parents=True)
    (crew / "t.jsonl").write_bytes(b"transcript\n")
    return crew


def _answered(monkeypatch, bound_ctx, change: Callable[[dict[str, Any]], None]) -> None:
    """The gateway's real sessions answer, with *change* applied before the run reads it."""
    seam = bound_ctx.host_exports
    real = seam.sessions

    def answered(**flags: bool) -> dict[str, Any]:
        answer = real(**flags)
        change(answer)
        return answer

    monkeypatch.setattr(seam, "sessions", answered)


class TestTheCountIsRecordedAndSaid:
    def test_a_left_out_count_is_recorded_and_logged(
        self, tmp_path, monkeypatch, bound_ctx, caplog
    ):
        _transcript(tmp_path)
        _answered(monkeypatch, bound_ctx, lambda answer: answer.update(leftOut=3))

        with caplog.at_level(logging.WARNING):
            record, members = back_up_sessions_folder(monkeypatch, tmp_path)

        assert record["left_out"] == 3
        assert backup.uploaded_left_out(ACCOUNT) == {record["key"]: 3}
        assert "leaves out 3 entries" in caplog.text
        assert sorted(members) == ["crew/t.jsonl"]

    def test_a_run_that_left_nothing_out_records_zero_and_says_nothing(
        self, tmp_path, monkeypatch, caplog
    ):
        _transcript(tmp_path)

        with caplog.at_level(logging.WARNING):
            record, _members = back_up_sessions_folder(monkeypatch, tmp_path)

        assert record["left_out"] == 0
        assert backup.uploaded_left_out(ACCOUNT) == {record["key"]: 0}
        assert "leaves out" not in caplog.text

    @pytest.mark.skipif(
        not backup._CAN_PIN_TRAVERSAL,
        reason="the gateway's own walk runs only where it can be pinned to descriptors",
    )
    def test_files_the_gateways_walk_cannot_carry_are_counted(self, tmp_path, monkeypatch, caplog):
        # The real walk, no answer rewritten: the two chat images belong to a transcript
        # whose first line is no chat header, so they may not travel, and the binary
        # file is neither text nor an image; all three are left out, and the count the
        # run records is the one the gateway's walk made.
        crew = _transcript(tmp_path)
        attachments = crew / "t.attachments"
        attachments.mkdir()
        (attachments / "one.png").write_bytes(_IMAGE)
        (attachments / "two.png").write_bytes(_IMAGE + b"\xff")
        (crew / "notes.bin").write_bytes(b"\xff\xfe\x00")

        with caplog.at_level(logging.WARNING):
            record, members = back_up_sessions_folder(monkeypatch, tmp_path)

        assert sorted(members) == ["crew/t.jsonl"]
        assert record["left_out"] == 3
        assert "leaves out 3 entries" in caplog.text


class TestAMalformedSessionsAnswerSendsNothing:
    @pytest.mark.parametrize(
        "change",
        [
            lambda answer: answer.pop("leftOut"),
            lambda answer: answer.update(leftOut=-1),
            lambda answer: answer.update(leftOut="3"),
            lambda answer: answer.update(leftOut=3.0),
            lambda answer: answer.update(leftOut=True),
            lambda answer: answer.update(leftOut=None),
        ],
        ids=["missing", "negative", "text", "float", "bool", "none"],
    )
    def test_a_count_that_is_not_a_count_fails_the_run(
        self, tmp_path, monkeypatch, bound_ctx, change
    ):
        _transcript(tmp_path)
        _answered(monkeypatch, bound_ctx, change)
        pushed: dict[str, bytes] = {}

        with pytest.raises(ValueError, match="carries no left-out count"):
            back_up_sessions_folder(monkeypatch, tmp_path, pushed)

        assert pushed == {}, "nothing may be uploaded"
        assert exports_left() == [], "the export does not outlive the run"
        assert backup.uploaded_left_out(ACCOUNT) == {}

    @pytest.mark.parametrize(
        "change",
        [
            lambda answer: answer.pop("conversationsSkipped"),
            lambda answer: answer.update(conversationsSkipped=5),
            lambda answer: answer.update(conversationsSkipped="Not A Code"),
            lambda answer: answer.update(conversationsSkipped="x" * 65),
        ],
        ids=["missing", "number", "not-a-code", "too-long"],
    )
    def test_a_conversation_outcome_that_is_not_a_code_fails_the_run(
        self, tmp_path, monkeypatch, bound_ctx, change
    ):
        _transcript(tmp_path)
        _answered(monkeypatch, bound_ctx, change)
        pushed: dict[str, bytes] = {}

        with pytest.raises(ValueError, match="carries no conversation outcome"):
            back_up_sessions_folder(monkeypatch, tmp_path, pushed)

        assert pushed == {}, "nothing may be uploaded"
        assert exports_left() == [], "the export does not outlive the run"
