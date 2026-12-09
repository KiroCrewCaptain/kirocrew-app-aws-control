"""The kiro-cli terminal conversation export the sessions archive carries.

``data.sqlite3`` is both the conversation store and the identity auth store, so the
archive carries a table-scoped export of it, never the file. The gateway makes that
export inside the sessions archive (``ctx.host_exports.sessions(conversations=True)``,
App Kit level 41): it reads the store read-only, copies only the allowlisted chat
tables, redacts every text cell, and records the read under its own credential-read
audit. These tests run ``run_sessions_backup`` under a Layer B grant that covers the
conversations, with the gateway's store lookup pointed at a synthetic store
(``harness.conversation_store``), and read what the run pushed: no byte of the auth half
leaves, the archived row count matches the source, and a store the gateway cannot carry
whole leaves the archive without it and the run record saying why. Where a case is
about WHICH store is found, the gateway's lookup
(``host_export_conversations.store_location``) is run directly. The source DB is
synthetic and stays inside ``tmp_path``.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from aws_control_backup_helpers import (
    CONVERSATIONS_DB_ARCNAME,
    CONVERSATIONS_MANIFEST_ARCNAME,
    run_sessions_capturing,
)
from harness import SESSIONS_DIR_NAME, conversation_store, session_trees

from kiro_crew.apps import host_export_conversations as conversations
from kiro_crew.testing.synthetic_credentials import github_classic
from backend import backup

#: A credential the plan redacts: a GitHub classic token with a valid checksum.
_SECRET = github_classic(seed=101)

# A column name and value that would be a live bearer token if it leaked, plus a
# whole auth table. The export must carry NEITHER.
_TOKEN_TABLE = "auth_kv"
_TOKEN_COLUMN = "bearer_token"
_TOKEN_VALUE = "SECRET-BEARER-TOKEN-must-not-leak-abc123"

#: The crew transcript every run carries, so a run whose conversations were left out
#: still has something to send and its record can say why they were left out.
_CREW_MEMBER = "crew/t.jsonl"

#: Every case that reaches the gateway's export through the run. The run refuses where
#: the walk cannot be pinned (``TestRefusalWithoutPinnedTraversal`` in the ownership
#: suite covers that), and the gateway's export refuses there too.
needs_pinning = pytest.mark.skipif(
    not backup._CAN_PIN_TRAVERSAL,
    reason="the sessions backup refuses where the walk cannot be pinned to descriptors",
)


@pytest.fixture(autouse=True)
def _layer_b_with_conversations(tmp_path, monkeypatch):
    """A Layer B grant whose scope covers the conversations, and one crew transcript."""
    monkeypatch.setattr(backup, "_state_path", lambda: tmp_path / "backup.json")
    monkeypatch.setattr(backup, "sessions_layer_b_enabled", lambda account: True)
    monkeypatch.setattr(backup, "layer_b_grant_covers_conversations", lambda account: True)
    home = tmp_path / "crew_home"
    (home / SESSIONS_DIR_NAME).mkdir(parents=True)
    (home / SESSIONS_DIR_NAME / "t.jsonl").write_bytes(b"transcript\n")
    session_trees(monkeypatch, home, tmp_path / "no-kiro-cli-sessions")


def _build_source_db(path: Path, *, conversation_rows: int) -> None:
    """Write a synthetic kiro-cli store: a conversation table AND an auth table.

    The token-bearing table and token-named column give the leak test something to
    look for. Left in WAL mode and checkpointed, matching a quiescent store.
    """
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE conversations_v2 (conversation_id TEXT PRIMARY KEY, value TEXT)")
        conn.executemany(
            "INSERT INTO conversations_v2 (conversation_id, value) VALUES (?, ?)",
            [(f"conv-{i}", json.dumps({"turn": i})) for i in range(conversation_rows)],
        )
        conn.execute(f'CREATE TABLE "{_TOKEN_TABLE}" (k TEXT, {_TOKEN_COLUMN} TEXT)')
        conn.execute(
            f'INSERT INTO "{_TOKEN_TABLE}" (k, {_TOKEN_COLUMN}) VALUES (?, ?)',
            ("idc:default", _TOKEN_VALUE),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _source_store(tmp_path: Path, monkeypatch, *, conversation_rows: int) -> Path:
    """A synthetic store the gateway's lookup answers with. Returns its path."""
    db = tmp_path / "data.sqlite3"
    _build_source_db(db, conversation_rows=conversation_rows)
    conversation_store(monkeypatch, db)
    return db


