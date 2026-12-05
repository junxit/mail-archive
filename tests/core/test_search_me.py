"""Search's "me" (#12): from:me, to:me and is:needs-reply, over a mailbox whose conversations
(#10) run through INBOX and Sent, where some mail is only in the vault.

"Me" is the addresses search is given, which the config's accounts give it, with each retired
account's that vault.db recorded (:meth:`mail_archive.config.Config.me`, #223). is:needs-reply
is mail to me, not from me, with no later message from me in its conversation, a reply only in
the vault included (#159): over that mailbox with a new cache.db, and over generated mail and
the demo mailbox, against working it out the slow way.
"""

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing
from datetime import timedelta
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from mail_archive.config import Config
from mail_archive.core import search as search_module
from mail_archive.core.conversations import update_indexed
from mail_archive.core.db import CACHE, CACHE_FILE, connect, transaction
from mail_archive.core.search import BodyKey, Hit, index_vault, search
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import open_vault, retire_account, retired_accounts
from mail_archive.demo.generator import AccountShape, account_spec
from mail_archive.demo.mailbox import DemoMailbox
from tests.archiving import generated_server
from tests.core.test_state import ACCOUNT, WHEN, Mailbox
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


# --- A reply only in the vault (#159) ------------------------------------------------------------


def new_cache(box: Mailbox, root: Path, *, sync: bool = True) -> None:
    """Delete cache.db, which is disposable (D8), and sync again, unless nothing would: mail no
    longer on the server has no row of the header cache now.

    Args:
        box: The mailbox.
        root: Its directory.
        sync: Whether to sync, as for an account the config file lists.
    """
    box.cache.close()
    for each in root.glob(f"{CACHE_FILE}*"):
        each.unlink()
    box.cache = connect(root / CACHE_FILE, CACHE)
    if sync:
        assert box.sync().swept


def thread_the_vault(box: Mailbox, *, retired: tuple[str, ...] = ()) -> None:
    """Index the vault and thread the copies indexing read, as the TUI does at its start: a copy
    whose message the header cache has no row for is threaded by its own file (#103, #116)."""
    with attach_vault(box.cache, box.vault):
        index_vault(box.cache, box.vault)
    update_indexed(box.cache, retired=retired)


def expunged(box: Mailbox, folder: str, *messages: str) -> None:
    """Delete messages from a folder on the server, each named by its subject."""
    uids = box.cache.execute(
        "SELECT s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE f.name = ? AND s.present = 1 AND s.subject IN (SELECT value FROM json_each(?))",
        (folder, json.dumps(messages)),
    ).fetchall()
    assert len(uids) == len(messages)
    box.server.expunge(folder, [uid for (uid,) in uids])


def test_a_reply_only_in_the_vault_counts(box: Mailbox, tmp_path: Path) -> None:
    """My replies archived from Sent, then gone from the server, with cache.db new: the header
    cache has no row of them, so they are only in the vault. Once their own files thread them
    (#103), each answers its question: the one still on the server, and the one only in the
    vault (#159). The follow-up came after my reply, and the Cc and the old question got no
    reply at all, so they still need one."""
    box.archive(folder="Sent")
    expunged(box, "Sent", MY_REPLY, MY_OLD_REPLY)
    new_cache(box, tmp_path)
    assert subjects(box, "is:needs-reply") == [PLANS, FOLLOW_UP, QUESTION, ANSWERED, OLD]

    thread_the_vault(box)

    rows = box.cache.execute(
        "SELECT count(*) FROM server_messages WHERE subject IN (?, ?)", (MY_REPLY, MY_OLD_REPLY)
    ).fetchone()
    assert rows == (0,)
    (question,) = box.cache.execute(
        "SELECT thread FROM server_messages WHERE subject = ?", (QUESTION,)
    ).fetchone()
    own = dict(box.cache.execute("SELECT subject, thread FROM bodies WHERE thread IS NOT NULL"))
    assert own[MY_REPLY] == question
    assert own[MY_OLD_REPLY] == own[ANSWERED] != question
    assert found(box, "is:needs-reply") == [
        ("server", PLANS),
        ("server", FOLLOW_UP),
        ("vault", OLD),
    ]
    assert {QUESTION, ANSWERED, MY_REPLY, MY_OLD_REPLY} <= set(subjects(box, "-is:needs-reply"))


