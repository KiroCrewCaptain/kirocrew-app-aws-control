"""The chat pictures the sessions backup carries through the gateway's export.

The run asks ``ctx.host_exports.sessions`` for the pictures on every run
(``attachments=True``, ``hostData`` ``export.sessions.attachments``, App Kit level 67).
The gateway carries a session's pictures folder (``crew/<stem>.attachments/``) only for a
chat whose transcript went and whose header lets it travel: a raster image byte for byte,
a picture that reads as text redacted, anything else left out and counted. While the
owner has not approved the entry, the gateway refuses that call, and the run asks once
more with only ``attachments`` turned off, so a run asks at most twice and goes on with
the pictures counted in ``left_out``. Any other refusal, and a refusal of that second
call, fails the run as before.

The gateway is the pinned Kiro Crew's own ``HostExportsSDK`` (``harness.HostExports``);
only the grant it reads is answered by the harness (``harness.host_data_granted``). The
pictures are built here, and the one credential is a synthetic token.
"""

from __future__ import annotations

import gzip
import json
import logging
import tarfile
from pathlib import Path
from typing import Any, NamedTuple
from unittest import mock

import pytest
from aws_control_backup_helpers import ACCOUNT
from harness import SESSIONS_DIR_NAME, exports_left, host_data_granted, session_trees

from kiro_crew.apps import host_data_grants
from kiro_crew.testing.synthetic_credentials import github_classic
from backend import backup

pytestmark = pytest.mark.skipif(
    not backup._CAN_PIN_TRAVERSAL,
    reason="the sessions backup refuses where the walk cannot be pinned to descriptors",
)

#: The pictures' own entry: an update that adds it holds it until the owner approves.
_PICTURES = host_data_grants.EXPORT_SESSIONS_ATTACHMENTS

#: The operation every row of the gateway's sessions export carries.
_OPERATION = "host_export_sessions"

#: A credential the gateway's redactor masks: a GitHub classic token with a valid checksum.
_TOKEN = github_classic(seed=211)

#: The persistent chat every case keeps its pictures beside.
_STEM = "dashboard_one"
_FOLDER = f"crew/{_STEM}.attachments"

#: One picture of each raster format the gateway carries as it is. Each holds a NUL and
#: a 0xFF byte, so none of them reads as UTF-8 text.
_RASTERS = {
    "one.png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\x00\x01",
    "two.jpg": b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\xff\x01",
    "three.gif": b"GIF89a\x01\x00\x01\x00\x80\xff\x00\x01",
    "four.webp": b"RIFF\x1a\x00\x00\x00WEBPVP8 \xff\x00\x01",
    "five.bmp": b"BM\x3a\x00\x00\x00\x00\x00\xff\x00\x01",
}

#: The warning's words for pictures that wait for the owner's approval.
_HELD_WORDS = "the chat pictures among them wait for the owner's approval"


class _Pushed(NamedTuple):
    """What one run handed the push: the compressed archive and each member's bytes."""

    archive: bytes
    members: dict[str, bytes]