class _Pushed(NamedTuple):
    """What one sessions run recorded, and what it pushed of the conversation export."""

    record: dict[str, Any]
    members: dict[str, bytes]
    db: bytes | None
    manifest: dict[str, Any] | None

    @property
    def names(self) -> list[str]:
        return sorted(self.members)

    @property
    def skipped(self) -> str:
        return self.record.get("conversations_skipped", "")

    def carries_no_conversations(self) -> bool:
        return self.names == [_CREW_MEMBER] and self.db is None and self.manifest is None


def _back_up() -> _Pushed:
    record, members = run_sessions_capturing()
    manifest = members.get(CONVERSATIONS_MANIFEST_ARCNAME)
    return _Pushed(
        record,
        members,
        members.get(CONVERSATIONS_DB_ARCNAME),
        json.loads(manifest) if manifest is not None else None,
    )


def _read_back(tmp_path: Path, db: bytes | None, name: str = "readback.sqlite3") -> Path:
    assert db is not None, "the export must have carried the conversations DB"
    path = tmp_path / name
    path.write_bytes(db)
    return path


def _tables(path: Path) -> set[str]:
    with contextlib.closing(sqlite3.connect(str(path))) as conn:
        return {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall()
        }


def _count(path: Path, table: str) -> int:
    with contextlib.closing(sqlite3.connect(str(path))) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _answers(monkeypatch, bound_ctx) -> list[dict[str, Any]]:
    """Each answer the gateway's sessions export gives the run, as it gives it."""
    seam = bound_ctx.host_exports
    real = seam.sessions
    answers: list[dict[str, Any]] = []

    def recorded(**flags: bool) -> dict[str, Any]:
        answers.append(real(**flags))
        return answers[-1]

    monkeypatch.setattr(seam, "sessions", recorded)
    return answers


class TestTheExportIsTheGateways:
    @needs_pinning
    def test_the_scratch_export_is_cut_under_the_gateways_masked_root(
        self, tmp_path, monkeypatch, bound_ctx
    ):
        """The scratch export is cut under the gateway's masked staging root.

        Never under this app's own folder, which the agent's file tools can reach, and
        never in a shared temp root: a same-UID agent that swaps the directory first
        makes every pinned check pass on its own file.
        """
        from kiro_crew.deploy.transfer_staging import STAGING_DIR_LEAF

        seen: list[Path] = []
        real = conversations.export_into

        def recording(tar, scratch):
            seen.append(Path(scratch))
            return real(tar, scratch)

        monkeypatch.setattr(conversations, "export_into", recording)
        _source_store(tmp_path, monkeypatch, conversation_rows=3)
        pushed = _back_up()

        assert len(seen) == 1, seen
        assert tmp_path / "crew_home" / STAGING_DIR_LEAF in seen[0].parents, seen
        assert Path(bound_ctx.data_dir) not in seen[0].parents
        assert not seen[0].exists(), "the scratch goes with the gateway's staging"
        assert pushed.manifest is not None and pushed.manifest["total_rows"] == 3

    def test_a_platform_without_pinning_reads_no_store(self, tmp_path, monkeypatch):
        """No weaker read is invented for a host that cannot pin descriptors.

        This app's own pre-flight is forced to pass, so the refusal is the gateway's:
        its export refuses before the store is even looked up, and the run fails
        naming that, with nothing sent.
        """
        from kiro_crew import pinned_fs

        looked_up: list[bool] = []

        def lookup() -> tuple[Path | None, str]:
            looked_up.append(True)
            return tmp_path / "data.sqlite3", ""

        _build_source_db(tmp_path / "data.sqlite3", conversation_rows=3)
        monkeypatch.setattr(conversations, "store_location", lookup)
        monkeypatch.setattr(backup, "_CAN_PIN_TRAVERSAL", True)
        monkeypatch.setattr(pinned_fs, "supports_pinned_tree_walk", lambda: False)
        pushed: dict[str, bytes] = {}
        with pytest.raises(RuntimeError, match=r"sessions export \(unsupported_platform\)"):
            run_sessions_capturing(pushed)

        assert looked_up == []
        assert pushed == {}


