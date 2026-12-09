"""Every value and helper this app copies from Kiro Crew equals the pinned Kiro Crew's.

The built-in read these from the gateway. The app keeps its own copies
(``backend/aws_values.py``, ``backend/_facade_mirror.py``, ``backend/loop_lock.py`` and
``backend/body_numbers.py``), so it reaches the host for none of them. Kiro Crew is a
pinned test dependency (``tests/requirements.txt``), so each copy is compared here with
the pinned original:

* data is compared for equality: the consent ids, the profile and region patterns, the
  default region, the drive's tag, the consent card's wording, and the TLS-only
  bucket-policy statement, byte for byte as the drive serializes it into the policy;
* the facade mirror is compared as code;
* every other helper is driven through the same inputs as the original and must give
  the same answers. ``trimmed_stderr`` is the one helper that differs by design: it
  scrubs through the backend SDK's outbound pass where the engine calls the gateway's
  redactor directly, so it answers as the engine's on text with nothing to remove, and
  on a credential it must remove what the engine removes, before the cut.

A failure here means Kiro Crew changed one of them: update the copy, never the
comparison.
"""

from __future__ import annotations

import ast
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from backend import _facade_mirror, aws_values, body_numbers, loop_lock, routes, storage
from kiro_crew import _facade_mirror as host_facade_mirror
from kiro_crew import aws_consent
from kiro_crew import loop_lock as host_loop_lock
from kiro_crew.dashboard import body_numbers as host_body_numbers
from kiro_crew.apps import backend_sdk
from kiro_crew.deploy import engine
from kiro_crew.deploy import profiles as deploy_profiles
from kiro_crew.platform import context
from kiro_crew.testing.synthetic_credentials import aws_secret, github_classic

# ---------------------------------------------------------------------------
# Data: the consent gate's
# ---------------------------------------------------------------------------


def test_the_consent_ids_are_the_gates_own():
    assert aws_values.SERVICE_S3 == aws_consent.SERVICE_S3 == "s3"
    assert aws_values.SERVICE_COST_EXPLORER == aws_consent.SERVICE_COST_EXPLORER == "ce"
    assert {aws_values.SERVICE_S3, aws_values.SERVICE_COST_EXPLORER} <= set(
        aws_consent.GATED_SERVICES
    )


def test_the_paid_services_are_the_aws_cli_seams_own():
    from kiro_crew.apps import aws_cli_sdk

    assert aws_values.PAID_SERVICES == aws_cli_sdk.PAID_SERVICES


#: Names on both sides of the profile pattern's edges: the leading character, the
#: charset, the length cap and a trailing newline.
_PROFILE_NAMES = (
    "dev",
    "a",
    "Dev.prod_1+x@y=z-2",
    "0lead",
    "-dash-first",
    "_under-first",
    ".dot-first",
    "",
    "dev\n",
    "dev x",
    "dev;id",
    "dev$HOME",
    "dév",
    "x" * 128,
    "x" * 129,
)


def test_the_profile_pattern_is_the_consent_gates():
    assert aws_values.PROFILE_RE.pattern == aws_consent._PROFILE_RE.pattern
    assert aws_values.PROFILE_RE.flags == aws_consent._PROFILE_RE.flags
    for name in _PROFILE_NAMES:
        assert bool(aws_values.PROFILE_RE.match(name)) is bool(
            aws_consent._PROFILE_RE.match(name)
        ), repr(name)


@pytest.mark.parametrize("profile", ["", "dev", "kirocrew-drive"])
def test_the_credential_source_wording_is_the_gates(profile: str):
    assert aws_values.credential_source(profile) == aws_consent.credential_source(profile)


# ---------------------------------------------------------------------------
# Data: the deploy profile registry's and the deploy engine's
# ---------------------------------------------------------------------------


def test_the_region_pattern_is_the_profile_registrys():
    assert aws_values.REGION_RE.pattern == deploy_profiles._REGION_RE.pattern
    assert aws_values.REGION_RE.flags == deploy_profiles._REGION_RE.flags
    for region in (
        "us-west-2",
        "eu-central-1",
        "us-gov-west-1",
        "cn-north-1",
        "",
        "us-west",
        "US-WEST-2",
        "us-west-2;x",
    ):
        assert bool(aws_values.REGION_RE.match(region)) is bool(
            deploy_profiles._REGION_RE.match(region)
        ), repr(region)


