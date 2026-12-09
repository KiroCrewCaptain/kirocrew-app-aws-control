"""The backend suite's floor: its helpers on ``sys.path`` and a bound hook context.

The isolated host (data home, AWS config, git) is the repository's root
``conftest.py``. Here:

* ``tests`` is on the path, because the built-in's suite imports its helpers by
  bare name (``from aws_control_backup_helpers import ...``).
* Every test runs with a context bound the way ``register_routes`` and
  ``on_startup`` bind the gateway's: the host's own audit sink, scrubber and owner
  gate, a lifecycle that reads the host's install record, a data directory that
  follows ``KIROCREW_HOME``, and the host's key registry and artifact library
  seams, with this manifest's ``permissions.hostData`` approved. A test that
  models a gateway without one of them replaces it.
* This app's seam providers answer core's callers, as the built-in copy's do in
  the gateway.
* The gateway's sessions export never reaches this machine's own kiro-cli session
  folder or conversation store: they read as absent unless a test points them at its
  own (``harness.session_trees``, ``harness.conversation_store``).
* A gateway event loop runs on a thread of its own for the whole session, and is
  the loop ``on_startup`` would have bound, so a job thread's consent check
  (``_host.authorize_from_thread``) has a running loop to ask on, as in the gateway.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))


@pytest.fixture(scope="session")
def gateway_loop():
    """The gateway's event loop: running on its own thread until the session ends."""
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _serve() -> None:
        asyncio.set_event_loop(loop)
        loop.call_soon(ready.set)
        loop.run_forever()

    thread = threading.Thread(target=_serve, name="test-gateway-loop", daemon=True)
    thread.start()
    assert ready.wait(30), "the test gateway loop did not start"
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(30)
    loop.close()


@pytest.fixture(autouse=True)
def bound_ctx(_isolated_home: Path, gateway_loop: asyncio.AbstractEventLoop):
    """The context ``register_routes`` / ``on_startup`` would bind, for every test."""
    from harness import host_data_granted, make_ctx

    from backend import _host

    ctx = make_ctx()
    previous = _host.context()
    _host.bind(ctx)
    with host_data_granted(), mock.patch.object(_host, "_gateway_loop", gateway_loop):
        yield ctx
    _host.bind(previous)


@pytest.fixture(autouse=True)
def _no_kiro_cli_stores_of_this_machine(tmp_path: Path):
    """kiro-cli's sessions folder and conversation store, as a host without kiro-cli has.

    Both are found from the real home directory (``Path.home()``), which no test
    isolates, so the gateway's sessions export would otherwise archive whatever the
    machine running the suite holds. Yields the gateway's real store lookup, for a test
    that runs it over store candidates of its own.
    """
    from kiro_crew.apps import host_export_conversations
    from kiro_crew.config import paths

    absent = tmp_path / "no-kiro-cli-sessions"
    real_lookup = host_export_conversations.store_location
    with (
        mock.patch.object(paths, "kiro_sessions_dir", lambda: absent),
        mock.patch.object(
            host_export_conversations, "store_location", lambda: (None, "store_absent")
        ),
    ):
        yield real_lookup


@pytest.fixture(scope="session", autouse=True)
def _this_app_provides_the_core_seams():
    """Make this app's seam providers the ones core's callers reach, for the session.

    The pinned Kiro Crew still ships the built-in, whose ``seams.py`` registers the
    same seams under the same app id the first time any seam is looked up, so the
    app's own ``ctx.seams`` registration is refused there, by design, and the
    built-in's provider keeps answering. That load is forced first, and this
    repository's providers then take its place under the same id through Kiro Crew's
    registry module, as the built-in's own ``seams.py`` registers, so core's callers
    of the account policy reach the code under test. The test suite may name that
    module; the backend never does (``tests/test_no_host_imports.py``).
    """
    from kiro_crew.apps import seams as host_seams

    from backend import seams

    host_seams.provider(host_seams.SEAM_AWS_ACCOUNT_POLICY)
    for seam, provider in seams.PROVIDERS.items():
        host_seams.register(seam, seams.APP_ID, provider)
    assert host_seams.aws_account_policy() is seams.PROVIDERS["aws_account_policy"]
    yield
