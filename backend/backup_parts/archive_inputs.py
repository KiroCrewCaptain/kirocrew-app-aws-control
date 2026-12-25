"""What both archive builders upload: the gateway's export, held through one descriptor.

:func:`_gateway_export` asks the gateway for its redacted copy (``ctx.host_exports``),
:func:`_sessions_export` asks for the sessions copy with the chat pictures, and once
more without them when the owner has not approved them, and :func:`_take_export`
stages that copy where the gateway's AWS CLI may read an upload body, then proves the
staged file holds the bytes the gateway wrote, through the descriptor
:func:`_open_pinned_archive_fd` opens on it. That descriptor is also the proof the staged
archive is a singly-named regular file of this process's own. :func:`_sessions_carried`
reads what the staged sessions archive holds, for its run record, and
:func:`_chats_name_pictures` whether a chat in it has a stored picture.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import stat
import tarfile
from pathlib import Path
from typing import Any, NamedTuple, Optional

from . import _FACADE_MODULE
from .fingerprints import _OffsetReader, _read_at
from .identity import KIND_SESSIONS
from .traversal import _O_DIRECTORY, _O_NOFOLLOW
from .._host import open_file_no_reparse, stat_owned_by_current_user

logger = logging.getLogger(_FACADE_MODULE)


#: The folder under this app's data directory the gateway writes every export into.
_EXPORTS_DIR = "exports"


#: An export's file name as the gateway makes one: ``<kind>-<UTC stamp>-<8 hex>.tar.gz``.
#: Matched in full before the name is opened or removed, so a name the gateway did not
#: make never reaches either.
_EXPORT_NAME_RE = re.compile(r"(?P<kind>[a-z]+)-\d{8}T\d{6}Z-[0-9a-f]{8}\.tar\.gz\Z")


_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


#: A refusal's ``reason`` as the gateway codes one, the only form a run record repeats.
_REASON_RE = re.compile(r"[a-z_]{1,64}\Z")


#: A refusal the run reports in its own words rather than as the gateway's code: the
#: sessions export finding nothing to archive is what the run always said when both
#: session trees and the conversation store gave it nothing, and a permission that waits
#: for the owner is something they can act on.
_APPROVAL_TEXT = (
    "this app's new permissions wait for your approval on the app's page, "
    "so nothing was sent to AWS"
)
_REFUSAL_TEXT = {
    "nothing_to_export": "no session files to archive",
    "not_approved": _APPROVAL_TEXT,
    "not_declared": _APPROVAL_TEXT,
}


#: The refusals of the sessions call made with the chat pictures that mean the pictures'
#: own entry (``export.sessions.attachments``) does not stand: an update that added it
#: waits for the owner (``not_approved``), or the manifest in force does not declare it
#: (``not_declared``). The run then asks once more, changing only ``attachments`` to
#: false. The gateway's refusal names no entry, so the same two codes for
#: ``export.sessions`` or ``export.conversations`` are asked once more too, and that
#: second refusal fails the run as any refusal does.
_PICTURES_HELD = frozenset({"not_declared", "not_approved"})


#: The gateway's code for a snapshot it could not show free of credentials.
_REDACTION_FAILED = "redaction_failed"
#: The most characters of the gateway's own words a run's error repeats.
_MAX_REFUSAL_WORDS = 600


#: The most paths of left out files one run record keeps, and the longest path among them.
_MAX_LEFT_OUT_NAMES = 200
_MAX_LEFT_OUT_NAME = 512


#: The sessions archive's roots: the gateway's transcripts, kiro-cli's own session files,
#: and the conversation tables. Only the first is carried without the Layer B permission.
_CREW_ROOT = "crew"
_CLI_ROOT = "cli"
_CONVERSATIONS_ROOT = "conversations"


_COPY_CHUNK = 1024 * 1024


def _gateway_export(kind: str, **flags: bool) -> Any:
    """The gateway's redacted *kind* export: ``ctx.host_exports.<kind>(**flags)`` (level 41).

    The gateway builds the archive itself, redacts it every time, and writes it into
    this app's ``exports`` folder; the answer names it (``name``, ``size``, ``sha256``).
    Blocking and long, so it runs on the job's own thread. Fails closed: a context
    without the seam raises ``HostUnavailable``, and a refusal (the entry not declared
    or not approved, the app off, a snapshot that could not be built or redacted) is a
    ``RuntimeError`` naming the gateway's code, or saying in the run's own words that
    there was nothing to archive. Either way the gateway wrote nothing and nothing is
    staged, so nothing can be sent.
    """
    from .._host import host_exports

    seam = host_exports()
    try:
        return getattr(seam, kind)(**flags)
    except PermissionError as exc:
        raise _refused(kind, exc) from exc


def _sessions_export(*, cli: bool, conversations: bool) -> tuple[Any, bool]:
    """The gateway's sessions export with the chat pictures, and whether they were held.

    Asks with ``attachments=True`` on every run, so the gateway reads the owner's
    approval of the pictures again each time; nothing here remembers a refusal. A
    refusal whose code is in :data:`_PICTURES_HELD` is asked once more with
    ``attachments=False`` and the same *cli* and *conversations*, and that answer comes
    back with ``True``: the pictures are left out of it and counted in its ``leftOut``.
    Any other refusal, and a refusal of that second call, fails as :func:`_gateway_export`
    fails. So a run asks at most twice.
    """
    from .._host import host_exports

    seam = host_exports()
    try:
        return seam.sessions(cli=cli, conversations=conversations, attachments=True), False
    except PermissionError as exc:
        if _refusal_code(exc) not in _PICTURES_HELD:
            raise _refused(KIND_SESSIONS, exc) from exc
    try:
        return seam.sessions(cli=cli, conversations=conversations, attachments=False), True
    except PermissionError as exc:
        raise _refused(KIND_SESSIONS, exc) from exc


def _files_left_out(answer: Any) -> Optional[dict[str, Any]]:
    """The files the gateway's snapshot goes without: ``{"count", "names"}``, or ``None``.

    The gateway leaves out a file it cannot check for credentials, such as a picture. It
    answers how many (``leftOut``) and the first paths (``leftOutNames``). A path the page
    cannot show as one line of text is not named, so *count* can be more than the names.
    ``None`` when nothing was left out, and from a gateway that does not say.
    """
    count = answer.get("leftOut") if isinstance(answer, dict) else None
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        return None
    listed = answer.get("leftOutNames")
    names = [
        name
        for name in (listed if isinstance(listed, list) else [])[:_MAX_LEFT_OUT_NAMES]
        if isinstance(name, str) and name.isprintable() and 0 < len(name) <= _MAX_LEFT_OUT_NAME
    ]
    return {"count": count, "names": names[:count]}


def _tree_with_left_out(tree: str, left_out: Optional[dict[str, Any]]) -> str:
    """*tree*, the archive's fingerprint, changed by what the archive goes without.

    A new picture changes no file in the archive, only the list in its manifest, which the
    fingerprint skips. A restore keeps the live files on that list, so an archive with an
    older list is not the same backup. With nothing left out *tree* stays as it is.
    """
    if not tree or left_out is None:
        return tree
    said = json.dumps([tree, left_out["count"], left_out["names"]])
    return hashlib.sha256(said.encode("utf-8")).hexdigest()


def _refusal_code(exc: PermissionError) -> str:
    """The gateway's reason code on a refusal, or ``refused`` when it carries none."""
    reason = getattr(exc, "reason", "")
    return reason if isinstance(reason, str) and _REASON_RE.match(reason) else "refused"


