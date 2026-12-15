"""The aws-control app's provider for Kiro Crew's registration seams.

Kiro Crew core asks one question only this app can answer, and never imports
the app to ask it:

* ``aws_account_policy``: which AWS profile an account-level paid service runs
  under, and what kind of sign-in a profile uses (``backend/accounts.py``).

The built-in also answered ``crew_runtime``, where the crew container runtime's
Docker build context is, and ``transfer_staging``, a private directory for a file
the AWS CLI must read by name. No core caller asks either any more: the crew
container runtime ships with Kiro Crew itself (``kiro_crew.crew_image``), and core
cuts its own staging directory. So this app registers no provider for them.

The built-in answered from a ``seams.py`` core imported on its first lookup. This
app registers its provider from ``on_startup`` through the hook context
(:func:`register_providers`, ``ctx.seams``, App Kit level 66), under the context's
own app id and for this load only: a disable, an update or an uninstall removes it,
and core then answers as with no provider. While Kiro Crew still ships the built-in
copy, that copy holds the seam under the same id and keeps answering, so the
registration is refused there, which is expected.

Every provider method looks its target up on the owning module at call time, so
a test that patches that module's function patches what core reaches too. Each
answer reads the CLI through the gateway's ``ctx.aws_cli``.

This module stays light (no import beyond the standard library at load), because
core may import it in any process: :func:`register` is the hook Kiro Crew's one-time
seam load calls on an adopted tree whose built-in copy is gone.
"""

from __future__ import annotations

import logging
from typing import Any

#: The manifest name, which is the id every seam records its provider under.
APP_ID = "aws-control"

logger = logging.getLogger(__name__)


class _AwsAccountPolicy:
    """The ``AwsAccountPolicy`` protocol core declares, from ``backend/accounts.py``."""

    async def resolve_consent_target(self) -> tuple[str, str] | None:
        from . import accounts

        return await accounts.resolve_consent_target()

    async def configured_region(self, profile: str) -> str:
        from . import accounts

        return await accounts.configured_region(profile)

    async def is_sso_profile(self, profile: str) -> bool:
        from . import accounts

        # Core asks this to tell a sign-in that ran out from a profile that never
        # resolved. An ``aws login`` session runs out the way an SSO one does.
        kind = await accounts.classify_profile(profile)
        return kind in (accounts.KIND_SSO, accounts.KIND_LOGIN)


#: seam name, as core declares it -> the provider this app gives it.
PROVIDERS: dict[str, Any] = {
    "aws_account_policy": _AwsAccountPolicy(),
}

#: Whether a context without ``ctx.seams`` was already reported, so it is said once.
_reported_no_seams = False


def register_providers() -> list[str]:
    """Register every provider through the bound context's ``ctx.seams``.

    Called from ``on_startup`` after the context is bound. Returns what ``on_startup``
    reports in ``ctx.health``, one line per seam:

    * another app holds the seam: core asks that app, so the paid-service consent
      target falls back to its answer instead of this app's accounts;
    * any other refusal, one this app cannot place (its load was unloaded since the
      context was built, or wording the gateway has not used before), and a seam the
      gateway does not declare.

    The seam held by this app's own built-in copy is expected while Kiro Crew still
    ships that copy, whose provider keeps answering: logged, not reported. A context
    without ``ctx.seams`` registers nothing and is logged once. Never raises, so one
    refused seam does not take the app's routes and backups down with it.
    """
    from . import _host

    global _reported_no_seams
    registry = _host.core_seams()
    if registry is None:
        if not _reported_no_seams:
            _reported_no_seams = True
            logger.warning(
                "aws-control: this Kiro Crew has no ctx.seams; the account policy is not "
                "registered, so Kiro Crew's paid-service consent card does not ask this app"
            )
        return []
    problems: list[str] = []
    for seam, provider in PROVIDERS.items():
        try:
            registry.register(seam, provider)
        except PermissionError as exc:
            holder = _host.seam_holder(exc, seam)
            if holder == APP_ID:
                logger.info(
                    "aws-control: %s is held by this app's own built-in copy, "
                    "whose provider keeps answering",
                    seam,
                )
            elif holder is not None:
                problems.append(
                    f"{seam} is held by app {holder!r}, so the paid-service consent target "
                    "falls back to that app's answer instead of this app's accounts"
                )
            else:
                problems.append(f"{seam}: {exc}")
        except Exception as exc:  # noqa: BLE001 - reported in ctx.health, never raised
            problems.append(f"{seam}: {exc}")
    return problems


def register(_registry: Any) -> list[str]:
    """The adopted-tree hook (``backend.seams:register``): registers nothing.

    Kiro Crew's one-time seam load calls it with a registry that takes this app's own
    id, and with no hook context, in every process once the built-in copy is gone. The
    account policy cannot answer from there: every answer reads the AWS CLI or the key
    registry through the context (``ctx.aws_cli``, ``ctx.aws_profiles``), so without
    one each would fail or read empty, and a provider registered there would hold the
    seam against :func:`register_providers`. So the account policy is registered only
    through ``ctx.seams``, and this hook has nothing to report.
    """
    return []
