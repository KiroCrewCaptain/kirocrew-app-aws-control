"""The snapshot backup uploads the gateway's redacted export, and nothing when there is none.

``run_snapshot_backup`` asks ``ctx.host_exports.snapshot`` (App Kit level 41) for the
data-home snapshot: the gateway builds it, redacts it every time and writes the
redacted archive into this app's ``exports`` folder. The run copies it to where the
gateway's AWS CLI reads an upload body, proves the copy is the file the gateway
answered for (its size and SHA-256), and uploads that; the export is removed either
way. A context without the seam, a refusal, or a copy that is not the export fails the
run with nothing authorized or sent.

The gateway here is the pinned Kiro Crew's own ``HostExportsSDK``
(``harness.HostExports``). Most tests replace the snapshot engine it runs
(``harness.gateway_snapshot``); one runs the real engine and the real redaction.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

import pytest
from harness import exports_left, gateway_snapshot, host_data_granted

from kiro_crew import pinned_fs, platform_compat
from kiro_crew.testing.synthetic_credentials import github_classic
from backend import _host, backup, storage

ACCOUNT = "111122223333"
SECRET = github_classic(seed=11)
#: The bundle root the stand-in engine writes, named as the real engine names one.
ROOT = "kirocrew-snapshot-20260101T000000Z"
#: An export name in the shape the gateway makes one.
EXPORT_NAME = "snapshot-20260101T000000Z-0123abcd.tar.gz"
#: The bytes a same-UID writer plants over the staged copy.
PLANTED = b"PLANTED-BYTES-THE-GATEWAY-NEVER-EXPORTED"


def _tar(path: Path, members: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return path


def _members(body: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
        members = {}
        for member in tar.getmembers():
            extracted = tar.extractfile(member) if member.isfile() else None
            if extracted is not None:
                members[member.name] = extracted.read()
        return members


def _engine(body: bytes) -> Callable[[list[str]], int]:
    """A snapshot engine that writes one bundle holding *body*."""

    def build(argv: list[str]) -> int:
        _tar(Path(argv[0]) / f"{ROOT}.tar.gz", {f"{ROOT}/config.json": body})
        return 0

    return build


class _Gateway:
    """The gateway's checked AWS call, recording each upload body as it would read it."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []

    def __call__(
        self, args: list[str], profile: str, *, action: str, timeout: int = 30, **kwargs: Any
    ) -> str:
        if "put-object" in args:
            body = Path(args[args.index("--body") + 1])
            assert body.parent == Path(kwargs["staging"].path), "the body is not in staging"
            self.bodies.append(body.read_bytes())
        return "{}"


class _OneExport:
    """``ctx.host_exports`` that writes *body* into ``exports`` and answers over it.

    *answer* overrides fields of the answer the gateway would give; *plant* replaces
    the write (a link or a FIFO at the export's name).
    """

    def __init__(
        self,
        data_dir: Path,
        body: bytes,
        *,
        plant: Callable[[Path], None] | None = None,
        **answer: Any,
    ) -> None:
        self.data_dir = data_dir
        self.body = body
        self.plant = plant
        self.answer = answer

    def snapshot(self) -> Any:
        exports = self.data_dir / "exports"
        exports.mkdir(parents=True, exist_ok=True)
        target = exports / EXPORT_NAME
        if self.plant is not None:
            self.plant(target)
        else:
            target.write_bytes(self.body)
        answer: dict[str, Any] = {
            "name": EXPORT_NAME,
            "path": str(target),
            "size": len(self.body),
            "sha256": hashlib.sha256(self.body).hexdigest(),
        }
        answer.update(self.answer)
        return answer


@pytest.fixture
def run(tmp_path, monkeypatch):
    """``run_snapshot_backup`` with the drive answered locally and the upload recorded."""
    monkeypatch.setattr(backup, "_state_path", lambda: tmp_path / "backup.json")
    monkeypatch.setattr(backup.storage, "list_object_versions", lambda *a, **k: [])
    gateway = _Gateway()
    authorize = mock.Mock()
    monkeypatch.setattr(storage, "_checked", gateway)
    monkeypatch.setattr(backup, "_authorize_upload", authorize)
    monkeypatch.setattr(backup, "_publish_label", lambda *a, **k: None)
    monkeypatch.setattr(backup, "_prune_remote_archives", lambda *a, **k: None)

    def _call() -> dict[str, Any]:
        return backup.run_snapshot_backup(
            ACCOUNT, "p", "us-west-2", "bkt", caller=backup.CALLER_OWNER
        )

    return SimpleNamespace(call=_call, gateway=gateway, authorize=authorize)


