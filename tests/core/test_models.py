"""Tests for the dataclasses that IMAP sessions return."""

from datetime import UTC, datetime

import pytest

from mail_archive.core.models import (
    SPECIAL_USE,
    BodyPart,
    Envelope,
    FlagRow,
    FolderInfo,
    HeaderRow,
    RawMessage,
    normalize_flags,
)

WHEN = datetime(2026, 9, 24, 9, 30, tzinfo=UTC)


def test_normalize_flags_spells_system_flags_one_way() -> None:
    """System flags ignore case, ``\\Recent`` goes, and keywords stay as they are."""
    flags = ["\\SEEN", "\\answered", "\\Flagged", "\\Recent", "$Forwarded", "NonJunk"]
    assert normalize_flags(flags) == {"\\Seen", "\\Answered", "\\Flagged", "$Forwarded", "NonJunk"}
    assert normalize_flags([]) == frozenset()


def test_folder_attributes_ignore_case() -> None:
    """Attributes match without case, and SPECIAL-USE comes back in canonical spelling."""
    folder = FolderInfo("Sent Items", "/", frozenset({"\\HASNOCHILDREN", "\\sent"}))
    assert folder.has_attribute("\\HasNoChildren")
    assert not folder.has_attribute("\\Noselect")
    assert folder.special_use == "\\Sent"
    assert folder.selectable


def test_folder_special_use_prefers_the_first_in_order() -> None:
    """A folder with two SPECIAL-USE attributes reports the earlier one in SPECIAL_USE."""
    folder = FolderInfo("Mixed", "/", frozenset({"\\Trash", "\\All"}))
    assert folder.special_use == "\\All"
    assert SPECIAL_USE.index("\\All") < SPECIAL_USE.index("\\Trash")
    assert FolderInfo("Plain", None).special_use is None


@pytest.mark.parametrize("attribute", ["\\Noselect", "\\NoSelect", "\\NonExistent"])
def test_unselectable_folders(attribute: str) -> None:
    """``\\Noselect`` and ``\\NonExistent`` folders can't be opened, however they are spelled."""
    assert not FolderInfo("[Gmail]", "/", frozenset({attribute})).selectable


def test_body_part_lowercases_what_servers_spell_differently() -> None:
    """Types, parameter names and dispositions are lowercased; parameter values are not."""
    part = BodyPart(
        "TEXT/PLAIN",
        {"CHARSET": "UTF-8"},
        "ATTACHMENT",
        {"FileName": "Notes.TXT"},
    )
    assert (part.content_type, part.maintype, part.subtype) == ("text/plain", "text", "plain")
    assert part.params == {"charset": "UTF-8"}
    assert part.disposition == "attachment"
    assert part.disposition_params == {"filename": "Notes.TXT"}


def test_walk_goes_depth_first() -> None:
    """``walk`` yields a part before its children, in document order."""
    tree = BodyPart(
        "multipart/mixed",
        parts=[
            BodyPart(
                "multipart/alternative", parts=[BodyPart("text/plain"), BodyPart("text/html")]
            ),
            BodyPart("image/png"),
        ],
    )
    assert isinstance(tree.parts, tuple)
    assert [part.content_type for part in tree.walk()] == [
        "multipart/mixed",
        "multipart/alternative",
        "text/plain",
        "text/html",
        "image/png",
    ]


@pytest.mark.parametrize(
    ("part", "expected"),
    [
        (BodyPart("application/pdf", disposition="attachment"), True),
        (BodyPart("text/plain", disposition="attachment"), True),
        (
            BodyPart("image/png", disposition="inline", disposition_params={"filename": "a.png"}),
            False,
        ),
        (BodyPart("application/pdf", disposition_params={"filename": "a.pdf"}), True),
        (BodyPart("application/pdf", {"name": "a.pdf"}), True),
        (BodyPart("application/pdf", {"name*": "utf-8''%C3%A9.pdf"}), True),
        (BodyPart("application/pdf", disposition_params={"filename*0": "long"}), True),
        (BodyPart("message/rfc822"), True),
        (BodyPart("message/rfc822", disposition="inline"), False),
        (BodyPart("text/plain", {"charset": "utf-8"}), False),
        (BodyPart("text/calendar"), False),
        (BodyPart("multipart/mixed", disposition="attachment"), False),
    ],
)
def test_what_counts_as_an_attachment(part: BodyPart, expected: bool) -> None:
    """Attachments are parts marked so, or named or attached messages without a disposition."""
    assert part.is_attachment is expected


def test_has_attachment_looks_through_the_tree() -> None:
    """A message has an attachment if any part below the root is one."""
    pdf = BodyPart("application/pdf", disposition="attachment")
    nested = BodyPart("multipart/mixed", parts=[BodyPart("multipart/alternative", parts=[pdf])])
    assert nested.has_attachment
    assert not BodyPart("multipart/alternative", parts=[BodyPart("text/plain")]).has_attachment


def test_rows_need_dates_with_a_time_zone() -> None:
    """A naive INTERNALDATE or Date is ambiguous, so the rows refuse it."""
    naive = datetime(2026, 9, 24, 9, 30)
    with pytest.raises(ValueError, match="internal_date"):
        HeaderRow(1, frozenset(), naive, 10, Envelope(), BodyPart("text/plain"))
    with pytest.raises(ValueError, match="date"):
        Envelope(date=naive)


def test_rows_normalize_flags_and_labels() -> None:
    """Every row puts its flags in canonical form, and keeps labels as a frozenset."""
    row = HeaderRow(
        1,
        frozenset({"\\seen", "\\Recent"}),
        WHEN,
        10,
        Envelope(),
        BodyPart("text/plain"),
        gm_labels=frozenset({"\\Inbox"}),
    )
    assert row.flags == {"\\Seen"}
    flags = FlagRow(1, frozenset({"\\FLAGGED"}), 5, gm_labels={"Receipts"})
    assert flags.flags == {"\\Flagged"}
    assert flags.gm_labels == frozenset({"Receipts"})
    assert RawMessage(1, frozenset({"\\draft"}), 3, b"abc").flags == {"\\Draft"}


def test_raw_message_repr_leaves_out_the_bytes() -> None:
    """A message can be megabytes long, so its repr doesn't print it."""
    message = RawMessage(1, frozenset(), 3, b"secret body")
    assert "secret body" not in repr(message)
