"""Search's "me" (#12): from:me, to:me and is:needs-reply, over a mailbox whose conversations
(#10) run through INBOX and Sent, where some mail is only in the vault.

"Me" is the addresses search is given, which the config's accounts give it
(:attr:`mail_archive.config.Config.addresses`). is:needs-reply is mail to me, not from me,
with no later message from me in its conversation.
"""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from mail_archive.core.db import transaction
from mail_archive.core.search import index_vault, search
from mail_archive.core.state import attach_vault
from tests.core.test_state import WHEN, Mailbox
from tests.messages import crlf

#: My address, in the To and Cc of the mail below.
ME = "tobias@example.org"


def mail(
    subject: str,
    sender: str,
    to: str,
    message_id: str,
    *,
    cc: str | None = None,
    refs: tuple[str, ...] = (),
) -> bytes:
    """Build a message, a reply when it refers to others.

    Args:
        subject: Its subject.
        sender: Its From.
        to: Its To.
        message_id: Its Message-ID, without brackets.
        cc: Its Cc, if any.
        refs: The Message-IDs it replies to, oldest first, without brackets.

    Returns:
        Its bytes.
    """
    lines = [
        "Date: Thu, 24 Sep 2026 10:48:00 +0200",
        f"From: {sender}",
        f"To: {to}",
        *([f"Cc: {cc}"] if cc else []),
        f"Subject: {subject}",
        f"Message-ID: <{message_id}>",
    ]
    if refs:
        lines.append(f"In-Reply-To: <{refs[-1]}>")
        lines.append("References: " + " ".join(f"<{ref}>" for ref in refs))
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "", subject]
    return crlf("\n".join(lines) + "\n")


INES = "Ines Moreau <ines@example.com>"
RENEE = "Renee Faure <renee@example.net>"
TOBIAS = f"Tobias Klein <{ME}>"

QUESTION = "Question"
MY_REPLY = "Re: Question"
FOLLOW_UP = "Re: Re: Question"
PLANS = "Plans"
NEWSLETTER = "Newsletter"
TO_SELF = "Note to self"
OLD = "Old question"
ANSWERED = "Answered long ago"
MY_OLD_REPLY = "Re: Answered long ago"


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Mailbox]:
    """A mailbox with conversations through INBOX and Sent, its INBOX archived, and two old
    messages, one I answered and one I didn't, then deleted from the server.

    Yields:
        The mailbox.
    """
    mailbox = Mailbox(tmp_path)
    server = mailbox.server
    server.add_folder("Sent", special_use="\\Sent")
    hour = timedelta(hours=1)
    day = timedelta(days=1)
    hugo, news = "hugo@example.org", "news@example.com"
    inbox = [
        (mail(QUESTION, INES, TOBIAS, "q1@example.com"), WHEN),
        (
            mail(FOLLOW_UP, INES, TOBIAS, "q2@example.com", refs=("q1@example.com", "r1@x.org")),
            WHEN + 2 * hour,
        ),
        (mail(PLANS, hugo, "x@example.net", "p1@x.org", cc="TOBIAS@Example.ORG"), WHEN + 3 * hour),
        (mail(NEWSLETTER, news, "readers@example.com", "n1@x.com"), WHEN + 4 * hour),
        (mail(TO_SELF, TOBIAS, TOBIAS, "s1@x.org"), WHEN + 5 * hour),
        (mail(OLD, RENEE, TOBIAS, "o1@example.net"), WHEN - 10 * day),
        (mail(ANSWERED, RENEE, TOBIAS, "a1@example.net"), WHEN - 9 * day),
    ]
    uids = [server.add_message("INBOX", raw, internal_date=when) for raw, when in inbox]
    sent = [
        (mail(MY_REPLY, TOBIAS, INES, "r1@x.org", refs=("q1@example.com",)), WHEN + hour),
        (mail(MY_OLD_REPLY, TOBIAS, RENEE, "a2@x.org", refs=("a1@example.net",)), WHEN - 8 * day),
    ]
    for raw, when in sent:
        server.add_message("Sent", raw, internal_date=when)
    mailbox.sync()
    mailbox.archive(folder="INBOX")
    server.expunge("INBOX", uids[-2:])  # The old question and the one answered.
    mailbox.sync()
    yield mailbox
    mailbox.close()