def test_a_draft_only_in_the_vault_is_no_reply(box: Mailbox, tmp_path: Path) -> None:
    """A draft only in the vault doesn't answer either: one archived from Drafts without the
    \\Draft flag, and one with the flag, its file's ``D``, archived from Trash, as a client that
    discards to Trash leaves it; both gone from the server, with cache.db new, and in the
    question's conversation. The reply I then send, only in the vault too, does."""
    server = box.server
    server.add_folder("Drafts", special_use="\\Drafts")
    hour = timedelta(hours=1)
    question = mail(LUNCH, RENEE, TOBIAS, "l1@example.net")
    server.add_message("INBOX", question, internal_date=WHEN + 6 * hour)
    later = WHEN + 7 * hour
    server.add_message("Drafts", lunch_reply("l2@x.org"), internal_date=later)
    server.add_message("Trash", lunch_reply("l4@x.org"), flags={"\\Draft"}, internal_date=later)
    box.sync()
    box.archive(folder="Drafts")
    box.archive(folder="Trash")
    expunged(box, "Drafts", f"Re: {LUNCH}")
    expunged(box, "Trash", f"Re: {LUNCH}")
    new_cache(box, tmp_path)
    thread_the_vault(box)
    (lunch,) = box.cache.execute(
        "SELECT thread FROM server_messages WHERE subject = ?", (LUNCH,)
    ).fetchone()
    drafts = box.cache.execute("SELECT thread FROM bodies WHERE subject = ?", (f"Re: {LUNCH}",))
    assert drafts.fetchall() == [(lunch,), (lunch,)]
    names = dict(
        box.vault_db.execute(
            "SELECT vf.name, v.file_name FROM messages v JOIN folders vf ON vf.id = v.folder_id "
            "WHERE vf.name IN ('Drafts', 'Trash')"
        )
    )
    assert names["Drafts"].endswith(":2,.eml") and names["Trash"].endswith(":2,D.eml")
    assert subjects(box, "is:needs-reply") == [LUNCH, PLANS, FOLLOW_UP, OLD]

    server.add_message("Sent", lunch_reply("l5@x.org"), internal_date=WHEN + 8 * hour)
    box.sync()
    box.archive(folder="Sent")
    expunged(box, "Sent", f"Re: {LUNCH}")
    new_cache(box, tmp_path)
    thread_the_vault(box)
    assert subjects(box, "is:needs-reply") == [PLANS, FOLLOW_UP, OLD]


def gone_for_good(gmail: Mailbox) -> None:
    """Delete every message of a Gmail account for good: from All Mail, which moves it to
    Trash, then from Trash."""
    server = gmail.server
    for folder in (server.special_folder("\\All"), server.special_folder("\\Trash")):
        with server.connect() as session:
            session.examine(folder)
            uids = session.search_all_uids()
        server.expunge(folder, uids)


def test_a_gmail_draft_only_in_the_vault_is_no_reply(gmail: Mailbox, tmp_path: Path) -> None:
    """On Gmail a draft is archived from All Mail with the \\Draft label, which vault.db keeps:
    deleted for good, with cache.db new, it still doesn't answer the question, deleted too,
    whose conversation its own file threads it in (#103). The reply I then send, deleted the
    same way, does."""
    conversation = 4242
    hour = timedelta(hours=1)
    server = gmail.server
    question = mail(LUNCH, RENEE, TOBIAS, "l1@example.net")
    server.add_message("INBOX", question, internal_date=WHEN, gm_thrid=conversation)
    server.add_message(
        "[Gmail]/Drafts", lunch_reply("l2@x.org"), internal_date=WHEN + hour, gm_thrid=conversation
    )
    assert gmail.sync().swept
    gmail.archive()
    labels = [json.loads(each) for (each,) in gmail.vault_db.execute("SELECT labels FROM messages")]
    assert ["\\Draft"] in labels
    gone_for_good(gmail)
    new_cache(gmail, tmp_path)
    thread_the_vault(gmail)
    assert gmail.cache.execute("SELECT count(*) FROM server_messages").fetchone() == (0,)
    threads = gmail.cache.execute("SELECT DISTINCT thread FROM bodies").fetchall()
    assert len(threads) == 1 and threads[0][0] is not None
    assert subjects(gmail, "is:needs-reply") == [LUNCH]

    server.add_message(
        "[Gmail]/Sent Mail",
        lunch_reply("l3@x.org"),
        internal_date=WHEN + 2 * hour,
        gm_thrid=conversation,
    )
    assert gmail.sync().swept
    gmail.archive()
    gone_for_good(gmail)
    new_cache(gmail, tmp_path)
    thread_the_vault(gmail)
    assert subjects(gmail, "is:needs-reply") == []


