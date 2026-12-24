"""The owner learns why the nightly backup stopped, once, and where to fix it.

A nightly wake that cannot back anything up because a permission of this app waits for
the owner, or because the default account has had no working key for a whole nightly
window, sends one notification per streak, tries again when the note did not get through, and tells them again after a
recovery. The accounts read names the same reason, on the 403 the held permission turns
it into as well, and a backup started by hand is refused with it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from aws_control_app_helpers import (  # noqa: F401 - _fresh_snapshot is an autouse fixture
    ACCOUNT,
    _fresh_snapshot,
    _GatewayRefused,
    _payload,
    _registered,
    _request,
)
from harness import host_data_granted

from backend import _host, hooks, notify
from backend import accounts as accounts_mod
from backend import backup as backup_mod
from backend import routes as routes_mod
from kiro_crew import aws_consent
from kiro_crew.deploy import profiles as deploy_profiles

HELD = backup_mod.SKIP_NOT_APPROVED
NO_KEY = backup_mod.SKIP_NO_KEY


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_mod, "_state_path", lambda: tmp_path / "backup.json")


@pytest.fixture
def pushed(monkeypatch) -> AsyncMock:
    """Every note handed to the gateway, which takes it unless a test says otherwise."""
    push = AsyncMock(return_value=True)
    monkeypatch.setattr(notify, "_push", push)
    return push


@pytest.fixture
def key(monkeypatch) -> dict[str, Any]:
    """One registered key, the default, whose identity check answers ``key["answer"]``."""
    state: dict[str, Any] = {"answer": aws_consent.Identity(ok=True, account=ACCOUNT)}

    async def probe(_profile: str, _region: str, **_kwargs: Any) -> Any:
        answer = state["answer"]
        if _kwargs.get("refresh"):  # the wake's own live check, after the sweep
            answer = state.get("live", answer)
        if isinstance(answer, Exception):
            raise answer
        return answer

    registry = {
        "profiles": [{"name": "main", "region": "us-west-2", "account": ACCOUNT}],
        "default": "main",
    }
    monkeypatch.setattr(deploy_profiles, "load_registry", lambda *_a, **_k: registry)
    monkeypatch.setattr(_host.context().aws_cli, "probe_identity", probe)
    monkeypatch.setattr(accounts_mod, "classify_profile", AsyncMock(return_value="other"))
    return state


def _wake() -> mock.Mock:
    accounts_mod.invalidate_cache()
    sdk = mock.Mock(start_async=AsyncMock(return_value="run-1"))
    asyncio.run(hooks._run_once(sdk))
    return sdk


def _notes(pushed: AsyncMock) -> list[dict[str, str]]:
    return [call.args[0] for call in pushed.await_args_list]


def _ran_today() -> None:
    backup_mod._record_run(ACCOUNT, backup_mod.KIND_SNAPSHOT, "snapshots/i/a.tar.gz", 9, "fp", "v1")


def _backdate_skip() -> None:
    """The standing skip began one whole nightly window ago."""
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=backup_mod.NIGHTLY_WINDOW_SECS)

    def mutate(state: dict[str, Any]) -> None:
        state[backup_mod.NIGHTLY_SKIP_STATE_KEY]["since"] = since.isoformat()

    backup_mod._locked_state_update(mutate)


class TestOneNotePerStreak:
    @pytest.mark.parametrize("refusal", ["not_approved", "not_declared"])
    def test_a_permission_that_waits_is_told_once_and_again_after_a_recovery(
        self, pushed, key, refusal
    ):
        backup_mod.set_nightly(ACCOUNT, True)
        _ran_today()
        with host_data_granted(refusal=refusal):
            for _ in range(3):
                _wake().start_async.assert_not_called()
        (note,) = _notes(pushed)
        assert note["channel"] == "backup"
        assert note["url"] == "/apps/detail/aws-control"
        assert refusal not in note["title"] + note["body"]
        row = backup_mod.nightly_skip()
        assert row is not None and (row["reason"], row["consecutive"]) == (HELD, 3)

        _wake()  # approved
        assert backup_mod.nightly_skip() is None
        with host_data_granted(refusal=refusal):
            _wake()
        assert len(_notes(pushed)) == 2

    def test_no_working_key_is_told_once_in_its_own_words(self, pushed, key):
        backup_mod.set_nightly(ACCOUNT, True)
        key["answer"] = aws_consent.Identity(ok=False, account="")
        _wake()
        _wake()
        assert _notes(pushed) == [], "a key that is renewed in time cost no backup"
        _backdate_skip()
        _wake()
        _wake()
        (note,) = _notes(pushed)
        assert note["url"] == "/apps/aws-control"
        assert "key" in note["body"]
        assert "permission" not in note["body"]

    def test_a_held_identity_check_is_not_reported_as_a_broken_key(self, pushed, key):
        backup_mod.set_nightly(ACCOUNT, True)
        key["answer"] = _GatewayRefused("not_approved")
        _wake()
        row = backup_mod.nightly_skip()
        assert row is not None and row["reason"] == HELD
        assert [n["url"] for n in _notes(pushed)] == ["/apps/detail/aws-control"]

    def test_another_reason_is_a_new_streak(self, pushed, key):
        backup_mod.set_nightly(ACCOUNT, True)
        key["answer"] = aws_consent.Identity(ok=False, account="")
        _wake()
        with host_data_granted(refusal="not_approved"):
            _wake()
        row = backup_mod.nightly_skip()
        assert row is not None and (row["reason"], row["consecutive"]) == (HELD, 1)
        assert [n["url"] for n in _notes(pushed)] == ["/apps/detail/aws-control"]

    @pytest.mark.parametrize(
        "fault", [aws_consent.Identity(ok=False, account=""), _GatewayRefused("busy")]
    )
    def test_a_passing_fault_does_not_end_a_streak_of_a_waiting_permission(
        self, pushed, key, fault
    ):
        backup_mod.set_nightly(ACCOUNT, True)
        with host_data_granted(refusal="not_approved"):
            _wake()
        key["live"] = fault
        _wake()
        with host_data_granted(refusal="not_approved"):
            _wake()
        assert len(_notes(pushed)) == 1

    def test_a_passing_fault_ends_a_streak_of_a_broken_key(self, pushed, key):
        backup_mod.set_nightly(ACCOUNT, True)
        key["answer"] = aws_consent.Identity(ok=False, account="")
        _wake()
        assert backup_mod.nightly_skip() is not None
        key["answer"] = aws_consent.Identity(ok=True, account=ACCOUNT)
        key["live"] = aws_consent.Identity(ok=False, account="")
        _wake()
        assert backup_mod.nightly_skip() is None

    def test_nothing_is_said_when_no_nightly_is_switched_on(self, pushed, key):
        with host_data_granted(refusal="not_approved"):
            _wake()
        pushed.assert_not_awaited()
        assert backup_mod.nightly_skip() is None

    @pytest.mark.parametrize("failure", [False, RuntimeError("no gateway")])
    def test_a_note_that_did_not_get_through_is_tried_again(self, pushed, key, failure):
        backup_mod.set_nightly(ACCOUNT, True)
        pushed.side_effect = [failure, True]
        with host_data_granted(refusal="not_approved"):
            for _ in range(3):
                _wake()
        assert pushed.await_count == 2

    def test_a_refusal_for_another_reason_stays_an_error(self, pushed, key):
        backup_mod.set_nightly(ACCOUNT, True)
        with host_data_granted(refusal="not_enabled"), pytest.raises(PermissionError):
            _wake()
        pushed.assert_not_awaited()

    def test_a_run_that_failed_on_a_waiting_permission_is_told_until_one_completes(
        self, pushed, key
    ):
        backup_mod.set_nightly(ACCOUNT, True)
        backup_mod.record_nightly_failure(
            ACCOUNT,
            backup_mod.KIND_SNAPSHOT,
            "held",
            run_witness=None,
            approval=True,
        )
        with mock.patch.object(backup_mod, "due_for_nightly", return_value=False):
            _wake()
            _wake()
            assert len(_notes(pushed)) == 1
            _ran_today()
            _wake()
        assert backup_mod.nightly_skip() is None


class TestThePush:
    def test_the_note_reaches_the_producer_endpoint_with_the_apps_own_token(self, monkeypatch):
        seen: list[tuple[str, dict[str, Any], dict[str, str]]] = []

        async def _endpoint(request: web.Request) -> web.Response:
            seen.append((request.path, await request.json(), dict(request.cookies)))
            return web.json_response({"ok": True})

        async def _drive() -> tuple[bool, int]:
            app = web.Application()
            app.router.add_post(notify.PUSH_PATH, _endpoint)
            async with TestServer(app, host="127.0.0.1") as server:
                ctx = _host.context()
                origin = f"http://127.0.0.1:{server.port}"
                monkeypatch.setattr(ctx, "gateway_origin", lambda: origin, raising=False)
                monkeypatch.setattr(ctx, "app_token", AsyncMock(return_value="tok"), raising=False)
                return await notify.nightly_off(HELD), server.port or 0

        sent, port = asyncio.run(_drive())
        assert sent is True
        ((path, body, cookies),) = seen
        assert path == "/api/notifications/push"
        assert cookies == {f"mc_token_{port}": "tok"}
        assert body["channel"] == notify.CHANNEL

    def test_a_context_without_a_token_or_origin_sends_nothing(self):
        assert asyncio.run(notify.nightly_off(NO_KEY)) is False

    def test_the_manifest_declares_the_channel(self):
        import json

        from harness import APP_JSON

        from kiro_crew.apps.manifest import AppManifest

        manifest = AppManifest.from_dict(json.loads(APP_JSON.read_text(encoding="utf-8")))
        assert [c.id for c in manifest.notifications.channels] == [notify.CHANNEL]
        assert manifest.notifications.validate() == []


def _call(method: str, route: str, body: dict[str, Any] | None = None) -> web.Response:
    match_info = {"account": ACCOUNT} if "{account}" in route else None
    request = _request(method, route.format(account=ACCOUNT), match_info=match_info)
    if body is not None:
        request.json = AsyncMock(return_value=body)  # type: ignore[method-assign]
    with (
        mock.patch.object(routes_mod, "is_app_enabled", return_value=True),
        mock.patch.object(routes_mod, "_owner_refusal", AsyncMock(return_value=None)),
    ):
        return asyncio.run(_registered()[(method, route)](request))  # type: ignore[operator]


class TestThePageIsTold:
    @pytest.mark.parametrize(("nightly", "off"), [(True, HELD), (False, None)])
    def test_the_refused_accounts_read_says_why_the_nightly_is_off(self, key, nightly, off):
        backup_mod.set_nightly(ACCOUNT, nightly)
        with host_data_granted(refusal="not_approved"):
            response = _call("GET", "/accounts")
        assert response.status == 403
        assert _payload(response)["code"] == "not_approved"
        assert _payload(response)["nightlyOff"] == off

    def test_the_accounts_read_follows_the_key_without_waiting_for_a_wake(self, key):
        backup_mod.set_nightly(ACCOUNT, True)
        key["answer"] = aws_consent.Identity(ok=False, account="")
        assert _payload(_call("GET", "/accounts"))["nightlyOff"] == NO_KEY
        key["answer"] = aws_consent.Identity(ok=True, account=ACCOUNT)
        accounts_mod.invalidate_cache()
        assert _payload(_call("GET", "/accounts"))["nightlyOff"] is None

    def test_an_approved_identity_check_reaches_the_next_read(self, key):
        backup_mod.set_nightly(ACCOUNT, True)
        key["answer"] = _GatewayRefused("not_approved")
        assert _payload(_call("GET", "/accounts"))["nightlyOff"] == HELD
        key["answer"] = aws_consent.Identity(ok=True, account=ACCOUNT)
        assert _payload(_call("GET", "/accounts"))["nightlyOff"] is None


class TestABackupStartedByHand:
    def _run(self) -> web.Response:
        return _call("POST", "/backup/{account}/run", {"kind": "snapshot"})

    def test_a_waiting_permission_is_named(self, key):
        with host_data_granted(refusal="not_approved"):
            response = self._run()
        assert response.status == 403
        assert _payload(response)["code"] == "not_approved"
        assert "wait for the owner's approval" in _payload(response)["error"]

    def test_a_held_identity_check_is_not_answered_as_a_broken_connection(self, key):
        key["answer"] = _GatewayRefused("not_approved")
        response = self._run()
        assert response.status == 403
        assert "wait for the owner's approval" in _payload(response)["error"]

    def test_a_broken_key_still_reads_as_one(self, key):
        key["answer"] = aws_consent.Identity(ok=False, account="")
        response = self._run()
        assert response.status == 409
        assert _payload(response)["code"] == "account_unavailable"