def _refused(kind: str, exc: PermissionError) -> RuntimeError:
    """The run's error for the gateway refusing the *kind* export: its code, or its words."""
    code = _refusal_code(exc)
    if code in _REFUSAL_TEXT:
        return RuntimeError(_REFUSAL_TEXT[code])
    said = f"the gateway refused the {kind} export ({code}), so nothing was sent to AWS"
    if code == _REDACTION_FAILED and (why := _refusal_words(exc)):
        # The gateway masks this text itself. It names the files that stopped the snapshot,
        # which is the one thing the reader can act on.
        said = f"{said}: {why}"
    return RuntimeError(said)


def _refusal_words(exc: PermissionError) -> str:
    """What the gateway says about a refusal beside its code, as one bounded line."""
    text = " ".join(str(exc).split())
    if text.rstrip(".").endswith(_REDACTION_FAILED):
        return ""  # its text for a refusal with no words of its own
    line = "".join(char for char in text if char.isprintable())
    return line if len(line) <= _MAX_REFUSAL_WORDS else f"{line[:_MAX_REFUSAL_WORDS]}..."


def _export_name(kind: str, answer: Any) -> str:
    """The *kind* export's file name from the gateway's answer, or ``ValueError``.

    Matched in full against the names the gateway makes, so only a name this call's
    export can have is ever opened or removed.
    """
    if not isinstance(answer, dict):
        raise ValueError("the gateway's export answer is not a record")
    name = answer.get("name")
    matched = _EXPORT_NAME_RE.match(name) if isinstance(name, str) else None
    if matched is None or matched["kind"] != kind:
        raise ValueError(f"the gateway's answer names no {kind} export")
    return name