def _nothing_sent(run: SimpleNamespace) -> None:
    run.authorize.assert_not_called()
    assert run.gateway.bodies == [], "nothing may be uploaded"


class TestTheUploadIsTheGatewaysExport:
    def test_the_uploaded_bytes_are_the_redacted_copy_not_the_bundle(self, run):
        copies: list[bytes] = []

        def redact(bundle: Path, work: Path) -> Path:
            copy = _tar(work / "copy.tar.gz", {f"{ROOT}/config.json": b'{"token": "masked"}'})
            copies.append(copy.read_bytes())
            return copy

        with gateway_snapshot(_engine(f'{{"token": "{SECRET}"}}'.encode()), redact) as seen:
            record = run.call()

        assert len(seen["built"]) == 1 and seen["for_app"] == [True]
        assert run.gateway.bodies == copies, "the upload is the gateway's redacted copy"
        assert all(SECRET.encode() not in body for body in _members(copies[0]).values())
        assert record["bytes"] == len(copies[0])
        assert exports_left() == [], "the export does not outlive the run"

    @pytest.mark.skipif(
        not pinned_fs.supports_pinned_tree_walk(),
        reason="the gateway refuses the snapshot export where it cannot stage through "
        "descriptors; the refusal is pinned below",
    )
    def test_a_real_snapshot_leaves_with_its_credential_masked(
        self, run, bound_ctx, tmp_path, monkeypatch
    ):
        # The real engine and the gateway's real redaction, over a home holding one
        # credential: the bytes that reach AWS are the ones the gateway answered for, and
        # the credential is not in them.
        home = tmp_path / "home"
        (home / "workspace").mkdir(parents=True)
        (home / "workspace" / "note.md").write_text(f"token={SECRET}\n", encoding="utf-8")
        monkeypatch.setenv("KIROCREW_HOME", str(home))
        answers: list[dict[str, Any]] = []
        seam = bound_ctx.host_exports
        real = seam.snapshot

        def recorded() -> dict[str, Any]:
            answers.append(real())
            return answers[-1]

        monkeypatch.setattr(seam, "snapshot", recorded)
        run.call()

        (body,) = run.gateway.bodies
        assert hashlib.sha256(body).hexdigest() == answers[0]["sha256"]
        members = _members(body)
        assert any(name.endswith("/workspace/note.md") for name in members), sorted(members)
        assert all(SECRET.encode() not in content for content in members.values())
        assert exports_left() == []

    def test_the_export_is_removed_when_the_run_fails_after_it(self, run):
        run.authorize.side_effect = RuntimeError("S3 consent no longer holds")
        with gateway_snapshot(_engine(b"{}")):
            with pytest.raises(RuntimeError, match="consent no longer holds"):
                run.call()
        assert run.gateway.bodies == []
        assert exports_left() == []


def _archive(tmp_path: Path) -> bytes:
    return _tar(tmp_path / "one.tar.gz", {f"{ROOT}/config.json": b"{}"}).read_bytes()