@needs_pinning
class TestConversationExport:
    def test_a_credential_in_a_conversation_is_redacted_before_it_ships(
        self, tmp_path, monkeypatch
    ):
        """A key a model was shown does not leave the host in the archive.

        The allowlist bounds tables, not text: a pasted key lands in `value`, so the
        text is scrubbed on the way into the export.
        """
        db = _source_store(tmp_path, monkeypatch, conversation_rows=0)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            conn.execute(
                "INSERT INTO conversations_v2 (conversation_id, value) VALUES (?, ?)",
                ("c1", f"here is my key {_SECRET}, use it"),
            )
            conn.commit()

        pushed = _back_up()

        assert pushed.db is not None
        assert _SECRET.encode() not in pushed.db
        assert b"REDACTED" in pushed.db

    def test_the_redaction_is_byte_stable_across_exports(self, tmp_path, monkeypatch):
        """Two exports of one unchanged store produce identical rows.

        The bytes feed `_tree_fingerprint`, so a per-run placeholder would defeat the
        unchanged-run skip. Measured because `security.redaction` holds a per-process
        random key for another function. The skip itself is held off here, so both
        runs push and both exports can be read.
        """
        db = _source_store(tmp_path, monkeypatch, conversation_rows=0)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            conn.execute(
                "INSERT INTO conversations_v2 (conversation_id, value) VALUES (?, ?)",
                ("c1", "key AKIAIOSFODNN7EXAMPLE and token ghp_" + "a" * 36),
            )
            conn.commit()
        monkeypatch.setattr(backup, "_unchanged_baseline", lambda *a, **k: None)

        def _rows(name: str):
            path = _read_back(tmp_path, _back_up().db, name)
            with contextlib.closing(sqlite3.connect(str(path))) as c:
                return c.execute("SELECT * FROM conversations_v2 ORDER BY 1").fetchall()

        # Compared as ROWS, not as archive bytes: a `tar.gz` embeds per-entry mtimes,
        # so the container differs between two builds of one tree by design and
        # `_tree_fingerprint` exists for exactly that reason. What must be stable is
        # what the fingerprint hashes -- the member's content.
        assert _rows("first.sqlite3") == _rows("second.sqlite3")

    def test_a_redactor_failure_ships_nothing_and_says_why(self, tmp_path, monkeypatch):
        """Unable to scrub means do not ship, not drop the row and not ship it raw.

        The reason also suppresses the retention sweep: an earlier archive may hold
        what this run could not carry. The redactor fails on the conversation cells
        only, so the transcript beside them still leaves.
        """
        from kiro_crew.apps import app_redaction

        _source_store(tmp_path, monkeypatch, conversation_rows=3)
        real = app_redaction.redacted_for_app

        def _boom(text: str) -> str:
            if text.startswith("conv-") or '"turn"' in text:
                raise RuntimeError("redactor exploded")
            return real(text)

        monkeypatch.setattr(app_redaction, "redacted_for_app", _boom)

        pushed = _back_up()

        assert pushed.skipped == "conversations_unredactable"
        assert pushed.carries_no_conversations()

    def test_a_value_wider_than_the_ceiling_ships_nothing_and_says_why(self, tmp_path, monkeypatch):
        """A single oversized field is refused, and the refusal precedes any fetch.

        One field can be arbitrarily wide and exhaust memory, so the width is measured
        in SQL before the first ``fetchmany``. The reason suppresses the retention sweep.
        """
        monkeypatch.setattr(conversations, "MAX_CELL_BYTES", 64)
        db = _source_store(tmp_path, monkeypatch, conversation_rows=3)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            conn.execute(
                "INSERT INTO conversations_v2 (conversation_id, value) VALUES (?, ?)",
                ("conv-wide", "x" * 65),
            )
            conn.commit()

        pushed = _back_up()

        assert pushed.skipped == "conversations_oversized"
        assert pushed.carries_no_conversations()

    def test_a_value_exactly_at_the_ceiling_is_carried(self, tmp_path, monkeypatch):
        """The ceiling is a maximum, not a threshold the widest allowed value trips.

        An off-by-one (``>=`` for ``>``) fires only on a host sitting on the boundary,
        so the oversized test alone cannot catch it.
        """
        monkeypatch.setattr(conversations, "MAX_CELL_BYTES", 64)
        db = _source_store(tmp_path, monkeypatch, conversation_rows=1)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            conn.execute(
                "INSERT INTO conversations_v2 (conversation_id, value) VALUES (?, ?)",
                ("conv-edge", "x" * 64),
            )
            conn.commit()

        pushed = _back_up()

        assert pushed.skipped == ""
        assert pushed.manifest is not None and pushed.manifest["total_rows"] == 2

    def test_an_allocation_failure_costs_the_member_not_the_whole_backup(
        self, tmp_path, monkeypatch
    ):
        """A ``MemoryError`` in the copy is reported, never propagated.

        The ceiling should make this unreachable; it is caught anyway so this
        sub-member cannot lose the whole transcript archive.
        """
        _source_store(tmp_path, monkeypatch, conversation_rows=2)

        def _exhausted(*_args, **_kwargs):
            raise MemoryError("cannot allocate the batch")

        monkeypatch.setattr(conversations, "_copy_table", _exhausted)

        pushed = _back_up()

        assert pushed.skipped == "conversations_memory_exhausted"
        assert pushed.carries_no_conversations()

    def test_no_byte_of_the_auth_half_reaches_the_archive(self, tmp_path, monkeypatch):
        """The exported DB carries the conversation table and NOTHING else.

        MUTATION: add ``_TOKEN_TABLE`` to the gateway's ``CONVERSATION_TABLES`` so the
        auth table is copied -> this test reddens on the token name/value being
        present. The permissive path (allowlist = conversations only) passes.
        """
        _source_store(tmp_path, monkeypatch, conversation_rows=7)
        pushed = _back_up()
        assert pushed.db is not None, "the export must have written the conversations DB"

        # 1. The token bytes appear NOWHERE in the exported database, or in anything
        # else that was pushed.
        assert _TOKEN_VALUE.encode() not in pushed.db
        assert _TOKEN_TABLE.encode() not in pushed.db
        assert _TOKEN_COLUMN.encode() not in pushed.db
        assert _TOKEN_VALUE.encode() not in b"".join(pushed.members.values())

        # 2. The exported DB's own schema lists ONLY the conversation table.
        assert _tables(_read_back(tmp_path, pushed.db)) == {"conversations_v2"}

        # 3. No token bytes leaked into any archive member name.
        assert not any(_TOKEN_TABLE in n or _TOKEN_COLUMN in n for n in pushed.names)

    def test_archived_conversation_count_matches_source(self, tmp_path, monkeypatch):
        """The manifest count and the exported rows both equal the source's 7.

        MUTATION: make the gateway's ``_copy_table`` stop early (``break`` after the
        first ``fetchmany``) -> the exported row count drops below 7 and this reddens.
        The full copy passes.
        """
        source_db = _source_store(tmp_path, monkeypatch, conversation_rows=7)
        source_count = _count(source_db, "conversations_v2")
        assert source_count == 7

        pushed = _back_up()
        assert pushed.manifest is not None
        assert pushed.manifest["total_rows"] == source_count
        assert pushed.manifest["tables"]["conversations_v2"] == source_count
        assert _count(_read_back(tmp_path, pushed.db), "conversations_v2") == source_count

    def test_the_answer_counts_the_source_rows(self, tmp_path, monkeypatch, bound_ctx):
        """The gateway answers the row count it carried, and the run records the members.

        MUTATION: answer 0 rows unconditionally -> reddens here. Real count passes.
        """
        answers = _answers(monkeypatch, bound_ctx)
        _source_store(tmp_path, monkeypatch, conversation_rows=7)

        pushed = _back_up()

        assert [answer["conversationRows"] for answer in answers] == [7]
        assert [n for n in pushed.names if n.startswith("conversations/")] == sorted(
            [CONVERSATIONS_DB_ARCNAME, CONVERSATIONS_MANIFEST_ARCNAME]
        )
        assert pushed.record["conversations_retained"] is True

    def test_missing_store_is_a_no_op_not_an_error(self):
        """No store on this host -> add nothing, raise nothing, and say so.

        The gateway's lookup names the absence (``store_absent``), and the record
        repeats it, so the retention sweep keeps an earlier archive that may hold rows.

        MUTATION: raise instead of returning on ``db is None`` -> reddens.
        """
        pushed = _back_up()
        assert pushed.carries_no_conversations()
        assert pushed.skipped == "store_absent"

    def test_committed_rows_in_a_live_wal_are_exported(self, tmp_path, monkeypatch):
        """A live store with a non-checkpointed WAL still exports every committed row.

        The store is opened read-only, so a checkpoint would raise; a non-empty WAL is
        the normal state of a live terminal.
        """
        db = tmp_path / "data.sqlite3"
        # Build a store and leave a WRITER connection open with committed but
        # NOT-checkpointed rows, so a real non-empty -wal sits beside the file.
        writer = sqlite3.connect(str(db))
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(
            "CREATE TABLE conversations_v2 (conversation_id TEXT PRIMARY KEY, value TEXT)"
        )
        writer.executemany(
            "INSERT INTO conversations_v2 (conversation_id, value) VALUES (?, ?)",
            [(f"conv-{i}", "x") for i in range(5)],
        )
        writer.commit()
        try:
            wal = tmp_path / "data.sqlite3-wal"
            assert wal.exists() and wal.stat().st_size > 0, "the WAL must be non-empty and live"
            conversation_store(monkeypatch, db)

            pushed = _back_up()
            assert pushed.manifest is not None and pushed.manifest["total_rows"] == 5
            assert _count(_read_back(tmp_path, pushed.db), "conversations_v2") == 5
        finally:
            writer.close()

    def test_a_failed_credential_audit_drops_the_export(self, tmp_path, monkeypatch):
        """An export whose credential-read audit cannot be recorded is dropped.

        The store holds live bearer tokens, so opening it owes an SEL trail.
        """
        _source_store(tmp_path, monkeypatch, conversation_rows=7)
        monkeypatch.setattr("kiro_crew.hooks.emit_internal_read_audit", lambda rid, outcome: False)

        pushed = _back_up()

        assert pushed.skipped == "credential_audit_unavailable"
        assert pushed.carries_no_conversations()

    def test_a_successful_export_emits_the_credential_read_audit(self, tmp_path, monkeypatch):
        """A successful export records a 'success' audit under the gateway's own id.

        MUTATION: remove the `emit_internal_read_audit(... "success")` call -> no
        success audit is recorded and this reddens.
        """
        _source_store(tmp_path, monkeypatch, conversation_rows=7)
        calls: list[tuple[str, str]] = []

        def record(rid, outcome):
            calls.append((rid, outcome))
            return True

        monkeypatch.setattr("kiro_crew.hooks.emit_internal_read_audit", record)
        pushed = _back_up()
        assert pushed.manifest is not None and pushed.manifest["total_rows"] == 7
        assert (conversations.READ_ID, "success") in calls

    def test_present_but_empty_table_is_carried_with_its_schema(self, tmp_path, monkeypatch):
        """An empty conversation table still exports (schema preserved), count 0.

        Distinguishes "no rows yet" (carry the schema, count 0) from "no table at
        all" (carry nothing). MUTATION: skip present-but-empty tables -> the
        member disappears and this reddens.
        """
        _source_store(tmp_path, monkeypatch, conversation_rows=0)

        pushed = _back_up()
        assert CONVERSATIONS_DB_ARCNAME in pushed.names
        assert pushed.manifest is not None and pushed.manifest["total_rows"] == 0
        assert pushed.manifest["tables"]["conversations_v2"] == 0
        assert _tables(_read_back(tmp_path, pushed.db)) == {"conversations_v2"}


