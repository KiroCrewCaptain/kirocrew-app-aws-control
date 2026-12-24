"""Account routes: the account list, reconnect plans, the profile registry, the
bill and the IAM policy."""

from __future__ import annotations

import asyncio
import os
from typing import Any

from aiohttp import web

from .._host import aws_profiles
from .. import _host
from .. import accounts as accounts_mod
from .. import backup as backup_mod
from .. import costs as costs_mod
from .common import (
    _account_target,
    _aws_failed,
    _bad_request,
    _body,
    _consent,
    _not_found,
    _refused_by_gateway,
    _safe_error,
    _unavailable,
    _unsupported,
)
from .._host import AWSError
from ..aws_values import PROFILE_RE, SERVICE_COST_EXPLORER

# --------------------------------------------------------------------------
# Accounts + reconnect (foundations)
# --------------------------------------------------------------------------


async def _nightly_off(snapshot: dict[str, Any] | None) -> str | None:
    """Why the nightly backup cannot run now, or ``None``: ``nightlyOff`` for the page.

    *snapshot* is the accounts read, ``None`` when the gateway refused it over a
    permission that waits for the owner. ``None`` too when no nightly is switched on.
    Worked out per read rather than taken from the loop's skip record, which is as old as
    the latest wake.
    """
    if snapshot is None or accounts_mod.identity_check_waits(snapshot):
        reason = backup_mod.SKIP_NOT_APPROVED
    elif accounts_mod.default_account_works(snapshot):
        return None
    else:
        reason = backup_mod.SKIP_NO_KEY
    return reason if await asyncio.to_thread(backup_mod.nightly_enabled_any_account) else None


async def _handle_accounts(request: web.Request) -> web.Response:
    refresh = request.rel_url.query.get("refresh") == "1"
    try:
        snapshot = await accounts_mod.list_accounts(refresh=refresh)
    except PermissionError as exc:
        # The refusal is itself the answer to "why is the nightly off", so it carries it:
        # the page can say so without any read the held permission guards.
        refused = (
            _refused_by_gateway(exc, nightlyOff=await _nightly_off(None))
            if _host.waits_for_approval(exc)
            else None
        )
        if refused is None:
            raise
        return refused
    payload = {
        **snapshot,
        "nightlyOff": await _nightly_off(snapshot),
        "nightlyNoKeySkip": await asyncio.to_thread(backup_mod.nightly_skip),
    }
    return web.json_response(payload)


async def _handle_reconnect_plan(request: web.Request) -> web.Response:
    """Classification + guidance, no action. Registered profiles only, so
    attacker-shaped names are never echoed into a guidance card."""
    name = request.match_info.get("name", "")
    reg = await asyncio.to_thread(aws_profiles().registry)
    if name not in {p["name"] for p in reg["profiles"]}:
        return _not_found("unknown profile", "unknown_profile")
    kind = await accounts_mod.classify_profile(name)
    plan = accounts_mod.reconnect_plan(kind, name)
    return web.json_response(plan)


#: Ceiling on registered profiles, matching the deploy registry's own cap, which the
#: gateway enforces on every add. The portal must not be the surface that grows the
#: registry past what deploy will accept, or a profile registered here becomes
#: unusable there.
_MAX_REGISTERED = 50


def _aws_cli_v1() -> web.Response:
    """The scan failed because the gateway's ``aws`` is AWS CLI v1, which has no
    ``configure list-profiles``. 501 rather than 503: every retry fails the same way."""
    return _unsupported(
        "the gateway's aws is AWS CLI v1, which cannot list profiles; "
        "put AWS CLI v2 first on the gateway's PATH",
        "unsupported_aws_cli_v1",
    )