def _export_fields(kind: str, answer: Any) -> tuple[str, int, str]:
    """``(name, size, sha256)`` from the gateway's answer, or ``ValueError``."""
    name = _export_name(kind, answer)
    size, digest = answer.get("size"), answer.get("sha256")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ValueError("the gateway's export answer carries no size")
    if not isinstance(digest, str) or not _SHA256_RE.match(digest):
        raise ValueError("the gateway's export answer carries no SHA-256")
    return name, size, digest


def _copy_fd(source: int, target: int) -> None:
    while chunk := os.read(source, _COPY_CHUNK):
        view = memoryview(chunk)
        while view:
            view = view[os.write(target, view) :]


def _sha256_at(fd: int) -> str:
    """The SHA-256 of *fd*'s bytes, read at explicit offsets (its position is left alone)."""
    digest = hashlib.sha256()
    offset = 0
    while chunk := _read_at(fd, _COPY_CHUNK, offset):
        digest.update(chunk)
        offset += len(chunk)
    return digest.hexdigest()


def _take_export(kind: str, answer: Any, staging: Path, dir_fd: int, staged_name: str) -> int:
    """Stage the gateway's *kind* export as *staged_name*, and answer a descriptor on it.

    The gateway wrote the export into ``<this app's data dir>/exports/`` (the ``data_dir``
    it gave the context, never a path the app chose). The AWS CLI reads an upload body
    only from a live ``ctx.aws_cli.staging`` directory, so the export is copied into
    *staging*, created exclusively relative to *dir_fd*, and the copy in ``exports`` is
    removed whatever happens next, so a redacted copy does not outlive the run.

    The staged copy is then opened ONCE through :func:`_open_pinned_archive_fd` and
    proved to be the export: its size and its SHA-256, read through that descriptor,
    must be the ones the gateway answered for the file it wrote. Only then is the
    descriptor handed back, and the fingerprints and the upload all read it. A copy
    that differs (a file swapped in at the name, a short copy) raises ``ValueError``
    with the descriptor closed, so no byte the gateway did not export can be uploaded.
    The staged file goes with *staging*.

    The export is removed on every exit once ``exports`` is held, an answer whose size
    or digest is malformed included. Only a name the gateway makes for this kind is
    removed, and only through the descriptor on ``exports``.

    Both opens refuse a link at the final name in the open itself: relative to a
    no-follow descriptor on ``exports`` on a host with ``dir_fd``, and through the
    backend SDK's ``open_file_no_reparse`` without one (Windows). The Windows arm is
    unreachable from a real gateway, which refuses both exports there (no
    descriptor-pinned staging for the snapshot, no pinned walk for the sessions), and is
    kept so the same proof runs wherever an export is handed over.
    """
    from .._host import app_data_dir

    # Only the name is needed to remove the export, so it is checked first: an answer
    # that names this kind's export but carries a bad size or digest still has its file
    # removed below, while a name the gateway does not make is never opened or removed.
    name = _export_name(kind, answer)
    exports = app_data_dir() / _EXPORTS_DIR
    read_flags = os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    write_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | getattr(os, "O_BINARY", 0)
    pinned = os.open in os.supports_dir_fd
    try:
        exports_fd = (
            os.open(str(exports), os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW) if pinned else -1
        )
    except OSError:
        # No descriptor on `exports` means no way to remove the export that does not
        # resolve `exports` by name again, and following whatever stands there now is
        # what the no-follow open refused. The export is left, and said so.
        logger.warning(
            "aws-control: this app's exports folder could not be opened, so the gateway's "
            "%s export was left in it",
            kind,
        )
        raise
    try:
        _, size, digest = _export_fields(kind, answer)
        if pinned:
            source = os.open(name, read_flags, dir_fd=exports_fd)
        else:
            source = open_file_no_reparse(exports / name)
        try:
            if not stat.S_ISREG(os.fstat(source).st_mode):
                raise ValueError("the gateway's export is not a regular file")
            if pinned:
                target = os.open(staged_name, write_flags, 0o600, dir_fd=dir_fd)
            else:
                target = os.open(os.path.join(str(staging), staged_name), write_flags, 0o600)
            try:
                _copy_fd(source, target)
            finally:
                os.close(target)
        finally:
            os.close(source)
    finally:
        try:
            if pinned:
                os.unlink(name, dir_fd=exports_fd)
            else:
                os.unlink(exports / name)
        except OSError:
            logger.warning(
                "aws-control: the gateway's %s export could not be removed from this app's "
                "exports folder",
                kind,
            )
        if pinned:
            os.close(exports_fd)
    fd = _open_pinned_archive_fd(staging, dir_fd, staged_name)
    try:
        if os.fstat(fd).st_size != size or _sha256_at(fd) != digest:
            raise ValueError(f"the staged {kind} archive is not the export the gateway wrote")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_pinned_archive_fd(staging: Path, dir_fd: int, name: str) -> int:
    """Open an EXISTING ``name`` under *dir_fd* and prove it is a file of its own.

    Both backup kinds stage their archive BY NAME in the pinned staging directory
    (:func:`_take_export` copies the gateway's export there), so the earliest a run can
    take hold of the file is after it exists. The checks (``O_NOFOLLOW`` + ``S_ISREG`` +
    ``st_nlink == 1`` + owner) are taken here so the fingerprints and the upload share
    one already-proven descriptor.

    *staging* is the directory the descriptor pins, consulted only where ``os.open``
    cannot take a ``dir_fd`` -- which on a real host means Windows. There the name is
    opened through the backend SDK's ``open_file_no_reparse``, which refuses a reparse
    point at the name in the open itself, and the pinned directory handle holds the path
    in place (a pinned directory can be neither renamed nor deleted). No real host
    reaches that arm: the gateway refuses both exports on Windows, so no archive is
    staged there.

    Raises ``OSError`` when the name is a symlink (``O_NOFOLLOW``) and
    ``ValueError`` when the descriptor is not a singly-named regular file owned by
    this process.
    """
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    if os.open in os.supports_dir_fd:
        fd = os.open(name, flags, dir_fd=dir_fd)
    else:
        fd = open_file_no_reparse(os.path.join(str(staging), name))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("the staged archive is not a regular file")
        if info.st_nlink != 1:
            raise ValueError("the staged archive has more than one name")
        if not stat_owned_by_current_user(info):
            raise ValueError("the staged archive is owned by another user")
    except Exception:
        os.close(fd)
        raise
    return fd


