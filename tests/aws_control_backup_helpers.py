"""Shared constants, a sessions run that records its push, and a Layer B harness.

``ACCOUNT`` is the account id under test. ``ARCHIVE_FINGERPRINT`` is the MD5 hex
digest of ``ARCHIVE_BYTES``, a fake download body. ``_SCOPED`` is the default scope
marker ``_store`` writes. :func:`run_sessions_capturing` runs an owner sessions backup
and answers what it pushed; :func:`back_up_sessions_folder` runs one over a test's own
sessions folder alone.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tarfile
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from harness import SESSIONS_DIR_NAME, conversation_store, session_trees

from backend import backup

ACCOUNT = "111122223333"

#: Sentinel for `_store`'s `scope` argument. A sentinel rather than a default string
#: because `None` has to mean "write NO scope marker" -- the legacy grant shape -- and
#: that is a value a caller passes deliberately, not the absence of an argument.
_SCOPED = object()

#: The conversation export's members in the sessions archive, under their own root.
#: Literal, so a change in the archive's layout a restore reads shows up here.
CONVERSATIONS_DB_ARCNAME = "conversations/conversations.sqlite3"
CONVERSATIONS_MANIFEST_ARCNAME = "conversations/CONVERSATIONS_MANIFEST.json"

#: What the fake downloads write, and the fingerprint a matching upload record
#: must carry -- the restore verdict is decided on the bytes that arrive.
ARCHIVE_BYTES = b"archive"
# nosemgrep: python.lang.security.insecure-hash-algorithms-md5.insecure-hash-algorithm-md5 -- a fixture fingerprint in the upload record's MD5 shape and not a security digest
ARCHIVE_FINGERPRINT = hashlib.md5(ARCHIVE_BYTES).hexdigest()


def run_sessions_capturing(
    pushed: dict[str, bytes] | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Run an owner sessions backup with the push mocked: the record and what was pushed.

    The pushed archive is the gateway's export as the run staged it, read by the name
    the push is handed: each member's name, with a file's bytes. *pushed*, when given,
    is filled as the push happens, so a caller whose run raises still sees what left.
    """
    captured: dict[str, bytes] = {} if pushed is None else pushed

    def fake_put(
        profile,
        region,
        bucket,
        section,
        key,
        local_path,
        *,
        account=None,
        timeout=None,
        staging=None,
        body_fd=None,
    ):
        if key.endswith(backup.LABEL_OBJECT_NAME):
            return
        with tarfile.open(local_path) as tar:
            for member in tar.getmembers():
                body = tar.extractfile(member) if member.isfile() else None
                captured[member.name] = body.read() if body is not None else b""

    with (
        mock.patch.object(backup, "_authorize_upload"),
        mock.patch.object(backup.storage, "put_file", side_effect=fake_put),
    ):
        record = backup.run_sessions_backup(
            ACCOUNT, "p", "us-west-2", "bkt", caller=backup.CALLER_OWNER
        )
    return record, captured


