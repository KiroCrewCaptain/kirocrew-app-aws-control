"""The aws-control app's providers for Kiro Crew's registration seams.

Kiro Crew core asks three questions only this app can answer, and never imports
the app to ask them (``kiro_crew.apps.seams``):

* ``crew_runtime``: where the crew container runtime's Docker build context is
  (``crew/runtime/``). The crew bundle that image copies in, and the digest the
  image cache keys it on, are Kiro Crew's own (``kirocrew crew-bundle``), so this
  app carries no bundle builder and provides no digest;
* ``aws_account_policy``: which AWS profile an account-level paid service runs
  under, and what kind of sign-in a profile uses (``backend/accounts.py``);
* ``transfer_staging``: a private directory under the sandbox-masked transfer
  root, for a file the AWS CLI must read by name (``backend/storage.py``).

The built-in answered from a ``seams.py`` core imported on its first lookup. An
installed app has no such hook, so :func:`register` is called from this app's
``on_startup`` (the path ``kiro_crew.apps.seams`` documents for an installed
app), through the gateway's registry resolved by name in ``_host``. The id is the
manifest name, the same one the built-in registered under, so an adopted copy
replaces the built-in's providers rather than colliding with them.

Every provider method looks its target up on the owning module at call time, so
a test that patches that module's function patches what core reaches too. A
provider answers whether or not the app is enabled, as the built-in's did.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

#: The manifest name, which is the id every seam records its provider under.
APP_ID = "aws-control"

#: The app's root directory (the parent of ``backend/``).
APP_ROOT = Path(__file__).resolve().parents[1]

#: The crew container runtime: the Docker build context the remote-crew images are
#: built from (``Dockerfile``, ``Dockerfile.crew``, ``Dockerfile.microvm``,
#: ``container/``, ``vendor/``).
CREW_RUNTIME_DIR = APP_ROOT / "crew" / "runtime"


class _CrewRuntime:
    """``kiro_crew.apps.seams.CrewRuntime``, from ``crew/runtime/``."""

    @property
    def runtime_dir(self) -> Path:
        return CREW_RUNTIME_DIR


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


class _TransferStaging:
    """``kiro_crew.apps.seams.TransferStaging``, from ``backend/storage.py``."""

    def pinned_staging(self, prefix: str) -> AbstractContextManager[tuple[Path, int]]:
        from . import storage

        return storage.pinned_staging(prefix)


#: seam constant name on ``kiro_crew.apps.seams`` -> the provider this app gives it.
PROVIDERS: dict[str, Any] = {
    "SEAM_CREW_RUNTIME": _CrewRuntime(),
    "SEAM_AWS_ACCOUNT_POLICY": _AwsAccountPolicy(),
    "SEAM_TRANSFER_STAGING": _TransferStaging(),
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