class _SessionsCarried(NamedTuple):
    """What a staged sessions archive carries, as its run record states it."""

    #: kiro-cli session files under ``cli/``: Layer B's transcript half.
    cli_files: int
    #: Members under ``conversations/``: the conversation tables and their manifest.
    conversation_members: int
    #: Why the gateway carried no conversation tables when they were asked for, or ``""``.
    conversations_skipped: str
    #: Entries the gateway's walk left out of the archive, as it counted them: a link, a
    #: hard link, a FIFO, a file over its size limit, a file that is neither text nor an
    #: image, a chat picture the owner has not approved or one of an incognito or
    #: temporary chat, a name its redactor would change, a folder it could not open or
    #: that sits too deep.
    left_out: int


def _sessions_carried(answer: Any, fd: int) -> _SessionsCarried:
    """What the staged sessions archive behind *fd* carries; ``ValueError`` if unreadable.

    The record says what the archive HOLDS, read from the descriptor the upload reads,
    never what was asked for: a permitted run whose kiro-cli folder is empty carries no
    ``cli`` root, and filing it as carrying Layer B would send a restore looking for a
    fidelity the object does not hold. A run record is written once, so nothing would
    correct it. The gateway answers why it left the conversation tables out, and that
    reason is repeated only in the form the gateway codes one. It answers how many
    entries its walk left out too (``leftOut``), and that count must be a non-negative
    integer: a run that cannot say how much it left out does not upload.
    """
    skipped = answer.get("conversationsSkipped") if isinstance(answer, dict) else None
    if not isinstance(skipped, str) or (skipped and not _REASON_RE.match(skipped)):
        raise ValueError("the gateway's sessions answer carries no conversation outcome")
    left_out = answer.get("leftOut")
    if not isinstance(left_out, int) or isinstance(left_out, bool) or left_out < 0:
        raise ValueError("the gateway's sessions answer carries no left-out count")
    roots: dict[str, int] = {}
    try:
        with io.BufferedReader(_OffsetReader(fd)) as raw:
            with tarfile.open(fileobj=raw, mode="r:gz") as tar:
                for member in tar:
                    root = member.name.partition("/")[0]
                    roots[root] = roots.get(root, 0) + 1
    except (tarfile.TarError, OSError) as exc:
        raise ValueError("the staged sessions archive cannot be read") from exc
    return _SessionsCarried(
        roots.get(_CLI_ROOT, 0), roots.get(_CONVERSATIONS_ROOT, 0), skipped, left_out
    )