def back_up_sessions_folder(
    monkeypatch, data_home: Path, pushed: dict[str, bytes] | None = None
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Back up ``<data_home>/sessions`` alone, as an owner run without Layer B.

    The gateway's sessions export walks the folder (``harness.session_trees``, with no
    kiro-cli folder), and the run keeps its state beside it. Answers as
    :func:`run_sessions_capturing`.
    """
    session_trees(monkeypatch, data_home, data_home / "no-kiro-cli-sessions")
    monkeypatch.setattr(backup, "_state_path", lambda: data_home / "backup.json")
    return run_sessions_capturing(pushed)


class _SessionsArchiveLayerBGateHarness:
    """Non-collected base of the ``TestSessionsArchiveLayerBGate*`` test classes.

    The autouse ``_isolated_state`` keeps state under ``tmp_path`` and stubs the host's
    kiro-cli store. ``_run_capturing_names`` runs a backup with the push mocked and
    returns the record and the member names of the archive the gateway exported.
    """

    @pytest.fixture(autouse=True)
    # nosemgrep: kirocrew.test-autouse-shared-monkeypatch -- pre-existing autouse state pin moved verbatim; no test that inherits it calls monkeypatch.undo()
    def _isolated_state(self, tmp_path, monkeypatch):
        monkeypatch.setattr(backup, "_state_path", lambda: tmp_path / "backup.json")
        # These tests assert exact member lists, so a real kiro-cli store on the host
        # would add a `conversations/` root. The empty reason is a stub convenience:
        # the real resolver reports `store_absent` for absence.
        conversation_store(monkeypatch, None)
        yield

    @staticmethod
    def _synthetic_store(tmp_path, monkeypatch, *, rows: int = 3):
        """Point the export at a synthetic conversation store. Returns its path.

        The allowlisted table plus a token-bearing table that must never ride. What the
        gateway's export carries is pinned in test_aws_control_backup_conversations.py.
        """
        db = tmp_path / "data.sqlite3"
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "CREATE TABLE conversations_v2 (conversation_id TEXT PRIMARY KEY, value TEXT)"
            )
            conn.executemany(
                "INSERT INTO conversations_v2 (conversation_id, value) VALUES (?, ?)",
                [(f"conv-{i}", json.dumps({"turn": i})) for i in range(rows)],
            )
            conn.execute("CREATE TABLE auth_kv (k TEXT, bearer_token TEXT)")
            conn.execute(
                "INSERT INTO auth_kv (k, bearer_token) VALUES (?, ?)",
                ("idc:default", "SECRET-BEARER-TOKEN-must-not-leak"),
            )
            conn.commit()
        finally:
            conn.close()
        conversation_store(monkeypatch, db)
        return db

    @staticmethod
    def _both_halves(tmp_path, monkeypatch):
        """Populate both halves and point the gateway's export at them. Returns the cli dir."""
        crew = tmp_path / "crew_home" / SESSIONS_DIR_NAME
        crew.mkdir(parents=True)
        (crew / "t.jsonl").write_bytes(b"transcript\n")
        cli = tmp_path / "cli_sessions"
        cli.mkdir(parents=True)
        # Both Layer B files, named as kiro-cli names them: the envelope and the
        # events blob. Withholding must withhold BOTH, not whichever one a
        # narrower filter happened to match.
        (cli / "abc.json").write_bytes(b"{}\n")
        (cli / "abc.jsonl").write_bytes(b"{}\n")
        session_trees(monkeypatch, tmp_path / "crew_home", cli)
        return cli

    @staticmethod
    def _store(tmp_path, value, account: str = ACCOUNT, *, scope: Any = _SCOPED) -> None:
        """Write the permission straight into the state document.

        Raw JSON, so a malformed value the validating writer cannot produce can reach
        the reader. ``scope=None`` writes a grant with no scope marker, covering the
        ``cli`` half only.
        """
        entry: dict[str, Any] = {backup.SESSIONS_LAYER_B_KEY: value}
        if scope is _SCOPED:
            entry[backup.SESSIONS_LAYER_B_SCOPE_KEY] = (
                backup.SESSIONS_LAYER_B_SCOPE_WITH_CONVERSATIONS
            )
        elif scope is not None:
            entry[backup.SESSIONS_LAYER_B_SCOPE_KEY] = scope
        (tmp_path / "backup.json").write_text(
            json.dumps({"accounts": {account: entry}}),
            encoding="utf-8",
        )

    @staticmethod
    def _run_capturing_names(monkeypatch):
        """Run a sessions backup with the push mocked. Returns (record, names)."""
        record, pushed = run_sessions_capturing()
        return record, sorted(pushed)

    def _skip_without_pinning(self):
        if not backup._CAN_PIN_TRAVERSAL:
            pytest.skip(
                "descriptor-pinned traversal is unavailable here, so the backup"
                " refuses by design -- TestRefusalWithoutPinnedTraversal covers that"
            )
