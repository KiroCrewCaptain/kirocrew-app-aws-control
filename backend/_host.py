"""Every place this app reaches into the Kiro Crew gateway, in one module.

An installed app's Python runs inside the gateway process. No other module under
``backend/`` names a ``kiro_crew`` module (``tests/test_no_host_imports.py``); what
the app takes from the gateway comes through this file, from two public surfaces only.

1. **App Kit seams**, read off the hook context with ``getattr`` (feature-detected).
   The context is bound once per enable (:func:`bind`, from ``on_startup`` and from
   ``register_routes``), because the built-in's modules call these from deep inside
   the domain code, far from any handler:

   - ``hooks.routes`` records: :class:`Route`, a local frozen dataclass a level-1
     ``RouteRegistry`` accepts structurally;
   - ``ctx.lifecycle.is_enabled()`` (level 2), as :func:`is_app_enabled`: the app's
     own on/off switch, which every route checks first. Without it the app reads as
     off and every route refuses;
   - ``ctx.require_owner(request, operation)`` (level 1), as :func:`require_owner`:
     the host's owner gate. Without it every caller is refused, the owner included;
   - ``ctx.is_restricted_session(request)`` (level 22), as
     :func:`is_restricted_session`: the host's memory write gate, which every write
     asks about the session the request names. Without it a request that names a
     session is refused;
   - ``ctx.job`` (``permissions.jobs``), as :func:`get_sdk`: the durable-jobs runtime
     the backups run on. Without it no backup can start;
   - ``ctx.audit.record`` (level 0), as :func:`sel` ``().log_api_access``. Rows read
     caller ``app:aws-control`` and operation ``aws-control.<verb>``;
   - ``ctx.data_dir``, as :func:`app_data_dir`. Before a hook bound the context
     there is none, and the read is refused;
   - ``ctx.aws_cli`` (level 33), as :func:`aws_cli`: the AWS CLI through the gateway's
     chokepoint. Every call is :func:`run_aws` or :func:`_checked`; a file the CLI reads
     or writes is in a directory its ``staging`` cut. Its identity probe is
     :func:`probe_identity`, and its paid-service consent is :func:`authorize` on the
     event loop and :func:`authorize_from_thread` on a job thread, each keeping the
     ticket for the calls the same task makes (:func:`consent_scope`). Its
     ``harden_bucket`` (level 51) locks down the drive bucket the same seam just
     created. Without the seam every AWS call is refused;
   - ``ctx.aws_profiles`` (level 39, ``permissions.hostData`` ``awsProfiles.*``), as
     :func:`aws_profiles`: the key registry, read, added to and removed from by the
     gateway under the registry's own lock, the AWS CLI's profile names, and the
     drive-tier IAM policy text;
   - ``ctx.artifact_library`` (level 39, ``hostData`` ``artifacts.read``), as
     :func:`artifact_library`: the artifact library, listed and read, never written;
   - ``ctx.host_exports`` (level 41, ``hostData`` ``export.*``), as
     :func:`host_exports`: the redacted copies of the person's data the gateway makes
     itself and writes into this app's own ``exports`` folder. The snapshot backup
     archives its ``snapshot()``, and the sessions archive its ``sessions()``;
   - ``ctx.seams`` (level 66), as :func:`core_seams`: where ``on_startup`` registers
     the account policy core asks this app for (``backend/seams.py``), under this
     context's own app id and for this load only. :func:`seam_holder` reads which app
     holds a seam from the gateway's refusal.

   - ``ctx.app_token()`` and ``ctx.gateway_origin()`` (level 5), read by
     ``backend/notify.py`` for the one gateway route this app calls, its own
     notifications. Without them no note is sent and nothing else changes.

2. **The backend SDK**, ``kiro_crew.apps.backend_sdk`` (:data:`SDK`), the one host
   module this file names, read by name (:data:`HOST_IMPORTS`): the error classes the
   gateway's seams raise (``AWSError``, the artifact library's not-found one, the
   durable-jobs two), the atomic write, the app's own bounded pool the backup state
   writes run on (``blocking_pool``, level 68, ``backend/state_pool.py``), the lock
   and link helpers, the no-reparse open and the ownership check the staged archive
   is pinned with, the publish governance answer, the outbound scrub
   (``scrub_outbound``) and the two content checks a Library push must pass. Each is
   the gateway's own object or a call-time delegate to it. A name is resolved from
   the running gateway when it is read, with a stand-in for a gateway that lacks it. **Every stand-in refuses**: a missing
   function raises :class:`HostUnavailable`, and a missing exception type is a
   subclass of it. :func:`missing` names what this gateway did not provide;
   ``register_routes`` then serves only refusals and ``on_startup`` starts nothing
   (``ctx.health`` names the gap). PORTING.md lists each name with what it replaced.

What the built-in took from the gateway that is plain data, or a helper with no policy
of its own, is not read here at all: the consent ids, the profile and region patterns,
the drive's tag and TLS-only statement, the facade mirror, the per-loop lock and the
body integer are the app's own copies (``aws_values``, ``_facade_mirror``,
``loop_lock``, ``body_numbers``), held equal to the pinned Kiro Crew's by
``tests/test_copied_host_values.py``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import importlib
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Iterator, Mapping

from aiohttp import web

from .aws_values import PAID_SERVICES

#: Must equal ``app.json`` ``name``.
APP_NAME = "aws-control"

#: The App Kit seam level this app is written against. Its newest seam is the backend
#: SDK's ``blocking_pool`` (level 68), the app's own pool for the backup state writes;
#: below it are ``ctx.seams`` (66), where the account policy is registered, the
#: backend SDK's error classes the AWS CLI and host-data seams raise (61),
#: ``ctx.aws_cli.harden_bucket`` (51), ``ctx.host_exports`` (41),
#: ``ctx.is_restricted_session`` (22) and ``ctx.lifecycle`` (2).
REQUIRED_SDK_LEVEL = 68

#: The level from which ``ctx.require_owner`` takes ``host_only``. The app runs below it.
HOST_ONLY_SDK_LEVEL = 115

logger = logging.getLogger(f"kirocrew.app.{APP_NAME}")

Handler = Callable[[web.Request, Any], Awaitable[web.StreamResponse]]


@dataclass(frozen=True)
class Route:
    """One ``hooks.routes`` record, accepted structurally by the gateway."""

    method: str
    path: str
    handler: Handler


class HostUnavailable(RuntimeError):
    """The running gateway does not provide a host function this work needs."""


# ── the bound hook context ──

_ctx: Any = None

#: The gateway's event loop, the one ``ctx.aws_cli.authorize`` must be awaited on, as
#: :func:`bind` last saw it running. A job thread has no loop of its own and reaches
#: this one through :func:`authorize_from_thread`.
_gateway_loop: asyncio.AbstractEventLoop | None = None


def bind(ctx: Any) -> None:
    """Make *ctx* the context the domain modules read their seams from.

    Called on the gateway's loop from ``on_startup``, which is where the loop a job
    thread authorizes on is learned. A call with no running loop keeps the one known.
    """
    global _ctx, _gateway_loop
    _ctx = ctx
    try:
        _gateway_loop = asyncio.get_running_loop()
    except RuntimeError:
        pass


def context() -> Any:
    """The bound hook context, or ``None`` before a hook ran."""
    return _ctx


def sdk_level(ctx: Any = None) -> int:
    """The seam level the gateway reports; 0 for a gateway that predates the field."""
    level = getattr(ctx if ctx is not None else _ctx, "sdk_level", 0)
    return level if isinstance(level, int) and not isinstance(level, bool) else 0


def is_app_enabled(name: str = APP_NAME) -> bool:
    """Whether this app is installed and switched on (``ctx.lifecycle.is_enabled``).

    Blocking (a file read), so the routes call it through ``asyncio.to_thread``, as
    the built-in called the host's ``is_app_enabled``. No bound context, no
    lifecycle seam, a seam that raises, or a name other than this app's: off.
    """
    if name != APP_NAME:
        return False
    lifecycle = getattr(_ctx, "lifecycle", None)
    check = getattr(lifecycle, "is_enabled", None)
    if not callable(check):
        return False
    try:
        return check() is True
    except Exception:  # noqa: BLE001 - an unreadable switch reads as off
        logger.warning(
            "aws-control: the lifecycle seam failed; treating the app as off", exc_info=True
        )
        return False


def _owner_denied() -> web.Response:
    return web.json_response(
        {"error": "owner authorization required", "code": "owner_only"}, status=403
    )


async def require_owner(
    request: web.Request, operation: str, *, host_only: bool = False
) -> web.StreamResponse | None:
    """``None`` when the caller is the dashboard owner, else the refusal to return.

    *host_only* asks for the machine's owner alone. A gateway below
    :data:`HOST_ONLY_SDK_LEVEL` does not know the argument and gets the plain call. That
    is on purpose: Kiro Crew 0.17.0's own routes ask no more, and a refusal there would
    take the setting from its owner too.

    *operation* is bare (``"access"``): the host prefixes the app's name when it
    audits a denial. A gateway without the seam refuses everyone.
    """
    gate = getattr(_ctx, "require_owner", None)
    if not callable(gate):
        return _owner_denied()
    if host_only and sdk_level() >= HOST_ONLY_SDK_LEVEL:
        return await gate(request, operation, host_only=True)
    return await gate(request, operation)


#: The header a request names its session in, as the gateway spells it.
SESSION_KEY_HEADER = "X-Session-Key"


async def is_restricted_session(request: web.Request) -> bool:
    """Whether *request*'s session must not change anything (``ctx.is_restricted_session``).

    Every write asks this first. A request that names no session (no ``X-Session-Key``,
    or only whitespace in it; the app's own page sends none) is not asked about one and
    is not restricted, which is also what the host's restricted-mode predicate answers
    for it. A request that names one is judged by the host's memory write gate (App Kit
    level 22), both halves in its order: a key no live or saved session owns, a saved
    private mode, an incognito or guest session, an inherited non-persistent mode, a
    restricted slot and a channel conversation marked private are restricted, each
    decision leaving its own Security Event Log row. Fails closed: a context without
    the seam, a check that raises, and any answer but ``False`` are restricted.
    """
    key = request.headers.get(SESSION_KEY_HEADER, "")
    if not (isinstance(key, str) and key.strip()):
        return False
    check = getattr(_ctx, "is_restricted_session", None)
    if not callable(check):
        return True
    try:
        return (await check(request)) is not False
    except Exception:  # noqa: BLE001 - an unjudged session is a restricted one
        logger.warning(
            "aws-control: the session check failed; treating the session as restricted",
            exc_info=True,
        )
        return True


def get_sdk(name: str = APP_NAME) -> Any:
    """The bound context's durable-jobs SDK (``ctx.job``), or ``None``.

    The built-in looked the SDK up by app name in the host's registry, so a re-enable
    (a fresh context, a fresh SDK) was picked up on the next wake. Rebinding the
    context on every enable does the same here.
    """
    if name != APP_NAME:
        return None
    return getattr(_ctx, "job", None)


def aws_profiles() -> Any:
    """``ctx.aws_profiles``: the key registry, through the gateway (App Kit level 39).

    The gateway puts it on the context of an app whose manifest declares
    ``permissions.hostData`` ``awsProfiles.read`` or ``awsProfiles.edit``, and every call
    re-reads the owner's approval and enable. A refusal is a ``PermissionError`` whose
    ``reason`` names it, raised having read or written nothing. Blocking, so a caller on
    the event loop runs it through ``asyncio.to_thread``. A context without the seam
    refuses, as a missing host function did.
    """
    seam = getattr(_ctx, "aws_profiles", None)
    if seam is None:
        raise HostUnavailable("this Kiro Crew does not provide ctx.aws_profiles")
    return seam


def artifact_library() -> Any:
    """``ctx.artifact_library``: the artifact library, read-only (App Kit level 39).

    On the context of an app that declares ``permissions.hostData`` ``artifacts.read``.
    It refuses the way :func:`aws_profiles` does, raises the backend SDK's
    ``ArtifactNotFoundError`` for a slug the library does not hold, and is blocking. A
    context without the seam refuses.
    """
    seam = getattr(_ctx, "artifact_library", None)
    if seam is None:
        raise HostUnavailable("this Kiro Crew does not provide ctx.artifact_library")
    return seam


def host_exports() -> Any:
    """``ctx.host_exports``: redacted copies the gateway makes for this app (App Kit level 41).

    On the context of an app whose manifest declares a ``permissions.hostData``
    ``export.*`` entry. The gateway builds each copy itself, redacts it every time, and
    writes the finished archive into ``<ctx.data_dir>/exports/`` through a pinned,
    exclusive, no-follow create; the app names no path. Every call re-reads the owner's
    approval of the entry and the app's enable, and a refusal is a ``PermissionError``
    whose ``reason`` names it, raised having written nothing. Blocking and long: call
    it off the event loop. A context without the seam refuses, as a missing host
    function did.
    """
    seam = getattr(_ctx, "host_exports", None)
    if seam is None:
        raise HostUnavailable("this Kiro Crew does not provide ctx.host_exports")
    return seam


def core_seams() -> Any:
    """``ctx.seams``: where this app fills a seam core declares (App Kit level 66), or ``None``.

    ``register(seam, provider)`` makes *provider* core's answer to *seam* under this
    context's own app id, until a disable, an update or an uninstall unloads this load.
    It raises ``ValueError`` for a seam core does not declare, and ``PermissionError``
    when another holder has the seam (another app, or this app's own built-in copy, which
    keeps answering) or when this context's load was unloaded since it was built.
    Nothing is registered then. A context without the seam answers ``None``.
    """
    seam = getattr(_ctx, "seams", None)
    return seam if callable(getattr(seam, "register", None)) else None


#: ``ctx.seams.register``'s refusal of a seam another holder has, as its whole message
#: (``seams.register_from_context``): the gateway's ``PermissionError`` carries no field
#: naming the holder, so :func:`seam_holder` reads it from this wording alone.
_HELD_BY = re.compile(r"seam '(?P<seam>[^'\\]+)' is already provided by app '(?P<app>[^'\\]+)'")


def seam_holder(refusal: BaseException, seam: str) -> str | None:
    """The app that holds *seam*, when *refusal* is ``ctx.seams.register`` saying so.

    ``None`` for any other refusal: one for another seam, the refusal of a context whose
    load was unloaded, and wording this app does not know, which the caller reports as a
    refusal it cannot place. A ``PermissionError`` with one string argument that is the
    whole of the gateway's sentence is the only one read.
    """
    if not isinstance(refusal, PermissionError) or len(refusal.args) != 1:
        return None
    message = refusal.args[0]
    match = _HELD_BY.fullmatch(message) if isinstance(message, str) else None
    if match is None or match["seam"] != seam:
        return None
    return match["app"]


#: The refusals of a gateway seam that mean a permission waits for the owner: an update
#: added it and the owner has not approved it yet (``not_approved``), or the manifest in
#: force does not declare it (``not_declared``).
_APPROVAL_REFUSALS = frozenset({"not_approved", "not_declared"})


def waits_for_approval(exc: BaseException | None) -> bool:
    """Whether *exc*, or the refusal it was raised from, is a permission that waits."""
    while exc is not None:
        if isinstance(exc, PermissionError):
            return getattr(exc, "reason", None) in _APPROVAL_REFUSALS
        exc = exc.__cause__
    return False


def aws_cli() -> Any:
    """``ctx.aws_cli``: the AWS CLI through the gateway's chokepoint (App Kit level 33).

    The gateway puts it on the context of an app whose manifest declares
    ``permissions.awsCli``, the operations of its frozen table this app runs. Every
    call re-reads the owner's approval of that operation and the app's enable, checks
    the argv against the table, appends ``--profile`` and ``--region`` itself, and
    writes one audit row, allowed or denied. A paid-service call (``s3``, ``s3api``,
    ``ce``) also needs the consent ticket :func:`authorize` keeps. A refusal raises
    its ``Refused`` (a ``PermissionError`` carrying ``reason``), having run nothing.
    A context without the seam refuses, as a missing host function did.
    """
    seam = getattr(_ctx, "aws_cli", None)
    if seam is None:
        raise HostUnavailable("this Kiro Crew does not provide ctx.aws_cli")
    return seam


#: The probe's answer for a profile or region the gateway will not pass to the CLI:
#: the consent gate's own wording, which the built-in's probe answered with.
INVALID_TARGET_DETAIL = "The configured AWS profile or region is not valid."
_INVALID_TARGET_REASONS = frozenset({"invalid_profile", "invalid_region"})


@dataclass(frozen=True)
class UnverifiedIdentity:
    """An identity probe the gateway did not run, shaped as its answer is."""

    ok: bool = False
    account: str = ""
    arn: str = ""
    detail: str = ""


async def probe_identity(profile: str, region: str, *, refresh: bool = False) -> Any:
    """Which account *profile* resolves to: ``ctx.aws_cli.probe_identity`` (level 33).

    The free ``sts:GetCallerIdentity`` the consent cards show, cached briefly by the
    gateway unless *refresh*. A profile or region the gateway refuses as malformed
    answers unverified, with the wording the built-in's probe used; any other refusal
    (the operation not approved, the app off) raises, having run nothing.
    """
    try:
        return await aws_cli().probe_identity(profile, region, refresh=refresh)
    except PermissionError as exc:
        if getattr(exc, "reason", None) in _INVALID_TARGET_REASONS:
            return UnverifiedIdentity(detail=INVALID_TARGET_DETAIL)
        raise


# ── paid-service consent: the gateway's tickets, kept per task ──

#: How long :func:`authorize_from_thread` waits for the gateway's answer: its grant
#: reads and the live identity probe, whose own budget is 15 seconds.
AUTHORIZE_TIMEOUT_SECS = 60.0

#: consent service -> (the gateway's ticket, when this app received it), for the task
#: or thread inside one :func:`consent_scope`. ``None`` outside every scope, where no
#: ticket is kept. Never mutated in place: a copy is set, so a thread that copied the
#: context never sees another task's ticket.
_TICKETS: contextvars.ContextVar[Mapping[str, tuple[Any, float]] | None] = contextvars.ContextVar(
    "aws_control_consent_tickets", default=None
)


@contextlib.contextmanager
def consent_scope() -> Iterator[None]:
    """Keep the tickets :func:`authorize` issues for the calls inside this block.

    Opened by every route and by the backup runner, so a ticket serves only the
    request or run that asked for it, and is gone when it ends.
    """
    token = _TICKETS.set(MappingProxyType({}))
    try:
        yield
    finally:
        _TICKETS.reset(token)


def _hold(service: str, ticket: Any) -> None:
    held = _TICKETS.get()
    if held is None or ticket is None:
        return
    _TICKETS.set(MappingProxyType({**held, service: (ticket, time.monotonic())}))


async def authorize(service: str, profile: str, region: str) -> Any:
    """``ctx.aws_cli.authorize``: a consent ticket for *service*, or ``None``.

    The operator's recorded grant for *profile* and *region* and a live check that the
    profile still resolves to the account it names, made by the gateway, which logs
    and audits a refusal itself. Awaited on the gateway's loop; the ticket is kept in
    the current :func:`consent_scope` for the paid calls that follow.
    """
    ticket = await aws_cli().authorize(service, profile=profile, region=region)
    _hold(service, ticket)
    return ticket


def authorize_from_thread(service: str, profile: str, region: str) -> Any:
    """:func:`authorize` from a job thread, on the gateway's loop; ``None`` refuses.

    ``ctx.aws_cli.authorize`` must run on the gateway's loop, and a job thread has
    none, so the coroutine is handed to that loop (``run_coroutine_threadsafe``) and
    this thread waits for its answer, at most :data:`AUTHORIZE_TIMEOUT_SECS`. Fails
    closed: no loop known or running, a call from the loop's own thread (which would
    wait on itself), a timeout or any error answers ``None``, as no grant does.
    """
    loop = _gateway_loop
    if loop is None or loop.is_closed() or not loop.is_running():
        logger.warning("aws-control: no gateway loop to authorize %s on; refused", service)
        return None
    try:
        on_loop = asyncio.get_running_loop() is loop
    except RuntimeError:
        on_loop = False
    if on_loop:
        logger.warning("aws-control: %s authorized from the loop's own thread; refused", service)
        return None
    try:
        seam = aws_cli()
        future = asyncio.run_coroutine_threadsafe(
            seam.authorize(service, profile=profile, region=region), loop
        )
    except Exception:  # noqa: BLE001 - no ticket is the only answer a failure may give
        logger.warning("aws-control: %s consent could not be asked; refused", service)
        return None
    try:
        ticket = future.result(AUTHORIZE_TIMEOUT_SECS)
    except concurrent.futures.TimeoutError:
        future.cancel()
        logger.warning("aws-control: %s consent did not answer in time; refused", service)
        return None
    except Exception:  # noqa: BLE001 - as above
        logger.warning("aws-control: %s consent could not be checked; refused", service)
        return None
    _hold(service, ticket)
    return ticket


# ── the CLI call: the gateway's run and checked, under the task's ticket ──

#: How old a kept ticket may be before a paid call asks the gateway for a new one. Its
#: tickets last 900 seconds (``TICKET_TTL_SECS``), so a call that starts near the end
#: of one still has a minute before it lapses.
RENEW_AFTER_SECS = 840.0


def _ticket(service: str, profile: str, region: str) -> Any:
    """The ticket a paid call of *service* under *profile* and *region* runs on.

    The one :func:`consent_scope` keeps for this profile (and, when *region* is given,
    this region), while it is younger than :data:`RENEW_AFTER_SECS`; otherwise a new one
    from :func:`authorize_from_thread`, asked for the kept ticket's region when the call
    names none. ``None`` when the gateway issues none, so the call is refused there.
    """
    held = _TICKETS.get() or {}
    kept = held.get(service)
    if kept is not None:
        ticket, received = kept
        same_profile = getattr(ticket, "profile", None) == profile
        if same_profile and region in ("", getattr(ticket, "region", None)):
            if time.monotonic() - received < RENEW_AFTER_SECS:
                return ticket
            region = region or getattr(ticket, "region", "") or ""
    return authorize_from_thread(service, profile, region)


def run_aws(
    args: list[str],
    profile: str,
    timeout: int = 30,
    *,
    region: str = "",
    staging: Any = None,
) -> tuple[int, str, str]:
    """``ctx.aws_cli.run``: ``aws <args>`` under *profile*; ``(returncode, stdout, stderr)``.

    The gateway appends ``--profile`` and ``--region`` itself, so *args* carry neither:
    *region* is the call's region (``""`` the profile's own). A paid service's call
    (``s3``, ``s3api``, ``ce``) carries the ticket :func:`_ticket` picks and runs in its
    region. *staging* is the live ``ctx.aws_cli.staging`` directory holding the call's
    ``--body`` or output file. Blocking: call it off the event loop. A refusal raises
    the seam's ``Refused`` (a ``PermissionError``), having run nothing.
    """
    seam = aws_cli()
    service = PAID_SERVICES.get(args[0]) if args else None
    consent = _ticket(service, profile, region) if service else None
    return seam.run(args, profile, timeout, region=region, staging=staging, consent=consent)


def _checked(
    args: list[str],
    profile: str,
    *,
    action: str,
    timeout: int = 30,
    region: str = "",
    staging: Any = None,
) -> str:
    """``ctx.aws_cli.checked``: :func:`run_aws`, raising ``AWSError`` on a non-zero exit.

    The stdout of a call that succeeded. The failure text is the gateway's: the CLI's
    stderr, redacted and then trimmed, with an IAM hint naming *action* only for an
    authorization error.
    """
    seam = aws_cli()
    service = PAID_SERVICES.get(args[0]) if args else None
    consent = _ticket(service, profile, region) if service else None
    return seam.checked(
        args,
        profile,
        action=action,
        timeout=timeout,
        region=region,
        staging=staging,
        consent=consent,
    )


def app_data_dir(name: str = APP_NAME) -> Path:
    """This app's data directory: ``ctx.data_dir``.

    Every read runs inside a route or a hook, after :func:`bind`. Before a context is
    bound, or on one without a ``data_dir``, there is no directory to name, so the read
    is refused rather than guessed.
    """
    if name != APP_NAME:
        raise HostUnavailable(f"{APP_NAME} has no data directory for {name!r}")
    data_dir = getattr(_ctx, "data_dir", None)
    if isinstance(data_dir, Path):
        return data_dir
    raise HostUnavailable("no hook context with a data directory is bound yet")


class _Audit:
    """``sel().log_api_access(...)`` over ``ctx.audit.record``.

    The built-in's call sites keep their shape. ``caller`` and ``source`` are
    dropped: the host attributes the row to this app itself (``app:aws-control``),
    so an app cannot write a row as anyone else. The built-in's ``aws_control.``
    operation prefix is dropped too, because the host namespaces the operation with
    the app's own name. Never raises, like the SEL write it replaces.
    """

    def log_api_access(
        self,
        *,
        operation: str,
        outcome: str,
        resources: str = "",
        error: str = "",
        caller: str = "",
        source: str = "",
        **_extra: Any,
    ) -> None:
        audit = getattr(_ctx, "audit", None)
        record = getattr(audit, "record", None)
        if not callable(record):
            logger.warning("aws-control: no audit seam; an audit row was not written")
            return
        op = operation.removeprefix("aws_control.")
        try:
            record(op, outcome, resources=resources, error=error)
        except Exception:  # noqa: BLE001 - auditing must not break the operation
            logger.debug("aws-control: audit record failed", exc_info=True)


_AUDIT = _Audit()


def sel() -> _Audit:
    """The audit writer (the name the built-in's call sites use)."""
    return _AUDIT


# ── the backend SDK, read by name ──

#: The public backend SDK package, the one host module this app names.
SDK = "kiro_crew.apps.backend_sdk"

#: module -> the names this app uses from it, each a function or a class, exactly as a
#: ``from <module> import <name>`` reads it. The backend SDK is the only row.
HOST_IMPORTS: dict[str, tuple[str, ...]] = {
    SDK: (
        "AWSError",
        "ArtifactNotFoundError",
        "JobError",
        "UnknownJobKind",
        "atomic_write",
        "blocking_pool",
        "contains_credential_finding",
        "contains_exfiltration_url",
        "file_lock",
        "is_link_or_junction",
        "open_file_no_reparse",
        "open_lock_file",
        "publish_denied_reason",
        "scrub_outbound",
        "stat_owned_by_current_user",
    ),
}

_SDK_NAMES = frozenset(HOST_IMPORTS[SDK])

#: Names that are exception types: their stand-in must be catchable.
_EXCEPTIONS = frozenset({"AWSError", "JobError", "UnknownJobKind", "ArtifactNotFoundError"})


def _stand_in(name: str) -> Any:
    qualified = f"{SDK}.{name}"
    if name in _EXCEPTIONS:
        return type(name, (HostUnavailable,), {"_aws_control_stand_in": True})

    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise HostUnavailable(f"this Kiro Crew does not provide {qualified}")

    refused.__name__ = f"refused_{name}"
    refused._aws_control_stand_in = True  # type: ignore[attr-defined]
    return refused


def _sdk_module() -> Any:
    """The backend SDK package, or ``None`` on a gateway without it."""
    try:
        return importlib.import_module(SDK)
    except Exception:  # noqa: BLE001 - any import failure means "not provided"
        return None


def _resolve(name: str) -> Any:
    """The backend SDK's *name* as the package binds it now, or ``None`` without it."""
    module = _sdk_module()
    if module is None:
        return None
    try:
        return getattr(module, name, None)
    except Exception:  # noqa: BLE001 - a lazy binding that fails is a name not provided
        return None


_STAND_INS_MADE: dict[str, Any] = {}


def _lookup(name: str) -> Any:
    """The gateway's value for *name*, read from the backend SDK NOW, or its stand-in.

    Read per call rather than bound once, so each ``from ._host import X`` behaves as
    the built-in's ``from kiro_crew.<module> import X`` did at the same place: once at
    import for a module-level import, and on every call for one inside a function
    (where a test's patch of the host module is what the code must see).
    """
    value = _resolve(name)
    if value is None:
        if name not in _STAND_INS_MADE:
            _STAND_INS_MADE[name] = _stand_in(name)
        value = _STAND_INS_MADE[name]
    return value


def __getattr__(attr: str) -> Any:
    if attr in _SDK_NAMES:
        return _lookup(attr)
    raise AttributeError(f"module {__name__!r} has no attribute {attr!r}")


_MISSING: list[str] = (
    [SDK]
    if _sdk_module() is None
    else [f"{SDK}.{name}" for name in HOST_IMPORTS[SDK] if _resolve(name) is None]
)


def missing() -> list[str]:
    """The backend SDK, or the names of it, this gateway did not provide, in table order."""
    return list(_MISSING)