def test_the_conversation_read_id_is_registered_in_hooks():
    """The audit id the gateway's export uses must be registered, or every read
    fail-closes. Pins the reader to the hooks registry so they cannot drift.
    """
    from kiro_crew import hooks

    assert conversations.READ_ID in hooks._AUDIT_ONLY_READ_IDS


class TestTheGatewaysStoreLookup:
    """Which kiro-cli store the gateway's export reads, asked of its own lookup."""

    @pytest.fixture
    def lookup(self, _no_kiro_cli_stores_of_this_machine):
        """The gateway's real lookup (the suite's floor stubs the one the export calls)."""
        return _no_kiro_cli_stores_of_this_machine

    def test_an_env_relocated_store_is_not_consulted(self, tmp_path, monkeypatch, lookup):
        """``XDG_DATA_HOME`` / ``LOCALAPPDATA`` are deliberately IGNORED.

        The agent fence is home-anchored, so a redirected root sits outside it where an
        agent could plant rows for an unattended upload. The cost: a relocated-store
        install backs up no terminal conversations.
        """
        if sys.platform not in ("linux", "linux2"):
            pytest.skip("XDG_DATA_HOME relocation is the POSIX layout")
        xdg = tmp_path / "xdg"
        store = xdg / "kiro-cli"
        store.mkdir(parents=True)
        db = store / "data.sqlite3"
        _build_source_db(db, conversation_rows=4)
        with monkeypatch.context() as m:
            m.setenv("XDG_DATA_HOME", str(xdg))
            m.setattr(Path, "home", classmethod(lambda cls: tmp_path / "nowhere"))
            resolved = lookup()[0]
        assert resolved is None

    def test_a_linked_ancestor_is_refused_before_the_store_is_stat_ed(
        self, tmp_path, monkeypatch, lookup
    ):
        """An ancestor redirection is refused, and no stat runs on that candidate.

        On Windows a junction to ``\\\\host\\share`` makes the stat itself an outbound
        SMB handshake. A POSIX symlink stands in for the junction.

        ``is_file`` raises under the linked ancestor, which pins the order: a leaf-first
        check also returns ``None`` here.
        """
        from kiro_crew import identity_stores

        if sys.platform not in ("linux", "linux2"):
            pytest.skip("a POSIX directory symlink stands in for the Windows junction")
        # Derived from the resolver itself, not hardcoded: only FIXED home-anchored
        # paths are candidates, because the environment is not consulted.
        home = tmp_path / "home"
        candidate = identity_stores.state_db_candidates(sys.platform, home, {})[0]
        # Plant the real store elsewhere and redirect an ANCESTOR of that fixed
        # candidate path at it, which is the shape the guard has to catch.
        real = tmp_path / "real"
        (real / candidate.parent.name).mkdir(parents=True)
        _build_source_db(real / candidate.parent.name / candidate.name, conversation_rows=2)
        linked_ancestor = candidate.parent.parent
        linked_ancestor.parent.mkdir(parents=True, exist_ok=True)
        linked_ancestor.symlink_to(real, target_is_directory=True)

        class _StatRan(Exception):
            pass

        def _refuse_stat(self):
            # Only a candidate under the redirected ancestor is a violation. Any
            # other candidate is stat-ed legitimately and must answer normally, or
            # this test would trip on an unrelated path and prove nothing.
            if str(linked_ancestor) in str(self):
                raise _StatRan(f"is_file() ran on {self}, which has a linked ancestor")
            return False

        with monkeypatch.context() as m:
            m.delenv("XDG_DATA_HOME", raising=False)
            m.setattr(Path, "home", classmethod(lambda cls: home))
            m.setattr(Path, "is_file", _refuse_stat)
            resolved, declined = lookup()
        assert resolved is None
        # And the refusal must be REPORTABLE, not indistinguishable from "this host
        # has no store". The run suppresses the retention sweep on a non-empty
        # reason, and this layout -- a link anywhere above the store, up to and
        # including the home directory -- is an ordinary one that would otherwise
        # prune the last archive that held the conversations.
        #
        # MUTATION: return a bare `None` for a rejected candidate and this reddens.
        assert declined == "store_rejected_link"

    def test_a_host_with_no_store_reports_absence(self, tmp_path, monkeypatch, lookup):
        """An absent store is reported, because an EARLIER archive may hold rows.

        A store wiped, reinstalled or on an unmounted volume was present for last week's
        archive, so the reason must be set and the sweep suppressed.
        """
        home = tmp_path / "empty_home"
        home.mkdir()
        with monkeypatch.context() as m:
            # The gateway's lookup refuses a store re-rooted by either variable before it
            # looks for one, and a CI host may set them; absence is the case here.
            m.delenv("XDG_DATA_HOME", raising=False)
            m.delenv("LOCALAPPDATA", raising=False)
            m.setattr(Path, "home", classmethod(lambda cls: home))
            resolved, declined = lookup()
        assert resolved is None
        assert declined == "store_absent"

    def test_appdata_is_not_a_relocation_signal(self, tmp_path, monkeypatch, lookup):
        """`APPDATA` names a root kiro-cli does not write, so a mismatch proves nothing.

        A redirected Roaming folder is an ordinary enterprise setup; reporting it as a
        relocation would suppress retention forever. A legacy store there is reported
        as `store_absent`, which the last case pins.

        Paths come from `tmp_path`: `pathlib` follows the real OS, not `sys.platform`,
        and no literal is absolute under both.
        """
        from kiro_crew import identity_stores

        home = tmp_path / "home"
        home.mkdir()
        far = tmp_path / "far" / "Roaming"
        assert far.is_absolute()
        with monkeypatch.context() as m:
            m.setattr(Path, "home", classmethod(lambda cls: home))
            m.setattr(sys, "platform", "win32")
            m.delenv("LOCALAPPDATA", raising=False)
            m.delenv("XDG_DATA_HOME", raising=False)

            # The candidate set is identical either way, which is exactly why this
            # variable carries no information about where the store lives.
            fixed = set(identity_stores.state_db_candidates("win32", home, {}))
            named = set(
                identity_stores.state_db_candidates("win32", home, {"APPDATA": str(far.parent)})
            )
            assert named == fixed

            m.setenv("APPDATA", str(far))
            assert lookup() == (None, "store_absent")

            # `LOCALAPPDATA` DOES re-root its candidate, so it still reports.
            m.setenv("LOCALAPPDATA", str(tmp_path / "elsewhere"))
            assert lookup() == (None, "store_relocated_outside_fence")
            m.delenv("LOCALAPPDATA")

            # Premise this rests on: a legacy install whose store really is at the
            # redirected Roaming root has nothing at either fixed candidate, so the
            # skip is still reported and retention is still suppressed -- by
            # `store_absent` rather than by a relocation reason.
            legacy = far / "kiro-cli"
            legacy.mkdir(parents=True)
            (legacy / "data.sqlite3").write_bytes(b"legacy store")
            assert lookup() == (None, "store_absent")

    def test_a_stale_leftover_does_not_mask_the_live_store(self, tmp_path, monkeypatch, lookup):
        """With both Windows stores present the most recently written one is exported.

        Same arbitration as `identity_stores.selected_store`. In WAL mode a commit lands
        in the `-wal` sidecar, so the main file's mtime alone makes a live store look older.
        """
        home = tmp_path / "home"
        local = home / "AppData" / "Local" / "kiro-cli" / "data.sqlite3"
        roaming = home / "AppData" / "Roaming" / "kiro-cli" / "data.sqlite3"
        for db in (local, roaming):
            db.parent.mkdir(parents=True)
            db.write_bytes(b"store")

        with monkeypatch.context() as m:
            m.setattr(Path, "home", classmethod(lambda cls: home))
            m.setattr(sys, "platform", "win32")
            m.delenv("LOCALAPPDATA", raising=False)
            m.delenv("APPDATA", raising=False)

            os.utime(local, (1_000, 1_000))
            os.utime(roaming, (2_000, 2_000))
            assert lookup() == (roaming, "")

            # A tie keeps table order, so the current layout wins rather than the
            # legacy root. Otherwise the answer would depend on dict ordering.
            os.utime(roaming, (1_000, 1_000))
            assert lookup() == (local, "")

            # Roaming's MAIN file stays older; only its WAL sidecar is newer. A reader
            # that consults the main file alone picks Local and exports the leftover.
            (roaming.parent / "data.sqlite3-wal").write_bytes(b"wal")
            os.utime(roaming.parent / "data.sqlite3-wal", (3_000, 3_000))
            assert lookup() == (roaming, "")


