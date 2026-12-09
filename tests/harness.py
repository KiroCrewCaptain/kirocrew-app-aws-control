"""Serve the backend the way the gateway's RouteRegistry does, and build its context.

The registry mounts one catch-all at ``/api/apps/{app_name}/{path}``, matches the
remainder against each route record, injects path params into ``match_info`` and
calls ``handler(request, ctx)``. :func:`mount` does the same on a test's own
``web.Application``, with aiohttp's router doing the matching under the same
prefix, so a test request uses the URL a dashboard request uses.

:func:`make_ctx` builds the context at App Kit level 2 with the host's real
``AuditSDK`` and ``ScrubSDK`` (Kiro Crew is a pinned test dependency), the host's
own owner gate, a lifecycle whose ``is_enabled`` asks the host's install
record, so a fresh test home reads the app as off, as it did for the built-in,
and the host's real ``ctx.aws_profiles`` and ``ctx.artifact_library``, which
:func:`host_data_granted` admits as an install whose owner approved this
manifest's ``permissions.hostData``.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest import mock

from aiohttp import web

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
    sdk_level: int = 61
    scrub: Any = None
    audit: Any = None
    job: Any = None
    lifecycle: Any = None
    http_app: Any = None
    aws_profiles: Any = None
    artifact_library: Any = None
    health: FakeHealth = field(default_factory=FakeHealth)
    fixed_data_dir: Path | None = None

    async def require_owner(self, request: web.Request, operation: str) -> Any:
        """The host's own level-1 owner gate (``AppContext.require_owner``), unchanged."""
        from kiro_crew.apps.context import AppContext

        return await AppContext.require_owner(self, request, operation)  # type: ignore[arg-type]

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

    values: dict[str, Any] = {
        "scrub": ScrubSDK(),
        "audit": AuditSDK(APP_NAME),
        "lifecycle": HostLifecycle(APP_NAME),
        "aws_profiles": AwsProfilesSDK(APP_NAME),
        "artifact_library": ArtifactLibrarySDK(APP_NAME),
    }
    values.update(overrides)
    return FakeCtx(**values)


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
def host_data_granted(refusal: str = "") -> Iterator[None]:
    """The owner approved this manifest's ``permissions.hostData`` and the app is on.

    ``ctx.aws_profiles`` and ``ctx.artifact_library`` re-read that grant on every call
    (``host_data_grants.grant_refusal``); a test home holds no install record, so this
    answers it as an approved, enabled install would: an entry ``app.json`` declares
    is admitted and any other is refused as undeclared. *refusal* refuses every entry
    with that reason instead (an approval withdrawn, the app switched off).
    """
    from kiro_crew.apps import host_data_grants

    declared = declared_host_data()

    def _refusal(app_name: str, entry: str) -> str:
        if refusal:
            return refusal
        if app_name != APP_NAME or entry not in declared:
            return host_data_grants.NOT_DECLARED
        return ""

    with mock.patch.object(host_data_grants, "grant_refusal", _refusal):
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