def found(box: Mailbox, query: str, me: tuple[str, ...] = (ME,)) -> list[tuple[str, str]]:
    """Search with my addresses, and list each hit's kind and subject, newest first."""
    with attach_vault(box.cache, box.vault):
        index_vault(box.cache, box.vault)
        return [(hit.kind, hit.subject or "") for hit in search(box.cache, query, me=me).hits]


def subjects(box: Mailbox, query: str, me: tuple[str, ...] = (ME,)) -> list[str]:
    """The subjects a search finds, newest first."""
    return [subject for _, subject in found(box, query, me)]


def test_the_conversations_run_through_inbox_and_sent(box: Mailbox) -> None:
    """The question, my reply and the follow-up are one thread; the old answered question and
    my reply to it are another, though the question is gone from the server."""
    threads = dict(
        box.cache.execute("SELECT subject, thread FROM server_messages WHERE thread IS NOT NULL")
    )
    assert threads[QUESTION] == threads[MY_REPLY] == threads[FOLLOW_UP]
    assert threads[ANSWERED] == threads[MY_OLD_REPLY] != threads[QUESTION]
    assert found(box, f'"{ANSWERED}"') == [("server", MY_OLD_REPLY), ("vault", ANSWERED)]


def test_from_me_is_mail_from_one_of_my_addresses(box: Mailbox) -> None:
    """from:me finds what I sent, on the server and in the vault; -from:me the rest."""
    assert subjects(box, "from:me") == [TO_SELF, MY_REPLY, MY_OLD_REPLY]
    assert set(subjects(box, "-from:me")) == {
        FOLLOW_UP,
        PLANS,
        NEWSLETTER,
        QUESTION,
        OLD,
        ANSWERED,
    }
    assert subjects(box, "from:me", me=("ines@example.com",)) == [FOLLOW_UP, QUESTION]


def test_to_me_is_mail_to_one_of_my_addresses_in_to_or_cc(box: Mailbox) -> None:
    """to:me finds mail with my address in To or Cc, in any case, on the server and only in the
    vault; -to:me the rest."""
    assert found(box, "to:me") == [
        ("server", TO_SELF),
        ("server", PLANS),  # Cc, in capitals.
        ("server", FOLLOW_UP),
        ("server", QUESTION),
        ("vault", ANSWERED),
        ("vault", OLD),
    ]
    assert subjects(box, "-to:me") == [NEWSLETTER, MY_REPLY, MY_OLD_REPLY]
    assert subjects(box, "to:me from:me") == [TO_SELF]
    assert subjects(box, "to:me plans") == [PLANS]


def test_with_no_addresses_me_matches_nothing(box: Mailbox) -> None:
    """With no account, there's no me: from:me, to:me and is:needs-reply find nothing."""
    for query in ("from:me", "to:me", "is:needs-reply"):
        assert subjects(box, query, me=()) == []
    assert len(subjects(box, "-to:me", me=())) == 9


def test_needs_reply_is_mail_to_me_with_no_later_message_from_me(box: Mailbox) -> None:
    """The follow-up came after my reply, so it needs one; the question before it doesn't. The
    Cc needs one, and the old question only in the vault, which I never answered; the one I
    answered doesn't, though it left the server. Mail not to me, and mail from me, never
    does."""
    assert found(box, "is:needs-reply") == [
        ("server", PLANS),
        ("server", FOLLOW_UP),
        ("vault", OLD),
    ]
    assert set(subjects(box, "-is:needs-reply")) == {
        TO_SELF,
        NEWSLETTER,
        MY_REPLY,
        QUESTION,
        ANSWERED,
        MY_OLD_REPLY,
    }
    assert subjects(box, "is:needs-reply -state:only") == [PLANS, FOLLOW_UP]


