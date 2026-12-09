"""The platform capability the sessions archive needs, and the open flags it rests on.

The gateway walks the session trees through held directory descriptors
(``ctx.host_exports.sessions``), and refuses where the platform cannot. The run asks the
same question first, so it refuses with a reason a person can read before anything is
asked of the gateway: :func:`kind_unavailable_reason` turns the capability into the one
per-kind refusal every surface quotes. ``_O_NOFOLLOW`` and ``_O_DIRECTORY`` are the open
flags the staged export is taken with (``archive_inputs``).
"""

from __future__ import annotations

import os

from .identity import KIND_SESSIONS

#: ``O_NOFOLLOW`` refuses to open a symlink at all, so an open with it cannot be
#: redirected by a link planted at the name. It does not exist on Windows.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


#: ``O_DIRECTORY`` makes "open this only if it is a directory" atomic with the open,
#: so a pinned directory cannot be a file (or, with ``O_NOFOLLOW`` alongside it, a
#: link) where a directory was expected. Absent on Windows.
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


#: Whether this platform can do the pinned traversal at all. Both are needed:
#: ``dir_fd`` for ``os.open`` (the ``openat`` syscall) and an fd-accepting
#: ``os.scandir``. POSIX has both; Windows has neither, and there the gateway refuses
#: the sessions export too.
_CAN_PIN_TRAVERSAL = (
    os.open in getattr(os, "supports_dir_fd", set())
    and os.scandir in getattr(os, "supports_fd", set())
    and _O_DIRECTORY != 0
)


#: Why the sessions backup refuses rather than degrading to a name-based walk.
#: Phrased for a human reading a failed run record, so it says what is missing and
#: that the refusal is the safe outcome rather than a bug to work around.
_NO_PINNING_REASON = (
    "sessions backup needs descriptor-pinned directory traversal (openat), which "
    "this platform does not provide. Walking these agent-writable directories by "
    "name would leave a window in which a directory swapped for a link could be "
    "archived and uploaded, so the backup is refused instead."
)


def kind_unavailable_reason(kind: str) -> str | None:
    """Why ``kind`` cannot run on THIS platform, or ``None`` when it can.

    The refusal itself is not new -- :func:`run_sessions_backup` has always
    raised on a platform without descriptor-pinned traversal, and the gateway's
    sessions export refuses there as well, so that fail-close stays. What was
    missing is a way to ASK before starting: the kind was registered and offered
    identically everywhere, so on Windows the owner pressed a button and got a
    ``RuntimeError`` back as a failed run record. A capability question deserves an
    answer before the work, not an exception after it, so the same condition is
    readable up front here and the route layer turns it into a stated refusal.

    Returns the prose reason so every surface quotes ONE explanation. Callers
    must treat a non-``None`` result as "offer this as unavailable", not as an
    error to log.
    """
    if kind == KIND_SESSIONS and not _CAN_PIN_TRAVERSAL:
        return _NO_PINNING_REASON
    return None
