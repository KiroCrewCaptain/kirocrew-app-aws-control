"""Create drive names the bucket it leaves behind when it stops after the create.

Once ``create-bucket`` has succeeded, every later stop (the owner check, the
gateway's refused or failed hardening, a CLI that does not finish) raises ``storage.BucketLeftBehind`` naming that bucket, and the
bootstrap route sends the name as the 502's ``bucket`` field. The page reads
that field to say which empty bucket to delete; a create that stopped before
any bucket existed carries no ``bucket``, and the page keeps saying nothing was
changed.
"""

from __future__ import annotations

import asyncio
import subprocess
from unittest import mock
from unittest.mock import AsyncMock

import pytest
from aws_control_app_helpers import (  # noqa: F401 -- fixtures are used by name
    ACCOUNT,
    _enabled_owner_env,
    _fresh_snapshot,
    _GatewayRefused,
    _payload,
    _registered,
    _request,
    _scripted_gateway,
)

from kiro_crew import aws_consent
from kiro_crew.deploy.engine import AWSError
from backend import storage

BUCKET = "kirocrew-drive-0123456789ab"


def _gateway(harden_error: Exception | None = None) -> mock.Mock:
    """``ctx.aws_cli`` at App Kit level 51 whose hardening raises *harden_error*, if any."""
    return mock.Mock(
        Refused=_GatewayRefused,
        authorize=AsyncMock(return_value=object()),
        harden_bucket=mock.Mock(side_effect=harden_error, return_value=()),
    )


def _no_drive_listed(args, profile, *, action, timeout=30, region="", staging=None):
    """``_checked`` for every gateway call: discovery lists no tagged bucket."""
    if args[:2] == ["resourcegroupstaggingapi", "get-resources"]:
        return '{"ResourceTagMappingList": []}'
    return ""


def _failing_on(verb: str, error: Exception):
    """``_checked`` that raises *error* on the ``s3api <verb>`` call."""

    def checked(args, profile, *, action, timeout=30, region="", staging=None):
        if args[:2] == ["s3api", verb]:
            raise error
        return _no_drive_listed(args, profile, action=action, timeout=timeout)

    return checked


def _create(checked, run_aws=None, aws=None):
    """Run the real ``create_drive`` through *aws*, the bound ``ctx.aws_cli``; the error."""
    from backend import _host

    with (
        mock.patch.object(_host.context(), "aws_cli", aws if aws is not None else _gateway()),
        mock.patch.object(storage, "new_bucket_name", return_value=BUCKET),
        mock.patch.object(storage, "_checked", side_effect=checked),
        mock.patch.object(
            storage, "run_aws", side_effect=run_aws or (lambda *a, **k: (0, "", ""))
        ),
        pytest.raises(AWSError) as raised,
    ):
        storage.create_drive("p", "us-west-2", ACCOUNT)
    return raised.value


class TestTheCreateNamesTheBucketItLeaves:
    def test_a_failed_create_names_no_bucket(self):
        """``create-bucket`` itself failed: there is no bucket to name."""
        error = AWSError("s3:CreateBucket failed: AccessDenied")
        failed = _create(_failing_on("create-bucket", error))
        assert failed is error
        assert not isinstance(failed, storage.BucketLeftBehind)

    def test_a_failed_owner_check_names_the_bucket_with_its_own_message(self):
        failed = _create(_no_drive_listed, run_aws=lambda *a, **k: (1, "", "(403) Forbidden"))
        assert isinstance(failed, storage.BucketLeftBehind)
        assert failed.bucket == BUCKET
        assert str(failed).startswith(f"bucket {BUCKET} could not be confirmed to belong")
        assert isinstance(failed.__cause__, AWSError)

    def test_a_failed_hardening_step_names_the_bucket_and_keeps_the_iam_hint(self):
        error = AWSError("s3:PutBucketVersioning failed: AccessDenied", missing_statement="Drive")
        failed = _create(_no_drive_listed, aws=_gateway(error))
        assert isinstance(failed, storage.BucketLeftBehind)
        assert failed.bucket == BUCKET
        message = str(failed)
        assert BUCKET in message and "s3:PutBucketVersioning failed" in message
        assert "not a drive" in message and "Create drive again" in message
        assert failed.missing_statement == "Drive"
        assert failed.__cause__ is error

    def test_a_cli_that_does_not_finish_after_the_create_names_the_bucket(self):
        timeout = subprocess.TimeoutExpired("aws", 30)

        def run_aws(args, profile, timeout_secs=30, **_kwargs):
            if args[:2] == ["s3api", "head-bucket"]:
                raise timeout
            return 0, "", ""

        failed = _create(_no_drive_listed, run_aws=run_aws)
        assert isinstance(failed, storage.BucketLeftBehind)
        assert failed.bucket == BUCKET and failed.__cause__ is timeout
        assert "not a drive" in str(failed)

    @pytest.mark.parametrize(
        "error",
        [
            AWSError("s3:PutEncryptionConfiguration failed: AccessDenied"),
            _GatewayRefused("not_enabled"),
        ],
        ids=["step-failed", "refused"],
    )
    def test_a_stopped_gateway_hardening_names_the_bucket(self, error):
        failed = _create(_no_drive_listed, aws=_gateway(error))
        assert isinstance(failed, storage.BucketLeftBehind)
        assert failed.bucket == BUCKET and failed.__cause__ is error


def _confirm(checked, aws=None):
    """POST a confirmed bootstrap that runs the real create through *aws*; the response."""
    handlers = _registered()
    p1, p2, p3 = _enabled_owner_env()
    with (
        p1,
        p2,
        p3,
        mock.patch.object(aws_consent, "refuse_and_log", AsyncMock(return_value=True)),
        _scripted_gateway(aws if aws is not None else _gateway()),
        mock.patch.object(storage, "new_bucket_name", return_value=BUCKET),
        mock.patch.object(storage, "_checked", side_effect=checked),
        mock.patch.object(storage, "run_aws", return_value=(0, "", "")),
    ):
        req = _request("POST", f"/drive/{ACCOUNT}/bootstrap", match_info={"account": ACCOUNT})
        req.json = AsyncMock(return_value={"confirm": True})  # type: ignore[method-assign]
        return asyncio.run(
            handlers[("POST", "/drive/{account}/bootstrap")](req)  # type: ignore[operator]
        )


class TestTheRouteSendsTheBucketItLeaves:
    def test_a_failed_hardening_step_answers_the_bucket(self):
        error = AWSError("s3:PutBucketVersioning failed: AccessDenied")
        resp = _confirm(_no_drive_listed, aws=_gateway(error))
        assert resp.status == 502
        body = _payload(resp)
        assert body["code"] == "aws_call_failed" and body["bucket"] == BUCKET
        assert BUCKET in body["error"] and "created" not in body

    def test_a_stopped_gateway_hardening_answers_the_bucket(self):
        resp = _confirm(_no_drive_listed, aws=_gateway(_GatewayRefused("not_just_created")))
        assert resp.status == 502
        body = _payload(resp)
        assert body["code"] == "aws_call_failed" and body["bucket"] == BUCKET

    def test_a_failed_create_answers_no_bucket(self):
        """Nothing was made, so the page keeps saying nothing was changed."""
        error = AWSError("s3:CreateBucket failed: AccessDenied")
        resp = _confirm(_failing_on("create-bucket", error))
        assert resp.status == 502
        body = _payload(resp)
        assert body["code"] == "aws_call_failed"
        assert "bucket" not in body
