"""The backup archive binds its checks to one descriptor, and its upload to that inode.

The archive is staged in the gateway's staging directory (``ctx.aws_cli.staging``),
which a same-UID process outside every sandbox can still write, so each step that
resolves the name could see a different file. ``_open_pinned_archive_fd`` opens it
once, and size and fingerprints read that descriptor, on every platform. The gateway
sends the body by NAME, so ``put_file`` checks the name still reaches that inode right
before the transfer (a swap there is refused with nothing sent) and right after it (a
swap racing the gateway's own open is caught, and the run records nothing).

These tests go through the real ``storage.put_file`` and stub the gateway's checked
call; a swap just before the CLI resolves the body is the race the second check
catches.
"""

from __future__ import annotations

import os
import stat
import tarfile
import tempfile
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from kiro_crew import platform_compat
from backend import backup, storage

ACCOUNT = "111122223333"

#: The bytes a same-UID attacker plants over the staged archive just before upload.
PLANTED = b"SECRET-CREDENTIAL-BYTES-THAT-WERE-NEVER-CHECKED"


class _NoPread:
    """A stand-in ``os`` whose ``pread`` is removed, to exercise the fallback.

    ``_read_at`` prefers ``os.pread`` where it exists and falls back to a
    save/seek/read/restore otherwise. Windows has no ``pread``, so the fallback
    is a real production path and gets its own coverage here.
    """

    def __init__(self) -> None:
        self._real = os

    def __getattr__(self, name: str) -> Any:
        if name == "pread":
            raise AttributeError("pread")
        return getattr(self._real, name)


def _read_whole(fd: int) -> bytes:
    """Every byte of *fd* from offset 0, without disturbing its position."""
    chunks: list[bytes] = []
    offset = 0
    while True:
        chunk = backup._read_at(fd, 1024 * 1024, offset)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        offset += len(chunk)


def _body_the_child_would_read(args: list[str], staging: Any = None) -> bytes:
    """The bytes the gateway resolves for ``--body``: the NAME, re-resolved.

    The gateway opens the name itself on POSIX and hands the CLI that descriptor; on
    Windows the CLI opens it. Either way the name is what it resolves, which is the
    whole exposure. When *staging* is given, the name sits inside it, the one place
    the gateway reads a body from.
    """
    body = args[args.index("--body") + 1]
    if staging is not None:
        assert Path(body).parent == Path(staging.path), f"{body} is not in the staging dir"
    return Path(body).read_bytes()


class _SwapOnUpload:
    """Stands in for the gateway's checked call, swapping the archive first.

    The swap lands in the narrowest window there is: after every local decision
    has been taken and immediately before the gateway resolves the body. The
    gateway reads the planted file, and the check after the transfer is what must
    catch it. With *swap* false it only records what the gateway would send.
    """

    def __init__(self, swap: bool = True) -> None:
        self.archive: Path | None = None
        self.uploaded: bytes = b""
        self.before_swap: bytes = b""
        self.swapped = False
        self.swap = swap

    def note_archive(self, local_path: str) -> None:
        self.archive = Path(local_path)
        try:
            self.before_swap = self.archive.read_bytes()
        except FileNotFoundError:
            self.before_swap = b""

    def __call__(
        self,
        args: list[str],
        profile: str,
        *,
        action: str,
        timeout: int = 30,
        **kwargs: Any,
    ) -> str:
        if "put-object" in args and self.archive is not None and self.swap and not self.swapped:
            self.swapped = True
            if self.archive.exists():
                if not self.before_swap:
                    self.before_swap = self.archive.read_bytes()
                # Unlink and re-create rather than truncate: this is the same-UID
                # replacement the module's own sandbox notes describe, and it leaves
                # any descriptor already open on the real inode pointing at it.
                self.archive.unlink()
                self.archive.write_bytes(PLANTED)
        if "put-object" in args:
            self.uploaded = _body_the_child_would_read(args, kwargs.get("staging"))
        return "{}"