#: What follows a chat's own name in the path of each picture stored for it.
_PICTURES_MARK = b".attachments/"
#: The longest file name, so no more than this before the mark can be the chat's name.
_MAX_NAME_BYTES = 255


def _chats_name_pictures(fd: int) -> bool:
    """Whether a chat in the staged sessions archive behind *fd* names a stored picture.

    The gateway's answer counts everything it left out as one number (``leftOut``), so it
    does not say that a picture was among it. The transcripts do: the message that shows a
    stored picture names its file, ``<chat>.attachments/<file>``. Only a chat the gateway
    would send pictures of counts, so an incognito or a temporary one does not. False when
    the archive cannot be read: this decides a note to the owner, never the backup.
    """
    chats: set[bytes] = set()
    named: set[bytes] = set()
    try:
        with io.BufferedReader(_OffsetReader(fd)) as raw:
            with tarfile.open(fileobj=raw, mode="r:gz") as tar:
                for member in tar:
                    folder, _, name = member.name.rpartition("/")
                    if folder.partition("/")[0] != _CREW_ROOT or not name.endswith(".jsonl"):
                        continue
                    lines = tar.extractfile(member)
                    if lines is None:
                        continue
                    for number, line in enumerate(lines):
                        if number == 0 and folder == _CREW_ROOT and _is_persistent(line):
                            chats.add(name.removesuffix(".jsonl").encode("utf-8"))
                        at = line.find(_PICTURES_MARK)
                        while at != -1:
                            before = line[max(0, at - _MAX_NAME_BYTES - 1) : at]
                            named.add(before.rpartition(b"/")[2])
                            at = line.find(_PICTURES_MARK, at + 1)
    except Exception:  # noqa: BLE001 - a zlib error among them; no fault here fails the run
        return False
    return not chats.isdisjoint(named)


def _is_persistent(header: bytes) -> bool:
    """Whether a transcript's first line is that of a chat the gateway sends pictures of."""
    try:
        meta = json.loads(header)
    except (ValueError, RecursionError):
        return False
    if not isinstance(meta, dict) or meta.get("_type") != "metadata":
        return False
    mode = meta.get("memory_mode", "persistent")
    return isinstance(mode, str) and mode.strip().lower() == "persistent"
