"""One note in the owner's notifications when the nightly backup stops or holds less.

The note goes to the gateway's own producer endpoint, ``POST /api/notifications/push``,
with this app's token (``ctx.app_token()``, App Kit level 5) as the session cookie, on
``ctx.gateway_origin()``. The gateway names this app as the source from that token,
refuses a channel ``app.json`` does not declare under ``notifications.channels``, and
holds every app to one rate limit. The token is asked for per note and never kept or
logged.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

import aiohttp

from . import _host
from . import backup as backup_mod

logger = logging.getLogger(__name__)

PUSH_PATH = "/api/notifications/push"
#: The channel ``app.json`` declares.
CHANNEL = "backup"
_CALL_TIMEOUT_SECS = 15.0

#: reason -> (the note's title, its text, the dashboard page it opens).
_NOTES: dict[str, tuple[str, str, str]] = {
    backup_mod.SKIP_NOT_APPROVED: (
        "Nightly backup needs your approval",
        "AWS Control has new permissions that wait for you. "
        "The nightly backup cannot finish until you approve them on the app's page.",
        f"/apps/detail/{_host.APP_NAME}",
    ),
    backup_mod.SKIP_NO_KEY: (
        "Nightly backup is off",
        "The default account has no working AWS key. "
        "The nightly backup stays off until you reconnect it in AWS Control.",
        f"/apps/{_host.APP_NAME}",
    ),
    backup_mod.PICTURES_NOT_APPROVED: (
        "Chat pictures are not in the nightly backup",
        "The last nightly backup went without the pictures shared in your chats, because "
        "AWS Control is not allowed to copy them yet. The rest of the backup was made as "
        "usual. You can allow the pictures on the app's page.",
        f"/apps/detail/{_host.APP_NAME}",
    ),
}


async def tell_owner(reason: str) -> bool:
    """Tell the owner what holds the nightly backup, or part of it, back. Never raises.

    True only when the gateway accepted the note, so the caller marks the streak as told
    only then and a note that did not get through is tried again on the next wake.
    """
    title, body, url = _NOTES[reason]
    note = {
        "channel": CHANNEL,
        "title": title,
        "body": body,
        "url": url,
        # The pictures note stands beside a note that the nightly is off, never over it.
        "group_key": (
            "nightly-backup-pictures"
            if reason == backup_mod.PICTURES_NOT_APPROVED
            else "nightly-backup-off"
        ),
    }
    try:
        return await _push(note)
    except Exception as exc:  # noqa: BLE001 - a note must never stop the nightly loop
        logger.warning("aws-control: the nightly note was not sent (%s)", type(exc).__name__)
        return False


async def _push(note: dict[str, str]) -> bool:
    ctx = _host.context()
    origin_fn = getattr(ctx, "gateway_origin", None)
    token_fn = getattr(ctx, "app_token", None)
    origin = origin_fn() if callable(origin_fn) else ""
    token = await token_fn() if origin and callable(token_fn) else ""
    if not origin or not token:
        logger.info("aws-control: this Kiro Crew gives the app no way to send a note now")
        return False
    headers = {"Cookie": f"mc_token_{urlsplit(origin).port}={token}"}
    timeout = aiohttp.ClientTimeout(total=_CALL_TIMEOUT_SECS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(origin + PUSH_PATH, json=note, headers=headers) as resp:
                if resp.status < 300:
                    return True
                logger.warning(
                    "aws-control: the gateway refused the nightly note (%d)", resp.status
                )
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.info("aws-control: the gateway could not be reached (%s)", type(exc).__name__)
    return False