def _chat(data_home: Path, stem: str = _STEM, mode: str = "persistent") -> Path:
    """A chat transcript whose header records *mode*, and its empty pictures folder."""
    crew = data_home / SESSIONS_DIR_NAME
    crew.mkdir(parents=True, exist_ok=True)
    lines = [{"_type": "metadata", "memory_mode": mode}, {"role": "user", "content": "hello"}]
    (crew / f"{stem}.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    folder = crew / f"{stem}.attachments"
    folder.mkdir()
    return folder


def _back_up(monkeypatch, data_home: Path, pushed: list[_Pushed]) -> dict[str, Any]:
    """One owner sessions backup of ``<data_home>/sessions`` alone; its run record.

    The upload is recorded instead of sent: each push appends to *pushed*, so a caller
    whose run raises still sees that nothing left.
    """
    session_trees(monkeypatch, data_home, data_home / "no-kiro-cli-sessions")
    monkeypatch.setattr(backup, "_state_path", lambda: data_home / "backup.json")

    def fake_put(profile, region, bucket, section, key, local_path, **_kwargs):
        if key.endswith(backup.LABEL_OBJECT_NAME):
            return
        members: dict[str, bytes] = {}
        with tarfile.open(local_path) as tar:
            for member in tar.getmembers():
                body = tar.extractfile(member) if member.isfile() else None
                members[member.name] = body.read() if body is not None else b""
        pushed.append(_Pushed(Path(local_path).read_bytes(), members))

    with (
        mock.patch.object(backup, "_authorize_upload"),
        mock.patch.object(backup.storage, "put_file", side_effect=fake_put),
    ):
        return backup.run_sessions_backup(
            ACCOUNT, "p", "us-west-2", "bkt", caller=backup.CALLER_OWNER
        )


def _calls(monkeypatch, bound_ctx) -> list[dict[str, bool]]:
    """The flags of each sessions call the run makes on the gateway, in order."""
    seam = bound_ctx.host_exports
    real = seam.sessions
    calls: list[dict[str, bool]] = []

    def recorded(**flags: bool) -> dict[str, Any]:
        calls.append(dict(flags))
        return real(**flags)

    monkeypatch.setattr(seam, "sessions", recorded)
    return calls


def _rows(monkeypatch) -> list[tuple[str, str, str]]:
    """Each Security Event Log row of the sessions export: ``(outcome, resources, error)``.

    Recorded on the way to the gateway's own audit, which still writes each row.
    """
    real = host_data_grants.audit
    rows: list[tuple[str, str, str]] = []

    def recorded(app_name, operation, outcome, *, resources="", error=""):
        if operation == _OPERATION:
            rows.append((outcome, resources, error))
        real(app_name, operation, outcome, resources=resources, error=error)

    monkeypatch.setattr(host_data_grants, "audit", recorded)
    return rows


def _pictures(members: dict[str, bytes]) -> dict[str, bytes]:
    """The members of the archive under the persistent chat's pictures folder, by name."""
    prefix = f"{_FOLDER}/"
    return {name[len(prefix) :]: body for name, body in members.items() if name.startswith(prefix)}


def _flags(attachments: bool) -> dict[str, bool]:
    """A sessions call's flags on an owner run without Layer B."""
    return {"cli": False, "conversations": False, "attachments": attachments}


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "leaves out" in r.getMessage()]