def test_a_retired_accounts_reply_only_in_the_vault_counts(box: Mailbox, tmp_path: Path) -> None:
    """A retired account's search hits are its vault copies alone (D7, #116). With cache.db new,
    which has no row of its mail, and which nothing syncs to write one, its copies are threaded
    by their own files at once, and my replies among them answer their questions as any
    account's do (#159)."""
    box.archive(folder="Sent")
    retire_account(box.vault.root, ACCOUNT, host="imap.example", username="tobias")
    new_cache(box, tmp_path, sync=False)

    def needs_reply() -> list[tuple[str, str]]:
        with attach_vault(box.cache, box.vault):
            index_vault(box.cache, box.vault)
            hits = search(box.cache, "is:needs-reply", me=(ME,), retired=[ACCOUNT]).hits
        return [(hit.kind, hit.subject or "") for hit in hits]

    assert [subject for _, subject in needs_reply()] == [PLANS, FOLLOW_UP, QUESTION, ANSWERED, OLD]
    thread_the_vault(box, retired=(ACCOUNT,))
    assert needs_reply() == [("vault", PLANS), ("vault", FOLLOW_UP), ("vault", OLD)]


def test_a_retired_accounts_own_address_is_me_as_vault_db_recorded_it(
    box: Mailbox, tmp_path: Path
) -> None:
    """Retired, with no account left in the config file, the account's address is still me, as
    vault.db recorded it from its entry, in any case (#223): to:me finds its mail to it, from:me
    what it sent, and is:needs-reply the mail to it that no later message from me answers, my
    replies only in the vault among them (#159). With no address recorded, as for an account
    retired before vault.db kept one, none of its mail is mine, as before."""
    box.archive(folder="Sent")
    retire_account(
        box.vault.root, ACCOUNT, host="imap.example", username="tobias", email="Tobias@Example.ORG"
    )
    new_cache(box, tmp_path, sync=False)
    thread_the_vault(box, retired=(ACCOUNT,))
    config = Config(path=tmp_path / "config.toml", vault=box.vault.root)  # Lists no account.

    def me() -> frozenset[str]:
        return config.me(retired_accounts(box.vault.root).values())

    def found(query: str) -> list[tuple[str, str]]:
        with attach_vault(box.cache, box.vault):
            hits = search(box.cache, query, me=me(), retired=[ACCOUNT]).hits
        return [(hit.kind, hit.subject or "") for hit in hits]

    assert me() == {ME}
    assert found("to:me") == [
        ("vault", TO_SELF),
        ("vault", PLANS),  # Cc, in capitals.
        ("vault", FOLLOW_UP),
        ("vault", QUESTION),
        ("vault", ANSWERED),
        ("vault", OLD),
    ]
    assert found("from:me") == [("vault", TO_SELF), ("vault", MY_REPLY), ("vault", MY_OLD_REPLY)]
    assert found("is:needs-reply") == [("vault", PLANS), ("vault", FOLLOW_UP), ("vault", OLD)]

    with transaction(box.vault_db):
        box.vault_db.execute("UPDATE retired_accounts SET email = NULL")

    assert me() == frozenset()
    for query in ("to:me", "from:me", "is:needs-reply"):
        assert found(query) == []


# --- is:needs-reply, the slow way ----------------------------------------------------------------


def listed(column: str | None) -> list[object]:
    """A JSON list column's values: none when it is NULL or no list, as SQL's tests read it."""
    try:
        values = json.loads(column) if column is not None else []
    except json.JSONDecodeError:
        return []
    return values if isinstance(values, list) else []


def rows_thread(
    cache: sqlite3.Connection,
    account: str,
    identity: str | None,
    folder: str | None,
    uidvalidity: int | None,
    uid: int | None,
) -> int | None:
    """A vault copy's thread through the header cache's rows of it: by identity, else where it
    was archived from; None when no such row is threaded."""
    if identity is not None:
        found = cache.execute(
            "SELECT thread FROM server_messages WHERE account = ? AND identity = ? "
            "AND thread IS NOT NULL",
            (account, identity),
        ).fetchone()
        if found is not None:
            return found[0]
    found = cache.execute(
        "SELECT s.thread FROM server_messages s JOIN folders g ON g.id = s.folder_id "
        "WHERE g.account = ? AND g.name = ? AND s.uidvalidity = ? AND s.uid = ? "
        "AND s.thread IS NOT NULL",
        (account, folder, uidvalidity, uid),
    ).fetchone()
    return None if found is None else found[0]


