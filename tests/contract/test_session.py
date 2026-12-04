"""The contract that every ImapSession implementation keeps.

These tests use only the ImapSession protocol and the ContractServer back door, so they run
unchanged against every server in ``servers.SERVERS``. Expectations that depend on what a
server supports, such as CONDSTORE or Gmail's extensions, follow its capabilities.
"""

import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import pytest

from mail_archive.core.identity import message_identity, normalize_message_id
from mail_archive.core.imap import ImapCommandError, ImapConnectionError, ImapSession
from mail_archive.core.models import Address, FolderInfo, IdentityRow
from mail_archive.core.vault import message_id_of, vault_identity
from tests.contract.servers import ContractServer
from tests.messages import INVOICE, MESSAGE_ID_CASES, NEWSLETTER, PLAIN, TWO_IDS, crlf, note

WHEN = datetime(2026, 9, 24, 9, 30, tzinfo=timezone(timedelta(hours=2)))


def append_notes(server: ContractServer, count: int, folder: str = "INBOX") -> list[int]:
    """Add numbered notes to a folder.

    Args:
        server: The server.
        count: How many.
        folder: The folder.

    Returns:
        Their UIDs, in the order they were added.
    """
    return [server.append(folder, note(n), internal_date=WHEN) for n in range(count)]


def inbox(session: ImapSession) -> FolderInfo:
    """Find INBOX in the folder list.

    Args:
        session: The session.

    Returns:
        INBOX's entry.
    """
    return next(folder for folder in session.list_folders() if folder.name == "INBOX")


def test_session_has_every_protocol_method(session: ImapSession) -> None:
    """The session implements the whole ImapSession protocol."""
    assert isinstance(session, ImapSession)


def test_capabilities_are_uppercase_names(session: ImapSession) -> None:
    """Capabilities are uppercase strings, and include an IMAP version."""
    capabilities = session.capabilities()
    assert {"IMAP4REV1", "IMAP4REV2"} & capabilities
    assert all(name == name.upper() for name in capabilities)


def test_list_has_inbox_and_the_special_use_folders(session: ImapSession) -> None:
    """LIST shows INBOX, and flags each standard folder with its SPECIAL-USE attribute."""
    folders = session.list_folders()
    assert "INBOX" in {folder.name for folder in folders}
    assert {"\\Drafts", "\\Junk", "\\Sent", "\\Trash"} <= {f.special_use for f in folders}
    assert all(folder.delimiter is None or len(folder.delimiter) == 1 for folder in folders)


def test_list_shows_nested_and_non_ascii_folders(
    server: ContractServer, session: ImapSession
) -> None:
    """Child folders use the delimiter, and names come back decoded from modified UTF-7."""
    delimiter = inbox(session).delimiter
    assert delimiter is not None
    child = f"Projects{delimiter}Réunions"
    server.create_folder("Projects")
    server.create_folder(child)
    folders = {folder.name: folder for folder in session.list_folders()}
    assert "Projects" in folders
    assert folders[child].delimiter == delimiter
    assert folders[child].selectable
    assert session.status(child).messages == 0


def test_status_counts_without_opening_the_folder(
    server: ContractServer, session: ImapSession
) -> None:
    """STATUS reports the counters, and leaves no folder open."""
    uids = append_notes(server, 2)
    status = session.status("INBOX")
    assert status.messages == 2
    assert status.uidnext > max(uids)
    assert status.uidvalidity > 0
    if "CONDSTORE" in session.capabilities():
        assert status.highest_modseq is not None
        assert status.highest_modseq > 0
    else:
        assert status.highest_modseq is None
    with pytest.raises(ImapCommandError):
        session.search_all_uids()


def test_inbox_ignores_case(server: ContractServer, session: ImapSession) -> None:
    """INBOX can be named in any case."""
    append_notes(server, 1)
    assert session.status("inbox") == session.status("INBOX")
    assert session.examine("Inbox").exists == 1