class TestApprovedPicturesTravel:
    def test_each_raster_format_goes_byte_for_byte_on_one_call(
        self, tmp_path, monkeypatch, bound_ctx, caplog
    ):
        folder = _chat(tmp_path)
        for name, body in _RASTERS.items():
            (folder / name).write_bytes(body)
        calls = _calls(monkeypatch, bound_ctx)
        pushed: list[_Pushed] = []

        with caplog.at_level(logging.WARNING):
            record = _back_up(monkeypatch, tmp_path, pushed)

        assert calls == [_flags(True)]
        assert _pictures(pushed[0].members) == _RASTERS
        assert record["left_out"] == 0
        assert record["uploaded"] is True
        assert _warnings(caplog) == []

    def test_a_picture_that_reads_as_text_arrives_redacted(self, tmp_path, monkeypatch):
        folder = _chat(tmp_path)
        svg = f'<svg xmlns="http://www.w3.org/2000/svg"><text>{_TOKEN}</text></svg>'
        (folder / "drawing.svg").write_text(svg, encoding="utf-8")
        pushed: list[_Pushed] = []

        record = _back_up(monkeypatch, tmp_path, pushed)

        carried = _pictures(pushed[0].members)
        assert set(carried) == {"drawing.svg"}
        assert carried["drawing.svg"].startswith(b"<svg")
        tar = gzip.decompress(pushed[0].archive)
        for spelling in ("utf-8", "utf-16-le", "utf-16-be"):
            assert _TOKEN.encode(spelling) not in tar, spelling
        assert record["left_out"] == 0

    def test_what_is_not_a_picture_is_left_out_and_counted(self, tmp_path, monkeypatch):
        folder = _chat(tmp_path)
        (folder / "kept.png").write_bytes(_RASTERS["one.png"])
        (folder / "wide.png").write_bytes("plain words".encode("utf-16-le"))
        (folder / "unknown.png").write_bytes(b"\xfe\xfd\xfc\xfb")
        (folder / "notes.txt").write_bytes(b"plain words")
        (folder / "nested").mkdir()
        (folder / "nested" / "deep.png").write_bytes(_RASTERS["one.png"])
        pushed: list[_Pushed] = []

        record = _back_up(monkeypatch, tmp_path, pushed)

        assert set(_pictures(pushed[0].members)) == {"kept.png"}
        assert record["left_out"] == 4
        assert "pictures_held" not in record, "approved, so the approval is not why"

    def test_an_incognito_or_temporary_chat_keeps_its_pictures(self, tmp_path, monkeypatch):
        (_chat(tmp_path) / "mine.png").write_bytes(_RASTERS["one.png"])
        for stem, mode in (("dashboard_two", "incognito"), ("dashboard_three", "temporary")):
            (_chat(tmp_path, stem, mode) / "private.png").write_bytes(_RASTERS["two.jpg"])
        pushed: list[_Pushed] = []

        record = _back_up(monkeypatch, tmp_path, pushed)

        carried = [name for name in pushed[0].members if ".attachments/" in name]
        assert carried == [f"{_FOLDER}/mine.png"]
        assert record["left_out"] == 2

    def test_a_restored_archive_holds_each_picture_as_it_was_stored(self, tmp_path, monkeypatch):
        folder = _chat(tmp_path)
        for name in ("one.png", "four.webp"):
            (folder / name).write_bytes(_RASTERS[name])
        pushed: list[_Pushed] = []
        record = _back_up(monkeypatch, tmp_path, pushed)

        def fake_get(profile, region, bucket, section, key, dest, *, account=None):
            Path(dest).write_bytes(pushed[0].archive)

        with mock.patch.object(backup.storage, "get_file", side_effect=fake_get):
            out = backup.restore_download("p", "us-west-2", "bkt", record["key"], account=ACCOUNT)

        assert out["origin"] == backup.ORIGIN_SELF
        with tarfile.open(out["path"]) as tar:
            for name in ("one.png", "four.webp"):
                body = tar.extractfile(f"{_FOLDER}/{name}")
                assert body is not None
                assert body.read() == (folder / name).read_bytes()


class TestHeldPicturesWaitForTheOwner:
    def test_the_codes_asked_again_are_the_gateways_own(self):
        # The backend imports nothing from Kiro Crew, so it spells the two codes itself.
        assert backup._PICTURES_HELD == {
            host_data_grants.NOT_DECLARED,
            host_data_grants.NOT_APPROVED,
        }

    def test_a_held_entry_costs_one_more_call_and_the_run_goes_on(
        self, tmp_path, monkeypatch, bound_ctx, caplog
    ):
        (_chat(tmp_path) / "one.png").write_bytes(_RASTERS["one.png"])
        calls = _calls(monkeypatch, bound_ctx)
        rows = _rows(monkeypatch)
        # Both runs upload, so the second is the same run as the first, not a skip.
        monkeypatch.setattr(backup, "_unchanged_baseline", lambda *a, **k: None)
        pushed: list[_Pushed] = []

        with host_data_granted(held={_PICTURES}), caplog.at_level(logging.WARNING):
            first = _back_up(monkeypatch, tmp_path, pushed)
            second = _back_up(monkeypatch, tmp_path, pushed)

        assert calls == [_flags(True), _flags(False)] * 2
        assert [row[0] for row in rows] == ["denied", "allowed"] * 2
        assert rows[0] == ("denied", f"entry={_PICTURES}", host_data_grants.NOT_APPROVED)
        assert rows[2] == rows[0]
        for record, run in zip((first, second), pushed):
            assert record["uploaded"] is True
            assert record["left_out"] == 1
            assert record["pictures_held"] is True, "the page says why they are missing"
            assert not [name for name in run.members if ".attachments/" in name]
        warned = _warnings(caplog)
        assert len(warned) == 2, "one warning per run"
        assert all(_HELD_WORDS in line and "leaves out 1 entries" in line for line in warned)
        assert exports_left() == []

    def test_an_approval_reaches_the_next_run_without_a_restart(
        self, tmp_path, monkeypatch, bound_ctx, caplog
    ):
        (_chat(tmp_path) / "one.png").write_bytes(_RASTERS["one.png"])
        calls = _calls(monkeypatch, bound_ctx)
        pushed: list[_Pushed] = []

        with host_data_granted(held={_PICTURES}):
            held = _back_up(monkeypatch, tmp_path, pushed)
        # caplog keeps every record of the test, so drop the held run's warning.
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            approved = _back_up(monkeypatch, tmp_path, pushed)

        assert calls == [_flags(True), _flags(False), _flags(True)]
        # The pictures moved the tree, so the second run uploads rather than skipping.
        assert approved["uploaded"] is True
        assert approved["tree"] != held["tree"]
        assert _pictures(pushed[1].members) == {"one.png": _RASTERS["one.png"]}
        assert approved["left_out"] == 0
        assert "pictures_held" not in approved
        assert _warnings(caplog) == []

    def test_a_held_entry_with_no_picture_says_nothing(
        self, tmp_path, monkeypatch, bound_ctx, caplog
    ):
        _chat(tmp_path)
        calls = _calls(monkeypatch, bound_ctx)
        pushed: list[_Pushed] = []

        with host_data_granted(held={_PICTURES}), caplog.at_level(logging.WARNING):
            record = _back_up(monkeypatch, tmp_path, pushed)

        assert calls == [_flags(True), _flags(False)]
        assert record["left_out"] == 0
        assert _warnings(caplog) == []