def slow_way(
    cache: sqlite3.Connection, me: tuple[str, ...], candidates: list[Hit]
) -> tuple[list[tuple[str, int]], set[str]]:
    """Work out is:needs-reply the slow way, from what ``to:me -from:me`` finds: the mail of it
    in a folder that isn't Junk or Trash, with no later message from me in its conversation that
    isn't a draft. Its messages are the header cache's rows of the thread, present or not, and
    the vault copies that only their own files thread there (#103, #159).

    Args:
        cache: The header cache, with vault.db attached.
        me: My addresses.
        candidates: What ``to:me -from:me`` finds, newest first.

    Returns:
        The hits, newest first, each as its kind and id; and the kinds of hit that only a reply
        in the vault answers.
    """
    mine = set(me)
    uses = dict(cache.execute("SELECT id, special_use FROM folders"))
    named = {
        (account, name): use
        for account, name, use in cache.execute("SELECT account, name, special_use FROM folders")
    }
    replies: dict[int, list[int]] = defaultdict(list)  # Each thread's dates of mine, by row.
    for thread, when, sender, flags, labels, folder in cache.execute(
        "SELECT thread, internal_date, from_address, flags, labels, folder_id FROM server_messages"
    ):
        draft = "\\Draft" in listed(flags) or uses[folder] == "\\Drafts"
        if thread is not None and when is not None and sender in mine:
            if not draft and "\\Draft" not in listed(labels):
                replies[thread].append(when)
    own: dict[int, list[int]] = defaultdict(list)  # And those of copies only in the vault.
    copies: dict[int, tuple[int | None, str | None]] = {}  # Each copy's thread and folder's use.
    rows = cache.execute(
        "SELECT v.id, v.account, v.identity, vf.name, v.uidvalidity, v.uid, v.sha256, "
        "v.file_name, v.labels, v.internal_date "
        "FROM vault.messages v JOIN vault.folders vf ON vf.id = v.folder_id"
    ).fetchall()
    for vault_id, account, identity, folder, uidvalidity, uid, sha256, name, labels, when in rows:
        thread = rows_thread(cache, account, identity, folder, uidvalidity, uid)
        if thread is None:
            key = BodyKey.of(
                identity=identity, folder=folder, uidvalidity=uidvalidity, uid=uid, sha256=sha256
            )
            assert key is not None
            condition, params = key.condition("b")
            body = cache.execute(
                f"SELECT b.thread, b.from_address, b.date FROM bodies b "  # noqa: S608
                f"WHERE b.account = ? AND {condition}",
                (account, *params),
            ).fetchone()
            if body is not None:
                thread, sender, dated = body
                date = when if when is not None else dated
                draft = (
                    fnmatchcase(name, "*[:;]2,*D*")
                    or named.get((account, folder)) == "\\Drafts"
                    or "\\Draft" in listed(labels)
                )
                if thread is not None and date is not None and sender in mine and not draft:
                    own[thread].append(date)
        copies[vault_id] = (thread, named.get((account, folder)))
    expected: list[tuple[str, int]] = []
    answered: set[str] = set()
    for hit in candidates:
        if hit.kind == "server":
            thread, use = cache.execute(
                "SELECT s.thread, f.special_use FROM server_messages s "
                "JOIN folders f ON f.id = s.folder_id WHERE s.id = ?",
                (hit.id,),
            ).fetchone()
        else:
            thread, use = copies[hit.id]
        if use in ("\\Junk", "\\Trash"):
            continue
        when = hit.internal_date
        if thread is not None and when is not None:
            if any(date > when for date in replies[thread]):
                continue
            if any(date > when for date in own[thread]):
                answered.add(hit.kind)
                continue
        expected.append((hit.kind, hit.id))
    return expected, answered


def needs_reply_both_ways(
    cache: sqlite3.Connection, me: tuple[str, ...]
) -> tuple[list[tuple[str, int]], list[tuple[str, int]], set[str]]:
    """Search for is:needs-reply, and work it out the slow way (:func:`slow_way`).

    Returns:
        What search finds, what the slow way does, and the kinds of hit that only a reply in
        the vault answers.
    """
    candidates = search(cache, "to:me -from:me", me=me, limit=10_000).hits
    hits = search(cache, "is:needs-reply", me=me, limit=10_000).hits
    expected, answered = slow_way(cache, me, candidates)
    return [(hit.kind, hit.id) for hit in hits], expected, answered


def delete_for_good(box: Mailbox, *, gmail: bool) -> None:
    """Delete every third message from the server for good, but those in Trash: on Gmail from
    All Mail, which moves it to Trash, then everything from Trash."""
    rows = box.cache.execute(
        "SELECT f.name, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE s.present = 1 AND f.special_use IS NOT '\\Trash' ORDER BY s.id"
    ).fetchall()
    for name, uid in rows[::3]:
        box.server.expunge(name, [uid])
    if gmail:
        trash = box.server.special_folder("\\Trash")
        with box.server.connect() as session:
            session.examine(trash)
            uids = session.search_all_uids()
        box.server.expunge(trash, uids)