def test_status_of_a_missing_folder_is_refused(session: ImapSession) -> None:
    """STATUS of a folder that doesn't exist raises ImapCommandError."""
    with pytest.raises(ImapCommandError):
        session.status("No such folder")


def test_examine_opens_the_folder_read_only(server: ContractServer, session: ImapSession) -> None:
    """EXAMINE reports the same counters as STATUS, and the folder is read-only."""
    append_notes(server, 2)
    status = session.status("INBOX")
    info = session.examine("INBOX")
    assert info.read_only
    assert info.exists == 2
    assert info.uidvalidity == status.uidvalidity
    assert info.uidnext == status.uidnext
    assert info.highest_modseq == status.highest_modseq


def test_a_failed_examine_leaves_no_folder_open(session: ImapSession) -> None:
    """As in IMAP, a failed EXAMINE closes the folder that was open."""
    session.examine("INBOX")
    with pytest.raises(ImapCommandError):
        session.examine("No such folder")
    with pytest.raises(ImapCommandError):
        session.search_all_uids()


def test_search_and_fetch_need_an_open_folder(session: ImapSession) -> None:
    """Every call that works on the open folder is refused when none is open."""
    calls: list[Callable[[], object]] = [
        session.search_all_uids,
        lambda: session.search_uids([1]),
        lambda: session.fetch_headers([1]),
        lambda: session.fetch_identities([1]),
        lambda: session.fetch_flags([1]),
        lambda: session.fetch_messages([1]),
    ]
    if "CONDSTORE" in session.capabilities():
        calls.append(lambda: session.fetch_changed_since(0))
    for call in calls:
        with pytest.raises(ImapCommandError):
            call()


def test_search_lists_every_uid_ascending(server: ContractServer, session: ImapSession) -> None:
    """UID SEARCH ALL returns every UID in the open folder, ascending."""
    uids = append_notes(server, 3)
    session.examine("INBOX")
    assert session.search_all_uids() == sorted(uids)


def test_search_uids_lists_those_the_folder_holds(
    server: ContractServer, session: ImapSession
) -> None:
    """UID SEARCH UID tells which of some UIDs are in the open folder, ascending."""
    first, second, third = append_notes(server, 3)
    server.expunge("INBOX", second)
    session.examine("INBOX")
    asked = [third, second, first, third, third + 100]
    assert session.search_uids(asked) == [first, third]


def test_fetch_headers_reads_flags_date_and_size(
    server: ContractServer, session: ImapSession
) -> None:
    """A header row has the flags, INTERNALDATE and RFC822.SIZE the message was stored with."""
    uid = server.append("INBOX", PLAIN, flags={"\\Seen", "\\Flagged"}, internal_date=WHEN)
    session.examine("INBOX")
    (row,) = session.fetch_headers([uid])
    assert row.uid == uid
    assert row.flags == {"\\Seen", "\\Flagged"}
    assert row.internal_date == WHEN
    assert row.internal_date.utcoffset() is not None
    assert row.size == len(PLAIN)


def test_fetch_headers_decodes_the_envelope(server: ContractServer, session: ImapSession) -> None:
    """Subjects and names are unfolded and decoded from RFC 2047; addresses are split out."""
    uid = server.append("INBOX", NEWSLETTER, internal_date=WHEN)
    session.examine("INBOX")
    (row,) = session.fetch_headers([uid])
    envelope = row.envelope
    assert envelope.subject == "Café menu for October"
    assert envelope.date == datetime(2026, 9, 24, 11, 12, tzinfo=timezone(timedelta(hours=2)))
    assert envelope.from_ == (Address("Boulangerie Léa", "news@lea.example.net"),)
    assert envelope.sender == envelope.from_
    assert envelope.reply_to == (Address(None, "replies@lea.example.net"),)
    assert envelope.to == (
        Address("Tobias Klein", "tobias@example.org"),
        Address("Moreau, Ines", "ines@example.com"),
    )
    assert envelope.cc == (Address("Renée Faure", "renee@example.net"),)
    assert envelope.bcc == ()
    assert envelope.message_id == "<menu-october@lea.example.net>"
    assert envelope.in_reply_to == "<menu-september@lea.example.net>"