async def _handle_profiles_available(request: web.Request) -> web.Response:  # noqa: ARG001
    """Profile NAMES the AWS CLI knows, annotated with whether we registered them.

    This is the answer to "why can I not see my accounts": the portal only ever
    showed the REGISTERED set, and nothing on the page listed what else exists,
    so an operator with many local profiles had no way in.

    Names only, and not read from disk -- the gateway's ``discover`` shells
    ``aws configure list-profiles``, which enumerates the sections itself, so no
    credential file is ever opened here. The call is local and free, so it needs
    no consent gate. Names still go through the redactor: a profile name is
    operator-authored text on a display path, the same reason the account
    snapshot redacts its own.
    """
    profiles = aws_profiles()
    available = await asyncio.to_thread(profiles.discover)
    # Discovery is POSIX-only, so the two reasons it returns nothing get
    # different answers. On Windows the platform is the more useful thing to
    # report and the payload already carries it, so that case keeps its 200 and
    # its own copy (which names WSL). Anywhere else, `None` means the scan could
    # not run: the frontend has a retryable notice for a failed scan and reads a
    # 200 as the authoritative list, so returning one here is what turns "could
    # not look" into "you have no profiles".
    supported = os.name != "nt"
    if available is None and supported:
        if await asyncio.to_thread(accounts_mod.aws_cli_is_v1):
            return _aws_cli_v1()
        return _unavailable(
            "could not list this machine's AWS profiles",
            "profiles_unavailable",
        )
    reg = await asyncio.to_thread(profiles.registry)
    registered = {p["name"] for p in reg["profiles"]}
    rows = [
        {"name": accounts_mod._safe_field(name), "registered": name in registered}
        for name in (available or [])
        if PROFILE_RE.match(name)
    ]
    return web.json_response(
        {
            "profiles": rows,
            "registeredCount": len(registered),
            "max": _MAX_REGISTERED,
            # `profiles` is empty in two cases, and `supported` is what tells
            # them apart. False: Windows, where discovery cannot run at all, so
            # the UI says that instead of implying the operator has none. True:
            # the scan ran and the machine really has nothing left to register.
            # A scan that could NOT run where it should have never reaches here,
            # because it answered 503 above.
            "supported": supported,
        }
    )


async def _handle_profiles_register(request: web.Request) -> web.Response:
    """Register selected LOCAL profiles into the registry the portal reads.

    Three refusals matter more than the happy path:

    * A name must be one ``aws configure list-profiles`` actually reports. The
      registry is agent-writable and its names reach an argv, so accepting an
      arbitrary string here would let a caller plant one -- the same class the
      read-side validation in ``accounts.py`` closes from the other end. When
      that listing could not run at all the batch is refused on that fact, not
      as unknown: an unchecked name and an absent one are different refusals,
      and only one of them tells the operator something true.
    * The name must match the shared profile pattern, checked before it is
      compared against anything.
    * The registry cap is enforced across the whole batch, so a partial batch
      registers the prefix that fits rather than silently overflowing.

    The write is the gateway's (``ctx.aws_profiles.add``): it holds the registry's
    lock across the read, the change and the save, checks the names against the
    AWS CLI's own listing again, and keeps the registry's cap. A name asked for
    twice is registered once and counted once as skipped, as before.

    Registration records NO account id: the account is whatever a live identity
    probe resolves, and writing a guessed one would seed the very stale mapping
    the drive routes re-probe to avoid. The REGION is the opposite case and is
    recorded: it is a value the profile states about itself, and leaving it empty
    makes the registry substitute its default region, which would create the
    drive bucket in the wrong region for any profile configured elsewhere.
    """
    body = await _body(request)
    raw = body.get("names")
    if not isinstance(raw, list) or not raw:
        return _bad_request("names must be a non-empty list", "invalid_names")
    requested = [str(n) for n in raw][:_MAX_REGISTERED]

    profiles = aws_profiles()
    discovered = await asyncio.to_thread(profiles.discover)
    if discovered is None:
        # Nothing can be checked against a scan that did not run, and refusing
        # the names as absent is the one answer the operator cannot act on: the
        # profiles ARE on the machine, and the message would say they are not.
        # Refuse the batch on the real reason instead, split the way the listing
        # above splits it -- 503 asks for a retry, which clears a failed scan and
        # never clears a platform that cannot scan at all. The listing answers
        # Windows with a 200 because a list plus `supported: false` is a complete
        # answer; registering is an action this platform cannot perform, so here
        # it is an error either way and only the retry semantics differ.
        if os.name == "nt":
            return _unsupported(
                "profile discovery is not supported on Windows, so no name can be checked",
                "unsupported_platform",
            )
        if await asyncio.to_thread(accounts_mod.aws_cli_is_v1):
            return _aws_cli_v1()
        return _unavailable(
            "could not list this machine's AWS profiles, so no name can be checked",
            "profiles_unavailable",
        )
    available = set(discovered)
    unknown = [n for n in requested if n not in available]
    if unknown:
        # Deliberately does not echo the rejected names: they are caller-supplied
        # and this response is a display surface.
        return _bad_request(
            f"{len(unknown)} name(s) are not profiles on this machine",
            "unknown_profile",
        )
    if any(not PROFILE_RE.match(n) for n in requested):
        return _bad_request("a profile name is not in the accepted form", "invalid_names")

    # The gateway refuses a name listed twice, so each goes once, in order.
    names = list(dict.fromkeys(requested))
    # Read each profile's own declared region BEFORE the registry lock is taken:
    # these are subprocess round trips and must not be held under it.
    regions = {n: await accounts_mod.configured_region(n) for n in names}

    result = await asyncio.to_thread(profiles.add, names, regions)
    added = len(result["added"])
    # The snapshot is TTL-cached, so without this the page the operator just
    # registered from would keep showing the old set for up to five minutes.
    accounts_mod.invalidate_cache()
    # Every requested name not added is skipped: already registered, past the cap,
    # or a repeat of one earlier in the batch.
    return web.json_response({"added": added, "skipped": len(requested) - added})


