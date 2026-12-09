"""The AWS names, patterns and texts this app shares with Kiro Crew, as its own copies.

The built-in read each of these from Kiro Crew's deploy engine, its deploy profile
registry or its paid-service consent gate. They are either data both sides must agree
on (the consent service ids, the tag a drive bucket carries, the TLS-only bucket-policy
statement, the profile and region patterns, the default region) or small helpers with
no policy of their own. ``tests/test_copied_host_values.py`` holds every one of them
equal to the pinned Kiro Crew's: a change on that side fails the test, and the copy
here follows it.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

# -- the paid-service consent gate --

#: The consent ids the gateway keys its paid-service grants by: ``s3`` covers the
#: drive, the Library and the backups, ``ce`` the bill.
SERVICE_S3 = "s3"
SERVICE_COST_EXPLORER = "ce"

#: The AWS CLI services whose calls the gateway's ``ctx.aws_cli`` runs only under a
#: consent ticket, each to the consent id the ticket is for (``aws_cli_sdk``).
PAID_SERVICES: dict[str, str] = {"s3": SERVICE_S3, "s3api": SERVICE_S3, "ce": SERVICE_COST_EXPLORER}

#: Profile names are interpolated into an ``aws`` CLI argv. Values are argv elements
#: (never a shell string), so the classic injection does not apply, but a leading dash
#: would still let a value be read as an OPTION rather than as the value of the option
#: before it. So the first character is alphanumeric, and the rest are the charset AWS
#: itself allows plus ``@`` and ``=`` (the IAM entity charset; existing configs may
#: carry them). ``\Z`` (not ``$``) so a trailing newline in a config-sourced value
#: cannot slip past. ``-`` stays last so the class is a literal, never a range. This is
#: a shell-safety gate, not a secret gate: a name shaped like a credential passes it.
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+@=-]{0,127}\Z")


def credential_source(profile: str) -> str:
    """Describe WHERE credentials for ``profile`` come from, for display.

    An empty profile passes nothing to the provider, so its own default chain resolves
    (environment variables, the shared config's ``default`` profile, container or
    instance metadata). Naming that explicitly is the point: "default" reads as safe,
    "whichever account the ambient environment resolves to" does not.
    """
    if profile:
        return f"profile {profile}"
    return "AWS CLI default credential provider chain"


# -- the deploy profile registry --

#: The shape of an AWS region name, which a profile's own ``region`` setting must have
#: before it is trusted: the config file is operator-writable text that would otherwise
#: flow into an argv.
REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d+$")


def now_iso() -> str:
    """The current UTC time, to the second, as the profile registry stamps it."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# -- the deploy engine --

#: The region a call runs in when neither the request nor the profile names one.
DEFAULT_REGION = "us-west-2"

#: The tag every bucket Kiro Crew creates carries, the drive's included; discovery by
#: tag requires it.
TAG_MANAGED = "kirocrew:managed"

#: The Sid of :func:`deny_insecure_transport_statement`, so a caller merging it into an
#: existing policy can tell whether it is already there.
DENY_INSECURE_TRANSPORT_SID = "KiroCrewDenyInsecureTransport"


def deny_insecure_transport_statement(bucket: str, partition: str = "aws") -> dict:
    """A bucket-policy statement that refuses every request not sent over TLS."""
    return {
        "Sid": DENY_INSECURE_TRANSPORT_SID,
        "Effect": "Deny",
        "Principal": "*",
        "Action": "s3:*",
        "Resource": [f"arn:{partition}:s3:::{bucket}", f"arn:{partition}:s3:::{bucket}/*"],
        "Condition": {"Bool": {"aws:SecureTransport": "false"}},
    }


#: What :func:`trimmed_stderr` answers in place of stderr the scrub could not run over,
#: and what a route's log-only error line carries in its place
#: (``routes_parts.common._log_safe_error``): the gateway's own wording for that state
#: (``kiro_crew.platform.context.LOG_WITHHELD_PLACEHOLDER``), the same words the backup
#: engine's log lines carry, so a reader sees one phrase whichever side withheld a text.
STDERR_WITHHELD = "<withheld: redaction unavailable>"


def trimmed_stderr(err: str, limit: int = 200) -> str:
    """CLI stderr, SCRUBBED and then trimmed -- in that order.

    Order is the whole point. Trimming first can cut a credential in half, and a
    half token matches no redaction pattern: the fragment then survives every
    downstream pass (a response body, an audit row, a log line) because by the
    time a redactor sees the string, the evidence that it WAS a credential is
    gone. Redacting the full text first means the placeholder is what gets
    trimmed, so the cutoff can only shorten already-safe text.

    The scrub is the backend SDK's outbound pass (``scrub_outbound``), read at call
    time: credential shapes, the credential values inside URLs and the links a reader
    would be shown as blocked, through the gateway's ACTIVE policy, so an edition's
    extra patterns apply too. Only its ``text`` is kept.

    Never raises. The scrub raises when the policy cannot be composed, and then the
    stderr is withheld: :data:`STDERR_WITHHELD` is what gets trimmed. Every caller puts
    the result in an ``AWSError``, and the handlers that catch one catch it AS an
    ``AWSError``: the backup skip probe logs ``head_object_meta``'s and uploads in full,
    drive creation and the first upload to a drive log ``ensure_tls_only_policy``'s and
    carry on without the policy, and drive creation turns ``_assert_owned_by``'s into
    ``BucketLeftBehind``. A raise of another type would escape them, so the refusal
    keeps its type and only the stderr is held back.
    An error that reaches a response body still goes through the HTTP surface's own
    scrub, which refuses as before. Callers may scrub again at their own boundary;
    these passes are idempotent.
    """
    from ._host import scrub_outbound

    try:
        text = scrub_outbound(err.strip()).text
    except Exception:  # noqa: BLE001 - any failure withholds the stderr, never passes it
        text = STDERR_WITHHELD
    return text[:limit]