def _build_store_with_tables(path: Path, *, v1_rows: int | None, v2_rows: int | None) -> None:
    """Write a synthetic kiro-cli store naming which chat tables exist.

    ``None`` leaves the table out; an int creates it with that many rows. The
    un-migrated table has the real shape (key and JSON blob). The auth table is always
    planted, so every test also checks the auth half is held back.
    """
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        if v1_rows is not None:
            conn.execute("CREATE TABLE conversations (key TEXT PRIMARY KEY, value TEXT)")
            conn.executemany(
                "INSERT INTO conversations (key, value) VALUES (?, ?)",
                [(f"/work/proj-{i}", json.dumps({"turn": i})) for i in range(v1_rows)],
            )
        if v2_rows is not None:
            conn.execute(
                "CREATE TABLE conversations_v2 (conversation_id TEXT PRIMARY KEY, value TEXT)"
            )
            conn.executemany(
                "INSERT INTO conversations_v2 (conversation_id, value) VALUES (?, ?)",
                [(f"conv-{i}", json.dumps({"turn": i})) for i in range(v2_rows)],
            )
        conn.execute(f'CREATE TABLE "{_TOKEN_TABLE}" (k TEXT, {_TOKEN_COLUMN} TEXT)')
        conn.execute(
            f'INSERT INTO "{_TOKEN_TABLE}" (k, {_TOKEN_COLUMN}) VALUES (?, ?)',
            ("idc:default", _TOKEN_VALUE),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


class TestBothChatTablesAreInTheAllowlist:
    """The allowlist names the terminal's un-migrated AND migrated chat tables.

    With only the migrated one, an un-migrated store would export nothing and report
    ``no_conversation_table``, so these tests pin the export and the reason together.
    """

    @staticmethod
    def _store(tmp_path: Path, monkeypatch, *, v1_rows: int | None, v2_rows: int | None) -> None:
        db = tmp_path / "data.sqlite3"
        _build_store_with_tables(db, v1_rows=v1_rows, v2_rows=v2_rows)
        conversation_store(monkeypatch, db)

    @needs_pinning
    def test_an_unmigrated_store_has_its_conversations_exported(
        self, tmp_path, monkeypatch, bound_ctx
    ):
        """A store with only the un-migrated table exports its rows.

        MUTATION: drop ``"conversations"`` from the gateway's ``CONVERSATION_TABLES``
        and this reddens -- the rows come back 0 and the reason becomes
        ``no_conversation_table``, which is the whole defect.
        """
        answers = _answers(monkeypatch, bound_ctx)
        self._store(tmp_path, monkeypatch, v1_rows=5, v2_rows=None)

        pushed = _back_up()

        assert pushed.skipped == ""
        assert [answer["conversationRows"] for answer in answers] == [5]
        assert len([n for n in pushed.names if n.startswith("conversations/")]) == 2
        assert pushed.manifest is not None
        assert pushed.manifest["tables"] == {"conversations": 5}
        assert pushed.manifest["total_rows"] == 5
        assert pushed.db is not None
        assert _TOKEN_VALUE.encode() not in pushed.db
        assert _TOKEN_TABLE.encode() not in pushed.db
        path = _read_back(tmp_path, pushed.db)
        assert _tables(path) == {"conversations"}
        assert _count(path, "conversations") == 5
        assert not any(_TOKEN_TABLE in n or _TOKEN_COLUMN in n for n in pushed.names)

    @needs_pinning
    def test_a_migrated_store_carries_both_tables_and_counts_them_apart(
        self, tmp_path, monkeypatch
    ):
        """Both tables ride, and the manifest counts them separately.

        A migrated store keeps the older table empty; the manifest shows it so a restore
        can tell an empty table from an omitted one.
        """
        self._store(tmp_path, monkeypatch, v1_rows=0, v2_rows=4)

        pushed = _back_up()
        assert pushed.manifest is not None
        assert pushed.manifest["tables"] == {"conversations": 0, "conversations_v2": 4}
        assert pushed.manifest["total_rows"] == 4
        assert pushed.db is not None
        assert _tables(_read_back(tmp_path, pushed.db)) == {"conversations", "conversations_v2"}
        assert _TOKEN_TABLE.encode() not in pushed.db

    @needs_pinning
    def test_rows_in_both_tables_are_both_carried(self, tmp_path, monkeypatch, bound_ctx):
        """A partly-migrated store loses neither half.

        MUTATION: drop either table name from the gateway's ``CONVERSATION_TABLES`` and
        this reddens on the total.
        """
        answers = _answers(monkeypatch, bound_ctx)
        self._store(tmp_path, monkeypatch, v1_rows=3, v2_rows=6)

        pushed = _back_up()

        assert [answer["conversationRows"] for answer in answers] == [9]
        assert pushed.manifest is not None
        assert pushed.manifest["tables"] == {"conversations": 3, "conversations_v2": 6}
        assert pushed.manifest["total_rows"] == 9

    @needs_pinning
    def test_no_chat_table_at_all_still_reports_no_conversation_table(self, tmp_path, monkeypatch):
        """A store holding neither chat table reports ``no_conversation_table``."""
        self._store(tmp_path, monkeypatch, v1_rows=None, v2_rows=None)

        pushed = _back_up()

        assert pushed.skipped == "no_conversation_table"
        assert pushed.carries_no_conversations()

    def test_the_allowlist_is_exactly_the_two_chat_tables(self):
        """The declared boundary, pinned as a value.

        The gateway's module header states the boundary and says this tuple is the
        single place it is expressed, so a change here without a change there is the
        drift this catches. MUTATION: add any third name and this reddens.
        """
        assert conversations.CONVERSATION_TABLES == ("conversations", "conversations_v2")
        assert _TOKEN_TABLE not in conversations.CONVERSATION_TABLES


# A WAL reset from a child process, stdlib only: POSIX locks are per process, so only
# another process (kiro-cli, in production) can see whether this one still holds the
# export's read lock.
_WAL_RESET_PROBE = textwrap.dedent("""
    import sqlite3, sys
    db = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
    busy, _log, _done = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    print("BUSY" if busy else "RESET")
    """)


def _another_process_resets_the_wal(db: Path) -> str:
    result = subprocess.run(
        [sys.executable, "-c", _WAL_RESET_PROBE, str(db)],
        # The child opens the database by its path; its working directory is the
        # test's own folder, so nothing it creates lands outside tmp_path.
        cwd=db.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    return (result.stdout or result.stderr).strip()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fcntl lock semantics")
class TestTheExportKeepsItsReadLock:
    """The export's read transaction survives the gateway's other readers of the file.

    The gateway also reads kiro-cli's ``data.sqlite3`` through ``kiro_cli`` (the spawn
    and prerequisite checks). One SQLite library defers a connection's close while
    another connection to the same file holds locks; a second library does not, and
    closing any descriptor drops every POSIX lock this process holds on the file.
    """

    @needs_pinning
    def test_a_kiro_cli_read_during_the_export_keeps_the_exports_lock(self, tmp_path, monkeypatch):
        from kiro_crew import kiro_cli

        db = tmp_path / "data.sqlite3"
        _build_source_db(db, conversation_rows=3)
        # Committed rows left in the WAL, on a connection kept open so its close does not
        # fold them: resetting the WAL then needs every reader to be gone.
        keeper = sqlite3.connect(str(db))
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        keeper.executemany(
            "INSERT INTO conversations_v2 (conversation_id, value) VALUES (?, ?)",
            [(f"conv-wal-{i}", json.dumps({"turn": i})) for i in range(50)],
        )
        keeper.commit()
        conversation_store(monkeypatch, db)
        real_copy = conversations._copy_table
        probes: list[str] = []

        def copy_then_read_state(source, target, table):
            copied = real_copy(source, target, table)
            if not probes:
                probes.append(_another_process_resets_the_wal(db))
                state = kiro_cli._open_state_db_readonly(db)
                assert state is not None
                state.execute("SELECT count(*) FROM conversations_v2").fetchone()
                state.close()
                probes.append(_another_process_resets_the_wal(db))
            return copied

        monkeypatch.setattr(conversations, "_copy_table", copy_then_read_state)
        try:
            pushed = _back_up()
        finally:
            keeper.close()
        assert probes == ["BUSY", "BUSY"], f"kiro-cli could reset the WAL mid-export: {probes}"
        assert pushed.manifest is not None and pushed.manifest["total_rows"] == 53