def test_envelope_fills_sender_and_reply_to_from_from(
    server: ContractServer, session: ImapSession
) -> None:
    """Without Sender and Reply-To headers, both repeat From, as RFC 3501 requires."""
    uid = server.append("INBOX", PLAIN, internal_date=WHEN)
    session.examine("INBOX")
    (row,) = session.fetch_headers([uid])
    assert row.envelope.from_ == (Address("Ines Moreau", "ines@example.com"),)
    assert row.envelope.sender == row.envelope.from_
    assert row.envelope.reply_to == row.envelope.from_
    assert row.envelope.in_reply_to is None


def test_fetch_headers_reads_the_extra_header_fields(
    server: ContractServer, session: ImapSession
) -> None:
    """References, List-Unsubscribe, Precedence and Auto-Submitted come back unfolded."""
    newsletter = server.append("INBOX", NEWSLETTER, internal_date=WHEN)
    plain = server.append("INBOX", PLAIN, internal_date=WHEN)
    session.examine("INBOX")
    rows = {row.uid: row for row in session.fetch_headers([newsletter, plain])}
    assert rows[newsletter].references == (
        "<menu-august@lea.example.net> <menu-september@lea.example.net>"
    )
    assert rows[newsletter].list_unsubscribe == (
        "<mailto:leave@lea.example.net>, <https://lea.example.net/leave>"
    )
    assert rows[newsletter].precedence == "bulk"
    assert rows[newsletter].auto_submitted == "auto-generated"
    assert rows[plain].references is None
    assert rows[plain].list_unsubscribe is None
    assert rows[plain].precedence is None
    assert rows[plain].auto_submitted is None


def test_fetch_headers_describes_the_mime_tree(
    server: ContractServer, session: ImapSession
) -> None:
    """BODYSTRUCTURE gives each part's type, parameters and disposition, and the attachments."""
    plain = server.append("INBOX", PLAIN, internal_date=WHEN)
    newsletter = server.append("INBOX", NEWSLETTER, internal_date=WHEN)
    invoice = server.append("INBOX", INVOICE, internal_date=WHEN)
    session.examine("INBOX")
    rows = {row.uid: row for row in session.fetch_headers([plain, newsletter, invoice])}

    text = rows[plain].body
    assert text.content_type == "text/plain"
    assert text.params["charset"].lower() == "utf-8"
    assert text.parts == ()
    assert not text.has_attachment

    alternative = rows[newsletter].body
    assert alternative.content_type == "multipart/alternative"
    assert [part.content_type for part in alternative.parts] == ["text/plain", "text/html"]
    assert not alternative.has_attachment

    mixed = rows[invoice].body
    assert [part.content_type for part in mixed.walk()] == [
        "multipart/mixed",
        "multipart/alternative",
        "text/plain",
        "text/html",
        "application/pdf",
    ]
    pdf = mixed.parts[1]
    assert pdf.disposition == "attachment"
    assert pdf.disposition_params["filename"] == "LU-2026-0917.pdf"
    assert pdf.is_attachment
    assert mixed.has_attachment


#: A message whose Message-ID is folded onto a second line, as a long one can be.
FOLDED_ID = crlf(
    """\
Date: Fri, 25 Sep 2026 08:00:00 +0000
From: Ines Moreau <ines@example.com>
To: tobias@example.org
Subject: A long id
Message-ID:
 <a-message-id-long-enough-to-fold@example.com>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

Hello.
"""
)

#: A message with no Message-ID at all.
NO_ID = crlf(
    """\
Date: Fri, 25 Sep 2026 08:00:00 +0000
From: Ines Moreau <ines@example.com>
To: tobias@example.org
Subject: No id

Hello.
"""
)