@pytest.fixture
def _sessions_host(tmp_path, monkeypatch):
    """A populated host with both session halves and isolated module state.

    Built on every platform. Where the traversal cannot be pinned the run refuses,
    and ``_run_with_swap`` asserts that refusal rather than the host being skipped.
    """
    crew = tmp_path / "crew_home" / backup.SESSIONS_DIR_NAME
    crew.mkdir(parents=True)
    (crew / "t.jsonl").write_bytes(b"transcript\n")
    cli = tmp_path / "cli_sessions"
    cli.mkdir(parents=True)
    (cli / "replay.jsonl").write_bytes(b"{}\n")
    monkeypatch.setattr(backup, "data_home", lambda: tmp_path / "crew_home")
    monkeypatch.setattr(backup, "kiro_sessions_dir", lambda: cli)
    monkeypatch.setattr(backup, "sessions_layer_b_enabled", lambda account: True)
    monkeypatch.setattr(backup, "_state_path", lambda: tmp_path / "backup.json")
    # No prior archive, so the unchanged-check cannot short-circuit the upload.
    monkeypatch.setattr(backup.storage, "list_object_versions", lambda *a, **k: [])
    # The archive stages in the bound ``ctx.aws_cli``'s staging, under the test's own
    # data home. The design needs no sandbox mask to run -- the inode pin is the hold,
    # present on every platform -- so nothing here fakes a mask.
    return tmp_path


def _run_with_swap(
    monkeypatch, *, swap_at_gateway: bool = True, swap_before_put: bool = False
) -> _SwapOnUpload | None:
    """Run one sessions backup whose archive may be swapped around the upload.

    *swap_at_gateway* swaps it inside the gateway's call, just before the body is
    resolved; *swap_before_put* swaps it just before ``put_file`` is called. With
    either, the run must raise, and the error is on the returned stand-in's
    ``error``.

    Returns ``None`` where this platform cannot pin a directory traversal. That case
    is ASSERTED here rather than skipped: the run must refuse in its own words and
    upload nothing at all, which is a stronger outcome than the swap these tests
    describe, and a caller that gets ``None`` has already had it verified.
    """
    swap = _SwapOnUpload(swap=swap_at_gateway)
    swap.error = None  # type: ignore[attr-defined]
    swap.recorded = False  # type: ignore[attr-defined]
    real_put = storage.put_file
    real_record = backup._record_run

    def watching_put(*args: Any, **kwargs: Any) -> str:
        # positional: profile, region, bucket, section, key, local_path
        key, local_path = args[4], args[5]
        if key.endswith(".tar.gz"):
            swap.note_archive(local_path)
            if swap_before_put:
                Path(local_path).unlink()
                Path(local_path).write_bytes(PLANTED)
        return real_put(*args, **kwargs)

    def record(*args: Any, **kwargs: Any) -> Any:
        swap.recorded = True  # type: ignore[attr-defined]
        return real_record(*args, **kwargs)

    monkeypatch.setattr(storage, "_checked", swap)
    monkeypatch.setattr(backup.storage, "put_file", watching_put)
    with (
        mock.patch.object(backup, "_authorize_upload"),
        mock.patch.object(backup, "_record_run", side_effect=record),
        # Both run after the archive PUT and would each reach the stub again;
        # neither is what these tests are about.
        mock.patch.object(backup, "_publish_label"),
        mock.patch.object(backup, "_prune_remote_archives"),
    ):
        if not backup._CAN_PIN_TRAVERSAL:
            # A platform without descriptor-pinned traversal refuses the sessions
            # backup outright. Assert the refusal rather than skip, so a regression
            # that let an unpinned walk through would redden.
            with pytest.raises(RuntimeError, match="openat|pinned|pin"):
                backup.run_sessions_backup(
                    ACCOUNT, "p", "us-west-2", "bkt", caller=backup.CALLER_OWNER
                )
            assert not swap.swapped, "nothing may be staged when the run refuses"
            assert not swap.uploaded, "a refused run must not upload"
            return None
        if swap_at_gateway or swap_before_put:
            with pytest.raises(backup.AWSError) as raised:
                backup.run_sessions_backup(
                    ACCOUNT, "p", "us-west-2", "bkt", caller=backup.CALLER_OWNER
                )
            swap.error = raised.value  # type: ignore[attr-defined]
        else:
            backup.run_sessions_backup(
                ACCOUNT, "p", "us-west-2", "bkt", caller=backup.CALLER_OWNER
            )
    return swap