def test_a_reply_that_left_the_server_still_counts(box: Mailbox) -> None:
    """My reply deleted from the server, and never archived, still answered the question: the
    header cache keeps its row, and its thread."""
    uid = box.cache.execute(
        "SELECT uid FROM server_messages WHERE subject = ?", (MY_REPLY,)
    ).fetchone()[0]
    box.server.expunge("Sent", [uid])
    box.sync()
    assert subjects(box, "is:needs-reply") == [PLANS, FOLLOW_UP, OLD]
    assert QUESTION not in subjects(box, "is:needs-reply")


LUNCH = "Lunch?"


def lunch_reply(message_id: str) -> bytes:
    """A reply of mine to Renee's lunch question, l1@example.net."""
    return mail(f"Re: {LUNCH}", TOBIAS, RENEE, message_id, refs=("l1@example.net",))


def test_a_draft_is_no_reply(box: Mailbox) -> None:
    """A reply I haven't sent doesn't answer: one in Drafts without the \\Draft flag, one
    discarded from there, which sync keeps as a row no longer present, and one with the flag
    in Trash, as a client that discards to Trash leaves it. The reply I then send does."""
    server = box.server
    server.add_folder("Drafts", special_use="\\Drafts")
    hour = timedelta(hours=1)
    question = mail(LUNCH, RENEE, TOBIAS, "l1@example.net")
    server.add_message("INBOX", question, internal_date=WHEN + 6 * hour)
    later = WHEN + 7 * hour
    server.add_message("Drafts", lunch_reply("l2@x.org"), internal_date=later)
    discarded = server.add_message(
        "Drafts", lunch_reply("l3@x.org"), flags={"\\Draft"}, internal_date=later
    )
    server.add_message("Trash", lunch_reply("l4@x.org"), flags={"\\Draft"}, internal_date=later)
    box.sync()
    server.expunge("Drafts", [discarded])
    box.sync()
    rows = box.cache.execute(
        "SELECT present, thread FROM server_messages WHERE subject IN (?, ?)",
        (LUNCH, f"Re: {LUNCH}"),
    ).fetchall()
    assert sorted(present for present, _ in rows) == [0, 1, 1, 1]
    assert len({thread for _, thread in rows}) == 1
    assert subjects(box, "is:needs-reply") == [LUNCH, PLANS, FOLLOW_UP, OLD]

    server.add_message("Sent", lunch_reply("l5@x.org"), internal_date=WHEN + 8 * hour)
    box.sync()
    assert subjects(box, "is:needs-reply") == [PLANS, FOLLOW_UP, OLD]


@pytest.fixture
def gmail(tmp_path: Path) -> Iterator[Mailbox]:
    """A Gmail account with nothing in it.

    Yields:
        The mailbox.
    """
    mailbox = Mailbox(tmp_path, gmail=True)
    yield mailbox
    mailbox.close()


def test_a_gmail_draft_is_no_reply(gmail: Mailbox) -> None:
    """On Gmail a draft is in All Mail, under the \\Draft label and its conversation's
    X-GM-THRID, even without the \\Draft flag: it doesn't answer; the reply I send does."""
    conversation = 4242
    hour = timedelta(hours=1)
    question = mail(LUNCH, RENEE, TOBIAS, "l1@example.net")
    gmail.server.add_message("INBOX", question, internal_date=WHEN, gm_thrid=conversation)
    gmail.server.add_message(
        "[Gmail]/Drafts",
        lunch_reply("l2@x.org"),
        internal_date=WHEN + hour,
        gm_thrid=conversation,
    )
    gmail.sync()
    draft = gmail.cache.execute(
        "SELECT labels, flags FROM server_messages WHERE subject = ?", (f"Re: {LUNCH}",)
    ).fetchone()
    assert draft == ('["\\\\Draft"]', "[]")
    assert subjects(gmail, "is:needs-reply") == [LUNCH]

    gmail.server.add_message(
        "[Gmail]/Sent Mail",
        lunch_reply("l3@x.org"),
        internal_date=WHEN + 2 * hour,
        gm_thrid=conversation,
    )
    gmail.sync()
    assert subjects(gmail, "is:needs-reply") == []