#: A message with no body and no blank line, whose last line, its Subject, has no line break.
#: RFC 3501 leaves the blank line that ends a header out of such a message's header fetches.
NO_BODY = crlf(
    "Date: Fri, 25 Sep 2026 08:00:00 +0000\n"
    "From: Ines Moreau <ines@example.com>\n"
    "To: tobias@example.org\n"
    "Message-ID: <no-body@example.com>\n"
    "Subject: No body"
)


def test_fetch_identities_reads_only_what_identifies_a_message(
    server: ContractServer, session: ImapSession
) -> None:
    """The minimal fetch gives the UID, RFC822.SIZE and the Message-ID header, unfolded."""
    plain = server.append("INBOX", PLAIN, internal_date=WHEN)
    folded = server.append("INBOX", FOLDED_ID, internal_date=WHEN)
    bare = server.append("INBOX", NO_ID, internal_date=WHEN)
    session.examine("INBOX")
    rows = {row.uid: row for row in session.fetch_identities([plain, folded, bare])}
    assert (rows[plain].size, rows[plain].message_id) == (len(PLAIN), "<lunch-friday@example.com>")
    assert rows[folded].message_id == "<a-message-id-long-enough-to-fold@example.com>"
    assert (rows[bare].size, rows[bare].message_id) == (len(NO_ID), None)


def test_fetch_identities_agrees_with_fetch_headers(
    server: ContractServer, session: ImapSession
) -> None:
    """A message's identity is the same from its identity row as from its header row.

    So a minimal row matches the message's header rows in other folders, on any server. That
    holds for a message with two Message-ID fields too: both rows take the first, whichever one
    the server's ENVELOPE reports. What threads it is the same too (#136): the identity row
    reads its In-Reply-To, References and Date from the whole header, the header row its
    References from its section and the others from ENVELOPE, so a minimal row is threaded as
    the header row that the daily retry reads will be; and on Gmail both read its X-GM-THRID
    (#242).
    """
    raws = [PLAIN, NEWSLETTER, INVOICE, FOLDED_ID, NO_ID, TWO_IDS]
    uids = [server.append("INBOX", raw, internal_date=WHEN) for raw in raws]
    session.examine("INBOX")
    headers = session.fetch_headers(uids)
    identities = session.fetch_identities(uids)
    assert [row.uid for row in headers] == [row.uid for row in identities] == uids
    for header, identity in zip(headers, identities, strict=True):
        assert (identity.size, identity.gm_msgid) == (header.size, header.gm_msgid)
        assert identity.gm_thrid == header.gm_thrid
        assert identity.message_id == header.message_id
        assert message_identity(
            gm_msgid=identity.gm_msgid, message_id=identity.message_id, size=identity.size
        ) == message_identity(
            gm_msgid=header.gm_msgid, message_id=header.message_id, size=header.size
        )
        assert (identity.in_reply_to, identity.references, identity.date) == (
            header.envelope.in_reply_to,
            header.references,
            header.envelope.date,
        )
    assert headers[-1].message_id == "<first-of-two@example.com>"
    reply = identities[raws.index(NEWSLETTER)]
    assert reply.in_reply_to == "<menu-september@lea.example.net>"
    assert reply.references == "<menu-august@lea.example.net> <menu-september@lea.example.net>"
    assert reply.date == datetime(2026, 9, 24, 11, 12, tzinfo=timezone(timedelta(hours=2)))


