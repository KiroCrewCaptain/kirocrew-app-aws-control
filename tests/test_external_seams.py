"""What changed in the move from built-in to installed app, pinned.

* ``register_routes(ctx)`` returns structural ``Route`` records for the
  ``RouteRegistry`` (relative paths, ``(request, ctx)`` handlers) and binds *ctx*;
  on a host that lacks a host function or the seam level, every path answers 503
  ``host_unavailable`` and ``ctx.health`` names the gap.
* The enabled check is ``ctx.lifecycle.is_enabled()``; without the seam the app
  reads as off.
* The owner check is ``ctx.require_owner``; without it every caller is refused.
* The durable jobs come from ``ctx.job``.
* SEL writes go through ``ctx.audit.record`` with the ``aws_control.`` prefix
  dropped (the host namespaces the operation itself).
* The data directory is ``ctx.data_dir``; before a context is bound it is refused,
  never computed by the app.
* ``on_startup`` registers the one core seam this app provides (the account
  policy) through ``ctx.seams``, and does nothing on a host that lacks what the app
  needs. The seam held by the built-in copy Kiro Crew still ships is expected; one
  another app holds is reported in ``ctx.health``.
* A write asks ``ctx.is_restricted_session`` about the session a request names; a
  request that names none is not asked about one.
* The page's consent card calls Kiro Crew's own ``/api/aws/consent``, declared as an
  exact entry; the app serves no consent route of its own.
* The key registry and the artifact library are read and edited through
  ``ctx.aws_profiles`` and ``ctx.artifact_library``, under the manifest's
  ``permissions.hostData``; a refusal answers with its reason code.
* Both backup archives are the gateway's redacted exports (``ctx.host_exports``,
  under ``hostData`` ``export.snapshot``, ``export.sessions`` and
  ``export.conversations``); without the seam the backup is refused.
* The AWS CLI, its identity probe and its paid-service consent come from
  ``ctx.aws_cli``: a ticket serves only the scope that asked for it, and a job
  thread asks on the gateway's loop or not at all.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock

import harness
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from backend import _host, hooks, routes, seams


def _payload(response: web.StreamResponse) -> dict:
    return json.loads(response.body.decode("utf-8"))  # type: ignore[attr-defined]


def _owner_request(method: str, path: str, *, body: bytes | None = None) -> web.Request:
    app = web.Application()
    app["state"] = SimpleNamespace(owner_id="owner-1")
    req = make_mocked_request(method, f"{harness.PREFIX}{path}", app=app, payload=None)
    req["app"] = ""
    req["user"] = "owner-1"
    if body is not None:
        req._read_bytes = body  # what aiohttp keeps after the first read
    return req


class TestRouteRecords:
    def test_records_are_relative_and_called_with_request_and_ctx(self, bound_ctx):
        records = routes.register_routes(bound_ctx)
        assert len(records) == 32
        for record in records:
            assert record.method in {"GET", "POST", "DELETE"}
            assert record.path.startswith("/") and not record.path.startswith("/api/")
            assert callable(record.handler)
        assert _host.context() is bound_ctx

    def test_the_table_is_the_builtins(self, bound_ctx):
        paths = [(r.method, r.path) for r in routes.register_routes(bound_ctx)]
        assert paths[0] == ("GET", "/accounts")
        assert paths[-1] == ("POST", "/install/label")
        assert not [p for p in paths if p[1].startswith("/consent")]
        assert len(set(paths)) == len(paths)

    def test_registering_creates_no_files(self, bound_ctx, _isolated_home):
        routes.register_routes(bound_ctx)
        assert not (Path(_isolated_home) / "apps").exists()

    def test_a_host_missing_a_function_serves_only_refusals(self, bound_ctx):
        with mock.patch.object(_host, "missing", return_value=["kiro_crew.snapshot"]):
            records = routes.register_routes(bound_ctx)
        assert bound_ctx.health.status == "degraded"
        assert "kiro_crew.snapshot" in bound_ctx.health.issues[0]
        response = asyncio.run(records[0].handler(_owner_request("GET", "/accounts"), bound_ctx))
        assert response.status == 503
        assert _payload(response)["code"] == "host_unavailable"

    def test_the_harness_host_is_at_the_required_level(self):
        assert harness.FakeCtx().sdk_level == _host.REQUIRED_SDK_LEVEL

    def test_a_host_below_the_required_level_serves_only_refusals(self):
        ctx = harness.make_ctx(sdk_level=_host.REQUIRED_SDK_LEVEL - 1)
        records = routes.register_routes(ctx)
        assert ctx.health.status == "degraded"
        assert f"seam level {_host.REQUIRED_SDK_LEVEL}" in ctx.health.issues[0]
        response = asyncio.run(records[0].handler(_owner_request("GET", "/accounts"), ctx))
        assert response.status == 503


class TestLifecycleGate:
    def test_the_switch_is_the_lifecycle_seam(self, bound_ctx):
        bound_ctx.lifecycle = SimpleNamespace(is_enabled=lambda: True)
        assert _host.is_app_enabled("aws-control") is True
        bound_ctx.lifecycle = SimpleNamespace(is_enabled=lambda: False)
        assert _host.is_app_enabled("aws-control") is False

    def test_no_seam_or_a_failing_seam_reads_as_off(self, bound_ctx):
        bound_ctx.lifecycle = None
        assert _host.is_app_enabled("aws-control") is False

        def _boom() -> bool:
            raise OSError("unreadable")

        bound_ctx.lifecycle = SimpleNamespace(is_enabled=_boom)
        assert _host.is_app_enabled("aws-control") is False

    def test_another_apps_name_is_never_on(self, bound_ctx):
        bound_ctx.lifecycle = SimpleNamespace(is_enabled=lambda: True)
        assert _host.is_app_enabled("personal-shopper") is False

    def test_a_disabled_app_refuses_through_the_seam(self, bound_ctx):
        bound_ctx.lifecycle = SimpleNamespace(is_enabled=lambda: False)
        handlers = harness.registered(bound_ctx)
        response = asyncio.run(handlers[("GET", "/accounts")](_owner_request("GET", "/accounts")))
        assert response.status == 403
        assert _payload(response)["code"] == "app_disabled"


class TestDataDir:
    def test_the_data_dir_is_the_bound_contexts(self, bound_ctx, tmp_path):
        bound_ctx.fixed_data_dir = tmp_path / "data"
        assert _host.app_data_dir("aws-control") == tmp_path / "data"

    def test_without_a_bound_data_dir_the_read_is_refused(self):
        for ctx in (None, SimpleNamespace()):
            _host.bind(ctx)
            with pytest.raises(_host.HostUnavailable):
                _host.app_data_dir("aws-control")

    def test_another_apps_data_dir_is_refused(self, bound_ctx):
        with pytest.raises(_host.HostUnavailable):
            _host.app_data_dir("personal-shopper")


class TestOwnerGate:
    def test_without_the_seam_everyone_is_refused(self):
        _host.bind(SimpleNamespace())
        response = asyncio.run(_host.require_owner(_owner_request("GET", "/accounts"), "access"))
        assert response is not None and response.status == 403
        assert _payload(response)["code"] == "owner_only"

    def test_the_owner_passes_the_hosts_gate(self, bound_ctx):
        assert (
            asyncio.run(_host.require_owner(_owner_request("GET", "/accounts"), "access")) is None
        )

    @pytest.mark.parametrize("known", [True, False])
    def test_the_routes_kept_for_the_machines_owner(self, bound_ctx, known):
        """And only of a gateway that knows the argument; an older one gets the plain call."""
        calls = []

        async def gate(request, operation, **kwargs):
            calls.append(kwargs)
            return web.json_response({"code": "owner_only"}, status=403)

        bound_ctx.sdk_level = _host.HOST_ONLY_SDK_LEVEL - (0 if known else 1)
        bound_ctx.require_owner = gate
        bound_ctx.lifecycle = SimpleNamespace(is_enabled=lambda: True)
        asked = set()
        for (method, path), handler in harness.registered(bound_ctx).items():
            calls.clear()
            assert asyncio.run(handler(_owner_request(method, path))).status == 403
            assert calls in ([{}], [{"host_only": True}])
            if calls[0]:
                asked.add((method, path))
        owners = {
            ("POST", "/profiles/register"),
            ("POST", "/profiles/unregister"),
            ("POST", "/backup/{account}/retention"),
            ("POST", "/backup/{account}/layer-b"),
        }
        assert asked == (owners if known else set())


#: An audit resource string naming the documentation account (built, not written out).
RESOURCES = "account=" + "1111" + "2222" + "3333"


class TestJobsAndAudit:
    def test_the_job_sdk_is_the_bound_contexts(self, bound_ctx):
        sentinel = object()
        bound_ctx.job = sentinel
        assert _host.get_sdk("aws-control") is sentinel
        assert _host.get_sdk("other") is None

    def test_an_audit_row_goes_through_ctx_audit_without_the_old_prefix(self, bound_ctx):
        rows: list[tuple] = []
        bound_ctx.audit = SimpleNamespace(record=lambda *a, **k: rows.append((a, k)))
        _host.sel().log_api_access(
            caller="aws-control-nightly",
            operation="aws_control.backup_upload",
            outcome="success",
            source="aws-control",
            resources=RESOURCES,
        )
        assert rows == [(("backup_upload", "success"), {"resources": RESOURCES, "error": ""})]

    def test_an_audit_seam_that_raises_never_reaches_the_caller(self, bound_ctx):
        def _boom(*_a, **_k):
            raise RuntimeError("sink down")

        bound_ctx.audit = SimpleNamespace(record=_boom)
        _host.sel().log_api_access(operation="aws_control.x", outcome="error")


class TestStartup:
    SEAM = "aws_account_policy"

    @staticmethod
    def _start(ctx) -> None:
        async def _drive() -> None:
            hooks._task = None
            with (
                mock.patch.object(hooks, "_loop", AsyncMock()),
                mock.patch.object(hooks.backup_mod, "clear_stop"),
            ):
                await hooks.on_startup(ctx)
            with mock.patch.object(hooks.backup_mod, "signal_stop"):
                await hooks.on_shutdown(ctx)

        asyncio.run(_drive())

    def test_on_startup_registers_the_account_policy_through_ctx_seams(self, bound_ctx):
        registered: list[tuple] = []
        bound_ctx.seams = SimpleNamespace(
            register=lambda seam, provider: registered.append((seam, provider))
        )
        self._start(bound_ctx)
        assert registered == [(self.SEAM, seams.PROVIDERS[self.SEAM])]
        assert bound_ctx.health.status == "healthy"

    def test_the_seam_held_by_this_apps_built_in_copy_is_expected(self, bound_ctx, caplog):
        """The pinned Kiro Crew ships the built-in copy, which holds the seam under this
        app's own id (``tests/conftest.py``), so the gateway's ``ctx.seams`` refuses it."""
        from kiro_crew.apps import seams as host_seams

        with pytest.raises(PermissionError) as refused:
            bound_ctx.seams.register(self.SEAM, seams.PROVIDERS[self.SEAM])
        assert _host.seam_holder(refused.value, self.SEAM) == "aws-control"
        caplog.set_level(logging.INFO, logger=seams.logger.name)
        self._start(bound_ctx)
        assert bound_ctx.health.status == "healthy"
        assert bound_ctx.health.issues == []
        assert [r.levelno for r in caplog.records if r.name == seams.logger.name] == [logging.INFO]
        assert "built-in copy" in caplog.text
        assert host_seams.aws_account_policy() is seams.PROVIDERS[self.SEAM]

    def test_a_seam_another_app_holds_is_a_warning_in_ctx_health(self, bound_ctx, caplog):
        from kiro_crew.apps import seams as host_seams

        other = ("other-app", object())
        caplog.set_level(logging.WARNING, logger=hooks.logger.name)
        with mock.patch.dict(host_seams._providers, {self.SEAM: other}):
            self._start(bound_ctx)
        assert bound_ctx.health.status == "degraded"
        (issue,) = bound_ctx.health.issues
        assert "'other-app'" in issue and "consent target falls back" in issue
        warned = [
            r
            for r in caplog.records
            if r.name == hooks.logger.name and "core seam" in r.getMessage()
        ]
        assert [r.levelno for r in warned] == [logging.WARNING]
        assert "'other-app'" in warned[0].getMessage()

    @pytest.mark.parametrize(
        "refusal",
        [
            PermissionError("app 'aws-control' was unloaded since this context was built"),
            PermissionError("seam 'aws_account_policy' is held, reason unknown"),
            ValueError("not a seam core declares"),
        ],
        ids=["unloaded", "unknown-wording", "undeclared"],
    )
    def test_any_other_refusal_is_reported_in_ctx_health(self, bound_ctx, refusal):
        def _refuse(seam, provider):
            raise refusal

        bound_ctx.seams = SimpleNamespace(register=_refuse)
        self._start(bound_ctx)
        assert bound_ctx.health.status == "degraded"
        (issue,) = bound_ctx.health.issues
        assert issue.startswith("a core seam was not registered: aws_account_policy: ")

    def test_a_context_without_ctx_seams_starts_without_it_and_says_so_once(
        self, bound_ctx, caplog
    ):
        bound_ctx.seams = None
        caplog.set_level(logging.WARNING, logger=seams.logger.name)
        with (
            mock.patch.object(seams, "_reported_no_seams", False),
            mock.patch.object(hooks, "_register_job_runners", AsyncMock()) as runners,
        ):
            self._start(bound_ctx)
            self._start(bound_ctx)
        assert runners.await_count == 2, "the backup runners still register"
        assert bound_ctx.health.status == "healthy"
        said = [r for r in caplog.records if r.name == seams.logger.name]
        assert len(said) == 1 and "ctx.seams" in said[0].getMessage()

    def test_the_holder_is_read_from_the_gateways_whole_sentence_only(self):
        held = "seam 'aws_account_policy' is already provided by app 'other-app'"
        assert _host.seam_holder(PermissionError(held), self.SEAM) == "other-app"
        for refusal in (
            PermissionError(held + "; and more"),
            PermissionError("note: " + held),
            PermissionError(held, "a second argument"),
            ValueError(held),
        ):
            assert _host.seam_holder(refusal, self.SEAM) is None, refusal
        assert _host.seam_holder(PermissionError(held), "stopped_loop_tombstone") is None

    def test_the_adopted_tree_hook_registers_nothing(self):
        """Kiro Crew's one-time seam load calls it with no context, where the account
        policy cannot answer, so the policy is registered through ``ctx.seams`` only."""
        registry = mock.Mock()
        assert seams.register(registry) == []
        assert registry.mock_calls == []

    def test_on_startup_on_a_host_without_the_seams_starts_nothing(self):
        ctx = harness.make_ctx(sdk_level=1)

        async def _drive() -> None:
            hooks._task = None
            with mock.patch.object(hooks, "_register_job_runners", AsyncMock()) as runners:
                await hooks.on_startup(ctx)
            assert runners.await_count == 0
            assert hooks._task is None

        asyncio.run(_drive())
        assert ctx.health.status == "degraded"

    def test_the_crew_image_is_kiro_crews_not_this_trees(self):
        """The crew container runtime, its image producers, its suite and the crew bundle
        are Kiro Crew's (``kiro_crew.crew_image``, ``kirocrew crew-bundle``): this tree
        ships no copy of any of them, and no provider answers ``crew_runtime``."""
        assert set(seams.PROVIDERS) == {"aws_account_policy"}
        assert not list((Path(__file__).resolve().parents[1] / "crew").rglob("*.py"))


class TestRestrictedSession:
    """Every write asks the gateway's ``ctx.is_restricted_session`` about the session the
    request names (``_host.is_restricted_session``)."""

    @staticmethod
    def _request(key: str | None) -> web.Request:
        headers = {} if key is None else {_host.SESSION_KEY_HEADER: key}
        return make_mocked_request(
            "POST", f"{harness.PREFIX}/drive/x", headers=headers, app=web.Application()
        )

    @pytest.mark.parametrize("key", [None, "", "   "], ids=["absent", "empty", "blank"])
    def test_a_request_that_names_no_session_is_not_asked_about_one(self, bound_ctx, key):
        check = AsyncMock(return_value=True)
        bound_ctx.is_restricted_session = check
        assert asyncio.run(_host.is_restricted_session(self._request(key))) is False
        check.assert_not_awaited()

    @pytest.mark.parametrize("answer", [True, False])
    def test_a_request_that_names_one_gets_the_gateways_answer(self, bound_ctx, answer):
        check = AsyncMock(return_value=answer)
        bound_ctx.is_restricted_session = check
        request = self._request("dashboard:ui")
        assert asyncio.run(_host.is_restricted_session(request)) is answer
        check.assert_awaited_once_with(request)

    def test_without_the_seam_a_named_session_is_restricted(self, bound_ctx):
        _host.bind(SimpleNamespace())
        try:
            assert asyncio.run(_host.is_restricted_session(self._request("dashboard:ui"))) is True
        finally:
            _host.bind(bound_ctx)

    @pytest.mark.parametrize(
        "check",
        [AsyncMock(side_effect=RuntimeError("store unreadable")), AsyncMock(return_value=None)],
        ids=["raises", "no-answer"],
    )
    def test_a_check_that_fails_or_does_not_answer_is_restricted(self, bound_ctx, check):
        bound_ctx.is_restricted_session = check
        assert asyncio.run(_host.is_restricted_session(self._request("dashboard:ui"))) is True


class TestConsentCard:
    """The page confirms paid services on Kiro Crew's own owner-only consent route."""

    def _api(self) -> list[str]:
        manifest = json.loads((Path(__file__).resolve().parents[1] / "app.json").read_text("utf-8"))
        return manifest["permissions"]["api"]

    def test_the_manifest_declares_the_hosts_consent_route_by_its_exact_entry(self):
        api = self._api()
        assert "=/api/aws/consent" in api
        # A bare entry would also admit every child path, and a wider one other routes.
        assert not [e for e in api if e.lstrip("=").rstrip("/*") in ("/api/aws", "/api")]
        assert "/api/aws/consent" not in api and "/api/aws/consent/*" not in api

    def test_no_app_route_serves_consent(self, bound_ctx):
        records = routes.register_routes(bound_ctx)
        assert not [r for r in records if "consent" in r.path]
        assert not hasattr(_host, "api_aws_consent_get")