class TestTheRunNamesTheFilesTheGatewayLeftOut:
    def _answers(self, run, bound_ctx, monkeypatch, body: bytes, **answer: Any) -> dict[str, Any]:
        monkeypatch.setattr(
            bound_ctx, "host_exports", _OneExport(bound_ctx.data_dir, body, **answer)
        )
        return run.call()

    def test_the_record_holds_the_number_and_the_names(self, run, bound_ctx, monkeypatch, tmp_path):
        names = [
            "workspace/cat.png",
            "uploads/a b.pdf",
            "bad\nname",
            7,
            "",
            "x" * 513,
            "caf\u00e9.png",
        ]
        record = self._answers(
            run, bound_ctx, monkeypatch, _archive(tmp_path), leftOut=9, leftOutNames=names
        )
        kept = ["workspace/cat.png", "uploads/a b.pdf", "caf\u00e9.png"]
        assert record["files_left_out"] == {"count": 9, "names": kept}
        assert backup.last_runs(ACCOUNT)[backup.KIND_SNAPSHOT]["files_left_out"]["count"] == 9
        # The retention sweep reads the sessions' count, and a snapshot adds none to it.
        assert "left_out" not in record and backup.uploaded_left_out(ACCOUNT) == {}

    @pytest.mark.parametrize("answer", [{}, {"leftOut": 0}, {"leftOut": True}, {"leftOut": "3"}])
    def test_nothing_left_out_adds_nothing(self, run, bound_ctx, monkeypatch, tmp_path, answer):
        record = self._answers(run, bound_ctx, monkeypatch, _archive(tmp_path), **answer)
        assert "files_left_out" not in record

    def test_a_new_file_that_is_left_out_makes_a_new_backup(
        self, run, bound_ctx, monkeypatch, tmp_path
    ):
        # The archive's files are the same; only the list in its manifest is another one,
        # and a restore keeps the live files on that list.
        monkeypatch.setattr(backup, "_unchanged_baseline", _same_tree)
        body = _archive(tmp_path)
        first = {"leftOut": 1, "leftOutNames": ["workspace/a.png"]}
        second = {"leftOut": 2, "leftOutNames": ["workspace/a.png", "workspace/b.png"]}
        assert self._answers(run, bound_ctx, monkeypatch, body, **first)["uploaded"] is True
        skipped = self._answers(run, bound_ctx, monkeypatch, body, **first)
        assert skipped["uploaded"] is False and skipped["files_left_out"]["count"] == 1
        again = self._answers(run, bound_ctx, monkeypatch, body, **second)
        assert again["uploaded"] is True and again["files_left_out"]["count"] == 2


def _same_tree(account: str, kind: str, tree: str, *_a: Any, **_k: Any) -> Any:
    """The baseline check without its call to the drive."""
    prior = backup.last_runs(account).get(kind)
    return prior if prior and prior["tree"] == tree else None


class TestARefusalSendsNothing:
    def test_a_context_without_the_seam_refuses_the_run(self, run, bound_ctx, monkeypatch):
        monkeypatch.setattr(bound_ctx, "host_exports", None)
        with pytest.raises(_host.HostUnavailable, match="host_exports"):
            run.call()
        _nothing_sent(run)

    @pytest.mark.parametrize(
        ("reason", "said"),
        [
            ("not_declared", "wait for your approval on the app's page"),
            ("not_approved", "wait for your approval on the app's page"),
            ("not_enabled", r"snapshot export \(not_enabled\)"),
        ],
    )
    def test_a_grant_the_gateway_refuses_fails_the_run_saying_why(self, run, reason, said):
        with gateway_snapshot(_engine(b"{}")) as seen, host_data_granted(reason):
            with pytest.raises(RuntimeError, match=said) as raised:
                run.call()
        assert isinstance(raised.value.__cause__, PermissionError)
        assert seen["built"] == [], "a refused export builds nothing"
        _nothing_sent(run)
        assert exports_left() == []

    @pytest.mark.parametrize(("reason", "waits"), [("not_approved", True), ("not_enabled", False)])
    def test_a_scheduled_run_records_whether_a_permission_waits(
        self, run, monkeypatch, reason, waits
    ):
        """Through the job runner, so the refusal is read off the error the run ends with."""
        monkeypatch.setattr(storage, "find_drive", lambda *a, **k: "bkt")
        monkeypatch.setattr(backup, "other_install_ids", lambda *a, **k: [])
        backup.set_nightly(ACCOUNT, True)
        claimed = SimpleNamespace(dedupe_key=ACCOUNT)
        runner = backup.make_job_runner(
            SimpleNamespace(get=lambda _id: claimed), backup.KIND_SNAPSHOT
        )
        params = {
            backup.JOB_PARAM_CALLER: backup.CALLER_SCHEDULED,
            backup.JOB_PARAM_PROFILE: "p",
            backup.JOB_PARAM_REGION: "us-west-2",
        }
        with gateway_snapshot(_engine(b"{}")), host_data_granted(reason):
            with pytest.raises(RuntimeError):
                runner(SimpleNamespace(run_id="r", params=params))
        assert backup.nightly_failures(ACCOUNT)[backup.KIND_SNAPSHOT]["consecutive"] == 1
        assert backup.nightly_waits_for_approval(ACCOUNT) is waits

    def test_a_redaction_that_cannot_complete_sends_nothing_and_says_what_stopped_it(self, run):
        from kiro_crew import snapshot as engine

        def cannot(bundle: Path, work: Path) -> Path:
            raise engine.RedactionFailed(f"1 file(s) are not text: {SECRET}")

        with gateway_snapshot(_engine(f"token={SECRET}".encode()), cannot):
            with pytest.raises(
                RuntimeError, match=r"snapshot export \(redaction_failed\)"
            ) as raised:
                run.call()
        # The gateway names the files and masks its own text.
        assert "1 file(s) are not text" in str(raised.value)
        assert SECRET not in str(raised.value)
        _nothing_sent(run)
        assert exports_left() == []

    @pytest.mark.parametrize(
        "reason",
        [None, 7, "Not A Code", f"leak {SECRET}", "x" * 65],
        ids=["none", "not-text", "not-a-code", "carries-a-credential", "too-long"],
    )
    def test_a_refusal_without_a_code_is_named_refused(self, run, bound_ctx, monkeypatch, reason):
        refusal = PermissionError(f"refused: {SECRET}")
        if reason is not None:
            refusal.reason = reason  # type: ignore[attr-defined]

        def snapshot() -> Any:
            raise refusal

        monkeypatch.setattr(bound_ctx, "host_exports", SimpleNamespace(snapshot=snapshot))
        with pytest.raises(RuntimeError, match=r"snapshot export \(refused\)") as raised:
            run.call()
        assert SECRET not in str(raised.value)
        _nothing_sent(run)