def test_a_message_has_one_identity_in_its_rows_and_its_vault_copy(
    server: ContractServer, session: ImapSession
) -> None:
    """A message's header row, its identity row and its vault copy agree on its Message-ID.

    Each takes the first Message-ID field, as core/vault.py reads it from what BODY.PEEK[]
    returns (message_id_of() and vault_identity()), so they give the message one identity, on
    each server here: whichever field its ENVELOPE reports when there are two, Dovecot's the
    last, and however the fields are written. The first may be folded, empty or hold no ID that
    can be read, and a field may have something more around its name, which makes it no
    Message-ID field, though Dovecot's HEADER.FIELDS (MESSAGE-ID) returns some such fields. Off
    Gmail that identity is the key "only copy" (#6) matches by; on Gmail it is the X-GM-MSGID,
    and the Message-ID columns still agree.

    Each server holds the bytes appended, and its RFC822.SIZE counts the bytes BODY[] sends.
    Dovecot's back door can't append a bare CR, so the Dovecot run leaves that case out
    (``carries()``).
    """
    cases = {
        **MESSAGE_ID_CASES,
        "plain": (PLAIN, "<lunch-friday@example.com>"),
        "folded": (FOLDED_ID, "<a-message-id-long-enough-to-fold@example.com>"),
        "none": (NO_ID, None),
    }
    cases = {name: case for name, case in cases.items() if server.carries(case[0])}
    names = {
        server.append("INBOX", raw, internal_date=WHEN): name for name, (raw, _) in cases.items()
    }
    session.examine("INBOX")
    headers = {row.uid: row for row in session.fetch_headers(names)}
    identities = {row.uid: row for row in session.fetch_identities(names)}
    copies = {copy.uid: copy for copy in session.fetch_messages(names)}
    assert set(headers) == set(identities) == set(copies) == set(names)
    for uid, name in names.items():
        header, identity, copy = headers[uid], identities[uid], copies[uid]
        assert copy.data == cases[name][0], name
        assert len(copy.data) == copy.size, name
        expected = cases[name][1]
        message_ids = (
            normalize_message_id(header.message_id),
            normalize_message_id(identity.message_id),
            message_id_of(copy.data),
        )
        assert message_ids == (expected, expected, expected), name
        identities_of = (
            message_identity(
                gm_msgid=header.gm_msgid, message_id=header.message_id, size=header.size
            ),
            message_identity(
                gm_msgid=identity.gm_msgid, message_id=identity.message_id, size=identity.size
            ),
            vault_identity(header.gm_msgid, message_id_of(copy.data), copy.size),
        )
        want = message_identity(
            gm_msgid=header.gm_msgid, message_id=expected, size=len(cases[name][0])
        )
        assert identities_of == (want, want, want), name


def test_a_message_with_no_body_and_no_blank_line_gets_an_identity_row(
    server: ContractServer, session: ImapSession
) -> None:
    """Header rows need the blank line that ends a header, which this message lacks.

    RFC 3501 leaves that line out of such a message's header fetches, but every server here
    adds it to HEADER.FIELDS, Dovecot included, so the message still gets its header row. It
    gets the same one when it is fetched again, as Dovecot may then answer from its cache. The
    minimal fetch reads BODY[HEADER], which for this message is the whole message: one that
    leaves the blank line out, as RFC 3501 says, is exactly as long as RFC822.SIZE, so nothing
    was cut from it either way, and the message gets its identity row too, each time.
    """
    assert not NO_BODY.endswith(b"\n")
    uid = server.append("INBOX", NO_BODY, internal_date=WHEN)
    session.examine("INBOX")
    first, again = (session.fetch_headers([uid]) for _ in range(2))
    assert first == again
    (header,) = first
    assert header.message_id == header.envelope.message_id == "<no-body@example.com>"
    expected = IdentityRow(
        uid,
        header.size,
        "<no-body@example.com>",
        header.gm_msgid,
        header.gm_thrid,
        date=header.envelope.date,
    )
    assert [session.fetch_identities([uid]) for _ in range(2)] == [[expected], [expected]]


def test_fetches_come_back_ascending_without_missing_uids(
    server: ContractServer, session: ImapSession
) -> None:
    """Rows are in UID order, repeats are fetched once, and unknown UIDs are left out."""
    first, _, third = append_notes(server, 3)
    session.examine("INBOX")
    asked = [third, third + 100, first, first]
    assert [row.uid for row in session.fetch_headers(asked)] == [first, third]
    assert [row.uid for row in session.fetch_identities(asked)] == [first, third]
    assert [row.uid for row in session.fetch_flags(asked)] == [first, third]
    assert [message.uid for message in session.fetch_messages(asked)] == [first, third]


