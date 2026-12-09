"""The one redaction sequence for text the backup engine publishes, renders or logs.

A label this install publishes to the drive, a label read back from another install,
a recorded nightly failure message the status route serves, and a conversation row
the sessions archive exports all pass through :func:`_redact_egress`. There is one
copy, because a second copy of the sequence is how one caller gains a redactor the
other never gets. A log line or audit field the retention sweep writes from an
exception passes through :func:`_redact_log_text`, the same sequence with a
placeholder in place of a raise.
"""

from __future__ import annotations

from typing import Any

#: Ceiling on a rendered label. A label written by ANOTHER install is
#: foreign-authored text arriving through the same door object names arrive
#: through, so it is bounded before it is rendered; the row it lands in is one
#: line of 12px caption.
LABEL_MAX_CHARS = 64


#: What a log line or audit field carries in place of text the scrub could not run
#: over. The gateway's own wording for the same state
#: (``kiro_crew.platform.context.LOG_WITHHELD_PLACEHOLDER``, pinned equal by a test):
#: it names the cause, because on a host where this fires the operator's real problem
#: is the redaction that could not be composed, not the missing line.
LOG_WITHHELD_PLACEHOLDER = "<withheld: redaction unavailable>"


def _redact_egress(text: str) -> str:
    """The gateway's outbound scrub, in one place, for everything the backup engine ships.

    Both callers need the same SEQUENCE and nothing else in common:
    :func:`sanitize_label` wraps it in a printable filter and a length bound, and
    :func:`_redacted_row` applies it per text column of the conversation export.
    Keeping the sequence here is the point -- :func:`sanitize_label`'s own note says a
    second copy of it is how one copy gains a redactor the other never gets, and an
    export that missed a redactor the labels have would ship the thing it was added
    for.

    ``scrub_outbound`` is the backend SDK's one outbound pass: credential shapes, the
    credential values inside URLs and the links a reader would be shown as blocked,
    through the gateway's ACTIVE policy, so an edition's extra patterns apply too. A
    conversation needs all of it, because a model was shown a key and was asked to
    POST somewhere. Only its ``text`` leaves. It raises when the policy cannot be
    composed, and that raise is left to the caller: :func:`_redacted_row` turns it
    into a refusal to ship the export, and :func:`sanitize_label` answers its
    fallback. Never catch it here and return the input.
    """
    from .._host import scrub_outbound

    return scrub_outbound(text).text


def _redact_log_text(text: str) -> str:
    """*text* scrubbed for a log line or an audit field, never raising, never raw.

    The retention sweep logs and audits ``str(exc)`` from inside handlers whose whole
    contract is that a backup already off the host is never turned into a failure, so
    this must not raise where :func:`_redact_egress` deliberately does. It is
    :func:`_redact_egress` itself, and any exception from it answers
    :data:`LOG_WITHHELD_PLACEHOLDER` instead of the text: the line and the audit row
    still record that something failed, and the text that could not be scrubbed is
    never written. Callers keep their own truncation, applied after this returns.
    """
    try:
        return _redact_egress(text)
    except Exception:  # noqa: BLE001 - any failure withholds the text, never passes it
        return LOG_WITHHELD_PLACEHOLDER


def sanitize_label(label: Any, *, fallback: str = "", limit: int = LABEL_MAX_CHARS) -> str:
    """A label safe to render, from a value that may not be ours.

    Applied to a label read from the BUCKET, where the writer is another install
    and the bytes are foreign-authored text. ``storage.list_section`` already runs
    object names through this same outbound scrub for exactly this reason -- a key
    authored outside this app can embed a credential or a beacon URL -- and a
    label arrives through the same door with the same problem, so it gets the same
    treatment rather than a weaker one because it is "just a name".

    Control characters go first: they are what turns one caption line into
    something that overwrites the row above it, and they survive the scrub
    untouched. Then the scrub, then the length bound.

    Applied to the LOCAL label too, on the way in. The owner types that one, so it
    is not hostile -- but it is the string this install publishes to a drive
    another install reads, and a value that would be scrubbed on arrival has no
    business being sent.

    ``limit`` exists because a second caller needs the same pipeline with a longer
    bound: a recorded failure message is a diagnostic, not a caption, and 64
    characters cuts it mid-sentence. Only the bound varies, so only the bound is a
    parameter -- a second copy of the filter-and-redact sequence is how one copy
    gains a redactor the other never gets.

    Never raises. A label the scrub cannot run over answers ``fallback``, like a
    label with nothing printable in it: its callers rely on that (a failure being
    recorded must not raise, a caption that cannot be read must not break the
    listing), and the text that could not be scrubbed is never returned.
    """
    if not isinstance(label, str):
        return fallback
    text = "".join(ch for ch in label if ch.isprintable()).strip()
    if not text:
        return fallback
    try:
        text = _redact_egress(text)
    except Exception:  # noqa: BLE001 - an unscrubbed label is never shown or published
        return fallback
    text = text.strip()
    if not text:
        return fallback
    return text[:limit]
