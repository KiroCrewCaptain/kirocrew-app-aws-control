"""The backend reaches Kiro Crew only through public surfaces.

An app outside Kiro Crew cannot rely on a private gateway name: it moves with the wheel,
and the pinned tree then breaks silently on the first release that moves it. So the
backend reaches the gateway through two public surfaces only, both in
``backend/_host.py``:

* the App Kit context its hooks are handed (``ctx``), bound by ``register_routes`` and
  ``on_startup``;
* the backend SDK, ``kiro_crew.apps.backend_sdk``, which ``backend/_host.py`` names by
  its one spelling (``_host.SDK``) and reads by name (``_host.HOST_IMPORTS``).

So: no backend module has an ``import kiro_crew`` / ``from kiro_crew ...`` statement or
an ``import_module("kiro_crew...")`` call; the only ``kiro_crew`` string in code is the
SDK package name in the resolver; ``HOST_IMPORTS`` holds that one row, pinned here, and
every name in it is one the SDK publishes at or below the level the app requires; and
nothing reads the gateway's dashboard state, its Application, or a private attribute of
either.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
CODE_DIRS = ("backend",)
_RESOLVER = APP_ROOT / "backend" / "_host.py"
_SDK = "kiro_crew.apps.backend_sdk"
_HOST_NAME = re.compile(r"kiro_crew(\.[A-Za-z_]+)*")

#: The modules whose ``import_module`` is handed a computed name, each naming this app's
#: own code or the backend SDK: the resolver's one call reads ``_host.SDK``, which the
#: host-name test pins, and the facades load their owner modules, whose names are built
#: from ``__package__``. A computed import in any other module fails the scan.
_COMPUTED_IMPORTS = frozenset(
    {
        "backend/_host.py",
        "backend/_facade_mirror.py",
        "backend/backup.py",
        "backend/routes.py",
        "backend/storage.py",
    }
)

#: module -> names: the backend SDK, and nothing else.
PINNED_HOST_IMPORTS: dict[str, tuple[str, ...]] = {
    _SDK: (
        "AWSError",
        "ArtifactNotFoundError",
        "JobError",
        "UnknownJobKind",
        "atomic_write",
        "blocking_pool",
        "contains_credential_finding",
        "contains_exfiltration_url",
        "file_lock",
        "is_link_or_junction",
        "open_file_no_reparse",
        "open_lock_file",
        "publish_denied_reason",
        "scrub_outbound",
        "stat_owned_by_current_user",
    ),
}


def _files() -> list[Path]:
    return sorted(p for d in CODE_DIRS for p in (APP_ROOT / d).rglob("*.py"))


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imports(tree: ast.Module) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "kiro_crew"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] == "kiro_crew":
                found.append(node.module)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in {"import_module", "__import__"} and node.args:
                arg = node.args[0]
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    found.append(f"<computed import at line {node.lineno}>")
                elif arg.value.split(".")[0] == "kiro_crew":
                    found.append(arg.value)
    return found


def _docstrings(tree: ast.Module) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _code(tree: ast.Module) -> str:
    """The module's code with every docstring dropped (mutates *tree*, parsed per call)."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


class TestNoHostImports(unittest.TestCase):
    def test_no_backend_module_imports_kiro_crew(self) -> None:
        files = _files()
        self.assertGreater(len(files), 30, "the scan found too few modules")
        for path in files:
            module = path.relative_to(APP_ROOT).as_posix()
            found = _imports(_tree(path))
            if module in _COMPUTED_IMPORTS:
                # A name this scan cannot see through (`_COMPUTED_IMPORTS` says whose).
                found = [f for f in found if not f.startswith("<computed import")]
            with self.subTest(module=module):
                self.assertEqual(found, [])

    def test_the_only_host_name_is_the_backend_sdk_in_the_resolver(self) -> None:
        for path in _files():
            tree = _tree(path)
            allowed = _docstrings(tree)
            stray = [
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and _HOST_NAME.fullmatch(node.value)
                and id(node) not in allowed
            ]
            expected = [_SDK] if path == _RESOLVER else []
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertEqual(stray, expected)

    def test_the_host_table_is_the_backend_sdk_alone(self) -> None:
        from backend import _host

        self.assertEqual(_host.SDK, _SDK)
        self.assertEqual(_host.HOST_IMPORTS, PINNED_HOST_IMPORTS)

    def test_every_sdk_name_is_published_at_the_level_the_app_requires(self) -> None:
        from kiro_crew.apps import backend_sdk

        from backend import _host

        published = set(backend_sdk.__all__)
        levels = getattr(backend_sdk, "_EXPORT_LEVELS", {})
        for name in _host.HOST_IMPORTS[_SDK]:
            with self.subTest(name=name):
                self.assertIn(name, published)
                self.assertLessEqual(
                    levels.get(name, backend_sdk.BACKEND_SDK_LEVEL), _host.REQUIRED_SDK_LEVEL
                )

    def test_every_pinned_name_exists_on_the_pinned_kiro_crew(self) -> None:
        """A rename in Kiro Crew shows up here, not as a quiet stand-in in production."""
        from backend import _host

        self.assertEqual(_host.missing(), [])

    def test_the_resolver_offers_no_lookup_of_an_arbitrary_module(self) -> None:
        from backend import _host

        for name in (
            "seam_registry",
            "_module",
            "_resolve_one",
            "_INDEX",
            "_is_restricted_session",
        ):
            with self.subTest(name=name):
                self.assertFalse(hasattr(_host, name))

    def test_nothing_reads_the_dashboard_state_or_the_gateways_application(self) -> None:
        private = re.compile(
            r"http_app|\.app\[|\.app\.get\(|DashboardState|\b_slots\b|_restricted_keys"
            r"|link_slack|notification_bus|notification_rate_limiter|get_slot"
        )
        for path in _files():
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertIsNone(private.search(_code(_tree(path))))

    def test_nothing_names_the_builtin_package(self) -> None:
        for path in _files():
            text = path.read_text(encoding="utf-8")
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertNotIn("apps.builtins", text)

    def test_the_scan_sees_each_import_form(self) -> None:
        """The detector itself: every spelling it must catch is caught."""
        sample = ast.parse(
            "import kiro_crew\n"
            "import kiro_crew.apps as a\n"
            "from kiro_crew.executors import run_in_embed_pool\n"
            "import importlib\n"
            "importlib.import_module('kiro_crew.embeddings')\n"
            "__import__('kiro_crew')\n"
            "importlib.import_module(name)\n"
            "from . import kiro_crew_like\n"
            "import kiro_crewish\n"
        )
        self.assertEqual(
            _imports(sample),
            [
                "kiro_crew",
                "kiro_crew.apps",
                "kiro_crew.executors",
                "kiro_crew.embeddings",
                "kiro_crew",
                "<computed import at line 7>",
            ],
        )


if __name__ == "__main__":
    unittest.main()