def test_fetching_no_uids_returns_nothing(session: ImapSession) -> None:
    """An empty fetch returns no rows, whether or not a folder is open; so does a search."""
    assert session.fetch_headers([]) == []
    assert session.fetch_identities([]) == []
    assert session.search_uids([]) == []
    session.examine("INBOX")
    assert session.search_uids([]) == []
    assert session.fetch_headers([]) == []
    assert session.fetch_identities([]) == []
    assert session.fetch_flags([]) == []
    assert session.fetch_messages([]) == []


def test_fetches_reject_uids_below_one(session: ImapSession) -> None:
    """UIDs start at 1, and mod-sequences at 0."""
    session.examine("INBOX")
    fetches: list[Callable[[list[int]], object]] = [
        session.search_uids,
        session.fetch_headers,
        session.fetch_identities,
        session.fetch_flags,
        session.fetch_messages,
    ]
    for fetch in fetches:
        with pytest.raises(ValueError):
            fetch([0])
    with pytest.raises(ValueError):
        session.fetch_changed_since(-1)


def test_fetch_messages_returns_the_exact_bytes(
    server: ContractServer, session: ImapSession
) -> None:
    """BODY.PEEK[] returns each message byte for byte, with its flags and RFC822.SIZE."""
    raws = [PLAIN, NEWSLETTER, INVOICE]
    uids = [server.append("INBOX", raw, flags={"\\Answered"}, internal_date=WHEN) for raw in raws]
    session.examine("INBOX")
    messages = session.fetch_messages(uids)
    assert [message.data for message in messages] == raws
    assert [message.size for message in messages] == [len(raw) for raw in raws]
    assert all(message.flags == {"\\Answered"} for message in messages)


def test_fetching_never_marks_mail_read(server: ContractServer, session: ImapSession) -> None:
    """Fetching headers and whole messages leaves \\Seen unset, seen from another session too."""
    uid = server.append("INBOX", INVOICE, internal_date=WHEN)
    session.examine("INBOX")
    session.fetch_headers([uid])
    session.fetch_identities([uid])
    session.fetch_messages([uid])
    (row,) = session.fetch_flags([uid])
    assert "\\Seen" not in row.flags
    with server.connect() as other:
        other.examine("INBOX")
        (row,) = other.fetch_flags([uid])
    assert "\\Seen" not in row.flags


def test_fetch_flags_reads_flags_and_keywords(server: ContractServer, session: ImapSession) -> None:
    """FLAGS keeps system flags and keywords; MODSEQ comes with CONDSTORE."""
    uid = server.append("INBOX", PLAIN, flags={"\\Answered", "$Forwarded"}, internal_date=WHEN)
    session.examine("INBOX")
    (row,) = session.fetch_flags([uid])
    assert row.uid == uid
    assert row.flags == {"\\Answered", "$Forwarded"}
    assert (row.modseq is not None) == ("CONDSTORE" in session.capabilities())


def test_new_mail_gets_a_higher_uid(server: ContractServer, session: ImapSession) -> None:
    """New mail raises UIDNEXT and the count, keeps UIDVALIDITY, and appears in a search."""
    (first,) = append_notes(server, 1)
    before = session.status("INBOX")
    second = server.append("INBOX", PLAIN, internal_date=WHEN)
    after = session.status("INBOX")
    assert second > first
    assert second >= before.uidnext
    assert after.uidnext > second
    assert after.messages == before.messages + 1
    assert after.uidvalidity == before.uidvalidity
    session.examine("INBOX")
    assert session.search_all_uids() == [first, second]


