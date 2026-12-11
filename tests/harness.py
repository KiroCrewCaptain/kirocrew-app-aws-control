"""Serve the backend the way the gateway's RouteRegistry does, and build its context.

The registry mounts one catch-all at ``/api/apps/{app_name}/{path}``, matches the
remainder against each route record, injects path params into ``match_info`` and
calls ``handler(request, ctx)``. :func:`mount` does the same on a test's own
``web.Application``, with aiohttp's router doing the matching under the same
prefix, so a test request uses the URL a dashboard request uses.

:func:`make_ctx` builds the context at the App Kit level the app requires with the
host's real ``AuditSDK``, ``ScrubSDK`` and ``SeamsSDK`` (Kiro Crew is a pinned test
dependency), the host's own owner gate and restricted-session check, a lifecycle
whose ``is_enabled`` asks the host's install
record, so a fresh test home reads the app as off, as it did for the built-in,
the host's real ``ctx.aws_profiles``, ``ctx.artifact_library`` and
``ctx.host_exports`` (:class:`HostExports`), which :func:`host_data_granted` admits as
an install whose owner approved this manifest's ``permissions.hostData``, and
:class:`FakeAwsCli` as ``ctx.aws_cli``, which checks every call by the gateway's own
rules. :func:`gateway_snapshot` stands in for the snapshot engine the gateway's
export runs; :func:`session_trees` and :func:`conversation_store` point the sessions
export at a test's own session folders and conversation store.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence
from unittest import mock

from aiohttp import web

from kiro_crew import history as _history

APP_NAME = "aws-control"
PREFIX = f"/api/apps/{APP_NAME}"
APP_JSON = Path(__file__).resolve().parents[1] / "app.json"


class FakeHealth:
    def __init__(self) -> None:
        self.status = "healthy"
        self.issues: list[str] = []

    def mark_degraded(self, issue: str) -> None:
        self.status = "degraded"
        self.issues.append(issue)


class HostLifecycle:
    """``ctx.lifecycle`` over the host's install record, read at call time.

    Looked up per call so a test that patches ``kiro_crew.apps.manager.is_app_enabled``
    (as the built-in's suite did) reaches it.
    """

    def __init__(self, name: str) -> None:
        self.name = name

    def is_enabled(self) -> bool:
        from kiro_crew.apps import manager

        return bool(manager.is_app_enabled(self.name))


@dataclass
class FakeCtx:
    """The hook context, as ``AppContext`` shapes it, for one test."""

    name: str = APP_NAME
    #: ``backend._host.REQUIRED_SDK_LEVEL``, the level the app needs (``test_external_seams``).
    sdk_level: int = 68
    scrub: Any = None
    audit: Any = None
    job: Any = None
    lifecycle: Any = None
    http_app: Any = None
    aws_profiles: Any = None
    artifact_library: Any = None
    aws_cli: Any = None
    host_exports: Any = None
    seams: Any = None
    health: FakeHealth = field(default_factory=FakeHealth)
    fixed_data_dir: Path | None = None
    logger: logging.Logger = field(
        default_factory=lambda: logging.getLogger(f"kirocrew.app.{APP_NAME}")
    )

    async def require_owner(self, request: web.Request, operation: str) -> Any:
        """The host's own level-1 owner gate (``AppContext.require_owner``), unchanged."""
        from kiro_crew.apps.context import AppContext

        return await AppContext.require_owner(self, request, operation)  # type: ignore[arg-type]

    async def is_restricted_session(self, request: web.Request) -> bool:
        """The host's own level-22 session check (``AppContext.is_restricted_session``)."""
        from kiro_crew.apps.context import AppContext

        return await AppContext.is_restricted_session(self, request)  # type: ignore[arg-type]

    @property
    def data_dir(self) -> Path:
        """The host's ``app_data_dir(<name>)``, read on every access.

        Computed the way the gateway computes ``ctx.data_dir``. Read per access because
        the built-in's suite moves ``KIROCREW_HOME`` per test, often in ``setUp``.
        """
        if self.fixed_data_dir is not None:
            return self.fixed_data_dir
        from kiro_crew.apps.manager import app_data_dir

        return Path(app_data_dir(self.name))


def make_ctx(**overrides: Any) -> FakeCtx:
    from kiro_crew.apps.artifact_library_sdk import ArtifactLibrarySDK
    from kiro_crew.apps.audit_sdk import AuditSDK
    from kiro_crew.apps.aws_profiles_sdk import AwsProfilesSDK
    from kiro_crew.apps.scrub_sdk import ScrubSDK
    from kiro_crew.apps.seams_sdk import SeamsSDK

    values: dict[str, Any] = {
        "scrub": ScrubSDK(),
        "audit": AuditSDK(APP_NAME),
        "lifecycle": HostLifecycle(APP_NAME),
        "aws_profiles": AwsProfilesSDK(APP_NAME),
        "artifact_library": ArtifactLibrarySDK(APP_NAME),
        "aws_cli": FakeAwsCli(),
        "seams": SeamsSDK(APP_NAME),
    }
    values.update(overrides)
    ctx = FakeCtx(**values)
    if "host_exports" not in overrides:
        ctx.host_exports = HostExports(lambda: ctx.data_dir)
    return ctx


class HostExports:
    """``ctx.host_exports`` (App Kit level 41): the host's own ``HostExportsSDK``.

    Built per call over :attr:`FakeCtx.data_dir` as it reads then, because the built-in's
    suite moves ``KIROCREW_HOME`` per test, so each export is written into the
    ``exports`` folder of the data directory the app reads at the same moment. The
    grant, the masked staging, the snapshot's redaction step, the sessions walk and the
    exclusive write into ``exports`` are the gateway's own; :func:`gateway_snapshot`
    replaces the snapshot engine and its redaction step.
    """

    def __init__(self, data_dir: Callable[[], Path]) -> None:
        self._data_dir = data_dir

    def _sdk(self) -> Any:
        from kiro_crew.apps.host_exports_sdk import HostExportsSDK

        return HostExportsSDK(APP_NAME, self._data_dir())

    def snapshot(self) -> dict[str, Any]:
        return self._sdk().snapshot()

    def sessions(
        self, *, cli: bool = False, conversations: bool = False, attachments: bool = False
    ) -> dict[str, Any]:
        return self._sdk().sessions(cli=cli, conversations=conversations, attachments=attachments)


@contextlib.contextmanager
def gateway_snapshot(
    build: Callable[[list[str]], int],
    redact: Callable[[Path, Path], Path] | None = None,
) -> Iterator[dict[str, list[Any]]]:
    """The snapshot engine ``ctx.host_exports.snapshot`` runs, with *build* making the bundle.

    *build* is handed the argv the gateway hands ``snapshot.snapshot_main`` (its own
    masked staging directory, then ``--keep 1``), writes a ``kirocrew-snapshot-*.tar.gz``
    there and answers the exit code. The redaction step
    (``snapshot.redacted_bundle_copy``) is *redact*, ``(bundle, workdir) -> copy``, or by
    default a pass that finds nothing to change and hands back a byte-identical copy, the
    way the built-in's suite ran its snapshots with the operator's redaction switch off.
    A test that needs the gateway's real redaction patches neither and builds a real
    bundle. Yields what ran: ``built`` (each argv), ``redacted`` (each bundle path) and
    ``for_app`` (each redaction's flag).
    """
    import shutil
    from types import SimpleNamespace

    from kiro_crew import snapshot

    seen: dict[str, list[Any]] = {"built": [], "redacted": [], "for_app": []}

    def _main(argv: list[str], *, scratch_dir: Any = None) -> int:
        seen["built"].append(list(argv))
        return build(list(argv))

    def _redaction(outfile: Path, workdir: Path, *, for_app: bool = False) -> Any:
        seen["redacted"].append(Path(outfile))
        seen["for_app"].append(for_app)
        if redact is not None:
            return redact(Path(outfile), Path(workdir)), SimpleNamespace(total=1)
        copy = Path(workdir) / f"{Path(outfile).stem}.redacted.tar.gz"
        shutil.copyfile(outfile, copy)
        return copy, SimpleNamespace(total=0)

    with (
        mock.patch.object(snapshot, "snapshot_main", _main),
        mock.patch.object(snapshot, "redacted_bundle_copy", _redaction),
    ):
        yield seen


#: The data home's sessions folder, the one the gateway's sessions export archives.
SESSIONS_DIR_NAME = _history.SESSIONS_DIR_NAME


def session_trees(monkeypatch: Any, crew_home: Path, cli: Path) -> None:
    """Point the gateway's sessions export at *crew_home*'s sessions folder and *cli*.

    The built-in's suite patched the app's own ``data_home`` and ``kiro_sessions_dir``.
    The walk is the gateway's now (``ctx.host_exports.sessions``), and it reads both
    from ``kiro_crew.config.paths`` when it runs, so the same two functions are patched
    there. The app's own folder does not move: the gateway derives ``ctx.data_dir``
    from its config directory, not from ``data_home``. *crew_home* must exist, because
    the gateway's masked staging root is cut under the data home.
    """
    from kiro_crew.config import paths

    monkeypatch.setattr(paths, "data_home", lambda: Path(crew_home))
    monkeypatch.setattr(paths, "kiro_sessions_dir", lambda: Path(cli))


def conversation_store(monkeypatch: Any, db: Path | None, reason: str = "") -> None:
    """Answer the gateway's kiro-cli store lookup with *db*, or with none and *reason*.

    The built-in's suite patched the app's own ``_kiro_cli_conversation_db``; the lookup
    is the gateway's now (``host_export_conversations.store_location``). An empty
    *reason* with no store is the old suite's stub convenience; the real lookup names
    why it found none.
    """
    from kiro_crew.apps import host_export_conversations

    monkeypatch.setattr(host_export_conversations, "store_location", lambda: (db, reason))


def exports_left(ctx: Any = None) -> list[str]:
    """The names in the bound context's ``<data_dir>/exports`` folder, sorted."""
    from backend import _host

    folder = Path((ctx or _host.context()).data_dir) / "exports"
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


class FakeAwsCli:
    """``ctx.aws_cli`` (App Kit level 33, ``harden_bucket`` 51) as a test's gateway runs it.

    Every call is checked by the pinned gateway's own rules
    (``kiro_crew.apps.aws_cli_sdk``): the frozen operation table and the argv's shape,
    the profile and region, a file operand inside a live :meth:`staging` directory,
    ``create-bucket``'s region and the bucket-owner pins, and for a paid service a
    ticket this fake issued for that service and profile, unexpired, its region the
    call's. A refusal raises the gateway's own ``AwsCliRefused``, is recorded in
    :attr:`refusals`, and runs nothing.

    What the gateway reaches, this reaches as the built-in's suite patched it, looked up
    per call: :meth:`authorize` asks ``kiro_crew.aws_consent.refuse_and_log`` and names
    the account the recorded grant names, as the gateway does, or for a test that
    answers consent without recording a grant, the account this fake's last
    :meth:`probe_identity` of that profile answered (none: no account);
    :meth:`probe_identity` is ``kiro_crew.aws_consent.probe_identity``; a call runs
    ``kiro_crew.deploy.engine.run_aws`` with ``--region`` appended where the gateway
    appends it (:attr:`calls`), and :meth:`checked` raises through the engine's
    ``checked_output``. :meth:`staging` is the gateway's own pinned staging directory.

    Not modelled: the owner's approval and enable (``grant_refusal``), the live account
    probe and ``head-bucket`` before a paid call, the body handed over as a descriptor
    (it is passed by name, as the gateway does on Windows), and the credential redaction
    of the CLI's output. The redaction is left out on purpose: the app redacts what it
    shows, and these tests pin that, which a second pass in front of it would hide.
    """

    def __init__(self) -> None:
        #: ``(argv as dispatched, profile)`` of every call that ran.
        self.calls: list[tuple[list[str], str]] = []
        #: The reason of every refusal, in order.
        self.refusals: list[str] = []
        #: ``(service, profile, region)`` of every :meth:`authorize` that issued a ticket.
        self.authorized: list[tuple[str, str, str]] = []
        self._tickets: set[Any] = set()
        self._probed: dict[tuple[str, str], str] = {}
        self._live: set[Any] = set()
        self._created: dict[str, tuple[str, str, Any, float]] = {}

    @property
    def Refused(self) -> type[Exception]:  # noqa: N802 - the seam's own name
        from kiro_crew.apps.aws_cli_sdk import AwsCliRefused

        return AwsCliRefused

    @property
    def AWSError(self) -> type[Exception]:  # noqa: N802 - the seam's own name
        from kiro_crew.deploy.engine import AWSError

        return AWSError

    @property
    def HardeningFailed(self) -> type[Exception]:  # noqa: N802 - the seam's own name
        from kiro_crew.apps.aws_cli_harden import BucketHardeningFailed

        return BucketHardeningFailed

    def _refuse(self, reason: str) -> Exception:
        self.refusals.append(reason)
        return self.Refused(reason)

    def issue(self, service: str, profile: str, region: str, account: str) -> Any:
        """A ticket for *service*, as :meth:`authorize` issues one, with no consent asked."""
        from kiro_crew.apps.aws_cli_sdk import TICKET_TTL_SECS, ConsentTicket

        ticket = ConsentTicket(
            service=service,
            profile=profile,
            region=region,
            account=account,
            _grant={},
            _expires=time.monotonic() + TICKET_TTL_SECS,
        )
        self._tickets.add(ticket)
        return ticket

    @contextlib.contextmanager
    def staging(self, prefix: str = "aws-") -> Iterator[Any]:
        from kiro_crew.apps.aws_cli_sdk import MAX_PREFIX_CHARS, StagingDir
        from kiro_crew.deploy.transfer_staging import pinned_staging

        if (
            not isinstance(prefix, str)
            or len(prefix) > MAX_PREFIX_CHARS
            or not all(c.isalnum() or c in "-_" for c in prefix)
        ):
            raise self._refuse("invalid_prefix")
        with pinned_staging(prefix) as (path, dir_fd):
            handle = StagingDir(path=path, dir_fd=dir_fd)
            self._live.add(handle)
            try:
                yield handle
            finally:
                self._live.discard(handle)

    async def authorize(self, service: str, *, profile: str, region: str) -> Any:
        from kiro_crew import aws_consent
        from kiro_crew.apps import aws_cli_sdk

        if (
            service not in set(aws_cli_sdk.PAID_SERVICES.values())
            or aws_cli_sdk.profile_refusal(profile)
            or aws_cli_sdk.region_refusal(region)
        ):
            self.refusals.append("invalid_args")
            return None
        if not await aws_consent.refuse_and_log(service, profile=profile, region=region):
            self.refusals.append("consent_required")
            return None
        grant = aws_consent.read_grant(service)
        if grant is not None:
            account = grant.account or ""
        else:
            account = self._probed.get((profile, region), "")
        self.authorized.append((service, profile, region))
        return self.issue(service, profile, region, account)

    async def probe_identity(self, profile: str, region: str, *, refresh: bool = False) -> Any:
        from kiro_crew import aws_consent
        from kiro_crew.apps import aws_cli_sdk

        refused = aws_cli_sdk.profile_refusal(profile) or aws_cli_sdk.region_refusal(region)
        if refused:
            raise self._refuse(refused)
        identity = await aws_consent.probe_identity(profile, region, use_cache=not refresh)
        if getattr(identity, "ok", False):
            self._probed[(profile, region)] = getattr(identity, "account", "") or ""
        return identity

    def _consent_refusal(self, service: str, profile: str, region: str, ticket: Any) -> str:
        if ticket not in self._tickets or ticket.service != service or ticket.profile != profile:
            return "consent_required"
        if region and region != ticket.region:
            return "region_mismatch"
        return "" if time.monotonic() < ticket._expires else "consent_required"

    def run(
        self,
        args: Sequence[str],
        profile: str,
        timeout: int = 30,
        *,
        region: str = "",
        staging: Any = None,
        consent: Any = None,
    ) -> tuple[int, str, str]:
        from kiro_crew.apps import aws_cli_sdk as sdk
        from kiro_crew.apps.aws_cli_operations import CONFIGURE_ENTRY, VERSION_ENTRY, entry_of
        from kiro_crew.deploy import engine

        refused = sdk.args_refusal(args)
        if refused:
            raise self._refuse(refused)
        args = sdk._canonical(args)
        entry = entry_of(args)
        refused = (
            sdk.profile_refusal(profile)
            or sdk.region_refusal(region)
            or sdk._timeout_refusal(timeout)
        )
        if refused:
            raise self._refuse(refused)
        service = sdk.PAID_SERVICES.get(args[0])
        if service is not None:
            refused = self._consent_refusal(service, profile, region, consent)
            if refused:
                raise self._refuse(refused)
        if staging is not None and staging not in self._live:
            raise self._refuse("staging_not_owned")
        call_region = consent.region if service is not None else region
        scoped = entry not in (VERSION_ENTRY, CONFIGURE_ENTRY)
        account = consent.account if service is not None else ""
        refused = sdk.file_refusal(args, staging) or (
            (sdk._region_bound(args, call_region) or sdk._owner_bound(args, account))
            if scoped
            else ""
        )
        if refused:
            raise self._refuse(refused)
        argv = list(args) + (["--region", call_region] if call_region and scoped else [])
        self.calls.append((list(argv), profile))
        rc, out, err = engine.run_aws(argv, profile, timeout)
        if rc == 0 and entry == sdk.CREATE_BUCKET_ENTRY:
            bucket = sdk._bucket_of(args)
            expires = time.monotonic() + sdk.HARDEN_WINDOW_SECS
            self._created[bucket] = (profile, call_region, consent, expires)
        return rc, out, err

    def checked(
        self,
        args: Sequence[str],
        profile: str,
        *,
        action: str,
        timeout: int = 30,
        region: str = "",
        staging: Any = None,
        consent: Any = None,
    ) -> str:
        from kiro_crew.deploy.engine import checked_output

        rc, out, err = self.run(
            args, profile, timeout, region=region, staging=staging, consent=consent
        )
        return checked_output(rc, out, err, action=action)

    def harden_bucket(self, bucket: str) -> tuple[str, ...]:
        from kiro_crew.apps import aws_cli_harden

        created = self._created.pop(bucket, None)
        if created is None or created[3] <= time.monotonic():
            raise self._refuse("not_just_created")
        profile, region, ticket, _expires = created
        return aws_cli_harden.run_steps(
            bucket,
            profile,
            region,
            refusal=lambda: self._consent_refusal("s3", profile, region, ticket),
            audit=lambda *_row: None,
        )


@contextlib.contextmanager
def paid_consent(
    profile: str, region: str, account: str, services: Sequence[str] = ("s3",)
) -> Iterator[None]:
    """A consent scope holding a ticket for each of *services*, as a route's check leaves it.

    For a test that calls a storage function straight, with no route in front of it to
    ask the bound ``ctx.aws_cli`` first.
    """
    from backend import _host

    aws = _host.aws_cli()
    with _host.consent_scope():
        for service in services:
            _host._hold(service, aws.issue(service, profile, region, account))
        yield


def _library_record(artifact: Any) -> dict[str, Any]:
    """*artifact* (a mapping or an object with the store's attribute names) as the
    gateway's ``ctx.artifact_library.read`` spells a record."""
    if isinstance(artifact, dict):
        return dict(artifact)
    return {
        "slug": artifact.slug,
        "name": artifact.name,
        "kind": artifact.kind,
        "version": artifact.version,
        "description": getattr(artifact, "description", ""),
        "tags": list(getattr(artifact, "tags", None) or []),
        "createdAt": getattr(artifact, "created_at", ""),
        "updatedAt": getattr(artifact, "updated_at", ""),
        "content": getattr(artifact, "content", ""),
        "sourceMissing": False,
    }


class FakeArtifactLibrary:
    """``ctx.artifact_library`` over the artifacts a test supplies, in the seam's shape.

    ``list`` answers each record without its ``content``; ``read`` answers the one
    whose slug it names, content included, or raises the store's own
    ``ArtifactNotFoundError``; ``is_slug`` is the gateway's own check. ``reads``
    records every slug read.
    """

    def __init__(self, *artifacts: Any) -> None:
        self.records = [_library_record(a) for a in artifacts]
        self.reads: list[str] = []

    @staticmethod
    def is_slug(slug: str) -> bool:
        from kiro_crew.apps.artifact_library_sdk import ArtifactLibrarySDK

        return ArtifactLibrarySDK.is_slug(slug)

    def list(self) -> list[dict[str, Any]]:
        unlisted = ("content", "sourceMissing")
        return [{k: v for k, v in r.items() if k not in unlisted} for r in self.records]

    def read(self, slug: str) -> dict[str, Any]:
        from kiro_crew.apps.backend_sdk import ArtifactNotFoundError

        self.reads.append(slug)
        for record in self.records:
            if record["slug"] == slug:
                return dict(record)
        raise ArtifactNotFoundError(f"artifact not found: {slug}")


@contextlib.contextmanager
def library_holding(*artifacts: Any) -> Iterator[FakeArtifactLibrary]:
    """The bound context's ``ctx.artifact_library`` holds exactly *artifacts*."""
    from backend import _host

    fake = FakeArtifactLibrary(*artifacts)
    with mock.patch.object(_host.context(), "artifact_library", fake):
        yield fake


def declared_host_data() -> frozenset[str]:
    """``app.json`` ``permissions.hostData``: the entries this app declares."""
    manifest = json.loads(APP_JSON.read_text(encoding="utf-8"))
    return frozenset(manifest["permissions"]["hostData"])


@contextlib.contextmanager
def host_data_granted(refusal: str = "", held: Iterable[str] = ()) -> Iterator[None]:
    """The owner approved this manifest's ``permissions.hostData`` and the app is on.

    ``ctx.aws_profiles``, ``ctx.artifact_library`` and ``ctx.host_exports`` re-read that
    grant on every call (``host_data_grants.grant_refusal``); a test home holds no install
    record, so this
    answers it as an approved, enabled install would: an entry ``app.json`` declares
    is admitted and any other is refused as undeclared. *refusal* refuses every entry
    with that reason instead (an approval withdrawn, the app switched off). An entry in
    *held* is declared but waits for the owner, as an update that added it does: it is
    refused as not approved.
    """
    from kiro_crew.apps import host_data_grants, host_exports_sdk

    declared = declared_host_data()
    waiting = frozenset(held)

    def _refusal(app_name: str, entry: str) -> str:
        if refusal:
            return refusal
        if app_name != APP_NAME or entry not in declared:
            return host_data_grants.NOT_DECLARED
        if entry in waiting:
            return host_data_grants.NOT_APPROVED
        return ""

    # ``host_exports_sdk`` holds its own binding of the name: the sessions export re-reads
    # the ``export.conversations`` grant through it.
    with (
        mock.patch.object(host_data_grants, "grant_refusal", _refusal),
        mock.patch.object(host_exports_sdk, "grant_refusal", _refusal),
    ):
        yield


def routes(ctx: Any = None) -> list[Any]:
    """``register_routes(ctx)``, with the bound context when *ctx* is ``None``."""
    from backend import _host, routes as routes_mod

    previous = _host.context()
    records = routes_mod.register_routes(ctx if ctx is not None else previous)
    if ctx is not None and previous is not None:
        _host.bind(previous)
    return records


def registered(ctx: Any = None) -> dict[tuple[str, str], Callable[[web.Request], Any]]:
    """``{(method, path): handler(request)}`` for every route record.

    The built-in's suite read ``app.router`` after ``register_routes(app)`` and called
    a handler with one request. A record's handler takes ``(request, ctx)``; this binds
    the context so a test still calls it with the request alone.
    """
    from backend import _host

    bound = ctx if ctx is not None else _host.context()

    def _one(handler: Any) -> Callable[[web.Request], Any]:
        async def _call(request: web.Request) -> Any:
            return await handler(request, bound)

        return _call

    return {(r.method, r.path): _one(r.handler) for r in routes(ctx)}


def mount(app: web.Application, ctx: Any = None) -> None:
    """Add every route record to *app* under :data:`PREFIX`, as the registry serves it."""
    for path_method, handler in registered(ctx).items():
        method, path = path_method
        app.router.add_route(method, f"{PREFIX}{path}", handler)