class TestOtherRefusalsKeepTheirMeaning:
    @pytest.mark.parametrize(
        ("code", "asked", "said"),
        [
            (host_data_grants.NOT_APPROVED, 2, "wait for your approval on the app's page"),
            (host_data_grants.NOT_DECLARED, 2, "wait for your approval on the app's page"),
            (host_data_grants.NOT_ENABLED, 1, r"refused the sessions export \(not_enabled\)"),
        ],
    )
    def test_a_refused_sessions_entry_fails_the_run_with_nothing_sent(
        self, tmp_path, monkeypatch, bound_ctx, code, asked, said
    ):
        # The gateway's refusal names no entry, so a code that could be the pictures'
        # is asked once more; that second refusal fails the run as any refusal does.
        (_chat(tmp_path) / "one.png").write_bytes(_RASTERS["one.png"])
        calls = _calls(monkeypatch, bound_ctx)
        rows = _rows(monkeypatch)
        pushed: list[_Pushed] = []

        with (
            host_data_granted(refusal=code),
            pytest.raises(RuntimeError, match=said),
        ):
            _back_up(monkeypatch, tmp_path, pushed)

        assert calls == [_flags(True), _flags(False)][:asked]
        assert rows == [("denied", "", code)] * asked
        assert pushed == []
        assert exports_left() == []

    @pytest.mark.parametrize("code", ["unsupported_platform", "build_failed"])
    def test_a_refusal_of_the_build_is_not_asked_again(
        self, tmp_path, monkeypatch, bound_ctx, code
    ):
        (_chat(tmp_path) / "one.png").write_bytes(_RASTERS["one.png"])
        calls: list[dict[str, bool]] = []

        def refused(**flags: bool) -> dict[str, Any]:
            calls.append(dict(flags))
            raise host_data_grants.HostDataRefused(code)

        monkeypatch.setattr(bound_ctx.host_exports, "sessions", refused)
        pushed: list[_Pushed] = []

        with pytest.raises(RuntimeError, match=rf"refused the sessions export \({code}\)"):
            _back_up(monkeypatch, tmp_path, pushed)

        assert calls == [_flags(True)]
        assert pushed == []

    def test_nothing_to_archive_still_reads_as_it_did(self, tmp_path, monkeypatch, bound_ctx):
        (tmp_path / SESSIONS_DIR_NAME).mkdir()
        calls = _calls(monkeypatch, bound_ctx)
        pushed: list[_Pushed] = []

        with pytest.raises(RuntimeError, match="no session files to archive"):
            _back_up(monkeypatch, tmp_path, pushed)

        assert calls == [_flags(True)]
        assert pushed == []
