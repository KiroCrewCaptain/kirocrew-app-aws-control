"""The aws-control app's provider for Kiro Crew's registration seams.

Kiro Crew core asks one question only this app can answer, and never imports
the app to ask it (``kiro_crew.apps.seams``):

* ``aws_account_policy``: which AWS profile an account-level paid service runs
  under, and what kind of sign-in a profile uses (``backend/accounts.py``).

The built-in also answered ``crew_runtime``, where the crew container runtime's
Docker build context is, and ``transfer_staging``, a private directory for a file
the AWS CLI must read by name. No core caller asks either any more: the crew
container runtime ships with Kiro Crew itself (``kiro_crew.crew_image``), and core
cuts its own staging directory. So this app registers no provider for them.

The built-in answered from a ``seams.py`` core imported on its first lookup. An
installed app has no such hook, so :func:`register` is called from this app's
``on_startup`` (the path ``kiro_crew.apps.seams`` documents for an installed
app), through the gateway's registry resolved by name in ``_host``. The id is the
manifest name, the same one the built-in registered under, so an adopted copy
replaces the built-in's providers rather than colliding with them.

Every provider method looks its target up on the owning module at call time, so
a test that patches that module's function patches what core reaches too. Each
answer reads the CLI through the gateway's ``ctx.aws_cli``, which runs nothing for
an app the owner switched off, so while this app is off a profile reads as
declaring no region and as not signing in through SSO, and no key verifies, so the
consent target is the registry default the fallback names. The built-in answered
whether or not it was enabled.
"""

from __future__ import annotations

from typing import Any

#: The manifest name, which is the id every seam records its provider under.
APP_ID = "aws-control"


class _AwsAccountPolicy:
    """``kiro_crew.apps.seams.AwsAccountPolicy``, from ``backend/accounts.py``."""

    async def resolve_consent_target(self) -> tuple[str, str] | None:
        from . import accounts

        return await accounts.resolve_consent_target()

    async def configured_region(self, profile: str) -> str:
        from . import accounts

        return await accounts.configured_region(profile)

    async def is_sso_profile(self, profile: str) -> bool:
        from . import accounts

        return await accounts.classify_profile(profile) == accounts.KIND_SSO


#: seam constant name on ``kiro_crew.apps.seams`` -> the provider this app gives it.
PROVIDERS: dict[str, Any] = {
    "SEAM_AWS_ACCOUNT_POLICY": _AwsAccountPolicy(),
}


def register(registry: Any) -> list[str]:
    """Register every provider on *registry* (``kiro_crew.apps.seams``).

    Returns the seams that could not be registered, each with its reason: a
    registry without the seam's name, or one that refuses this app because another
    app already holds the seam. Never raises, so one refused seam does not take the
    app's routes and backups down with it.
    """
    problems: list[str] = []
    register_fn = getattr(registry, "register", None)
    if not callable(register_fn):
        return [f"{name}: no seam registry on this Kiro Crew" for name in PROVIDERS]
    for constant, provider in PROVIDERS.items():
        seam = getattr(registry, constant, None)
        if not isinstance(seam, str):
            problems.append(f"{constant}: this Kiro Crew has no such seam")
            continue
        try:
            register_fn(seam, APP_ID, provider)
        except ValueError as exc:
            problems.append(f"{seam}: {exc}")
    return problems