class TestHostDataSeams:
    """The key registry and the artifact library come from the gateway, as declared."""

    def test_the_manifest_declares_what_the_seams_are_called_for(self):
        assert {
            "awsProfiles.read",
            "awsProfiles.edit",
            "artifacts.read",
            "export.snapshot",
            "export.sessions",
            "export.sessions.attachments",
            "export.conversations",
        } <= harness.declared_host_data()

    @pytest.mark.parametrize(
        "accessor", ["aws_profiles", "artifact_library", "aws_cli", "host_exports"]
    )
    def test_a_host_without_the_seam_refuses(self, bound_ctx, accessor):
        _host.bind(harness.make_ctx(**{accessor: None}))
        try:
            with pytest.raises(_host.HostUnavailable, match=accessor):
                getattr(_host, accessor)()
        finally:
            _host.bind(bound_ctx)

    def test_every_refusal_the_seams_name_has_its_own_answer(self):
        from kiro_crew.apps import artifact_library_sdk, aws_profiles_sdk

        named = {
            aws_profiles_sdk.INVALID_NAMES,
            aws_profiles_sdk.INVALID_REGION,
            aws_profiles_sdk.UNKNOWN_PROFILE,
            aws_profiles_sdk.PROFILES_UNAVAILABLE,
            aws_profiles_sdk.REGISTRY_UNREADABLE,
            aws_profiles_sdk.REGISTRY_UNWRITABLE,
            aws_profiles_sdk.CONSENT_UNWRITABLE,
            artifact_library_sdk.UNREADABLE,
            "not_approved",  # a permission waits for the owner
            "not_declared",
        }
        assert set(routes._REFUSALS) == named

    @pytest.mark.parametrize(
        "reason", ["not_declared", "not_approved", "not_enabled", "link_refused"]
    )
    def test_the_gateway_declining_a_call_is_a_403_with_its_code(self, reason):
        from kiro_crew.apps.host_data_grants import HostDataRefused

        response = routes._refused_by_gateway(HostDataRefused(reason))
        assert response is not None
        assert response.status == 403
        assert _payload(response)["code"] == reason

    def test_a_local_files_permission_error_is_not_a_gateway_refusal(self):
        assert routes._refused_by_gateway(PermissionError("x")) is None


