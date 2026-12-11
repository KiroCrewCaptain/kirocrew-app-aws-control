"""The app's own bounded pool for the backup state writes.

The backup settings writes (the nightly toggles, retention, Layer B and the label)
and the nightly loop's state writes take the backup state lock, which a running
backup upload can hold while it uploads. Through ``asyncio.to_thread`` each of those
writes would wait on a worker of the gateway's shared pool, the one the gateway and
every other app hand their blocking calls to. :func:`run_state_write`
runs them on a pool the app owns instead, built through the backend SDK's
``blocking_pool`` (App Kit level 68), so a long wait for the backup state never holds
the gateway's shared pool. Each write keeps its result, its errors and its wait: the
same callee and arguments, with the caller's context copied as ``asyncio.to_thread``
copies it.

Lifetime: importing this module starts no thread. ``on_startup`` builds the pool off
the event loop (:func:`start_state_pool`) and ``on_shutdown`` shuts it down without
waiting (:func:`stop_state_pool`): a write already running finishes, and one still
queued runs, as on the shared pool. A write that finds no pool builds it first. A
gateway that cannot build the pool, or a pool shut down between the pick and the
submit, runs the write through ``asyncio.to_thread``, as before.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

from . import _host

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

#: Workers for the backup state writes. The writes run on the app's own bounded
#: pool, so a long wait for the backup state never holds the gateway's shared pool.
MAX_STATE_WORKERS = 4

#: The pool's thread name prefix: its workers are ``aws-control-state_<n>``.
POOL_NAME = "aws-control-state"

_pool: ThreadPoolExecutor | None = None
#: Held by :func:`_build` only, which runs off the event loop, so the loop never
#: waits on a build in progress.
_pool_lock = threading.Lock()


def _build() -> ThreadPoolExecutor:
    """The pool, built once. Off the event loop: building it starts its first thread."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = _host.blocking_pool(MAX_STATE_WORKERS, POOL_NAME)
        return _pool


async def _ensure_pool() -> ThreadPoolExecutor | None:
    """The pool, built off the loop if there is none yet; ``None`` if it cannot be built."""
    pool = _pool
    if pool is not None:
        return pool
    try:
        return await asyncio.to_thread(_build)
    except RuntimeError:  # HostUnavailable is one: this gateway cannot build the pool
        logger.warning(
            "aws-control: the backup state pool could not be built; "
            "state writes run on the shared pool as before",
            exc_info=True,
        )
        return None


async def start_state_pool() -> None:
    """Build the pool off the event loop (``on_startup``). Never raises a refused build."""
    await _ensure_pool()


def stop_state_pool() -> None:
    """Shut the pool down without waiting (``on_shutdown``).

    A write already running finishes and one still queued runs (``cancel_futures`` is
    False), as on the shared pool. The next write or enable builds a new pool.
    """
    global _pool
    pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=False)


async def run_state_write(fn: Callable[..., _T], *args: Any) -> _T:
    """``await asyncio.to_thread(fn, *args)``, on the app's own pool.

    The context is copied first, as ``asyncio.to_thread`` copies it. The submit raises
    before *fn* runs when the pool was shut down after the pick, so only a write that
    did not run takes the fallback, and *fn* never runs twice: an error *fn* raises,
    ``RuntimeError`` included, reaches the caller once.
    """
    context = contextvars.copy_context()
    pool = await _ensure_pool()
    if pool is not None:
        loop = asyncio.get_running_loop()
        try:
            future = loop.run_in_executor(pool, functools.partial(context.run, fn, *args))
        except RuntimeError:
            pass  # shut down between the pick and the submit: fn did not run
        else:
            return await future
    return await asyncio.to_thread(fn, *args)