class TestUploadedBytesAreTheArchive:
    def test_a_swap_before_the_upload_is_refused_with_nothing_sent(
        self, _sessions_host, monkeypatch
    ):
        # The name no longer reaches the inode the run checked, so the upload is
        # refused before the gateway is asked for anything: the planted bytes never
        # leave, and nothing is recorded.
        swap = _run_with_swap(monkeypatch, swap_at_gateway=False, swap_before_put=True)
        if swap is None:
            return  # refusal already asserted
        assert not swap.uploaded, "nothing may be sent once the name was swapped"
        assert "replaced before the transfer" in str(swap.error)
        assert not swap.recorded, "a refused upload records no run"

    def test_a_swap_racing_the_gateways_open_is_caught_and_never_recorded(
        self, _sessions_host, monkeypatch
    ):
        # The gateway resolves the NAME, so a swap in the instant between the check
        # before the transfer and the gateway's own open is the one it sends. The
        # check after the transfer catches it: the run fails naming the swap and
        # records nothing, so retention and a restore never treat the object as
        # this install's archive.
        swap = _run_with_swap(monkeypatch)
        if swap is None:
            return  # refusal already asserted
        assert swap.swapped
        assert "replaced during the transfer" in str(swap.error)
        assert not swap.recorded, "an upload whose body was swapped is never recorded"

    def test_the_uploaded_archive_still_holds_both_session_halves(
        self, _sessions_host, monkeypatch
    ):
        swap = _run_with_swap(monkeypatch, swap_at_gateway=False)
        if swap is None:
            return
        names = _tar_member_prefixes(swap.uploaded)
        assert "crew" in names
        assert "cli" in names

    def test_the_recorded_fingerprint_describes_the_bytes_that_left(
        self, _sessions_host, monkeypatch, tmp_path
    ):
        # The body fingerprint the run records must be the digest of the bytes that
        # were actually uploaded -- the fingerprint reads the one pinned descriptor,
        # and the upload is claimed only when the name the gateway sent still reaches
        # it, so the record never describes an object the bucket does not hold.
        swap = _SwapOnUpload(swap=False)
        recorded: dict[str, str] = {}
        real_put = storage.put_file
        real_record = backup._record_run

        def watching_put(*args: Any, **kwargs: Any) -> str:
            if args[4].endswith(".tar.gz"):
                swap.note_archive(args[5])
            return real_put(*args, **kwargs)

        def capture_record(*args: Any, **kwargs: Any) -> Any:
            # positional (account, kind, key, size, body_fingerprint, version, ...)
            recorded["fingerprint"] = args[4]
            return real_record(*args, **kwargs)

        monkeypatch.setattr(storage, "_checked", swap)
        monkeypatch.setattr(backup.storage, "put_file", watching_put)
        monkeypatch.setattr(backup, "_record_run", capture_record)
        with (
            mock.patch.object(backup, "_authorize_upload"),
            mock.patch.object(backup, "_publish_label"),
            mock.patch.object(backup, "_prune_remote_archives"),
        ):
            if not backup._CAN_PIN_TRAVERSAL:
                pytest.skip("sessions backup refuses without descriptor-pinned traversal")
            backup.run_sessions_backup(ACCOUNT, "p", "us-west-2", "bkt", caller=backup.CALLER_OWNER)
        # Assert against the product's own fingerprint of the uploaded bytes, so
        # the test states the invariant (the record describes what left) without
        # re-stating which algorithm the fingerprint uses.
        expected = tmp_path / "uploaded.bin"
        expected.write_bytes(swap.uploaded)
        assert recorded["fingerprint"] == backup._body_fingerprint(expected)


def _tar_member_prefixes(body: bytes) -> set[str]:
    import io

    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
        return {name.split("/", 1)[0] for name in tar.getnames() if name}