class TestAwsCliSeam:
    """Consent is the gateway's: its tickets, kept per scope, asked for on its loop."""

    @staticmethod
    def _consent(granted: bool):
        return mock.patch("kiro_crew.aws_consent.refuse_and_log", AsyncMock(return_value=granted))

    def test_a_ticket_is_kept_only_inside_the_scope_that_asked(self):
        with self._consent(True):
            asyncio.run(_host.authorize("s3", "p", "us-west-2"))
            assert _host._TICKETS.get() is None
            with _host.consent_scope():
                ticket = asyncio.run(self._authorize_in_this_context("s3"))
                assert ticket is not None
            assert _host._TICKETS.get() is None

    @staticmethod
    async def _authorize_in_this_context(service: str):
        # ``asyncio.run`` runs in a copy of this context; read the hold back from it.
        ticket = await _host.authorize(service, "p", "us-west-2")
        held = _host._TICKETS.get()
        assert held is not None and held[service][0] is ticket
        return ticket

    def test_a_refusal_is_no_ticket_and_holds_nothing(self):
        with self._consent(False), _host.consent_scope():
            assert asyncio.run(_host.authorize("s3", "p", "us-west-2")) is None
            assert dict(_host._TICKETS.get() or {}) == {}

    def test_a_job_thread_asks_on_the_gateway_loop(self, gateway_loop):
        asked_on = []

        async def consent(*_a, **_k):
            asked_on.append(asyncio.get_running_loop())
            return True

        with (
            mock.patch("kiro_crew.aws_consent.refuse_and_log", consent),
            _host.consent_scope(),
        ):
            ticket = _host.authorize_from_thread("s3", "p", "us-west-2")
            assert ticket is not None
            assert _host._TICKETS.get()["s3"][0] is ticket
        assert asked_on == [gateway_loop]

    @pytest.mark.parametrize("loop", ["none", "stopped"])
    def test_a_job_thread_with_no_running_gateway_loop_is_refused(self, loop):
        stopped = asyncio.new_event_loop()
        try:
            with (
                self._consent(True),
                mock.patch.object(_host, "_gateway_loop", None if loop == "none" else stopped),
            ):
                assert _host.authorize_from_thread("s3", "p", "us-west-2") is None
        finally:
            stopped.close()

    def test_the_gateway_loop_never_waits_on_itself(self, gateway_loop):
        async def from_the_loop():
            return _host.authorize_from_thread("s3", "p", "us-west-2")

        with self._consent(True):
            answer = asyncio.run_coroutine_threadsafe(from_the_loop(), gateway_loop).result(30)
        assert answer is None

    def test_a_consent_answer_that_never_comes_is_refused(self, gateway_loop):
        cancelled = threading.Event()

        async def never(*_a, **_k):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with (
            mock.patch("kiro_crew.aws_consent.refuse_and_log", never),
            mock.patch.object(_host, "AUTHORIZE_TIMEOUT_SECS", 0.05),
            _host.consent_scope(),
        ):
            assert _host.authorize_from_thread("s3", "p", "us-west-2") is None
            assert dict(_host._TICKETS.get() or {}) == {}
        # The abandoned check is cancelled on the gateway's loop, not left running.
        assert cancelled.wait(30)

    def test_a_consent_check_that_raises_is_refused(self, gateway_loop):
        boom = AsyncMock(side_effect=RuntimeError("consent store unreadable"))
        with (
            mock.patch("kiro_crew.aws_consent.refuse_and_log", boom),
            _host.consent_scope(),
        ):
            assert _host.authorize_from_thread("s3", "p", "us-west-2") is None
            assert dict(_host._TICKETS.get() or {}) == {}

    def test_a_malformed_target_probes_as_unverified(self):
        identity = asyncio.run(_host.probe_identity("bad profile", "us-west-2"))
        assert identity.ok is False
        assert identity.detail == _host.INVALID_TARGET_DETAIL

    def test_any_other_probe_refusal_is_raised(self, bound_ctx):
        refused = bound_ctx.aws_cli.Refused("not_approved")
        with mock.patch.object(
            bound_ctx.aws_cli, "probe_identity", AsyncMock(side_effect=refused)
        ):
            with pytest.raises(PermissionError) as raised:
                asyncio.run(_host.probe_identity("p", "us-west-2"))
        assert raised.value.reason == "not_approved"

    def test_a_paid_call_the_gateway_refuses_answers_403_with_its_code(self, bound_ctx):
        response = routes._refused_by_gateway(bound_ctx.aws_cli.Refused("consent_required"))
        assert response is not None
        assert response.status == 403
        assert _payload(response)["code"] == "consent_required"


