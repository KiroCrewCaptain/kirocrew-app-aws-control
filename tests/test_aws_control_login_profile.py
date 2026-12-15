"""An ``aws login`` profile: its kind, its Reconnect command and what core is told.

``aws login`` writes a ``login_session`` line into the profile it signs in. A
profile that holds one is kind ``login``: Reconnect offers
``aws login --profile <name>``, and the account policy tells core the sign-in is
one that runs out, so the project chip can say ``expired``. A profile that was
``sso``, ``credential-process`` or ``other`` keeps its answer, and so does every
profile on a gateway that does not allow the read.

The gateway's AWS CLI seam is scripted here, so nothing depends on which settings
the Kiro Crew this suite is pinned to lets ``aws configure get`` read.
"""

from __future__ import annotations

import asyncio
from unittest import mock

import pytest
from aws_control_app_helpers import (  # noqa: F401 -- fixtures are used by name
    _fresh_snapshot,
    _GatewayRefused,
    _payload,
    _registered,
    _request,
    _scripted_gateway,
)

from kiro_crew.deploy import profiles as deploy_profiles
from backend import accounts as accounts_mod
from backend import routes as routes_mod
from backend import seams

PROFILE = "proj"


@pytest.fixture(autouse=True)
def _login_read_not_yet_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts on a gateway that has not refused the read."""
    monkeypatch.setattr(accounts_mod, "_login_read_refused", False, raising=False)


def _gateway(settings: dict[str, str], *, refuse: tuple[str, ...] = ()):
    """A ``ctx.aws_cli`` whose ``configure get`` answers *settings*, and what it was asked.

    A setting in *refuse* is refused the way the gateway refuses a setting it does
    not allow: a ``PermissionError`` whose ``reason`` is ``operation_not_allowed``.
    """
    asked: list[tuple[str, str]] = []

    def run(args: list[str], profile: str = "", timeout: int = 30, **_kw):
        assert args[:2] == ["configure", "get"] and len(args) == 3
        asked.append((profile, args[2]))
        if args[2] in refuse:
            raise _GatewayRefused("operation_not_allowed")
        value = settings.get(args[2], "")
        return (0, f"{value}\n", "") if value else (1, "", "")

    aws = mock.Mock()
    aws.run = run
    return aws, asked


def _kind(settings: dict[str, str], name: str = PROFILE, **kwargs) -> str:
    aws, _asked = _gateway(settings, **kwargs)
    with _scripted_gateway(aws):
        return asyncio.run(accounts_mod.classify_profile(name))


def _runs_out(settings: dict[str, str]) -> bool:
    """What core's ``aws_account_policy`` seam is told about the profile's sign-in."""
    aws, _asked = _gateway(settings)
    with _scripted_gateway(aws):
        return asyncio.run(seams.PROVIDERS["aws_account_policy"].is_sso_profile(PROFILE))


LOGIN = {"login_session": "arn:aws:iam::111122223333:user/someone", "region": "us-east-2"}
SSO = {"sso_session": "my-sso"}
LEGACY_SSO = {"sso_start_url": "https://example-org.awsapps.com/start"}
PROCESS = {"credential_process": "/usr/local/bin/tool"}
STATIC_KEYS = {"region": "us-east-1"}


def test_an_aws_login_profile_is_kind_login_with_its_own_reconnect_command():
    """The named case: ``configure get login_session`` answers for ``proj``."""
    handlers = _registered()
    aws, asked = _gateway(LOGIN)
    registry = {
        "version": 2,
        "default": "",
        "profiles": [
            {"name": PROFILE, "region": "us-east-2", "account": "", "verified_at": "", "note": ""}
        ],
    }
    with (
        mock.patch.object(routes_mod, "is_app_enabled", return_value=True),
        mock.patch.object(deploy_profiles, "load_registry", return_value=registry),
        _scripted_gateway(aws),
    ):
        resp = asyncio.run(
            handlers[("GET", "/profiles/{name}/reconnect-plan")](  # type: ignore[operator]
                _request(
                    "GET", f"/profiles/{PROFILE}/reconnect-plan", match_info={"name": PROFILE}
                )
            )
        )

    assert resp.status == 200
    assert _payload(resp) == {
        "method": "terminal",
        "kind": "login",
        "command": "aws login --profile proj",
    }
    # Setting names only, under the profile's own name: the value is never kept.
    assert asked == [
        (PROFILE, "sso_session"),
        (PROFILE, "sso_start_url"),
        (PROFILE, "credential_process"),
        (PROFILE, "login_session"),
    ]
    assert _runs_out(LOGIN) is True


@pytest.mark.parametrize(
    ("settings", "kind", "command", "runs_out"),
    [
        (SSO, "sso", "aws sso login --profile proj", True),
        (LEGACY_SSO, "sso", "aws sso login --profile proj", True),
        (PROCESS, "credential-process", "aws sts get-caller-identity --profile proj", False),
        (STATIC_KEYS, "other", "aws configure --profile proj", False),
        # A profile that holds an earlier kind's setting as well keeps that kind.
        ({**SSO, **LOGIN}, "sso", "aws sso login --profile proj", True),
        ({**PROCESS, **LOGIN}, "credential-process", "aws sts get-caller-identity --profile proj", False),
    ],
    ids=["sso", "legacy-sso", "credential-process", "static-keys", "sso+login", "process+login"],
)
def test_every_other_profile_keeps_its_answer(settings, kind, command, runs_out):
    assert _kind(settings) == kind
    assert accounts_mod.reconnect_plan(kind, PROFILE)["command"] == command
    assert _runs_out(settings) is runs_out


@pytest.mark.parametrize("name", ["bad name", "a;b", "$(id)", ""])
def test_a_name_outside_the_profile_charset_is_never_asked_about_or_shown(name):
    aws, asked = _gateway(LOGIN)
    with _scripted_gateway(aws):
        kind = asyncio.run(accounts_mod.classify_profile(name))

    assert kind == "other"
    assert asked == []
    assert accounts_mod.reconnect_plan("login", name) == {
        "method": "terminal",
        "kind": "other",
        "command": "",
    }


def test_a_gateway_that_does_not_allow_the_read_is_asked_once_and_answers_as_before():
    """An older Kiro Crew refuses ``login_session``; each refusal is a security log row."""
    aws, asked = _gateway(LOGIN, refuse=("login_session",))
    with _scripted_gateway(aws):
        first = asyncio.run(accounts_mod.classify_profile(PROFILE))
        second = asyncio.run(accounts_mod.classify_profile("other-proj"))

    assert (first, second) == ("other", "other")
    assert [setting for _profile, setting in asked].count("login_session") == 1
    assert accounts_mod.reconnect_plan(first, PROFILE)["command"] == "aws configure --profile proj"


def test_another_refusal_of_the_read_is_not_remembered():
    """Only "this gateway does not allow it" is final; a disabled app's refusal is not."""
    aws, asked = _gateway(LOGIN)
    real_run = aws.run
    refused_once: list[bool] = []

    def run(args, profile="", timeout=30, **kw):
        if args[2] == "login_session" and not refused_once:
            refused_once.append(True)
            raise _GatewayRefused("not_enabled")
        return real_run(args, profile, timeout, **kw)

    aws.run = run
    with _scripted_gateway(aws):
        first = asyncio.run(accounts_mod.classify_profile(PROFILE))
        second = asyncio.run(accounts_mod.classify_profile(PROFILE))

    assert (first, second) == ("other", "login")
    assert asked.count((PROFILE, "login_session")) == 1