def test_the_default_region_is_the_engines_and_the_registrys():
    assert aws_values.DEFAULT_REGION == engine.DEFAULT_REGION == deploy_profiles.DEFAULT_REGION


def test_the_drive_tag_and_the_tls_statement_id_are_the_engines():
    assert aws_values.TAG_MANAGED == engine.TAG_MANAGED
    assert aws_values.DENY_INSECURE_TRANSPORT_SID == engine.DENY_INSECURE_TRANSPORT_SID


@pytest.mark.parametrize(
    "args",
    [
        ("kirocrew-drive-0123456789ab",),
        ("b", "aws"),
        ("b", "aws-us-gov"),
        ("b", "aws-cn"),
    ],
)
def test_the_tls_only_statement_is_byte_equal_to_the_engines(args: tuple[str, ...]):
    ours = aws_values.deny_insecure_transport_statement(*args)
    theirs = engine.deny_insecure_transport_statement(*args)
    # As ``ensure_tls_only_policy`` serializes it into the bucket policy, key order
    # included: a statement that differed in any byte would be a different policy.
    assert json.dumps(ours).encode("utf-8") == json.dumps(theirs).encode("utf-8")
    assert ours == theirs


# ---------------------------------------------------------------------------
# Helpers, driven through the same inputs as the originals
# ---------------------------------------------------------------------------