class _RecordingAwsCli:
    """``ctx.aws_cli`` recording ``(argv, profile, region, consent)`` of each call."""

    def __init__(self, ticket=None) -> None:
        self.calls: list[tuple[list[str], str, str, object]] = []
        self.asked: list[tuple[str, str, str]] = []
        self.ticket = ticket

    async def authorize(self, service, *, profile, region):
        self.asked.append((service, profile, region))
        return self.ticket

    def run(self, args, profile, timeout=30, *, region="", staging=None, consent=None):
        self.calls.append((list(args), profile, region, consent))
        return 0, "{}", ""

    def checked(
        self, args, profile, *, action, timeout=30, region="", staging=None, consent=None
    ):
        self.calls.append((list(args), profile, region, consent))
        return "{}"


class TestAwsCliCalls:
    """``_host.run_aws`` and ``_checked``: each paid call carries the gateway's ticket."""

    LIST = ["s3api", "list-objects-v2", "--bucket", "b"]

    @staticmethod
    def _ticket(profile="p", region="us-west-2"):
        return SimpleNamespace(service="s3", profile=profile, region=region)

    def test_a_paid_call_runs_on_the_ticket_its_scope_kept(self, bound_ctx):
        kept = self._ticket()
        aws = _RecordingAwsCli(ticket=object())
        with mock.patch.object(bound_ctx, "aws_cli", aws), _host.consent_scope():
            _host._hold("s3", kept)
            _host._checked(self.LIST, "p", action="s3:ListBucket", region="us-west-2")
            _host.run_aws(self.LIST, "p", region="")
        assert [c[3] for c in aws.calls] == [kept, kept]
        assert aws.asked == [], "a kept ticket is not asked for again"

    def test_a_paid_call_with_no_kept_ticket_asks_the_gateway_first(self, bound_ctx):
        issued = self._ticket()
        aws = _RecordingAwsCli(ticket=issued)
        with mock.patch.object(bound_ctx, "aws_cli", aws), _host.consent_scope():
            _host.run_aws(self.LIST, "p", region="us-west-2")
            _host.run_aws(self.LIST, "p", region="us-west-2")
        assert aws.asked == [("s3", "p", "us-west-2")], "asked once, then kept"
        assert [c[3] for c in aws.calls] == [issued, issued]

    def test_a_refused_consent_reaches_the_gateway_as_no_ticket(self, bound_ctx):
        # The app never runs a paid call around the gateway: with no ticket the call is
        # still handed over, and the gateway refuses and audits it.
        aws = _RecordingAwsCli(ticket=None)
        with mock.patch.object(bound_ctx, "aws_cli", aws), _host.consent_scope():
            _host.run_aws(self.LIST, "p", region="us-west-2")
        assert aws.calls == [(self.LIST, "p", "us-west-2", None)]

    def test_the_bound_gateway_refuses_a_paid_call_without_consent(self):
        # The test context's gateway applies the pinned gateway's own ticket check.
        with (
            mock.patch("kiro_crew.aws_consent.refuse_and_log", AsyncMock(return_value=False)),
            _host.consent_scope(),
        ):
            with pytest.raises(PermissionError) as raised:
                _host.run_aws(self.LIST, "p", region="us-west-2")
        assert raised.value.reason == "consent_required"

    @pytest.mark.parametrize(
        ("profile", "region"), [("other", "us-west-2"), ("p", "eu-west-1")], ids=["profile", "region"]
    )
    def test_a_ticket_for_another_target_is_not_used(self, bound_ctx, profile, region):
        kept = self._ticket()
        issued = self._ticket(profile=profile, region=region)
        aws = _RecordingAwsCli(ticket=issued)
        with mock.patch.object(bound_ctx, "aws_cli", aws), _host.consent_scope():
            _host._hold("s3", kept)
            _host.run_aws(self.LIST, profile, region=region)
        assert aws.asked == [("s3", profile, region)]
        assert aws.calls[0][3] is issued

    def test_a_ticket_near_its_end_is_renewed_for_its_region(self, bound_ctx):
        kept = self._ticket()
        issued = self._ticket()
        aws = _RecordingAwsCli(ticket=issued)
        with mock.patch.object(bound_ctx, "aws_cli", aws), _host.consent_scope():
            _host._hold("s3", kept)
            aged = {"s3": (kept, _host.time.monotonic() - _host.RENEW_AFTER_SECS - 1)}
            _host._TICKETS.set(aged)
            _host.run_aws(self.LIST, "p", region="")
        assert aws.asked == [("s3", "p", "us-west-2")], "renewed in the kept ticket's region"
        assert aws.calls[0][3] is issued

    def test_a_call_to_a_free_service_carries_no_ticket(self, bound_ctx):
        aws = _RecordingAwsCli(ticket=object())
        with mock.patch.object(bound_ctx, "aws_cli", aws), _host.consent_scope():
            _host._checked(
                ["sts", "get-caller-identity", "--output", "json"],
                "p",
                action="sts:GetCallerIdentity",
            )
        assert aws.asked == []
        assert aws.calls[0][3] is None

    def test_the_renewal_leaves_a_minute_of_the_gateways_ticket(self):
        from kiro_crew.apps.aws_cli_sdk import TICKET_TTL_SECS

        assert TICKET_TTL_SECS - _host.RENEW_AFTER_SECS == 60