def test_a_flag_change_shows_in_changed_since(server: ContractServer, session: ImapSession) -> None:
    """A flag change raises HIGHESTMODSEQ, and CHANGEDSINCE returns only that message."""
    if "CONDSTORE" not in session.capabilities():
        pytest.skip("the server lacks CONDSTORE")
    uids = append_notes(server, 3)
    baseline = session.examine("INBOX").highest_modseq
    assert baseline is not None
    server.set_flags("INBOX", uids[1], {"\\Seen"})
    info = session.examine("INBOX")
    assert info.highest_modseq is not None
    assert info.highest_modseq > baseline
    changed = session.fetch_changed_since(baseline)
    assert [(row.uid, row.flags) for row in changed] == [(uids[1], {"\\Seen"})]
    assert changed[0].modseq is not None
    assert changed[0].modseq > baseline
    assert session.fetch_changed_since(info.highest_modseq) == []


def test_changed_since_includes_new_mail(server: ContractServer, session: ImapSession) -> None:
    """A message added after the mod-sequence counts as changed."""
    if "CONDSTORE" not in session.capabilities():
        pytest.skip("the server lacks CONDSTORE")
    append_notes(server, 1)
    baseline = session.examine("INBOX").highest_modseq
    assert baseline is not None
    added = server.append("INBOX", PLAIN, internal_date=WHEN)
    session.examine("INBOX")
    assert [row.uid for row in session.fetch_changed_since(baseline)] == [added]


def test_an_expunged_message_leaves_the_folder(
    server: ContractServer, session: ImapSession
) -> None:
    """After an expunge the count drops, and searches and fetches no longer see the UID."""
    gone, kept = append_notes(server, 2)
    server.expunge("INBOX", gone)
    assert session.status("INBOX").messages == 1
    session.examine("INBOX")
    assert session.search_all_uids() == [kept]
    assert session.search_uids([gone, kept]) == [kept]
    assert [row.uid for row in session.fetch_headers([gone, kept])] == [kept]
    assert [row.uid for row in session.fetch_identities([gone, kept])] == [kept]


def test_gmail_attributes_come_with_the_gmail_capability(
    server: ContractServer, session: ImapSession
) -> None:
    """X-GM-MSGID, X-GM-THRID and X-GM-LABELS appear on Gmail, and only there."""
    uid = server.append("INBOX", PLAIN, internal_date=WHEN)
    session.examine("INBOX")
    (row,) = session.fetch_headers([uid])
    (flags,) = session.fetch_flags([uid])
    (identity,) = session.fetch_identities([uid])
    if "X-GM-EXT-1" not in session.capabilities():
        nothing = (row.gm_msgid, row.gm_thrid, row.gm_labels, flags.gm_labels)
        assert nothing + (identity.gm_msgid, identity.gm_thrid) == (None,) * 6
        return
    assert row.gm_msgid is not None
    assert row.gm_thrid is not None
    assert row.gm_labels is not None
    assert flags.gm_labels == row.gm_labels
    assert (identity.gm_msgid, identity.gm_thrid) == (row.gm_msgid, row.gm_thrid)
    # The same message is in All Mail too, under its own UID but the same X-GM-MSGID.
    all_mail = next(f.name for f in session.list_folders() if f.special_use == "\\All")
    session.examine(all_mail)
    in_all_mail = session.fetch_headers(session.search_all_uids())
    assert row.gm_msgid in {other.gm_msgid for other in in_all_mail}


def test_logout_ends_the_session(server: ContractServer) -> None:
    """After LOGOUT every call raises ImapConnectionError, and a second logout does nothing."""
    session = server.connect()
    session.examine("INBOX")
    session.logout()
    session.logout()
    calls: list[Callable[[], object]] = [
        session.capabilities,
        session.list_folders,
        lambda: session.status("INBOX"),
        lambda: session.examine("INBOX"),
        session.search_all_uids,
        lambda: session.search_uids([1]),
        lambda: session.fetch_headers([1]),
        lambda: session.fetch_identities([1]),
        lambda: session.fetch_flags([1]),
        lambda: session.fetch_changed_since(0),
        lambda: session.fetch_messages([1]),
    ]
    for call in calls:
        with pytest.raises(ImapConnectionError):
            call()