def _outcome(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[str, Any]:
    """What a call answers: its value, or its exception's type and message."""
    try:
        return ("value", fn(*args, **kwargs))
    except Exception as exc:  # noqa: BLE001 - the exception IS the answer compared
        return (type(exc).__name__, str(exc))


#: The JSON body values a handler meets: numbers, numeric strings, the infinite
#: floats ``json.loads`` makes of ``1e999``, NaN, and the wrong types.
_BODY_VALUES = (
    0,
    86400,
    -3,
    "12",
    " 8 ",
    "-4",
    3.9,
    True,
    json.loads("1e999"),
    json.loads("-1e999"),
    float("nan"),
    None,
    "",
    "abc",
    "1e999",
    "1.5",
    [],
    {},
)


def test_body_int_answers_as_the_hosts():
    for value in _BODY_VALUES:
        assert _outcome(body_numbers.body_int, value) == _outcome(
            host_body_numbers.body_int, value
        ), repr(value)


#: CLI stderr with nothing in it to remove, so both sides must answer it byte for byte.
_PLAIN_STDERR = (
    "",
    "   \n",
    "An error occurred (AccessDenied) when calling the ListBuckets operation\n",
    "x" * 300,
)


def _credential_stderr() -> list[tuple[str, str]]:
    """CLI stderr carrying a credential, with the credential planted in it."""
    straddling = github_classic(seed=21)
    padded = github_classic(seed=22)
    aws_key = aws_secret(seed=23)
    return [
        # A credential the naive ``[:200]`` would cut in half.
        ("x" * 189 + " " + straddling + " trailing context", straddling),
        ("  token " + padded + "  ", padded),
        (f"aws_secret_access_key = {aws_key}", aws_key),
    ]


def test_trimmed_stderr_answers_as_the_engines():
    for err in _PLAIN_STDERR:
        for limit in (200, 40):
            assert aws_values.trimmed_stderr(err, limit=limit) == engine._trimmed_stderr(
                err, limit=limit
            ), (err[:20], limit)


def test_trimmed_stderr_removes_what_the_engine_removes_before_the_cut():
    for index, (err, secret) in enumerate(_credential_stderr()):
        start = err.strip().index(secret)
        # The engine removes it, so the copy must as well, at either limit.
        assert secret not in engine._trimmed_stderr(err, limit=len(err)), index
        for limit in (200, 40, len(err)):
            out = aws_values.trimmed_stderr(err, limit=limit)
            assert len(out) <= limit, (index, limit)
            assert secret not in out, (index, limit)
        # Cut INSIDE the credential: had the cut come first, the head of the token
        # before the limit would be the last thing in the result.
        for cut in (10, len(secret) // 2, len(secret) - 1):
            limit = start + cut
            out = aws_values.trimmed_stderr(err, limit=limit)
            assert len(out) <= limit, (index, limit)
            assert secret[:cut] not in out, (index, limit)
            assert secret[:10] not in out, (index, limit)


@pytest.mark.parametrize(
    "failure",
    [context.PlatformCompositionError("companion did not compose"), RuntimeError("other")],
    ids=["composition", "other"],
)
def test_trimmed_stderr_withholds_what_the_scrub_cannot_run_over(monkeypatch, failure):
    # Each caller raises the result inside an ``AWSError`` its handler catches as one,
    # so the scrub failing must not raise a different type out of here -- and the
    # stderr it could not scrub must not be returned in its place.
    def _boom(_text: str) -> Any:
        raise failure

    monkeypatch.setattr(backend_sdk, "scrub_outbound", _boom)
    for err, secret in _credential_stderr():
        out = aws_values.trimmed_stderr(err)
        assert out == aws_values.STDERR_WITHHELD
        assert secret not in out
    assert aws_values.trimmed_stderr("x" * 300, limit=10) == aws_values.STDERR_WITHHELD[:10]


def test_the_withheld_text_is_the_gateways_own_wording():
    from backend import backup

    assert aws_values.STDERR_WITHHELD == context.LOG_WITHHELD_PLACEHOLDER
    assert aws_values.STDERR_WITHHELD == backup.LOG_WITHHELD_PLACEHOLDER


_INSTANT = datetime(2026, 3, 4, 5, 6, 7, 891011, tzinfo=timezone.utc)


class _FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return _INSTANT.astimezone(tz)


def test_now_iso_answers_as_the_profile_registrys(monkeypatch):
    monkeypatch.setattr(aws_values, "datetime", _FrozenClock)
    monkeypatch.setattr(deploy_profiles, "datetime", _FrozenClock)
    assert aws_values.now_iso() == deploy_profiles.now_iso() == "2026-03-04T05:06:07+00:00"


def _lock_trace(cls: type) -> list[tuple[Any, ...]]:
    """One lock's answers through two loops in turn, then through two live loops."""
    trace: list[tuple[Any, ...]] = []
    lock = cls()
    trace.append(("outside any loop", lock.locked()))

    async def _first() -> None:
        trace.append(("before acquire", lock.locked()))
        trace.append(("acquire", await lock.acquire()))
        trace.append(("held", lock.locked()))
        lock.release()
        trace.append(("released", lock.locked()))
        async with lock:
            trace.append(("inside async with", lock.locked()))
        trace.append(("after async with", lock.locked()))
        await lock.acquire()  # left held as this loop closes

    asyncio.run(_first())
    # A closed loop's lock is swept, so the one left held no longer reads as held.
    trace.append(("outside, after a loop closed holding it", lock.locked()))

    async def _second() -> None:
        trace.append(("a fresh loop, before acquire", lock.locked()))
        trace.append(("release before acquire", _outcome(lock.release)))
        async with lock:
            trace.append(("a fresh loop, held", lock.locked()))

    asyncio.run(_second())
    trace.append(("warned after loops in turn", lock._warned))

    shared = cls()

    async def _take() -> bool:
        async with shared:
            return shared.locked()

    loop_a, loop_b = asyncio.new_event_loop(), asyncio.new_event_loop()
    try:
        trace.append(("loop a", loop_a.run_until_complete(_take()), shared._warned))
        # Loop a is still alive: a second live loop is warned about once.
        trace.append(("loop b, a alive", loop_b.run_until_complete(_take()), shared._warned))
    finally:
        loop_a.close()
        loop_b.close()
    trace.append(("outside, both closed", shared.locked()))
    return trace


def test_the_loop_bound_lock_answers_as_the_hosts():
    assert _lock_trace(loop_lock.LoopBoundLock) == _lock_trace(host_loop_lock.LoopBoundLock)


# ---------------------------------------------------------------------------
# The facade mirror, compared as code
# ---------------------------------------------------------------------------


def _code_below_the_docstring(path: str) -> str:
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    first = tree.body[0]
    assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
    assert isinstance(first.value.value, str), "the module opens with its docstring"
    tree.body = tree.body[1:]
    return ast.dump(tree)


def test_the_facade_mirror_is_the_pinned_code():
    assert _code_below_the_docstring(_facade_mirror.__file__) == _code_below_the_docstring(
        host_facade_mirror.__file__
    )


def test_both_facades_run_on_this_apps_mirror():
    assert type(routes) is _facade_mirror.MirroredModule
    assert type(storage) is _facade_mirror.MirroredModule
