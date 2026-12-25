"""Backup — memory/workspace snapshots and session archives on ``backup/``.

Two backup kinds, one push path:

* **Snapshot** (the mockup's "Memory & workspace" row): the gateway builds the
  portable ``.tar.gz`` its ``kirocrew snapshot`` engine makes (memory, crons, config,
  skills, workspace, notifications, security — its component set, unchanged), redacts
  it every time, and writes it into this app's ``exports`` folder
  (``ctx.host_exports.snapshot``). That redacted archive is staged and pushed to
  ``backup/snapshots/<install>/<name>.tar.gz``; the app never sees the unredacted
  bundle.
* **Sessions archive** (the "Sessions archive" row): one tarball of BOTH
  session halves — ``<data home>/sessions/`` (transcripts + rotated
  archives) and ``<kiro home>/sessions/cli/`` (the CLI replay logs) -- plus a
  table-scoped export of the kiro-cli TERMINAL conversation store, pushed to
  ``backup/sessions/<install>/<stamp>.tar.gz``. The gateway builds it, redacting
  every file and every conversation cell, and writes it into this app's ``exports``
  folder (``ctx.host_exports.sessions``); the app never reads a session file itself.
  The pictures shared in a chat go with it as they are, once the owner approves
  ``export.sessions.attachments`` for this app, and are left out and counted until
  then.
  Whole-set, not per-session:
  the "both halves move together" invariant is honoured by construction, and a
  run whose trees have not moved since the archive already in the drive uploads
  nothing at all -- see "Unchanged runs upload nothing" below. Splitting the set
  into per-session objects and sending only the changed ones is a different
  feature and deliberately not this one: the RFC lists incremental and
  deduplicating transfer among its non-goals.

**One drive can be reached by several installs.** Discovery is by tag, so a
second install finds the first one's bucket and writes to it by design — the
``<install>`` segment is what keeps the two apart afterwards, and it is a
random per-install id held in this app's own state, never the telemetry
install id. An archive uploaded before that segment existed carries no id and
is reported as being of unknown origin rather than claimed by whoever is
reading. The "install identity" note in ``backup_parts.identity`` says why the id
decides what is permitted while the human-readable label decides only what is
displayed.

State (`<app data dir>/backup.json`): this install's identity, plus the last
run per kind, the nightly toggle per account, and the per-account retention
count. The nightly loop lives in the app's ``on_startup`` hook.

**Unchanged runs upload nothing.** Every run builds its archive, then asks whether
that archive carries anything the drive does not already hold; if not, it records a
run saying so and sends no bytes. The comparison CANNOT be over archive bytes -- a
``tar.gz`` embeds per-entry mtimes and a gzip stamp, so two runs over an identical
tree produce different bytes and an archive-level check would report "changed" every
night. It is taken over the entry set instead (path, kind, permission mode, size and
content hash per member: ``_tree_fingerprint``), read from the packed payload so it
cannot drift from what would actually be sent. A skip is refused unless the previous
archive is PROVEN still in the drive at its recorded key and its recorded length,
because a record proves only that this install once wrote that key -- retention
deletes by design and a co-writer can overwrite a name. Every uncertain branch
uploads. See ``_unchanged_baseline``, which lists them.

**Retention runs after a successful push, never before it.** Both key shapes
above carry a timestamp, so nothing is ever overwritten and an unbounded drive
was the default: a nightly backup added one archive a night forever. Each push
therefore ends by retiring this install's oldest archives OF THAT KIND, but only
once an operator has set a count: retention is opt-in, and with no usable count
every archive is kept. The bucket is
versioned, so the sweep deletes object VERSIONS rather than objects -- a plain
delete would leave a marker and go on billing for the bytes behind it. It is
best-effort: a cleanup that fails logs one line and leaves the successful backup
alone. See ``_prune_remote_archives``.

**One import path over private owners.** This module is the engine's only import
path and its only patch surface. The responsibilities it composes live in
``backup_parts``, lowest layer first:

* ``egress_text`` -- the one redaction sequence for text that is published or shown;
* ``state`` -- ``backup.json``, its locks and lock order, the recovery overlay;
* ``identity`` -- the install id and label, and the archive key namespace;
* ``fingerprints`` -- body, tree and version-id proof;
* ``traversal`` -- the platform capability the sessions archive needs;
* ``ledger`` -- run records, and what this install uploaded;
* ``layer_b`` -- the Layer B grant and its scope;
* ``nightly`` -- the unattended grants, failure records, backoff and due-ness;
* ``uploads`` -- the upload gate, the recovery-read gate and the skip proof;
* ``catalog`` -- remote listings;
* ``retention`` -- the opt-in sweep;
* ``archive_inputs`` -- the gateway's export, staged and pinned;
* ``restore`` -- the staged restore and the recovery read behind it.

What stays here is what those owners are composed INTO: both archive builders and
every outbound archive and label PUT, and the Job SDK runner. The redaction-sink
registry names this module as the backup boundary for those PUTs. Every owner's
names resolve here, and a write through this module reaches every module holding
the name, so patching ``backup.X`` changes what the engine runs wherever that name
is read. The composition note at the end of this module says how, and what a patch
harness sees of it.

CALLER CONTRACT: handlers hold the consent gate; sync, subprocess/tar-bound
— call via ``asyncio.to_thread`` (pushes of a large sessions set can run
minutes; handlers use generous timeouts).
"""

from __future__ import annotations

import builtins as _builtins
import contextlib
import datetime as dt
import importlib as _importlib
import json
import logging
import os
import sys as _sys
import typing as _typing
from pathlib import Path
from types import ModuleType as _ModuleType
from typing import Any

from . import accounts as accounts_mod
from . import storage
from .backup_parts.archive_inputs import (
    _chats_name_pictures,
    _files_left_out,
    _gateway_export,
    _sessions_carried,
    _sessions_export,
    _take_export,
    _tree_with_left_out,
)
from .backup_parts.catalog import other_install_ids
from .backup_parts.fingerprints import _body_fingerprint, _tree_fingerprint
from .backup_parts.identity import (
    KIND_SESSIONS,
    KIND_SNAPSHOT,
    KIND_SUBPATHS,
    LABEL_OBJECT_NAME,
    _stamp,
    install_identity,
)
from .backup_parts.layer_b import (
    _audit_layer_b_decision,
    layer_b_grant_covers_conversations,
    sel,
    sessions_layer_b_enabled,
)
from .backup_parts.ledger import _record_run, _record_skip
from .backup_parts.nightly import (
    nightly_run_witness,
    note_pictures_wait,
    record_nightly_failure,
)
from .backup_parts.retention import _audit_retention, _prune_remote_archives, _record_last_sweep
from .backup_parts.state import (
    _PUSH_TIMEOUT_SECS,
    APP_NAME,
    _upload_lock,
    a_retained_archive_carries_conversations,
)
from .backup_parts.traversal import _CAN_PIN_TRAVERSAL, _NO_PINNING_REASON
from .backup_parts.uploads import (
    _STOP,
    CALLER_OWNER,
    CALLER_SCHEDULED,
    JOB_PARAM_CALLER,
    JOB_PARAM_PROFILE,
    JOB_PARAM_REGION,
    ScheduledUploadWithheld,
    _authorize_upload,
    _refuse_upload,
    _unchanged_baseline,
)

logger = logging.getLogger(__name__)