PRIZE = "You won a prize"
DELETED = "Deleted unread"
EMPTIED = "Emptied from Trash"


def test_mail_in_junk_or_trash_needs_no_reply(box: Mailbox) -> None:
    """Mail to me in a \\Junk or \\Trash folder needs no reply, on the server or only in the
    vault, archived from Trash before Trash was emptied; -is:needs-reply has it."""
    server = box.server
    server.add_folder("Junk", special_use="\\Junk")
    later = WHEN + timedelta(hours=6)
    server.add_message(
        "Junk", mail(PRIZE, "win@example.biz", TOBIAS, "w1@x.biz"), internal_date=later
    )
    server.add_message("Trash", mail(DELETED, RENEE, TOBIAS, "d1@example.net"), internal_date=later)
    emptied = server.add_message(
        "Trash", mail(EMPTIED, RENEE, TOBIAS, "e1@example.net"), internal_date=later
    )
    box.sync()
    box.archive(folder="Trash")
    server.expunge("Trash", [emptied])
    box.sync()
    assert {("server", PRIZE), ("server", DELETED), ("vault", EMPTIED)} <= set(found(box, "to:me"))
    assert found(box, "is:needs-reply") == [
        ("server", PLANS),
        ("server", FOLLOW_UP),
        ("vault", OLD),
    ]
    assert {PRIZE, DELETED, EMPTIED} <= set(subjects(box, "-is:needs-reply"))


def test_gmail_spam_and_trash_need_no_reply(gmail: Mailbox) -> None:
    """On Gmail, mail to me in [Gmail]/Spam or [Gmail]/Trash needs no reply; in All Mail it
    does."""
    server = gmail.server
    server.add_message("INBOX", mail(LUNCH, RENEE, TOBIAS, "l1@example.net"), internal_date=WHEN)
    server.add_message(
        "[Gmail]/Spam", mail(PRIZE, "win@example.biz", TOBIAS, "w1@x.biz"), internal_date=WHEN
    )
    server.add_message(
        "[Gmail]/Trash", mail(DELETED, RENEE, TOBIAS, "d1@example.net"), internal_date=WHEN
    )
    gmail.sync()
    assert set(subjects(gmail, "to:me")) == {LUNCH, PRIZE, DELETED}
    assert subjects(gmail, "is:needs-reply") == [LUNCH]


def test_after_the_cache_is_lost_vault_mail_is_matched_by_its_own_headers(box: Mailbox) -> None:
    """With cache.db new, mail only in the vault has no cache row: to:me and from:me read its
    file's headers. Its conversation is unknown until a sync threads what indexing read of its
    file (#103), so until then the question I answered needs a reply, and after it, it doesn't:
    my reply, still on the server, is in its conversation."""
    with transaction(box.cache):
        box.cache.execute("DELETE FROM accounts")  # Every cached row goes with it.
    box.sync()
    assert ("vault", ANSWERED) in found(box, "to:me")
    assert ("vault", OLD) in found(box, "to:me")
    assert subjects(box, "from:me") == [TO_SELF, MY_REPLY, MY_OLD_REPLY]
    assert subjects(box, "is:needs-reply") == [PLANS, FOLLOW_UP, ANSWERED, OLD]

    box.sync()

    assert subjects(box, "is:needs-reply") == [PLANS, FOLLOW_UP, OLD]
    assert ANSWERED in subjects(box, "-is:needs-reply")
