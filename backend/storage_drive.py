"""The drive bucket's identity and its key namespace.

The naming scheme and the tags discovery requires, the console sections and their key
prefixes with the key-length ceiling, and finding and creating the drive by tag. Key
validation itself, ``validate_key``, stays in the facade.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import subprocess
from typing import Any, Optional

from ._host import engine
from ._host import AWSError, _checked, _harden_bucket
from .aws_values import (
    DEFAULT_REGION,
    DENY_INSECURE_TRANSPORT_SID,
    TAG_MANAGED,
    deny_insecure_transport_statement,
    trimmed_stderr,
)

#: The facade's own logger (one object across the storage family), so the facade's
#: name check sees a single ``logger`` and log lines keep the facade's name.
logger = logging.getLogger(__name__.rpartition(".")[0] + ".storage")

BUCKET_PREFIX = "kirocrew-drive-"
#: The complete naming scheme new_bucket_name() produces: prefix + 12 hex
#: chars. Discovery requires a FULL match so a similarly-prefixed foreign
#: bucket can never be adopted as the drive.
_BUCKET_NAME_RE = re.compile(r"kirocrew-drive-[0-9a-f]{12}")
TAG_DRIVE = "kirocrew:drive"
#: One drive per account for now; the tag VALUE is reserved for a future
#: multi-drive world so discovery never has to change shape.
DRIVE_ID = "default"

#: Console section → key prefix. The section name is the API-level concept;
#: handlers map it here and a raw prefix never crosses the HTTP boundary.
SECTION_PREFIXES: dict[str, str] = {
    "library": "artifacts/",
    "drive": "drive/",
    "backup": "backup/",
}

_MAX_KEY_LEN = 900


def section_key(section: str, key: str) -> str:
    """The full object key for ``key`` inside ``section`` (validated)."""
    prefix = SECTION_PREFIXES[section]
    return f"{prefix}{key}"


def new_bucket_name() -> str:
    return f"{BUCKET_PREFIX}{secrets.token_hex(6)}"


# --- discovery (stateless-by-tag) ------------------------------------------


def searched_region(region: str) -> str:
    """The one region :func:`find_drive` searches when asked with ``region``."""
    return region or DEFAULT_REGION


def no_drive_message(region: str) -> str:
    """What to tell the owner when :func:`find_drive` found no drive.

    The drive is one per account, but the tagging API answers for one region only,
    so "no drive" means "none in this region". Saying which region was searched is
    what lets an owner whose drive was created from a profile in another region see
    why it is missing, instead of creating a second one.
    """
    return (
        f"this account has no drive yet in {searched_region(region)}; only that region "
        "is searched, so a drive created from a profile in another region is not seen"
    )


def find_drive(profile: str, region: str, *, account: str) -> Optional[str]:
    """Resolve the account's drive bucket by tags, or None when absent.

    Same trust posture as deploy-web's ``find_site_by_tag``: both tags ANDed,
    naming scheme required, ambiguity fails loud.

    ``account`` is the identity the caller verified, and the bucket that comes
    back is checked against it before it is returned. Discovery goes through the
    tagging API with a PROFILE, and a profile is a name resolved by a child CLI
    process -- repointed from A to B it discovers B's bucket, and a request for
    ``/drive/A`` would then read and write B's drive without B's owner ever
    consenting. The tags cannot carry that binding (they are attacker-writable in
    the same way the config file is), so the binding is asserted against S3
    itself. Every drive route resolves its bucket through here, which is why one
    assertion at this choke point binds the whole surface.
    """
    out = _checked(
        [
            "resourcegroupstaggingapi",
            "get-resources",
            "--tag-filters",
            f"Key={TAG_DRIVE},Values={DRIVE_ID}",
            f"Key={TAG_MANAGED},Values=true",
            "--resource-type-filters",
            "s3:bucket",
            "--region",
            searched_region(region),
            "--output",
            "json",
        ],
        profile,
        action="tag:GetResources",
    )
    try:
        data = json.loads(out or "{}")
    except json.JSONDecodeError:
        return None
    buckets: list[str] = []
    for mapping in data.get("ResourceTagMappingList", []):
        arn = mapping.get("ResourceARN", "")
        # Match the SERVICE, not the partition. An S3 bucket ARN is
        # ``arn:<partition>:s3:::<name>`` and the partition is not always
        # ``aws``: GovCloud tags come back as ``arn:aws-us-gov:s3:::...`` and
        # China as ``arn:aws-cn:s3:::...``. A hardcoded ``arn:aws:s3:::`` prefix
        # silently drops the drive we ourselves created on those partitions, so
        # the console reports no drive and a second confirm mints a second
        # billable bucket. Anchoring on ``:s3:::`` is partition-independent and
        # still rejects any other service's ARN.
        if ":s3:::" not in arn or not arn.startswith("arn:"):
            continue
        candidate = arn.split(":s3:::", 1)[1]
        # Full naming-scheme match, not a prefix: a bucket named
        # "kirocrew-drive-company-data" that somehow carries both tags must
        # not become the mutation target. Our names are always
        # BUCKET_PREFIX + token_hex(6) (see new_bucket_name).
        if _BUCKET_NAME_RE.fullmatch(candidate):
            buckets.append(candidate)
    if len(buckets) > 1:
        raise AWSError(
            f"ambiguous drive: {len(buckets)} buckets carry the drive tags — "
            "refusing to guess; remove the tag from the impostor"
        )
    if not buckets:
        return None
    # The tags said which bucket; S3 says whose it is. Only the second is
    # trustworthy, and it is asked BEFORE the name is handed to any caller.
    _assert_owned_by(buckets[0], profile, account)
    return buckets[0]


# --- creation ---------------------------------------------------------------


class BucketLeftBehind(AWSError):
    """Create drive stopped after its bucket was made; ``bucket`` names that bucket.

    The bucket never got the drive tags, so discovery never returns it and nothing is
    ever written to it: it is empty and is not a drive. The route sends the name beside
    the error, so the page can name the bucket to delete instead of saying that nothing
    was changed.
    """

    def __init__(
        self, message: str, *, bucket: str, missing_statement: Optional[str] = None
    ) -> None:
        super().__init__(message, missing_statement=missing_statement)
        self.bucket = bucket


def _assert_owned_by(bucket: str, profile: str, account: str) -> None:
    """Refuse to continue unless ``bucket`` really is owned by ``account``.

    The caller verifies the account by probing the profile's live identity, but
    ``create-bucket`` then runs in a FRESH CLI process that resolves the profile
    itself against a config file any local writer can change. No amount of
    re-ordering closes that: the two resolutions are separate processes, so the
    only way to know which account the bucket landed in is to ask about the
    bucket.

    ``head-bucket --expected-bucket-owner`` is that question -- S3 answers 403
    when the bucket is not owned by the id passed in. Binding credentials
    instead (resolving the profile once and reusing the material for both calls)
    would make this app read credential material, which the names-only invariant
    forbids for exactly the reasons that invariant exists.

    On mismatch this raises WITHOUT deleting the bucket. Two reasons: a delete is
    a blind destructive call into an account we just failed to identify, and it
    is not needed for safety -- the discovery tags have not been written yet, so
    the bucket is not a drive, is never returned by discovery, and never receives
    a single object. What is left behind is an empty, untagged, unbilled bucket,
    named in the error so the owner can remove it deliberately.
    """
    rc, _out, err = engine.run_aws(
        [
            "s3api",
            "head-bucket",
            "--bucket",
            bucket,
            "--expected-bucket-owner",
            account,
        ],
        profile,
        30,
    )
    if rc == 0:
        return
    # Ambiguity is treated exactly like mismatch. A throttle or a network blip
    # leaves us unable to say which account this is, and proceeding to tag it
    # would turn "unknown" into "this is your drive".
    # trimmed_stderr, never a raw slice: it redacts BEFORE truncating. Cutting
    # first can split a credential across the boundary, and a half-token matches
    # no redactor pattern downstream, so the fragment would travel into this
    # response and the audit log looking harmless.
    raise AWSError(
        f"bucket {bucket} could not be confirmed to belong to account {account}; "
        f"refusing to use it. If it was just created it is empty and untagged, is "
        f"not a drive, and can be removed. ({trimmed_stderr(err)})"
    )


def create_drive(
    profile: str, region: str, account: str, *, aws: Any = None, consent: Any = None
) -> str:
    """Create + harden the drive bucket, versioning ON. Returns the name.

    Caller holds the confirm gate; by the time this runs a human has approved
    the resource. ``account`` is the identity the caller verified, and is
    re-checked against the bucket itself once it exists -- see
    :func:`_assert_owned_by`.

    ``aws`` is the gateway's ``ctx.aws_cli`` when it hardens buckets itself
    (``_host.bucket_hardening``), with ``consent`` the S3 ticket it issued for
    this profile and region. Then the bucket is created through it, and after
    the owner check and the TLS-only policy the gateway runs the whole lockdown
    on it: versioning, the public access block, ownership controls, encryption
    and, last, the discovery tags. Without ``aws`` the same steps run through
    the host functions.

    Once the bucket exists, every way the rest can stop (the owner check, a
    refused hardening, a step that fails, a CLI that does not finish) raises
    :class:`BucketLeftBehind` naming it. That bucket is never tagged, so it is
    never discovered as a drive.

    Recovery-safe: if a prior attempt created the bucket but died before
    tagging, discovery misses it — acceptable at this stage because the opaque
    name never collides and hardening puts are idempotent.
    """
    bucket = new_bucket_name()
    location = []
    if region != "us-east-1":
        location = ["--create-bucket-configuration", f"LocationConstraint={region}"]
    if aws is not None:
        # The gateway appends the ticket's region itself and refuses a `--region`.
        create = ["s3api", "create-bucket", "--bucket", bucket, *location]
        aws.checked(create, profile, action="s3:CreateBucket", consent=consent)
    else:
        create = ["s3api", "create-bucket", "--bucket", bucket, "--region", region, *location]
        _checked(create, profile, action="s3:CreateBucket")
    # The bucket exists from here on, so whatever stops the rest, the error names it:
    # the owner reads "delete this bucket", never "nothing was changed". Any exception,
    # not only `AWSError`: a CLI that times out or cannot start leaves the same bucket.
    try:
        _make_drive(bucket, profile, region, account, aws)
    except BucketLeftBehind:
        raise
    except Exception as exc:
        raise BucketLeftBehind(
            f"bucket {bucket} was created, but setting it up stopped: {exc}. It has no "
            f"drive tags, so it is not a drive and holds nothing: fix the cause, run "
            f"Create drive again for a new one, and remove this bucket.",
            bucket=bucket,
            missing_statement=getattr(exc, "missing_statement", None),
        ) from exc
    return bucket


def _make_drive(bucket: str, profile: str, region: str, account: str, aws: Any) -> None:
    """Turn the bucket :func:`create_drive` just made into the drive, tags last."""
    # BEFORE anything makes this bucket usable or findable: confirm whose it is.
    try:
        _assert_owned_by(bucket, profile, account)
    except AWSError as exc:
        # Its message already names the bucket and says it is not a drive.
        raise BucketLeftBehind(str(exc), bucket=bucket) from exc
    # Versioning BEFORE the discovery tags (the drive's delta from
    # deploy-web): tags are what make the bucket discoverable, so everything
    # a discovered drive promises must already hold by the time they land.
    # A crash or missing permission here leaves an untagged bucket that
    # discovery never returns — an orphan to clean up, never a
    # half-configured drive that silently loses overwrite history. Through
    # the gateway, its hardening turns versioning on as its first step.
    if aws is None:
        _checked(
            [
                "s3api",
                "put-bucket-versioning",
                "--bucket",
                bucket,
                "--versioning-configuration",
                "Status=Enabled",
            ],
            profile,
            action="s3:PutBucketVersioning",
        )
    # Best effort, and here rather than in the shared `_harden_bucket`: deploy-web
    # writes its own bucket policy later with `put_oac_bucket_policy`, which would
    # replace this one. Not required, because the recommended drive IAM tier
    # deliberately has no s3:PutBucketPolicy -- with it, the same principal could
    # grant itself reads of the write-only backup prefix.
    try:
        ensure_tls_only_policy(bucket, profile, region, account=account)
    except (AWSError, OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "aws-control: drive %s was created without its TLS-only bucket policy "
            "(this needs s3:GetBucketPolicy and s3:PutBucketPolicy): %s",
            bucket,
            exc,
        )
    if aws is not None:
        # Versioning first, the tags last, every setting the gateway's own. A refusal
        # (nothing of the hardening ran) or a failed step (the steps after it did not
        # run) leaves a bucket without the discovery tags, so `find_drive` never
        # returns it; the create fails naming it, so the owner can remove it.
        try:
            aws.harden_bucket(bucket)
        except getattr(aws, "Refused", ()) as exc:
            reason = str(getattr(exc, "reason", "") or "refused")
            raise BucketLeftBehind(
                f"bucket {bucket} was created, but the gateway refused to harden it "
                f"({reason}). It has no drive tags, so it is not a drive and holds "
                f"nothing: run Create drive again for a new one, and remove this bucket.",
                bucket=bucket,
            ) from exc
        except AWSError as exc:
            raise BucketLeftBehind(
                f"bucket {bucket} was created, but hardening it stopped: {exc}. It has "
                f"no drive tags, so it is not a drive and holds nothing: fix the cause, "
                f"run Create drive again for a new one, and remove this bucket.",
                bucket=bucket,
                missing_statement=getattr(exc, "missing_statement", None),
            ) from exc
        return
    _harden_bucket(
        bucket,
        profile,
        f"TagSet=[{{Key={TAG_MANAGED},Value=true}},"
        f"{{Key={TAG_DRIVE},Value={DRIVE_ID}}}]",
    )


def _partition(region: str) -> str:
    """The ARN partition a bucket in ``region`` lives in."""
    if region.startswith("us-gov-"):
        return "aws-us-gov"
    if region.startswith("cn-"):
        return "aws-cn"
    return "aws"


def ensure_tls_only_policy(bucket: str, profile: str, region: str, *, account: str) -> None:
    """Make the drive's bucket policy refuse every request not sent over TLS.

    Merged, not replaced: every statement the owner wrote stays as written, even one
    about transport. Only a statement under this code's own Sid is rewritten, and only
    when it is not exactly the expected one. A policy that already carries exactly
    this statement is left alone, so this costs one read once applied. Both calls pin
    ``account`` as the bucket owner, like every other drive call.
    """
    rc, out, err = engine.run_aws(
        [
            "s3api",
            "get-bucket-policy",
            "--bucket",
            bucket,
            "--expected-bucket-owner",
            account,
            "--output",
            "json",
        ],
        profile,
        30,
    )
    if rc == 0:
        try:
            policy = json.loads(json.loads(out or "{}").get("Policy") or "{}")
        except (json.JSONDecodeError, AttributeError) as exc:
            raise AWSError(f"the bucket policy on {bucket} could not be read") from exc
        if not isinstance(policy, dict):
            raise AWSError(f"the bucket policy on {bucket} is not a JSON object")
    elif "NoSuchBucketPolicy" in (err or ""):
        policy = {}
    else:
        raise AWSError(
            f"the bucket policy on {bucket} could not be read ({trimmed_stderr(err)})"
        )
    statements = policy.get("Statement") or []
    if isinstance(statements, dict):
        statements = [statements]
    wanted = deny_insecure_transport_statement(bucket, _partition(region))
    if wanted in statements:
        return
    statements = [
        s
        for s in statements
        if not (isinstance(s, dict) and s.get("Sid") == DENY_INSECURE_TRANSPORT_SID)
    ]
    statements.append(wanted)
    policy = {"Version": policy.get("Version") or "2012-10-17", **policy, "Statement": statements}
    _checked(
        [
            "s3api",
            "put-bucket-policy",
            "--bucket",
            bucket,
            "--expected-bucket-owner",
            account,
            "--policy",
            json.dumps(policy),
        ],
        profile,
        action="s3:PutBucketPolicy",
    )