@pytest.mark.parametrize("shape", list(AccountShape), ids=str)
def test_needs_reply_is_what_the_slow_way_finds_with_the_cache_kept_or_new(
    tmp_path: Path, shape: AccountShape, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over generated mail, archived, then a third of it deleted from the server for good:
    is:needs-reply finds what working it out the slow way does. With the header cache as sync
    left it, every message has a row, so only a row answers, as before #159; with cache.db new,
    the mail deleted is only in the vault, threaded by its own files (#103), and on Gmail by
    the X-GM-THRID the vault kept, into Gmail's conversations (#157), and some mail is answered
    by a reply only there, both on the server and in the vault. With a word, whether each side
    starts from the word's matches or reads in date order, it finds those that hold the word."""
    me = (account_spec(shape).owner_address,)
    box = Mailbox(tmp_path)
    try:
        box.server, _ = generated_server(shape, seed=19, size=240)
        assert box.sync().swept
        box.archive()
        delete_for_good(box, gmail=shape is AccountShape.GMAIL)
        assert box.sync().swept
        with attach_vault(box.cache, box.vault):
            index_vault(box.cache, box.vault)
            hits, expected, answered = needs_reply_both_ways(box.cache, me)
        assert hits and hits == expected
        assert answered == set()

        new_cache(box, tmp_path)
        thread_the_vault(box)
        with attach_vault(box.cache, box.vault):
            hits, expected, answered = needs_reply_both_ways(box.cache, me)
            assert hits and hits == expected
            assert answered == {"server", "vault"}
            words = Counter(
                word.lower()
                for hit in search(box.cache, "is:needs-reply", me=me, limit=10_000).hits
                for word in (hit.subject or "").split()
                if len(word) >= 4 and word.isalpha()
            )
            word = words.most_common(1)[0][0]
            holding = {(hit.kind, hit.id) for hit in search(box.cache, word, limit=10_000).hits}
            wanted = [each for each in expected if each in holding]
            assert wanted
            for rare, window in ((10**9, 500), (0, 10**9)):  # From the matches; in date order.
                monkeypatch.setattr(search_module, "_RARE", rare)
                monkeypatch.setattr(search_module, "_WINDOW", window)
                found = search(box.cache, f"{word} is:needs-reply", me=me, limit=10_000).hits
                assert [(hit.kind, hit.id) for hit in found] == wanted
    finally:
        box.close()


def test_needs_reply_over_the_demo_is_what_the_slow_way_finds(demo_mailbox: DemoMailbox) -> None:
    """Over the demo mailbox, both its accounts, is:needs-reply finds what the slow way does;
    every message there has a row of the header cache, so only a row answers, as before #159."""
    me = tuple(account_spec(shape).owner_address for shape in AccountShape)
    path = demo_mailbox.backends.data_dir / CACHE_FILE
    with closing(connect(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo_mailbox.vault_root)):
            hits, expected, answered = needs_reply_both_ways(cache, me)
    assert hits and hits == expected
    assert answered == set()


@pytest.mark.parametrize("query", ["is:needs-reply", "-is:needs-reply", "is:needs-reply is:unread"])
def test_needs_reply_works_a_vault_rows_thread_out_once(
    demo_mailbox: DemoMailbox, query: str
) -> None:
    """On the vault side, is:needs-reply works a row's thread out once for both of the ways a
    reply counts, a row of the header cache or a copy only in the vault (#160): each statement
    that tests it looks the thread up by the copy's own file once, VAULT_THREAD's three lookups
    (own_thread()'s ``ob``), alone, negated or beside another filter."""
    me = tuple(account_spec(shape).owner_address for shape in AccountShape)
    path = demo_mailbox.backends.data_dir / CACHE_FILE
    statements: list[str] = []
    with closing(connect(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo_mailbox.vault_root)):
            cache.set_trace_callback(statements.append)
            try:
                search(cache, query, me=me)
            finally:
                cache.set_trace_callback(None)
            lookups = [
                sum(
                    detail.startswith(("SEARCH ob ", "SCAN ob "))
                    for *_, detail in cache.execute(f"EXPLAIN QUERY PLAN {statement}")
                )
                for statement in statements
                if "vault.messages" in statement
                and statement.lstrip().startswith(("SELECT", "WITH"))
            ]
    assert {each for each in lookups if each} == {3}  # Some statement tests it, each once.