class TestPutFileBodySource:
    """``put_file`` always sends the name, inside the caller's staging directory.

    For ``body_fd`` it also checks, before the transfer, that the name still reaches
    the descriptor's inode. Substitution refusals of the archive itself live in
    ``TestOpenPinnedArchiveFd``, where callers pin the descriptor.
    """

    @pytest.fixture(autouse=True)
    def _no_network(self, _floor_monkeypatch):
        self.seen: dict[str, bytes] = {}

        def fake_checked(args, profile, *, action, timeout=30, **kw):
            self.seen["body"] = _body_the_child_would_read(args, kw.get("staging"))
            return "{}"

        _floor_monkeypatch.setattr(storage, "_checked", fake_checked)

    @staticmethod
    def _staged(tmp_path):
        """A stand-in staging handle whose directory is *tmp_path*."""
        from types import SimpleNamespace

        return SimpleNamespace(path=tmp_path, dir_fd=-1)

    def test_a_bare_path_body_uploads_the_named_file(self, tmp_path):
        f = tmp_path / "archive.tar.gz"
        f.write_bytes(b"the real bytes")
        storage.put_file(
            "p",
            "r",
            "b",
            "backup",
            "k.tar.gz",
            str(f),
            account=ACCOUNT,
            staging=self._staged(tmp_path),
        )
        assert self.seen["body"] == b"the real bytes"

    def test_a_handed_descriptor_uploads_the_bytes_the_descriptor_holds(self, tmp_path):
        # The archive path: the caller opens+checks the file and hands over body_fd,
        # and the name the gateway is handed still reaches that inode.
        f = tmp_path / "archive.tar.gz"
        f.write_bytes(b"descriptor bytes")
        fd = os.open(f, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            storage.put_file(
                "p",
                "r",
                "b",
                "backup",
                "k.tar.gz",
                str(f),
                account=ACCOUNT,
                staging=self._staged(tmp_path),
                body_fd=fd,
            )
        finally:
            os.close(fd)
        assert self.seen["body"] == b"descriptor bytes"

    def test_a_name_swapped_after_the_descriptor_opened_is_refused_before_upload(
        self, tmp_path
    ):
        # The gateway sends the NAME, so a swap of the name after the open would send
        # bytes nothing checked. It is refused before the gateway is asked: the
        # planted bytes never leave.
        if not platform_compat.IS_POSIX:
            pytest.skip("an open file's name cannot be unlinked on Windows")
        f = tmp_path / "archive.tar.gz"
        f.write_bytes(b"descriptor bytes")
        fd = os.open(f, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            f.unlink()
            f.write_bytes(PLANTED)
            with pytest.raises(storage.AWSError, match="replaced before the transfer"):
                storage.put_file(
                    "p",
                    "r",
                    "b",
                    "backup",
                    "k.tar.gz",
                    str(f),
                    account=ACCOUNT,
                    staging=self._staged(tmp_path),
                    body_fd=fd,
                )
        finally:
            os.close(fd)
        assert "body" not in self.seen, "nothing may be sent"


class TestFingerprintsReadTheHeldInode:
    """Both fingerprints read the pinned descriptor at explicit offsets.

    A swap at the NAME after the descriptor is opened changes nothing the
    fingerprints see, because they never re-resolve the name.
    """

    def _pinned_fd(self, tmp_path, data: bytes) -> int:
        with tempfile.TemporaryDirectory(dir=tmp_path) as d:
            name = "archive.tar.gz"
            path = Path(d) / name
            with tarfile.open(path, "w:gz") as tar:
                blob = Path(d) / "m"
                blob.write_bytes(data)
                tar.add(blob, arcname="crew/m")
            dir_fd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                return backup._open_pinned_archive_fd(Path(d), dir_fd, name)
            finally:
                os.close(dir_fd)

    def test_the_body_digest_reads_the_descriptor_not_the_name(self, tmp_path):
        if not platform_compat.IS_POSIX:
            pytest.skip("dir_fd open is the POSIX arm")
        fd = self._pinned_fd(tmp_path, b"original")
        try:
            # The fd digest must be the product's digest of the bytes the fd holds.
            # Compare the two input modes of the one helper rather than restating
            # which algorithm it uses.
            same_bytes = tmp_path / "same.bin"
            same_bytes.write_bytes(_read_whole(fd))
            assert backup._body_fingerprint(fd=fd) == backup._body_fingerprint(same_bytes)
        finally:
            os.close(fd)

    def test_reading_from_a_descriptor_leaves_its_position_alone(self, tmp_path):
        if not platform_compat.IS_POSIX:
            pytest.skip("dir_fd open is the POSIX arm")
        fd = self._pinned_fd(tmp_path, b"original")
        try:
            os.lseek(fd, 7, os.SEEK_SET)
            backup._read_at(fd, 4, 0)
            assert os.lseek(fd, 0, os.SEEK_CUR) == 7
        finally:
            os.close(fd)


class TestOffsetReadWhereThereIsNoPread:
    """``_read_at`` falls back to seek/read/restore where ``os.pread`` is absent."""

    def test_the_fallback_reads_the_same_bytes_at_an_offset(self, tmp_path, monkeypatch):
        f = tmp_path / "f"
        f.write_bytes(b"0123456789")
        fd = os.open(f, os.O_RDONLY)
        try:
            monkeypatch.setattr(backup, "os", _NoPread())
            assert backup._read_at(fd, 3, 4) == b"4567"[:3]
        finally:
            os.close(fd)

    def test_the_fallback_puts_the_callers_position_back(self, tmp_path, monkeypatch):
        f = tmp_path / "f"
        f.write_bytes(b"0123456789")
        fd = os.open(f, os.O_RDONLY)
        try:
            os.lseek(fd, 2, os.SEEK_SET)
            monkeypatch.setattr(backup, "os", _NoPread())
            backup._read_at(fd, 3, 6)
            assert _NoPread()._real.lseek(fd, 0, os.SEEK_CUR) == 2
        finally:
            os.close(fd)


class TestOpenPinnedArchiveFd:
    """The checks ``_open_pinned_archive_fd`` makes on the descriptor it returns."""

    def _dir(self, tmp_path):
        d = tmp_path / "staging"
        d.mkdir()
        dir_fd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        return d, dir_fd

    def test_a_link_planted_at_the_archive_name_is_refused(self, tmp_path):
        if not platform_compat.IS_POSIX:
            pytest.skip("O_NOFOLLOW symlink refusal is the POSIX arm")
        d, dir_fd = self._dir(tmp_path)
        try:
            secret = tmp_path / "secret"
            secret.write_bytes(b"owner-only")
            (d / "archive.tar.gz").symlink_to(secret)
            with pytest.raises(OSError):
                backup._open_pinned_archive_fd(d, dir_fd, "archive.tar.gz")
        finally:
            os.close(dir_fd)

    def test_a_hard_link_at_the_archive_name_is_refused(self, tmp_path):
        if not platform_compat.IS_POSIX:
            pytest.skip("st_nlink check is the POSIX arm")
        d, dir_fd = self._dir(tmp_path)
        try:
            secret = tmp_path / "secret"
            secret.write_bytes(b"owner-only")
            os.link(secret, d / "archive.tar.gz")
            with pytest.raises(ValueError):
                backup._open_pinned_archive_fd(d, dir_fd, "archive.tar.gz")
        finally:
            os.close(dir_fd)

    def test_an_ordinary_file_is_opened_and_is_a_regular_file(self, tmp_path):
        if not platform_compat.IS_POSIX:
            pytest.skip("dir_fd open is the POSIX arm")
        d, dir_fd = self._dir(tmp_path)
        try:
            (d / "archive.tar.gz").write_bytes(b"bytes")
            fd = backup._open_pinned_archive_fd(d, dir_fd, "archive.tar.gz")
            try:
                info = os.fstat(fd)
                assert stat.S_ISREG(info.st_mode)
                assert info.st_nlink == 1
            finally:
                os.close(fd)
        finally:
            os.close(dir_fd)


class TestBackupRunsWithoutASealedMemfd:
    """Backup is NOT disabled on any platform.

    No capability predicate gates the
    sessions or snapshot kind on the presence of a sealable memfd or a sandbox mask:
    the inode pin works everywhere the backup already ran, so no platform loses the
    feature. These pin that contract.
    """

    def test_no_sealed_memfd_capability_predicate_remains(self):
        # No capability gate keys the kinds off a sealable memfd.
        assert not hasattr(storage, "can_hold_upload_body_from_creation")
        assert not hasattr(storage, "build_sealed_upload_body")

    def test_a_sessions_backup_completes_with_no_sealed_memfd(self, _sessions_host, monkeypatch):
        # Nothing fakes a sealable memfd or a sandbox mask: the run must still
        # complete and upload on this host, which is the no-regression guarantee.
        swap = _run_with_swap(monkeypatch, swap_at_gateway=False)
        if swap is None:
            return  # a no-pinning platform refuses by design; asserted in the helper
        assert swap.uploaded, "the sessions backup must upload on a host with no sealed memfd"

    def test_a_snapshot_backup_is_not_gated_by_a_sandbox_mask(self, tmp_path, monkeypatch):
        # run_snapshot_backup does not refuse up front on an unmasked host.
        monkeypatch.setattr(backup, "_state_path", lambda: tmp_path / "backup.json")
        monkeypatch.setattr(backup.storage, "list_object_versions", lambda *a, **k: [])

        def fake_snapshot(argv):
            out = Path(argv[0]) / "kirocrew-snapshot-20260101T000000Z.tar.gz"
            with tarfile.open(out, "w:gz") as tar:
                blob = Path(argv[0]) / "m"
                blob.write_bytes(b"snap")
                tar.add(blob, arcname="snap/m")
            return 0

        uploaded: dict[str, bytes] = {}

        def fake_checked(args, profile, *, action, timeout=30, **kw):
            if "put-object" in args:
                # The payload sits in the run's live staging directory, the one place
                # the gateway reads a body from.
                uploaded["body"] = _body_the_child_would_read(args, kw["staging"])
            return "{}"

        with (
            mock.patch.object(backup, "snapshot_main", side_effect=fake_snapshot),
            mock.patch.object(backup.snapshot, "prepare_redacted_copy", return_value=None),
            mock.patch.object(storage, "_checked", fake_checked),
            mock.patch.object(backup, "_authorize_upload"),
            mock.patch.object(backup, "_publish_label"),
            mock.patch.object(backup, "_prune_remote_archives"),
        ):
            record = backup.run_snapshot_backup(
                ACCOUNT, "p", "us-west-2", "bkt", caller=backup.CALLER_OWNER
            )
        assert record is not None
        assert uploaded.get("body"), "the snapshot backup must upload on an unmasked host"