async def _handle_profiles_unregister(request: web.Request) -> web.Response:
    """Drop selected profiles from the registry the portal reads.

    Registry-only, by construction: nothing on this path reaches
    ``create_aws_profile`` (the module's one ``aws configure`` writer) or the
    AWS CLI, so ``~/.aws/config``, ``~/.aws/credentials``, and every AWS
    resource the account holds are untouched. The drive bucket keeps billing
    until the operator deletes it in AWS; the share, library, and backup
    ledgers stay because they describe that bucket, not the key, and must
    render unchanged when the key is registered again.

    Names are validated against the shared profile pattern but NOT against
    ``ctx.aws_profiles.discover``: a profile already deleted from ``~/.aws`` is
    exactly the stale entry the operator most wants gone.

    The removal is the gateway's (``ctx.aws_profiles.remove``). Inside the
    registry's lock, and from the registry that lock read, it withdraws every
    consent grant naming a profile it is about to remove BEFORE it saves the
    registry, so a later re-registration under the same name starts unconsented
    even when the request dies between the two writes: a withdrawal that fails
    leaves the profile registered (500 ``consent_unwritable``) and the operator
    retries, whereas the reverse order would leave an unregistered profile still
    holding an authorization. A grant recorded for the profile after the removal
    is inert on its own -- every AWS Control call resolves account-to-profile
    through the registry, and the deploy engine refuses an unregistered profile --
    and the operator can see and withdraw it from the usage receipts.
    """
    body = await _body(request)
    raw = body.get("names")
    if not isinstance(raw, list) or not raw:
        return _bad_request("names must be a non-empty list", "invalid_names")
    requested = [str(n) for n in raw][:_MAX_REGISTERED]
    if any(not PROFILE_RE.match(n) for n in requested):
        return _bad_request("a profile name is not in the accepted form", "invalid_names")

    targets = set(requested)
    profiles = aws_profiles()
    reg = await asyncio.to_thread(profiles.registry)
    if not targets & {p["name"] for p in reg["profiles"]}:
        # A registry that never held any of the names has nothing to remove;
        # the names are caller-supplied and are deliberately not echoed.
        return _not_found("no such registered profile", "unknown_profile")

    # The gateway re-points the default at the first kept profile when it named a
    # removed one: the nightly backup and the deploy engine both resolve through it.
    # A withdrawal it cannot write refuses with ``consent_unwritable`` (500, not 502:
    # no AWS call was made, and the fix is the consent store's local file), having
    # removed nothing.
    result = await asyncio.to_thread(profiles.remove, sorted(targets))
    # Same TTL cache as registration: the page must not show a removed key for
    # up to five minutes after the operator removed it.
    accounts_mod.invalidate_cache()
    return web.json_response(
        {
            "removed": len(result["removed"]),
            "skipped": len(result["skipped"]),
            "consentWithdrawn": result["consentWithdrawn"],
        }
    )


# --------------------------------------------------------------------------
# Costs (Bill)
# --------------------------------------------------------------------------


async def _handle_costs(request: web.Request) -> web.Response:
    target = await _account_target(request)
    if isinstance(target, web.Response):
        return target
    account, profile, region = target
    cached = await asyncio.to_thread(costs_mod.read_cached, account)
    refresh = request.rel_url.query.get("refresh") == "1"
    if costs_mod.is_fresh(cached) and not refresh:
        return web.json_response({"fresh": True, **(cached or {})})
    denied = await _consent(SERVICE_COST_EXPLORER, profile, region)
    if denied:
        # Stale-but-present beats nothing: label the age, keep the page alive.
        if cached:
            return web.json_response({"fresh": False, "consentMissing": True, **cached})
        return denied
    try:
        result = await asyncio.to_thread(costs_mod.fetch_month_costs, profile, region, account)
    except AWSError as exc:
        if cached:
            return web.json_response({"fresh": False, "fetchError": _safe_error(exc), **cached})
        return _aws_failed(exc)
    return web.json_response({"fresh": True, **result})


# --------------------------------------------------------------------------
# IAM policy (local render — what the user pastes into their account)
# --------------------------------------------------------------------------


async def _handle_iam_policy(request: web.Request) -> web.Response:
    # The drive-tier policy text, rendered by the gateway (``ctx.aws_profiles``).
    policy = await asyncio.to_thread(aws_profiles().drive_policy)
    return web.json_response({"policy": policy})