def _publish_label(
    account: str,
    profile: str,
    region: str,
    bucket: str,
    identity: dict[str, str],
    *,
    caller: str,
) -> None:
    """Write this install's label beside its own archives. Best-effort, always.

    Without this, every archive from the OTHER machine reads as 32 hex characters
    -- and on a replacement machine, where nothing is provably ours, EVERY row
    does. A hex blob nobody can read is not attribution, so the label has to reach
    the reader, and the only channel between two installs is the bucket.

    **Takes its own authorization, once per PUT.** An authorization is only good
    for the write that immediately follows it: any S3 round trip in between is time
    in which consent can be withdrawn, so a single gate covering two uploads leaves
    the second one running on a decision that has expired. Ordering the writes
    differently cannot fix that -- it only chooses which write is exposed -- so the
    gate belongs to the write, and it lives INSIDE this function so a caller cannot
    separate the two by moving a call.

    Publishes under BOTH kind prefixes, not just the kind that triggered it. The
    reader takes the first sidecar it finds across kinds, so a rename followed by a
    backup of only one kind would leave the other prefix holding the old name and
    the reader could keep showing it. Writing both keeps every copy current, and
    they are a hundred bytes each.

    Never raises. A backup that reached the bucket must not be reported as failed
    because a caption did not, and the reader degrades to the id on its own when
    the sidecar is missing.

    The document carries the label and the time, and deliberately NOT the id: the
    id is in the KEY, where S3 put it, and repeating it in a body a writer controls
    would invite a reader to trust the copy that can lie.
    """
    from ._host import aws_cli

    try:
        # Staged where the gateway's AWS CLI may read an upload body: a private, pinned
        # directory it cuts under its masked staging root.
        with aws_cli().staging("kc-backup-label-") as staged:
            path = Path(staged.path) / LABEL_OBJECT_NAME
            path.write_text(
                json.dumps(
                    {
                        "label": identity["label"],
                        "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                    }
                ),
                encoding="utf-8",
            )
            for sub in KIND_SUBPATHS.values():
                # Inside the loop, not before it. The first PUT is an S3 round trip,
                # so a gate hoisted above the loop would leave the second write
                # running on a decision taken before that trip.
                #
                # `payload_kind=None` because this write is not any kind's payload:
                # it is one document, a label and a time, deliberately published
                # under BOTH prefixes. Keying it to the prefix it happens to be
                # writing would make an install with one kind's nightly off lose
                # that prefix's caption -- which is a rename going unseen, not a
                # transcript leaving the machine.
                _authorize_upload(account, profile, region, caller=caller, payload_kind=None)
                storage.put_file(
                    profile,
                    region,
                    bucket,
                    "backup",
                    f"{sub}/{identity['id']}/{LABEL_OBJECT_NAME}",
                    str(path),
                    account=account,
                    staging=staged,
                    timeout=60,
                )
    except Exception:
        logger.warning(
            "aws-control: this install's backup label could not be published; another "
            "install will show its id instead of its name",
            exc_info=True,
        )


#: The name the snapshot export is staged under. Each run stages into a private
#: directory of its own, and the pushed key carries its own stamp, so one name serves.
_SNAPSHOT_STAGED_NAME = "kirocrew-snapshot.tar.gz"


def run_snapshot_backup(
    account: str, profile: str, region: str, bucket: str, *, caller: str
) -> dict[str, Any]:
    """Stage the gateway's redacted snapshot export and push it. Returns the run record."""
    from ._host import aws_cli

    identity = install_identity()
    # The gateway's staging directory (``ctx.aws_cli.staging``): private, owner-only and
    # pinned, under its masked staging root, and the one place its AWS CLI may read the
    # upload body from.
    with aws_cli().staging("kc-backup-") as staged:
        tmp_dir, dir_fd = Path(staged.path), staged.dir_fd
        # The gateway builds the snapshot, redacts it, and writes the redacted archive
        # into this app's ``exports`` folder (``ctx.host_exports.snapshot``). Redaction
        # is the gateway's and runs every time: the operator's upload switch does not
        # apply to an app's copy, and a bundle that cannot be shown clean is refused
        # there, before anything is written. A refusal raises here, before
        # `_authorize_upload` and the push, so nothing is staged and nothing leaves.
        answer = _gateway_export(KIND_SNAPSHOT)
        # Take hold of the payload ONCE, and read nothing by name afterwards. The
        # export is staged where the gateway's AWS CLI may read an upload body and
        # pinned (``_take_export``, through ``_open_pinned_archive_fd``: O_NOFOLLOW +
        # S_ISREG + st_nlink == 1 + owner), and its size and SHA-256, read through that
        # descriptor, must be the ones the gateway answered for the file it wrote. From
        # here the entry-set digest, the size, the body digest and the AWS CLI's body
        # all come from this descriptor, so no step re-resolves the name, and a file
        # swapped between two of them cannot make the upload carry bytes nothing
        # measured. Its CONTENT is not held unrewritable in place: a same-UID writer the
        # staging census cannot see could rewrite the file before the transfer
        # finishes, which the post-transfer ``_assert_same_file`` inode backstop does
        # not catch either.
        payload = tmp_dir / _SNAPSHOT_STAGED_NAME
        payload_fd = _take_export(KIND_SNAPSHOT, answer, tmp_dir, dir_fd, payload.name)
        try:
            # Does this archive carry anything the drive does not already hold? Taken
            # over the PAYLOAD, so it is the bytes that would actually leave that are
            # compared -- a change in what the gateway's redaction removes changes those
            # without the source tree moving, and this notices.
            #
            # Placed BEFORE `_authorize_upload` deliberately. The gate's contract is
            # that it sits immediately before the PUT with nothing in between, so a
            # decision that can end the run has to be taken on this side of it; and a
            # run that is about to send nothing has no upload to authorize in the
            # first place.
            files_left_out = _files_left_out(answer)
            tree = _tree_with_left_out(
                _tree_fingerprint(payload, volatile_root=True, fd=payload_fd), files_left_out
            )
            baseline = _unchanged_baseline(
                account, KIND_SNAPSHOT, tree, profile, region, bucket, caller=caller
            )
            if baseline is not None:
                record = _record_skip(
                    account, KIND_SNAPSHOT, baseline, tree, files_left_out=files_left_out
                )
                if record is not None:
                    logger.info(
                        "aws-control: snapshot backup for %s found the tree unchanged since "
                        "the archive already in the drive, so it uploaded nothing",
                        account,
                    )
                    # No label publish and no retention sweep. Both exist to follow a
                    # push: a local rename reaches the drive on the next real upload
                    # rather than on this skip, and retention retires copies by count --
                    # running it here would let a stretch of unchanged nights walk the
                    # keep window down and delete the very archive the next skip has to
                    # prove is present.
                    return record
                logger.info(
                    "aws-control: snapshot backup for %s could not record its skip because "
                    "the recorded baseline moved while the archive was being built, so it "
                    "is uploading a full copy",
                    account,
                )
            # The snapshot engine names its bundle by second-resolution timestamp; a
            # racing pair would collide on the key, so the pushed key carries its own
            # entropy (the _stamp shape) rather than trusting any file name.
            #
            # The install id is a SEPARATE segment rather than more characters in the
            # file name, and the shape is what buys the listing its answer: one
            # delimited list of ``snapshots/`` returns the id of every install writing
            # here as a folder AND the pre-namespace archives as files, so "whose is
            # this" and "is another install writing here" come back together. An id
            # folded into the name would need the whole prefix walked to learn either.
            key = (
                f"{KIND_SUBPATHS[KIND_SNAPSHOT]}/{identity['id']}/"
                f"kirocrew-snapshot-{_stamp()}.tar.gz"
            )
            # The gate sits IMMEDIATELY before the archive PUT with nothing in
            # between -- no other network call, no second upload -- so the decision
            # that authorizes these bytes cannot go stale before they leave. The
            # label's own PUT takes its own authorization inside `_publish_label`,
            # which is why it can safely run afterwards.
            _authorize_upload(account, profile, region, caller=caller, payload_kind=KIND_SNAPSHOT)
            version = storage.put_file(
                profile,
                region,
                bucket,
                "backup",
                key,
                str(payload),
                account=account,
                staging=staged,
                timeout=_PUSH_TIMEOUT_SECS,
                body_fd=payload_fd,
            )
            record = _record_run(
                account,
                KIND_SNAPSHOT,
                key,
                os.fstat(payload_fd).st_size,
                _body_fingerprint(fd=payload_fd),
                version,
                tree=tree,
                files_left_out=files_left_out,
            )
        finally:
            os.close(payload_fd)
        # After the archive and after the ledger write, and with its own
        # authorization: a caption must never delay or endanger the payload.
        _publish_label(account, profile, region, bucket, identity, caller=caller)
        # LAST, and after a push that succeeded. This is the only step here that
        # deletes, so it runs once everything proving this run worked is already
        # done -- and it cannot fail the run. See _prune_remote_archives.
        _prune_remote_archives(
            account, profile, region, bucket, KIND_SNAPSHOT, identity["id"], key, caller=caller
        )
        return record


def run_sessions_backup(
    account: str, profile: str, region: str, bucket: str, *, caller: str
) -> dict[str, Any]:
    """Archive the session halves the operator permits, and push. Returns the run record.

    The gateway builds the archive (``ctx.host_exports.sessions``): it walks both
    session trees through held directory descriptors, adds kiro-cli's conversation
    tables table-scoped, redacts every file and every conversation cell, and writes
    the finished archive into this app's ``exports`` folder. The run asks for the chat
    pictures too, which the gateway carries as they are only while the owner approves
    them for this app; while they wait for that approval the run asks once more without
    them and goes on (``backup_parts.archive_inputs._sessions_export``). Refuses outright
    on a platform that cannot pin that walk to descriptors, before anything is asked of the
    gateway, which refuses there as well. The session directories are agent-writable
    and this archive is uploaded unattended, so a name-based walk would trade an
    unrecoverable outcome (credentials reached by a junction swapped in after the
    check) for a convenience.

    The crew half (the display transcript) always rides. The kiro-cli half --
    Layer B, the model's own context -- and the terminal's own conversation
    export ride only on the operator's
    standing permission (:func:`sessions_layer_b_enabled`), and the run record
    says which way it went, so which layers an archive holds is readable from the
    record instead of being a guess.

    Raises ``RuntimeError`` when that permission is revoked while the archive is
    being built: the bytes are discarded unuploaded and unrecorded rather than
    shipped under a permission the operator has withdrawn.
    """
    if not _CAN_PIN_TRAVERSAL:
        raise RuntimeError(_NO_PINNING_REASON)
    identity = install_identity()
    # Read ONCE, before the archive is asked for, so the gateway builds the whole tar
    # under one answer and cannot carry Layer B in one half of the build and omit it in
    # the other. The record is taken from what the archive actually holds, not from
    # this answer, so the two cannot disagree about what is inside the archive --
    # which is the reading a restore would otherwise trust. A withdrawal landing in
    # that window is caught before the upload instead, by refusing -- see the recheck
    # below, which adds no second answer for the record to disagree with.
    layer_b = sessions_layer_b_enabled(account)
    # Read beside the permission, so both describe the same moment. A grant recorded
    # before the conversation export was disclosed covers the `cli` half only; see
    # `layer_b_grant_covers_conversations`.
    layer_b_conversations = layer_b and layer_b_grant_covers_conversations(account)
    # Named for the record. Present only for the state that needs explaining: the
    # permission is on, and its grant does not reach the conversation export. A grant
    # that does reach it, or no grant at all, needs no scope line -- `layer_b` already
    # says which of those happened.
    layer_b_scope = "cli" if layer_b and not layer_b_conversations else ""
    _audit_layer_b_decision(account, layer_b, conversations=layer_b_conversations, caller=caller)
    name = f"sessions-{_stamp()}.tar.gz"
    # Stage into the private, owner-only directory the gateway cuts and PINS
    # (``ctx.aws_cli.staging``: under its masked staging root, with a pinned
    # directory handle), copy the gateway's export there, and take hold of the copy
    # ONCE (``_take_export`` through ``_open_pinned_archive_fd``), proving it holds
    # the bytes the gateway answered for. From that point the entry-set digest, the
    # size, the body digest and the AWS CLI's body all come from that one descriptor
    # checked at the point it is taken (O_NOFOLLOW + S_ISREG + st_nlink == 1 +
    # owner), so no step re-resolves the name. This is the same hold the snapshot
    # path uses.
    #
    # The inode pin fixes WHICH file the descriptor reaches; it does not hold the
    # file's CONTENT unrewritable in place against a same-UID writer for the whole
    # transfer. That needs the producer to write the body into a descriptor it never
    # lets a name reach, which this pin does not provide.
    from ._host import aws_cli

    with aws_cli().staging("kc-backup-") as staged:
        tmp_dir, dir_fd = Path(staged.path), staged.dir_fd
        archive = tmp_dir / name
        # The `cli` half and the kiro-cli terminal conversation store (the chat tables
        # in `data.sqlite3`, exported table-scoped and never file-copied, because the
        # same file holds live bearer tokens) are asked for on the SAME permission,
        # not on the crew half's terms, because they are the same data class: both
        # carry what a model actually held, while the crew transcript carries what was
        # DISPLAYED with display-time redaction applied. An export that rode ungated
        # would carry the terminal's context out of an install whose operator withheld
        # exactly that, through a second path the permission does not watch -- and an
        # object already in a bucket cannot be un-sent. It is also what puts the
        # export behind the withdrawal recheck below, which keys off `layer_b`.
        #
        # The conversations are gated on the grant's SCOPE, not just on the
        # permission. Both reasonless exits are the operator's own decision rather
        # than a failed read: no grant at all, and a grant whose recorded scope does
        # not reach this payload. A policy decline may be reasonless, and
        # deliberately sets NO `conversations_skipped`, because that field suppresses
        # the retention sweep. Writing one here would freeze retention on EVERY
        # install that granted Layer B before the export existed, all at once, which
        # is the unbounded-accumulation failure the suppression exists to avoid
        # rather than an instance of it.
        #
        # And suppressing nothing is SAFE here, which is the claim that makes the
        # reasonless exit legitimate rather than convenient. The sweep is only
        # dangerous when an earlier archive holds conversations this run does not,
        # and no released version wrote one: in every released build the sessions
        # archive has exactly the `crew` and `cli` roots and the export does not
        # exist. Nothing needs protecting, under any grant. The bound on that claim
        # is a host that ran an UNRELEASED build, which could hold conversations
        # under a legacy grant; that is a test host, not an operator install.
        #
        # Visibility is carried as the grant's STATE, the way the Layer B gate itself
        # is: `layer_b_scope` below says the grant covers `cli`, rather than claiming
        # an export was skipped. When the conversations WERE asked for and the gateway
        # could not carry them, its answer says why, and that reason is what the
        # record's `conversations_skipped` carries.
        #
        # A run with nothing to archive (no session file in either permitted tree and
        # no conversation member) is refused by the gateway, and reads as "no session
        # files to archive", as it always did.
        #
        # The chat pictures are asked for on every run, so an approval the owner gives
        # on the app's page reaches the next run. While they wait for it, the gateway
        # refuses the first call and the run asks once more without them: they are then
        # left out and counted in `left_out`, said in the one warning below, and the run
        # goes on.
        answer, pictures_held = _sessions_export(cli=layer_b, conversations=layer_b_conversations)
        archive_fd = _take_export(KIND_SESSIONS, answer, tmp_dir, dir_fd, name)
        try:
            # Counted from the archive, apart, because the RECORD below must describe
            # the archive, not the permission. A permitted run whose kiro-cli directory
            # is absent or empty -- an ordinary state on a fresh or CLI-idle install --
            # carries no `cli` root, and the crew half alone gets it past the gateway's
            # "nothing to archive" refusal, so recording the permission would file a
            # crew-only archive as carrying Layer B. Members and rows are kept apart as
            # well: a present-but-empty allowlisted table is carried so a restore sees
            # the real schema, which is a `conversations/` root with zero rows.
            carried = _sessions_carried(answer, archive_fd)
            # Said once on every run that left something out, whether it then uploads or
            # finds the trees unchanged, and recorded on both records below: a file the
            # gateway cannot carry (one that is neither text nor an image, or a chat
            # picture the owner has not approved) must not leave the backup with nothing
            # saying so. The count is all the gateway answers; the line adds only whether
            # the chat pictures were held for the owner's approval.
            if carried.left_out:
                logger.warning(
                    "aws-control: the sessions archive for %s leaves out %d entries the "
                    "gateway could not carry (a link, a hard link, a FIFO, a file over its "
                    "size limit, a file that is neither text nor an image, a picture of an "
                    "incognito or temporary chat, a name it would redact, or a folder it "
                    "could not read)%s; the run record's left_out says how many",
                    account,
                    carried.left_out,
                    (
                        "; the chat pictures among them wait for the owner's approval"
                        if pictures_held
                        else ""
                    ),
                )
            # The owner is told once when a NIGHTLY goes without a chat's pictures; a run
            # started by hand is watched, and the page says it there.
            pictures_missed = (
                pictures_held
                and carried.left_out > 0
                and caller == CALLER_SCHEDULED
                and _chats_name_pictures(archive_fd)
            )
            # The descriptor was taken on the archive this run staged and every later
            # step reads it, so the size, the tree digest, the body digest and the
            # uploaded bytes all describe one object reached without re-resolving the
            # name.
            #
            # `volatile_root=False`: this archive's roots are `crew`, `cli` and
            # `conversations`, which are meaningful and stable. Only the snapshot
            # bundle carries a timestamped root. The entry set is read from the pinned
            # descriptor (``fd``), not by re-opening the name.
            tree = _tree_fingerprint(None, volatile_root=False, fd=archive_fd)
            baseline = _unchanged_baseline(
                account, KIND_SESSIONS, tree, profile, region, bucket, caller=caller
            )
            if baseline is not None:
                record = _record_skip(
                    account,
                    KIND_SESSIONS,
                    baseline,
                    tree,
                    layer_b=(carried.cli_files > 0 or carried.conversation_members > 0),
                    conversations_skipped=carried.conversations_skipped,
                    layer_b_scope=layer_b_scope,
                    left_out=carried.left_out,
                    pictures_held=pictures_held,
                )
                if record is not None:
                    logger.info(
                        "aws-control: sessions backup for %s found both session trees unchanged "
                        "since the archive already in the drive, so it uploaded nothing",
                        account,
                    )
                    # As on the snapshot path, the label follows a push, so a local rename
                    # reaches the drive on the next real upload rather than on this skip.
                    # The retention sweep also stays on the path that pushed a new archive.
                    note_pictures_wait(held=pictures_held, missed=pictures_missed)
                    return record
                logger.info(
                    "aws-control: sessions backup for %s could not record its skip because "
                    "the recorded baseline moved while the archive was being built, so it "
                    "is uploading a full copy",
                    account,
                )
            key = f"{KIND_SUBPATHS[KIND_SESSIONS]}/{identity['id']}/{name}"
            # A WITHDRAWAL landing during the build must not ship. The permission is
            # read once at the top so one answer decides the whole tar, and that
            # invariant is deliberate -- but it leaves a window: enabled at the
            # read, withdrawn while the tar is written, and these bytes upload under a
            # permission the operator has withdrawn. Re-reading and REFUSING closes it
            # without breaking the invariant, because nothing is uploaded and nothing
            # is recorded, so there is no record to disagree with anything. Rebuilding
            # without Layer B instead would be the torn state the read-once rule
            # exists to prevent.
            #
            # Skipped on ONE path -- the attended owner's withheld run -- and when held,
            # taken BEFORE `_authorize_upload` so the whole decision-to-upload span is one
            # critical section. `_authorize_upload` states the invariant both halves of that
            # serve -- no check is separated from the upload by another blocking call.
            # Acquiring the lock after the authorization would put a blocking wait
            # between the consent check and `put_file`, because a concurrent account's
            # backup can hold this lock across its own upload and the recheck below
            # covers Layer B rather than consent.
            #
            # Which path may skip it is decided by what is RE-READ inside the block, not
            # by `layer_b` alone. The recheck below short-circuits when `layer_b` is
            # False, so it contributes no second read there -- but `_authorize_upload`
            # re-reads the unattended grant for a SCHEDULED caller, and that grant's
            # setter (`set_nightly_sessions`) writes under this same sidecar lock. The
            # crew display half rides on every run, withheld or not, so a scheduled
            # withheld run still has a permission that can be withdrawn mid-block and a
            # payload that ships if the withdrawal is missed. It keeps the lock.
            #
            # The attended owner's withheld run is the one shape with neither: both
            # scheduled-only re-reads are skipped, the recheck short-circuits, and what
            # remains -- `is_app_enabled`, the gateway's consent, STS -- is not stored in this
            # module's state file and takes no lock of ours, so an exclusive hold would
            # order nothing. Taking none satisfies the invariant directly:
            # `_authorize_upload` and `put_file` sit adjacent with no blocking call
            # between them. Taking one costs what an exclusive hold costs -- the lock
            # file is `_state_path()`'s sidecar, one path for every account, so every
            # state writer of every account (`_record_run`, `set_sessions_layer_b`,
            # `set_retention_keep`, the nightly loop) waits out this upload up to
            # `_STATE_LOCK_TIMEOUT_SECS` for a guarantee this one path does not need.
            # `contextlib.nullcontext` keeps that as one expression, so the body below
            # reads the same either way.
            #
            # `_upload_lock`, not `_state_lock`: the sidecar FILE lock alone, without
            # `_run_lock`. The setters (`set_sessions_layer_b` and `set_nightly_sessions`,
            # each -> `_locked_state_update` -> `_state_lock`) take this same file lock
            # exclusively, so an exclusive hold here still orders a revocation wholly
            # before or wholly after this block, in this process and in a second install
            # writing the same state -- the guarantee this gate exists for is untouched.
            # `_run_lock` ALSO
            # serializes `last_runs`, which the dashboard's backup-status read goes
            # through, so holding it across a PUT allowed `_PUSH_TIMEOUT_SECS` would
            # stall every account's status surface for one account's upload -- which is
            # why this block does not take it. Same shape, and same reason, as
            # `_delete_under_the_retention_gate`: it composes the sidecar file lock with
            # a dedicated gate rather than `_run_lock`, so a purge does not stall the
            # status read either.
            #
            # Nothing inside the block re-enters this lock. `_authorize_upload` reaches
            # `is_app_enabled`, the gateway's consent check (on the gateway's loop, which
            # takes no lock of ours), an STS call, `_refuse_upload`, and -- for a
            # scheduled caller -- the unattended grant readers and
            # `scheduled_sessions_blocked_reason`. The last two READ this module's state
            # file, which is what the hold above orders them against, but they read it
            # without taking the lock, so naming them here costs no reentrancy. The list
            # is written out in full deliberately: a list that stops at STS reads as
            # though the withheld path has no permission left to lose, which is the
            # reasoning the hold above exists to refuse.
            #
            # The run record is written after the block. `_record_run` reaches the
            # same file lock through `_state_lock`, but only after this block has
            # released, and it holds no `_run_lock` while it waits for it -- so it
            # cannot deadlock against this block and it cannot drag the status read in
            # with it. Both halves of that are load-bearing: omitting `_run_lock` HERE
            # is not enough on its own, because the stall arrives through the contending
            # writer rather than through this block. See the lock-order note above
            # `_state_lock`. The
            # retention sweep takes the same FILE lock under `_RETENTION_GATE`, but it
            # runs after this block has released, not inside it.
            #
            # The cost, on the permitted path, is that a same-account revocation and the
            # nightly loop wait for the in-flight upload, bounded by
            # `_PUSH_TIMEOUT_SECS`. A revocation that appears slow is the price of one
            # that cannot be overtaken, and the exposure it prevents has no recovery.
            # What does NOT wait is every status read: `last_runs` and
            # `uploaded_objects` take only `_run_lock`, which neither this block nor a
            # writer parked on the file lock holds.
            # Stated in the positive and checked in the negative, so a caller nobody
            # anticipated holds the lock rather than skipping it -- the direction to be
            # wrong in, since what the lock orders is unrecoverable once missed.
            withheld_and_attended = not layer_b and caller == CALLER_OWNER
            with contextlib.nullcontext() if withheld_and_attended else _upload_lock():
                # The live checks: the connection still points at this account, the app
                # is still enabled, and consent still stands. Immediately before the
                # upload, and under the lock when one is held, so none of them can go
                # stale between here and the upload.
                _authorize_upload(
                    account, profile, region, caller=caller, payload_kind=KIND_SESSIONS
                )
                # Only the withdrawn direction refuses. A grant landing mid-build leaves
                # an archive without Layer B, which is the withholding default and needs
                # no refusal -- the next run picks the grant up.
                #
                # Through `_refuse_upload` rather than a bare raise, so the refusal lands
                # in the SEL beside every other refused upload. A withdrawn permission is
                # exactly the denial an incident review looks for, and one refusal path
                # that leaves no record would make the audited ones look complete. It
                # takes no state lock itself, so it is safe to reach from in here.
                if layer_b and not sessions_layer_b_enabled(account):
                    _refuse_upload(
                        account,
                        "the Layer B permission was withdrawn while this archive was being"
                        " built, so it was not uploaded; start the backup again to store"
                        " the transcript half",
                        caller=caller,
                    )
                # The SCOPE is rechecked on the same footing, because the grant staying on
                # does not mean it still covers this payload. A disable followed by an
                # enable that names no scope leaves the permission ON with the marker gone,
                # so the check above passes while the conversations already written into
                # this tar sit outside what the grant now covers -- and the object cannot be
                # recalled once it is PUT. Same asymmetry as above: only the withdrawn
                # direction refuses, since a scope granted mid-build leaves an archive
                # without the
                # conversations, which is the withholding default and needs no refusal.
                if layer_b_conversations and not layer_b_grant_covers_conversations(account):
                    _refuse_upload(
                        account,
                        "the Layer B conversation scope was withdrawn while this archive"
                        " was being built, so it was not uploaded; start the backup again"
                        " to store the transcript half",
                        caller=caller,
                    )
                version = storage.put_file(
                    profile,
                    region,
                    bucket,
                    "backup",
                    key,
                    str(archive),
                    account=account,
                    staging=staged,
                    timeout=_PUSH_TIMEOUT_SECS,
                    body_fd=archive_fd,
                )
            record = _record_run(
                account,
                KIND_SESSIONS,
                key,
                os.fstat(archive_fd).st_size,
                _body_fingerprint(fd=archive_fd),
                version,
                tree=tree,
                layer_b=(carried.cli_files > 0 or carried.conversation_members > 0),
                conversations_skipped=carried.conversations_skipped,
                layer_b_scope=layer_b_scope,
                left_out=carried.left_out,
                pictures_held=pictures_held,
                # Records that THIS archive carries a `conversations/` root, so a later run
                # that carries none knows an older archive is the only copy. Keyed on
                # MEMBERS rather than rows, because a present-but-empty allowlisted table is
                # still carried and a restore still needs it.
                conversations_retained=carried.conversation_members > 0,
            )
            note_pictures_wait(held=pictures_held, missed=pictures_missed)
            # After the archive and after the ledger write, and with its own
            # authorization: a caption must never delay or endanger the payload.
            _publish_label(account, profile, region, bucket, identity, caller=caller)
            # LAST, and after a push that succeeded. This is the only step here that
            # deletes, so it runs once everything proving this run worked is already
            # done -- and it cannot fail the run. See _prune_remote_archives.
            #
            # SKIPPED whenever the conversation export reported ANY reason. Deliberately a
            # predicate on the field, not membership in a list of reasons: every reason the
            # gateway emits belongs in that list, so the list was only a slower way of
            # writing "any reason at all" -- and a sixth reason added later by someone who
            # never read this comment cannot be forgotten from a predicate, while it can
            # absolutely be forgotten from a frozenset. The two lists would have had to be
            # kept in sync forever, with a silent data-loss bug as the cost of drift.
            #
            # This includes a relocation. The relocation flag is read from THIS PROCESS's
            # environment, so a daemon-launched run and a shell-launched run can disagree
            # about it with the operator relocating nothing -- which means an earlier archive
            # really may hold conversations this one does not.
            #
            # Retention protects only the key this run just
            # uploaded, so at `keep=1` retiring the previous archive would erase the one
            # copy that still held the conversations, and `delete_object_versions` erases
            # versions outright -- there is no recovery for the retired object, while the
            # gap here recovers on the next successful run. Keeping one archive too many
            # costs storage; retiring the last complete one costs the data. The archives
            # accumulate past the keep count only while the condition persists, and
            # `conversations_skipped` in the record is what tells the operator why.
            #
            # It does NOT over-suppress, but the line is not where it first looks. What may
            # stay reasonless is a run that READ everything the host holds, or one where the
            # operator withheld the permission -- a consented withdrawal, and the default,
            # so an ordinary install prunes exactly as it did before this feature existed.
            # An ABSENT store does not qualify: the question is whether an earlier archive
            # holds rows this one does not, and a store missing at nightly-run time may have
            # been present when that archive was written. The accepted cost is narrow
            # because the permission is owner-gated and defaults off -- only a host that
            # opted INTO conversation backup and has no store to back up stops pruning, and
            # that combination is a misconfiguration the record now names rather than a
            # working state.
            #
            # THE DECLINE IS AUDITED. Suppressing the sweep suppresses the DELETION, never
            # the record of the decision: `_audit_retention` is only reachable from inside
            # `_prune_remote_archives`, so an early return here would have filed no SEL
            # event at all, on the one path in the app that erases object versions for good
            # -- exactly the invisibility that function exists to prevent, and its contract
            # says every terminal outcome files one "including the ones that deleted
            # nothing". A decline is a terminal outcome. It is filed as `failed` with the
            # reason as `error`, matching the sweep's own refusal-to-act on a listing that
            # does not show the archive just uploaded: nothing was deleted and the operator
            # needs to know why, which is not the same as a withdrawn consent (`denied`
            # belongs to the gate). This is also what keeps the accumulation VISIBLE: while
            # the condition persists the archives pile up past the keep count, and one event
            # per run naming the reason is how an auditor sees that rather than inferring it
            # from a sweep that silently never ran.
            # TWO independent conditions, not one replacing the other. The first is this
            # run's own export coming up short, which is the `skipped` reason above. The
            # second is this run carrying no conversations at all while an older RETAINED
            # archive carries them -- which the grant's own scope can produce with nothing
            # wrong: an in-scope run uploads conversations, the scope is then narrowed, and
            # the next run's archive omits them while the sweep would retire the one that
            # holds them. That path sets no skip reason, because a scope the operator
            # narrowed is a policy decline rather than a failed read, so the first condition
            # cannot see it.
            #
            # Expressed as a predicate over one persisted boolean rather than a set of
            # qualifying cases -- same reason the `skipped` suppression is a predicate: a
            # second list to keep in sync is a place to forget one, and the cost of
            # forgetting here is a permanent delete.
            #
            # Files the gateway's walk LEFT OUT are deliberately not a third condition.
            # Some are left out of every run (a file that is neither text nor an image,
            # or a chat picture the owner never approves), so a decline on them would
            # stop retention for good. The sweep itself keeps the newest archive that
            # left nothing out instead, one past the count
            # (`retention._newest_complete_archive`).
            decline = carried.conversations_skipped
            if not decline and carried.conversation_members == 0:
                if a_retained_archive_carries_conversations(account):
                    decline = "conversations_retained_in_an_older_archive"
            if decline:
                logger.warning(
                    "aws-control: skipping the sessions retention sweep for %s (%s), so an "
                    "older archive that may hold conversations this one does not is kept",
                    account,
                    decline,
                )
                reason = f"retention declined: {decline}"
                declined: dict[str, Any] = {
                    "kind": KIND_SESSIONS,
                    # "off" is reserved for "no count configured". The count may well be
                    # set here; this run simply did not act on it, which `result` and
                    # `error` say. Naming a number would claim a sweep that never ran.
                    "keep": "declined",
                    "live": 0,
                    "retired": 0,
                    "versions": 0,
                    "unclaimed": 0,
                    "unclaimedBytes": 0,
                    "unrecorded": 0,
                    "unrecordedBytes": 0,
                    "skipped": "",
                    "kept": "",
                }
                _audit_retention(
                    account,
                    declined,
                    caller=caller,
                    result="failed",
                    error=reason,
                )
                # Published as well as audited, for the reason every ending inside the
                # sweep is: without it the sessions row keeps serving whatever the last
                # sweep that RAN said, so a decline repeated every night would read as
                # the success before it. The reason rides in `skipped` here only; the
                # audit event carries it as `error`, as it always has.
                _record_last_sweep(
                    account, KIND_SESSIONS, {**declined, "skipped": reason}, "failed"
                )
            else:
                _prune_remote_archives(
                    account,
                    profile,
                    region,
                    bucket,
                    KIND_SESSIONS,
                    identity["id"],
                    key,
                    caller=caller,
                    # Only when THIS run carried no conversations. A run that carried them
                    # set the fact itself, so re-checking would refuse its own sweep.
                    recheck_conversations_retained=carried.conversation_members == 0,
                )
            return record
        finally:
            os.close(archive_fd)


#: The two Job SDK kinds this app registers. Same strings as ``KIND_*`` so a run
#: record read by a human names the backup the owner asked for.
JOB_KINDS = (KIND_SNAPSHOT, KIND_SESSIONS)


def _nightly_subject(kind: str) -> str:
    """The SEL subject for one scheduled backup kind. One spelling, so a run's
    records all file under the same subject for the kind."""
    return f"backup/{KIND_SUBPATHS[kind]}"


def _nightly_audit(operation: str, resources: str, outcome: str, *, error: str = "") -> None:
    """SEL record for an UNATTENDED backup step.

    The HTTP handlers get their audit from the dashboard layer; a scheduled run
    has no request, so without this the one S3 mutation this app makes with nobody
    present would leave no trail of having run, succeeded, found nothing to do, or
    failed. Best-effort by the same rule the handlers use: an audit failure must
    never abort the backup.
    """
    try:
        sel().log_api_access(
            caller="aws-control-nightly",
            operation=f"aws_control.{operation}",
            outcome=outcome,
            source=APP_NAME,
            resources=resources[:200],
            error=error[:200],
        )
    except Exception:
        logger.debug("aws-control nightly SEL audit failed", exc_info=True)


def make_job_runner(sdk: Any, kind: str) -> Any:
    """Build the Job SDK runner for ``kind``. Registered once, at app startup.

    A PLAIN ``def``, and it must stay one. ``JobSDK._execute`` calls the runner
    and DISCARDS its return value, so an ``async def`` here would hand back a
    coroutine nobody awaits: the body would never execute, nothing would raise,
    and the record would settle on ``done`` reporting a backup that never
    happened. ``register()`` validates the kind and not the callable, so this
    property is the app's to keep.

    That constraint is what shapes the resolution below. The SDK gives a runner
    its handle and nothing else, so the run's target is read back out of its own
    record, where ``start`` put it:

    * The ACCOUNT comes from ``dedupe_key``. It is the right carrier on its own
      merits, because the account is exactly this run's concurrency identity --
      two snapshot backups of one account must not both do the paid upload, and
      the SDK's index is ``(kind, dedupe_key)`` so snapshot and sessions for the
      same account still run independently. It is also the only field a runner
      can read without a private attribute (``get`` is public; the key is
      withheld from the HTTP view and never logged by the SDK).
    * The CALLER role comes from ``handle.params`` under ``JOB_PARAM_CALLER``.
      This is what lets ONE runner serve both the owner click and the nightly
      loop: the loop states ``CALLER_SCHEDULED`` when it starts the run, and this
      reads it back so the run applies the scheduled-only gates. An absent or
      unrecognised value is the owner path, the safe default. Because both
      callers share one ``(kind, dedupe_key)``, an owner's "Back up now" during a
      nightly ADOPTS the in-flight scheduled run -- the SDK returns the first
      caller's run and params do not merge, so the adopted run keeps
      ``CALLER_SCHEDULED`` and still runs the scheduled-only gates. The rule that
      keeps this honest for the owner is in the failure handler below: a
      scheduled-only precondition the owner controls (``ScheduledUploadWithheld``:
      the unattended grant is withdrawn, or scheduled transcripts are blocked here)
      is audited ``withheld`` and NOT fed into the nightly backoff, so an owner
      whose adopting click surfaces one of those gates never sees the schedule's
      backoff grow for a run they asked for.
    * profile/region/bucket are RE-RESOLVED here rather than carried, which is
      the rule this app already documents for the nightly loop: the drive is
      tag-discovered per run rather than trusted from memory. The one exception
      is the SCHEDULED path's profile/region: ``resolve_account_profile_cached``
      serves only from the warm snapshot and returns ``None`` once it is past
      ``accounts._PROBE_TTL_SECS``, and ``start_async`` is fire-and-forget, so
      this runner resolves LATER than the loop's live probe -- a gap longer than
      the TTL would audit a just-verified nightly as failed. The loop names the
      ``(profile, region)`` it freshly probed under ``JOB_PARAM_PROFILE`` /
      ``JOB_PARAM_REGION``, and a scheduled run falls back to it when the cache
      has expired. Wrong-account risk stays closed: the live
      ``sts:GetCallerIdentity`` below re-verifies the account before any byte
      leaves. The bucket is still always re-discovered.

    Every resolution step is therefore sync. ``accounts.resolve_account_profile``
    is a coroutine and is NOT reachable from a worker thread -- ``asyncio.run``
    would build a second event loop, which is the failure this package already
    carries a ``LoopBoundLock`` to avoid -- so this uses the sync cached resolver
    and lets the sync :func:`_authorize_upload` gate inside each runner make the
    paid-service decision, which it asks the gateway for on the gateway's own
    loop (``_host.authorize_from_thread``). That gate is the real one: it re-checks the LIVE account against
    the target, that the app is still enabled, that S3 consent still holds for
    this profile+region, and that the recorded grant names THIS account, all
    immediately before ``put_file``. So a run started through the generic
    ``_jobs`` surface, which does not pass this app's HTTP pre-flight, is
    authorized by the same gate as one started through it.

    Refusals raise. ``_execute`` records the exception's text as the run's
    ``error`` and the status as ``failed``, which is the honest terminal state
    for a request that named no reachable target. The messages deliberately do
    NOT quote the dedupe key: it is caller-supplied, and the SDK withholds it
    from both the log and the HTTP view for that reason.
    """
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown backup job kind: {kind!r}")

    from ._host import waits_for_approval

    def _run(handle: Any) -> None:
        from ._host import consent_scope

        # The consent tickets this run's gates obtain serve this run alone: the Job
        # SDK runs it on a thread of its own, and they go when it ends.
        with consent_scope():
            _run_in_scope(handle)

    def _run_in_scope(handle: Any) -> None:
        run = sdk.get(handle.run_id)
        account = run.dedupe_key if run is not None else ""
        # The caller role rides in `params` under JOB_PARAM_CALLER; the account
        # already rides in `dedupe_key`. This is the one extra fact a start has to
        # carry so a single registered runner serves BOTH the owner click and the
        # nightly loop: the loop states CALLER_SCHEDULED, and reading it back here
        # is what makes `_authorize_upload` and `work` apply the unattended grant
        # and sessions-redaction re-reads a scheduled payload must honour. Absent,
        # empty or unrecognised means the owner path -- the safe default, since
        # only the scheduled loop sets it and the owner path is the fuller one at
        # the drive gate.
        params = handle.params if hasattr(handle, "params") else {}
        caller = (
            CALLER_SCHEDULED if params.get(JOB_PARAM_CALLER) == CALLER_SCHEDULED else CALLER_OWNER
        )
        # An empty key reaches here from `POST /_jobs/{kind}/start` with no body:
        # the generic surface defaults `dedupe_key` to "". There is no account to
        # act on, and picking one would be acting on an account nobody named.
        if not account:
            raise RuntimeError("this backup run names no account; nothing was sent to AWS")
        if not (account.isascii() and account.isdigit() and len(account) == 12):
            raise RuntimeError(
                "this backup run does not name an account id; nothing was sent to AWS"
            )
        # The run slot's identity, read BEFORE the attempt and only for a scheduled
        # run: `record_nightly_failure` refuses to write when the slot has moved
        # since, so the witness has to be the slot as it stood before this attempt
        # could change it. An owner run never records a backoff (someone is present
        # and sees the failure), so it needs no witness.
        scheduled = caller == CALLER_SCHEDULED
        run_witness = nightly_run_witness(account, kind) if scheduled else None
        try:
            resolved = accounts_mod.resolve_account_profile_cached(account)
            if resolved is None and scheduled:
                # The cache serves only from the warm snapshot and returns None once
                # it is past `accounts._PROBE_TTL_SECS`. `start_async` is
                # fire-and-forget, so this runner thread resolves LATER than the
                # nightly loop's live `probe_identity` check; a gap longer than the
                # TTL would audit a just-verified nightly as failed. The loop names
                # the `(profile, region)` it freshly probed in `params`, so fall back
                # to it rather than re-failing. No wrong-account risk: the live
                # `sts:GetCallerIdentity` in `_authorize_upload` below still verifies
                # the account before anything leaves. The owner path keeps the
                # cache-only resolve: its route pre-flight has just warmed the snapshot.
                verified_profile = params.get(JOB_PARAM_PROFILE) or ""
                verified_region = params.get(JOB_PARAM_REGION) or ""
                if verified_profile and verified_region:
                    resolved = (verified_profile, verified_region)
            if resolved is None:
                raise RuntimeError(
                    "no working connection for this account — reconnect it, "
                    "then run the backup again"
                )
            profile, region = resolved
            # Authorize BEFORE discovery, not just before the upload. `find_drive`
            # reaches AWS to resolve the bucket by tags, so with consent withdrawn or
            # the app disabled the old order sent tagging-API requests on the owner's
            # credentials before any gate had run -- unauthorized calls made in the
            # course of refusing the work. The gate needs no bucket, so nothing forces
            # it to wait for discovery.
            #
            # This does NOT replace the pre-upload re-check inside `work`: an archive
            # build takes minutes, and consent can be withdrawn during it. This one
            # decides whether we may touch AWS at all; that one decides whether the
            # bytes may leave. Both are needed, and both audit through the same helper.
            _authorize_upload(account, profile, region, caller=caller, payload_kind=kind)
            bucket = storage.find_drive(profile, region, account=account)
            if not bucket:
                # The scheduled loop checks the drive BEFORE claiming a run, so a
                # scheduled run never reaches here with no drive; this guards the
                # generic `_jobs` entry point, where it is an honest failure for a
                # request that named a target with nowhere to push.
                raise RuntimeError(f"{storage.no_drive_message(region)}; nothing was sent to AWS")
            # A scheduled run spends the owner's money with nobody present, so it
            # records that another install already backs up to this drive -- evidence
            # a later panel view cannot reconstruct, since the console's `others`
            # count is LIVE. A NOTICE, not a gate: the keys carry an install id, so
            # two installs write to two prefixes and refusing would silently stop
            # backing one machine up. ONE list call, against the snapshot prefix only
            # (so the snapshot kind carries it, not sessions): a both-due wake must
            # not pay a second LIST, and a sessions-only wake must not pay a
            # snapshot-prefix LIST for a question about a run that is not happening.
            # Never raises -- a listing failure is one less log line, not a missed
            # nightly.
            if scheduled and kind == KIND_SNAPSHOT:
                try:
                    others = other_install_ids(profile, region, bucket, account=account)
                except Exception:
                    others = []
                    logger.debug("aws-control nightly: shared-drive check failed", exc_info=True)
                if others:
                    logger.warning(
                        "aws-control nightly: %d other install(s) also back up to this "
                        "drive (%s); each writes under its own prefix, so this run proceeds",
                        len(others),
                        ", ".join(others[:5]),
                    )
                    _nightly_audit("backup_shared_drive", f"installs={len(others)}", "invoked")
            # Resolved by NAME at call time, not captured at registration: the module
            # attribute stays the single definition of what a snapshot backup is.
            work = run_snapshot_backup if kind == KIND_SNAPSHOT else run_sessions_backup
            # Both callers reach this one runner now: an owner click through the app's
            # route or the `_jobs` surface, and the nightly loop, which claims its run
            # through `start_async` and names CALLER_SCHEDULED in `params` so this run
            # applies the unattended gates rather than attributing a 03:00 push to a
            # human who is not present.
            #
            # A scheduled run has no HTTP handler to add the audit the dashboard layer
            # puts on every owner-driven mutation, so it emits the same invoked /
            # (succeeded|unchanged) / failed trail here. The split matters: a run that
            # found the tree unchanged sent nothing, so recording it as a push would
            # file a SEL entry against a key no bytes reached tonight -- which the SDK's
            # own `done` record cannot tell apart from an ordinary upload.
            if scheduled:
                _nightly_audit("backup_nightly", _nightly_subject(kind), "invoked")
            record = work(account, profile, region, bucket, caller=caller)
            if scheduled:
                if isinstance(record, dict) and record.get("uploaded") is False:
                    _nightly_audit("backup_nightly", str(record.get("key", "")), "unchanged")
                else:
                    key = str(record.get("key", "")) if isinstance(record, dict) else ""
                    _nightly_audit("backup_nightly", key, "succeeded")
        except Exception as exc:
            # A SCHEDULED failure feeds the loop's backoff so a deterministic fault
            # is not re-attempted every wake (`due_for_nightly` reads this record,
            # not the SDK run), then re-raises so `_execute` still records the run
            # `failed`. The loop only claims a scheduled run once a drive exists, so
            # "no drive yet" never reaches here as a scheduled fault. A TEARDOWN is
            # not a fault: app disable / gateway stop surface as the stop-event
            # refusal `_authorize_upload` raises once `_STOP` is set, and counting
            # that would let a restart push the next night out, so it is recorded
            # nowhere. A scheduled-only precondition the owner controls -- the
            # unattended grant withdrawn, or scheduled transcripts blocked here
            # (`ScheduledUploadWithheld`) -- is likewise not a fault: it is the owner's
            # own setting declining the upload, so it is audited `withheld` and NOT
            # recorded into the backoff. This is the rule an ADOPTED run keeps: because
            # both callers share one `(kind, dedupe_key)`, an owner's "Back up now"
            # during a nightly adopts the in-flight scheduled run (the SDK keeps the
            # first caller's `CALLER_SCHEDULED` params; they do not merge), so without
            # this branch an owner surfacing one of these gates would see a failure they
            # did not cause and watch the backoff grow. An owner run just re-raises --
            # its failure is the owner's to see, not the schedule's.
            if scheduled and isinstance(exc, ScheduledUploadWithheld):
                # Owner-controlled withdrawal, not a fault: audited as withheld and
                # NOT recorded, so a withdrawn grant cannot push the next night out.
                _nightly_audit("backup_nightly", _nightly_subject(kind), "withheld")
            elif scheduled and not _STOP.is_set():
                _nightly_audit("backup_nightly", _nightly_subject(kind), "failed", error=str(exc))
                record_nightly_failure(
                    account,
                    kind,
                    str(exc),
                    run_witness=run_witness,
                    approval=waits_for_approval(exc),
                )
            elif scheduled:
                # Teardown, not a fault: audited as such and NOT recorded, so a clean
                # shutdown cannot push the next night out.
                _nightly_audit("backup_nightly", _nightly_subject(kind), "cancelled")
            raise

    return _run


# ---------------------------------------------------------------------------
# Composition: one import path and one patch surface over the owners
# ---------------------------------------------------------------------------
# The engine is split by responsibility across ``backup_parts``, and this module is
# its only import path. Callers and tests reach every name as ``backup.X`` -- private
# helpers included, because tests read and patch them -- so two properties hold.
#
# 1. A read answers with the object the owner holds. A name this module does not use
#    itself is NOT bound here: ``__getattr__`` reads it from its owner on each
#    access, through ``sys.modules``, which is the one-storage rule
#    ``test_mirrored_owner_storage.py`` enforces on every module of this shape. The
#    names this module's own functions use are bound here by ordinary imports, the
#    same way each part binds what it imports from a lower part.
# 2. A write reaches every binding of the name. A part resolves a name through its
#    own globals, and so does every part that imported it, so a patch that landed
#    only on this module would leave the code under test running the unpatched
#    object -- the test would pass while testing nothing. ``_Facade`` therefore writes
#    the value into every module that holds the name, which keeps the engine one
#    namespace for writes: shadowing a builtin reaches every part as well. Patch the
#    facade, never a part directly: a write into one part reaches no other holder.
#
# One consequence of (1) is visible to a patch harness. ``mock.patch`` undoes a name
# this module does not bind by deleting it and then writing the original back -- and
# under ``create=True`` it only deletes -- and the delete reaches every holder. So a
# patch of such a name never passes ``create=True`` (the composition-contract test fails
# on any test module that patches a forwarded name with ``create=True``, apart from its
# one allowlisted premise case), and a thread started inside it is joined before the
# patch ends.
#
# The machinery below holds dotted module NAMES, never module objects, and reads
# ``sys``, ``importlib`` and ``builtins`` through private aliases a patch of
# ``backup.sys`` cannot redirect. The composition-contract test pins that every
# module holding a name holds the SAME object, so a name and the symbol it denotes
# cannot come apart.

#: The owners, lowest layer first. A part imports only parts earlier in this order,
#: so for a name the package defines, the first part holding it is its definer; a
#: name a part imports from outside the package resolves from its first importer,
#: which holds the same object as every other holder.
_PART_MODULES: tuple[str, ...] = tuple(
    f"{__name__.rpartition('.')[0]}.backup_parts.{leaf}"
    for leaf in (
        "egress_text",
        "state",
        "identity",
        "fingerprints",
        "traversal",
        "ledger",
        "layer_b",
        "nightly",
        "uploads",
        "catalog",
        "retention",
        "archive_inputs",
        "restore",
    )
)

#: Builtin names, which a module shadows by binding them in its own namespace.
_BUILTIN_NAMES = frozenset(name for name in vars(_builtins) if not name.startswith("__"))


def _part(module: str) -> _ModuleType:
    """Return one part, read from where modules are stored.

    :data:`sys.modules` answers first, so a purged or replaced part is seen at once.
    ``importlib.import_module`` answers only a miss: it is an attribute any test can
    patch, and resolving every read through it would reroute this whole surface to
    that patch while it is installed.
    """
    try:
        return _sys.modules[module]
    except KeyError:
        return _importlib.import_module(module)


def _holder_tables() -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """``(exported, also_held)``: the parts holding each name, lowest layer first.

    A name this module binds itself goes to the second table, and only the parts that
    hold the SAME object count as holders of it; every other name a part holds goes to
    the first.
    """
    own = globals()
    exported: dict[str, list[str]] = {}
    also_held: dict[str, list[str]] = {}
    for module in _PART_MODULES:
        for name, value in list(vars(_part(module)).items()):
            if name.startswith("__"):
                continue
            if name in own:
                if own[name] is value:
                    also_held.setdefault(name, []).append(module)
            else:
                exported.setdefault(name, []).append(module)
    return (
        {name: tuple(holders) for name, holders in exported.items()},
        {name: tuple(holders) for name, holders in also_held.items()},
    )


_holder_split = _holder_tables()

#: Name -> the parts that hold it, lowest layer first, for every name a part holds and
#: this module does not bind. A read resolves the first; a write reaches them all.
_EXPORTS: dict[str, tuple[str, ...]] = _holder_split[0]

#: Name -> the parts that hold a name this module ALSO binds for its own functions.
#: A read answers from the binding here; a write reaches this module and all of them.
_ALSO_HELD: dict[str, tuple[str, ...]] = _holder_split[1]

del _holder_split


def _holders(name: str) -> tuple[str, ...]:
    """The parts a write of ``name`` through this module has to reach."""
    held = _EXPORTS.get(name) or _ALSO_HELD.get(name)
    if held is not None:
        return held
    return _PART_MODULES if name in _BUILTIN_NAMES else ()


if _typing.TYPE_CHECKING:
    # The exported names, as the type checker sees them: every one of them resolves
    # from its owner at run time through ``__getattr__`` below, which a checker is not
    # shown, so a misspelled or mis-called ``backup.X`` stays a type error. The
    # composition-contract test pins this list equal to ``_EXPORTS``.
    from .backup_parts.archive_inputs import (  # noqa: F401
        _APPROVAL_TEXT,
        _CLI_ROOT,
        _CONVERSATIONS_ROOT,
        _COPY_CHUNK,
        _CREW_ROOT,
        _EXPORT_NAME_RE,
        _EXPORTS_DIR,
        _MAX_LEFT_OUT_NAME,
        _MAX_LEFT_OUT_NAMES,
        _MAX_NAME_BYTES,
        _MAX_REFUSAL_WORDS,
        _PICTURES_HELD,
        _PICTURES_MARK,
        _REASON_RE,
        _REDACTION_FAILED,
        _REFUSAL_TEXT,
        _SHA256_RE,
        NamedTuple,
        _copy_fd,
        _export_fields,
        _export_name,
        _is_persistent,
        _open_pinned_archive_fd,
        _refusal_code,
        _refusal_words,
        _refused,
        _SessionsCarried,
        _sha256_at,
        open_file_no_reparse,
        stat_owned_by_current_user,
    )
    from .backup_parts.catalog import (  # noqa: F401
        _MAX_LISTING_PAGES,
        MAX_OTHER_INSTALLS,
        _archive_row,
        _archive_sort_key,
        _checked,
        _install_folders,
        _section_files,
        list_remote_backups,
        read_remote_label,
    )
    from .backup_parts.egress_text import (  # noqa: F401
        LABEL_MAX_CHARS,
        LOG_WITHHELD_PLACEHOLDER,
        _redact_egress,
        _redact_log_text,
        sanitize_label,
    )
    from .backup_parts.fingerprints import (  # noqa: F401
        _SNAPSHOT_MANIFEST_NAME,
        _VOLATILE_MANIFEST_FIELDS,
        _archive_entries,
        _entries_of,
        _is_provable_version_id,
        _manifest_digest,
        _OffsetReader,
        _read_at,
        hashlib,
        io,
        stat,
        tarfile,
    )
    from .backup_parts.identity import (  # noqa: F401
        _INSTALL_ID_RE,
        _KIND_BY_SUBPATH,
        INSTALL_KEY,
        KEY_SEP,
        ORIGIN_LEGACY,
        ORIGIN_OTHER,
        ORIGIN_SELF,
        ORIGIN_UNVERIFIED,
        UnprovenArchive,
        _default_label,
        _fallback_identity,
        _fallback_lock,
        _key_basename,
        _key_segments,
        _stored_identity,
        classify_key,
        re,
        secrets,
        set_install_label,
        uuid,
    )
    from .backup_parts.layer_b import (  # noqa: F401
        SESSIONS_LAYER_B_KEY,
        SESSIONS_LAYER_B_SCOPE_KEY,
        SESSIONS_LAYER_B_SCOPE_WITH_CONVERSATIONS,
        _audit_layer_b_grant,
        set_sessions_layer_b,
    )
    from .backup_parts.ledger import (  # noqa: F401
        _UNCONDITIONAL_RUN_WRITE,
        _record_run_locked,
        _run_process,
        _run_sequence,
        _uploaded_objects_locked,
        last_runs,
        remembered_archives,
        retention_owned_keys,
        uploaded_keys,
        uploaded_left_out,
        uploaded_objects,
        uploaded_versions,
    )
    from .backup_parts.nightly import (  # noqa: F401
        _NIGHTLY_CONSENT_READERS,
        BLOCK_HOST_UNSUPPORTED,
        BLOCK_OTHER_ACCOUNT,
        FAILURE_ERROR_MAX_CHARS,
        NIGHTLY_RETRY_BACKOFF_SECS,
        NIGHTLY_WINDOW_SECS,
        PICTURES_NOT_APPROVED,
        SKIP_NO_KEY,
        SKIP_NOT_APPROVED,
        Callable,
        _a_day_since_last_run,
        _backoff_withholds,
        _granted,
        clear_nightly_skip,
        due_for_nightly,
        due_for_sessions_nightly,
        mark_nightly_skip_notified,
        nightly_enabled,
        nightly_enabled_any_account,
        nightly_failures,
        nightly_retry_delay_secs,
        nightly_sessions_enabled,
        nightly_skip,
        nightly_skip_to_tell,
        nightly_waits_for_approval,
        record_nightly_skip,
        scheduled_sessions_blocked_code,
        scheduled_sessions_blocked_reason,
        scheduled_snapshot_blocked_code,
        set_nightly,
        set_nightly_sessions,
    )
    from .backup_parts.restore import (  # noqa: F401
        STAGING_NAME_MAX_BYTES,
        _recover_recorded_version,
        _staging_name,
        is_link_or_junction,
        restore_download,
        tempfile,
    )
    from .backup_parts.retention import (  # noqa: F401
        _RETENTION_GATE,
        RETENTION_KEEP_MIN,
        RETENTION_KEEP_STATE_KEY,
        RETENTION_KEPT_COMPLETE,
        RETENTION_LAST_SWEEP_STATE_KEY,
        RETENTION_UNCLAIMED_STATE_KEY,
        RETENTION_UNRECORDED_STATE_KEY,
        _audit_unfiled_authorization,
        _authorization_ending,
        _clamp_retention_keep,
        _current_version_is_ours,
        _delete_under_the_retention_gate,
        _filed_by_the_gate,
        _newest_complete_archive,
        _newest_first,
        _prune_recorded_versions,
        _record_unclaimed,
        _record_unrecorded,
        _retention_keep_for_sweep,
        _RetentionAuthorizationWithdrawn,
        _RetentionCountWithdrawn,
        retention_keep,
        retention_last_sweep,
        retention_unclaimed,
        retention_unrecorded,
        set_retention_keep,
    )
    from .backup_parts.state import (  # noqa: F401
        _AUTHORIZE_TIMEOUT_SECS,
        _FACADE_MODULE,
        _RUN_CONVERSATIONS_RETAINED,
        _STATE_LOCK_TIMEOUT_SECS,
        MAX_RECORDED_VERSIONS,
        MAX_REMEMBERED_UPLOADS,
        NIGHTLY_FAILURE_STATE_KEY,
        NIGHTLY_PICTURES_STATE_KEY,
        NIGHTLY_SKIP_STATE_KEY,
        SESSIONS_CONVERSATIONS_RETAINED_KEY,
        STATE_DIR_LEAF,
        UPLOAD_LEFT_OUT_STATE_KEY,
        Optional,
        _account_state,
        _account_view,
        _account_view_checked,
        _clear_nightly_failure,
        _forget_unpersisted,
        _held_runs,
        _locked_state_update,
        _merge_pending,
        _merge_unpersisted,
        _merge_uploads,
        _put_left_out,
        _read_state_checked,
        _read_state_for_update,
        _record_left_out,
        _release_persisted_facts,
        _release_persisted_versions,
        _remember_unpersisted,
        _run_is_newer,
        _run_left_out,
        _run_lock,
        _set_conversations_retained,
        _state_key,
        _state_lock,
        _state_path,
        _StateUnreadable,
        _unpersisted_conversations_retained,
        _unpersisted_left_out,
        _unpersisted_lock,
        _unpersisted_runs,
        _unpersisted_uploads,
        _unpersisted_versions,
        app_data_dir,
        atomic_write,
        errno,
        file_lock,
        open_lock_file,
        read_state,
        threading,
        write_state,
    )
    from .backup_parts.traversal import (  # noqa: F401
        _O_DIRECTORY,
        _O_NOFOLLOW,
        kind_unavailable_reason,
    )
    from .backup_parts.uploads import (  # noqa: F401
        _TEARDOWN_REFUSAL,
        SEL_OP_BASELINE_PROBE,
        SEL_OP_RETENTION,
        SEL_OP_UPLOAD,
        AWSError,
        NoReturn,
        _authorize_recovery_read,
        clear_stop,
        signal_stop,
    )
else:

    def __getattr__(name: str) -> Any:
        """Read an exported name from the part that owns it (:pep:`562`)."""
        holders = _EXPORTS.get(name)
        if holders is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        return getattr(_part(holders[0]), name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_EXPORTS))


class _Facade(_ModuleType):
    """Write a name into every module that holds it.

    An exported name is written to its parts only, so this module never holds a copy
    that would shadow the owner and go stale on the owner's next write -- including a
    ``global`` rebind inside the owner. ``monkeypatch`` and ``mock.patch`` restore by
    writing the remembered value back through here, so a patch and its undo reach the
    same bindings.
    """

    def __setattr__(self, name: str, value: Any) -> None:
        for module in _holders(name):
            setattr(_part(module), name, value)
        if name not in _EXPORTS:
            super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        for module in _holders(name):
            part = _part(module)
            if name in vars(part):
                delattr(part, name)
        if name not in _EXPORTS:
            super().__delattr__(name)


# ``from ... import *`` consults this list and never reaches ``__getattr__``, so it
# is derived to carry the public names a star import of one flat module would: the
# names bound here plus the exported ones, minus the private names a star import
# never carries.
__all__ = sorted(name for name in set(globals()) | set(_EXPORTS) if not name.startswith("_"))

# Installed last, so the forwarding is live for every caller but never runs while this
# module is still binding its own names.
_sys.modules[__name__].__class__ = _Facade