class TestTheStagedCopyIsTheExport:
    @pytest.mark.parametrize(
        "answer",
        [
            {"sha256": hashlib.sha256(PLANTED).hexdigest()},
            {"size": len(b"redacted") + 1},
        ],
        ids=["digest", "size"],
    )
    def test_a_copy_unlike_the_gateways_answer_is_not_sent(
        self, run, bound_ctx, monkeypatch, answer
    ):
        seam = _OneExport(bound_ctx.data_dir, b"redacted", **answer)
        monkeypatch.setattr(bound_ctx, "host_exports", seam)
        with pytest.raises(ValueError, match="not the export the gateway wrote"):
            run.call()
        _nothing_sent(run)
        assert exports_left() == []

    def test_a_staged_copy_swapped_before_it_is_pinned_is_not_sent(
        self, run, bound_ctx, monkeypatch
    ):
        # The narrowest window: after the copy is written and before the one descriptor
        # every later step reads is opened. A same-UID writer replacing the staged file
        # there is caught by the size and digest the gateway answered.
        real_open = backup._open_pinned_archive_fd

        def swapping(staging: Path, dir_fd: int, name: str) -> int:
            staged = Path(staging) / name
            staged.unlink()
            staged.write_bytes(PLANTED)
            return real_open(staging, dir_fd, name)

        monkeypatch.setattr(backup, "_open_pinned_archive_fd", swapping)
        with gateway_snapshot(_engine(b"{}")):
            with pytest.raises(ValueError, match="not the export the gateway wrote"):
                run.call()
        _nothing_sent(run)
        assert exports_left() == []

    @pytest.mark.parametrize(
        "answer",
        [
            {"name": "../backup.json"},
            {"name": "sessions-20260101T000000Z-0123abcd.tar.gz"},
            {"name": "snapshot-latest.tar.gz"},
            {"name": None},
            {"size": True},
            {"size": -1},
            {"size": "8"},
            {"sha256": "abc"},
            {"sha256": None},
        ],
        ids=lambda answer: "-".join(f"{k}={v}" for k, v in answer.items()),
    )
    def test_an_answer_that_names_no_snapshot_export_is_refused(
        self, run, bound_ctx, monkeypatch, answer
    ):
        seam = _OneExport(bound_ctx.data_dir, b"redacted", **answer)
        monkeypatch.setattr(bound_ctx, "host_exports", seam)
        with pytest.raises(ValueError, match="the gateway's (answer|export answer)"):
            run.call()
        _nothing_sent(run)

    @pytest.mark.parametrize(
        "answer",
        [
            {"size": True},
            {"size": -1},
            {"size": "8"},
            {"sha256": "abc"},
            {"sha256": None},
        ],
        ids=lambda answer: "-".join(f"{k}={v}" for k, v in answer.items()),
    )
    def test_a_malformed_answer_still_has_the_export_it_names_removed(
        self, run, bound_ctx, monkeypatch, answer
    ):
        # The answer names this run's export, so the file the gateway wrote is ours to
        # remove even though the rest of the answer is refused.
        seam = _OneExport(bound_ctx.data_dir, b"redacted", **answer)
        monkeypatch.setattr(bound_ctx, "host_exports", seam)
        with pytest.raises(ValueError, match="the gateway's export answer"):
            run.call()
        _nothing_sent(run)
        assert exports_left() == []

    def test_a_name_the_gateway_does_not_make_removes_nothing(self, run, bound_ctx, monkeypatch):
        # Only a name the gateway makes for this kind is ever removed: a path outside the
        # exports folder is left alone, and so is the export the answer did not name.
        outside = Path(bound_ctx.data_dir) / "backup.json"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_bytes(b"{}")
        seam = _OneExport(bound_ctx.data_dir, b"redacted", name="../backup.json")
        monkeypatch.setattr(bound_ctx, "host_exports", seam)
        with pytest.raises(ValueError, match="names no snapshot export"):
            run.call()
        _nothing_sent(run)
        assert outside.read_bytes() == b"{}"
        assert exports_left() == [EXPORT_NAME]

    def test_a_link_at_the_exports_folder_is_refused_and_what_it_reaches_left_alone(
        self, run, bound_ctx, monkeypatch, tmp_path, caplog
    ):
        if not platform_compat.IS_POSIX:
            pytest.skip("the O_NOFOLLOW refusal is the POSIX arm")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        exports = Path(bound_ctx.data_dir) / "exports"
        exports.parent.mkdir(parents=True, exist_ok=True)
        if exports.is_dir() and not exports.is_symlink():
            exports.rmdir()
        exports.symlink_to(elsewhere, target_is_directory=True)
        seam = _OneExport(bound_ctx.data_dir, b"redacted")
        monkeypatch.setattr(bound_ctx, "host_exports", seam)
        with caplog.at_level(logging.WARNING):
            with pytest.raises(OSError):
                run.call()
        _nothing_sent(run)
        assert (elsewhere / EXPORT_NAME).read_bytes() == b"redacted"
        assert "was left in it" in caplog.text

    def test_an_answer_that_is_not_a_record_is_refused(self, run, bound_ctx, monkeypatch):
        monkeypatch.setattr(
            bound_ctx, "host_exports", SimpleNamespace(snapshot=lambda: [EXPORT_NAME])
        )
        with pytest.raises(ValueError, match="is not a record"):
            run.call()
        _nothing_sent(run)

    def test_a_link_at_the_export_name_is_refused_and_its_target_left_alone(
        self, run, bound_ctx, monkeypatch, tmp_path
    ):
        if not platform_compat.IS_POSIX:
            pytest.skip("the O_NOFOLLOW refusal is the POSIX arm")
        secret = tmp_path / "secret"
        secret.write_bytes(SECRET.encode())
        seam = _OneExport(
            bound_ctx.data_dir, SECRET.encode(), plant=lambda at: at.symlink_to(secret)
        )
        monkeypatch.setattr(bound_ctx, "host_exports", seam)
        with pytest.raises(OSError):
            run.call()
        _nothing_sent(run)
        assert secret.read_bytes() == SECRET.encode(), "the link's target is not touched"
        assert exports_left() == []

    def test_a_fifo_at_the_export_name_is_refused_without_blocking(
        self, run, bound_ctx, monkeypatch
    ):
        if not hasattr(os, "mkfifo"):
            pytest.skip("this platform makes no FIFO")
        seam = _OneExport(bound_ctx.data_dir, b"", plant=lambda at: os.mkfifo(at))
        monkeypatch.setattr(bound_ctx, "host_exports", seam)
        with pytest.raises(ValueError, match="not a regular file"):
            run.call()
        _nothing_sent(run)
        assert exports_left() == []
