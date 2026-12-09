"""The ranged read a preview stages in the gateway's staging directory."""

from __future__ import annotations

import json
import os

from .storage_drive import section_key
from ._host import AWSError, _checked, aws_cli

#: Read-back chunk for the staged preview file. The window is a few hundred
#: KB at most, so this is about not asking for one oversized buffer, not about
#: throughput.
_STAGING_READ_CHUNK = 64 * 1024

#: S3's error code for a byte range that starts past the end of the object --
#: the only way a ``bytes=0-N`` range fails, which means the object is empty.
_S3_INVALID_RANGE_CODE = "InvalidRange"


def get_object_head_bytes(
    profile: str,
    region: str,
    bucket: str,
    section: str,
    key: str,
    *,
    account: str,
    max_bytes: int,
) -> tuple[bytes, int]:
    """The first ``max_bytes`` of ``section/key`` plus the object's FULL size.

    Exists for the gateway-proxied text preview: the browser cannot fetch a
    presigned URL itself because the bucket carries no CORS configuration, so
    the gateway reads on its behalf. A ``--range`` bounds the transfer to the
    preview window — S3 answers with the whole object when it is smaller than
    the range, which is the desired behaviour, not an error.

    The full size comes from the same response (``ContentRange``'s total,
    falling back to ``ContentLength``), so the caller can tell a truncated
    preview from a complete one without a second round trip. Owner-pinned
    like every other transfer, for :func:`put_file`'s name-reuse reason.

    The CLI only writes to a path, and a path in a shared temp directory is
    attacker-influenceable: a same-UID process watching that directory can swap the
    file for a link between our create and the CLI's open, and the CLI then lands the
    object bytes on whatever the link names. So the file is staged in the gateway's
    staging directory (``ctx.aws_cli.staging``): private, owner-only and pinned under
    its masked staging root, the one place its CLI may write to, which it opens to that
    one call alone. The gateway owns where that directory sits and the sandbox windows
    the CLI child needs to reach it, and refuses the call when the root lies beneath
    some other masked directory.

    Inside it this function creates the destination itself, exclusively (``O_EXCL``
    refuses a name something else planted first, a hard link to a sensitive file
    included), relative to the pinned directory where the platform allows, and holds
    that handle open across the CLI call. After the call the path is re-checked
    against the held file handle (device, inode, link count) and the bytes are read
    back through that handle rather than by reopening the path, so a link that
    appeared anyway is refused rather than followed. The directory is removed before
    returning, so nothing of the object outlives the call.
    """
    fd = -1
    # The directory is the gateway's: cut, owner-only and pinned under its masked
    # staging root, and removed when this block ends.
    with aws_cli().staging("drive-preview-") as staged:
        tmp_dir, dir_fd = str(staged.path), staged.dir_fd
        tmp_path = os.path.join(tmp_dir, "object")
        # Ours, exclusively, before the CLI ever sees the name. A pre-planted
        # entry of any kind fails the create instead of becoming the target.
        # Created RELATIVE to the pinned directory where the platform allows,
        # so even our own open cannot be steered by a re-resolved path.
        create_flags = (
            os.O_RDWR
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        try:
            if os.open in os.supports_dir_fd:
                fd = os.open("object", create_flags, 0o600, dir_fd=dir_fd)
            else:
                fd = os.open(tmp_path, create_flags, 0o600)
            created = os.fstat(fd)
            try:
                out = _checked(
                    [
                        "s3api",
                        "get-object",
                        "--bucket",
                        bucket,
                        "--key",
                        section_key(section, key),
                        "--range",
                        f"bytes=0-{max_bytes - 1}",
                        "--expected-bucket-owner",
                        account,
                        "--output",
                        "json",
                        tmp_path,
                    ],
                    profile,
                    action="s3:GetObject",
                    timeout=60,
                    region=region,
                    staging=staged,
                )
            except AWSError as exc:
                # A byte range is unsatisfiable against a 0-byte object, and S3
                # says so with 416 InvalidRange rather than an empty body. The
                # file is perfectly readable and simply empty -- an empty object
                # can be created out-of-band by any tool the bucket name reaches --
                # so that one answer is the empty preview, not a failure.
                if _S3_INVALID_RANGE_CODE in str(exc):
                    return b"", 0
                raise
            # The CLI wrote through the PATH; the bytes are read through the
            # HANDLE. The two must still be the same file, and that file must
            # have exactly the one name we gave it.
            landed = os.stat(tmp_path)
            if (landed.st_dev, landed.st_ino) != (created.st_dev, created.st_ino):
                raise ValueError("preview staging file was replaced during the transfer")
            if landed.st_nlink != 1:
                raise ValueError("preview staging file has been linked elsewhere")
            os.lseek(fd, 0, os.SEEK_SET)
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, _STAGING_READ_CHUNK)
                if not chunk:
                    break
                chunks.append(chunk)
            data = b"".join(chunks)
        finally:
            # The file handle goes before the gateway removes the directory: on
            # Windows an open handle is exactly what would make the removal fail.
            if fd >= 0:
                os.close(fd)
    try:
        meta = json.loads(out or "{}") or {}
    except json.JSONDecodeError:
        meta = {}
    size = 0
    content_range = str(meta.get("ContentRange", ""))
    if "/" in content_range:
        try:
            size = int(content_range.rsplit("/", 1)[1])
        except ValueError:
            size = 0
    if not size:
        size = int(meta.get("ContentLength", 0) or 0)
    # A garbled response must not report a shorter object than the bytes in
    # hand — that would read as "not truncated" on a truncated preview.
    return data, max(size, len(data))