def test_a_with_block_logs_out(server: ContractServer) -> None:
    """Leaving a ``with`` block logs the session out."""
    with server.connect() as session:
        session.list_folders()
    with pytest.raises(ImapConnectionError):
        session.list_folders()


# --- IDLE (#13) ------------------------------------------------------------------------------


def soon(action: Callable[[], object], seconds: float = 0.3) -> threading.Timer:
    """Run an action on another thread in a moment, as another client would.

    Args:
        action: What to run.
        seconds: How soon.

    Returns:
        The thread, started; join it.
    """
    timer = threading.Timer(seconds, action)
    timer.start()
    return timer


#: Changes another client makes to INBOX, given its one message's UID, that IDLE reports.
CHANGES: dict[str, Callable[[ContractServer, int], object]] = {
    "new mail": lambda server, uid: server.append("INBOX", note(9), internal_date=WHEN),
    "flags": lambda server, uid: server.set_flags("INBOX", uid, ["\\Flagged"]),
    "expunge": lambda server, uid: server.expunge("INBOX", uid),
}


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_idle_returns_when_another_client_changes_the_open_folder(
    server: ContractServer, session: ImapSession, change: str
) -> None:
    """New mail, changed flags and mail gone each end an IDLE as they happen, and the session
    goes on, with the folder still open."""
    (uid,) = append_notes(server, 1)
    session.examine("INBOX")
    timer = soon(lambda: CHANGES[change](server, uid))
    started = time.monotonic()
    try:
        assert session.idle(20) is True
    finally:
        timer.join()
    assert time.monotonic() - started < 15
    expected = {"new mail": 2, "flags": 1, "expunge": 0}[change]
    assert len(session.search_all_uids()) == expected


def test_idle_reports_a_change_made_before_it_began(
    server: ContractServer, session: ImapSession
) -> None:
    """Mail that came after the folder was opened, before the IDLE, is reported at once; once
    reported, the next IDLE waits for something new."""
    session.examine("INBOX")
    append_notes(server, 1)
    assert session.idle(20) is True
    assert session.idle(0.5) is False


def test_idle_ends_without_a_change_when_its_time_is_up(session: ImapSession) -> None:
    """With nothing changing, an IDLE ends when its time is up, and the session goes on."""
    session.examine("INBOX")
    started = time.monotonic()
    assert session.idle(0.5) is False
    assert 0.5 <= time.monotonic() - started < 10
    assert session.search_all_uids() == []


def test_idle_ends_when_interrupted(session: ImapSession) -> None:
    """An IDLE ends soon after ``interrupt`` says so, and the session goes on."""
    session.examine("INBOX")
    asked: list[float] = []

    def interrupt() -> bool:
        asked.append(time.monotonic())
        return len(asked) > 1

    started = time.monotonic()
    assert session.idle(60, interrupt=interrupt) is False
    assert time.monotonic() - started < 5
    assert session.status("INBOX").messages == 0


def test_idle_ignores_other_folders(server: ContractServer, session: ImapSession) -> None:
    """Only the open folder's changes end an IDLE."""
    server.create_folder("Projects")
    session.examine("INBOX")
    timer = soon(lambda: server.append("Projects", note(1), internal_date=WHEN))
    try:
        assert session.idle(2) is False
    finally:
        timer.join()


def test_idle_needs_an_open_folder(session: ImapSession) -> None:
    """With no folder open, IDLE is refused, and the session goes on."""
    with pytest.raises(ImapCommandError):
        session.idle(0.1)
    assert session.status("INBOX").messages == 0


def test_abort_from_another_thread_ends_an_idle(session: ImapSession) -> None:
    """abort(), from another thread, ends an IDLE within a few seconds; the session is over,
    and logging out raises nothing."""
    session.examine("INBOX")
    timer = soon(session.abort)
    started = time.monotonic()
    try:
        with pytest.raises(ImapConnectionError):
            session.idle(60)
    finally:
        timer.join()
    assert time.monotonic() - started < 5
    with pytest.raises(ImapConnectionError):
        session.status("INBOX")
    session.logout()
