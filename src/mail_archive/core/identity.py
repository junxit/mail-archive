"""Message identity and address normalization, in one place for the whole app.

A message keeps its identity across folders, UIDVALIDITY resets, the vault and backups, where its
UID doesn't. The rule (docs/PLAN.md §5.4) is:

- on Gmail, its ``X-GM-MSGID``;
- elsewhere, its normalized Message-ID plus its size, the RFC822.SIZE the server reports.

:func:`message_identity` turns that rule into one key. The header cache stores it on every row it
syncs, state (#6) matches vault copies against server copies by it, and tags (#32) are keyed on
it. A message with no Message-ID, off Gmail, has no identity: it can be matched only by where it
came from (account, folder, UIDVALIDITY and UID).

:func:`normalize_message_id` and :func:`normalize_address` are the only normalizations of those
values, so every caller, and every SQL query over what they stored, agrees on them.
"""

import re

_WHITESPACE = re.compile(r"\s+")


def normalize_message_id(value: str | None) -> str | None:
    """Put a Message-ID, or one ID from In-Reply-To or References, in its canonical form.

    The canonical form is the first ``<...>`` in the value, with any white space inside removed,
    which folding or a sloppy sender can put there. A value without angle brackets, as some
    broken senders write, gets them around its first word. Case is kept: the part before the
    ``@`` is case-sensitive. Normalizing a normalized ID changes nothing.

    Args:
        value: The header value as written, or None.

    Returns:
        The ID, such as ``"<lunch-friday@example.com>"``, or None if the value holds none.
    """
    if value is None:
        return None
    start = value.find("<")
    if start >= 0:
        end = value.find(">", start + 1)
        inner = value[start + 1 :] if end < 0 else value[start + 1 : end]
        inner = _WHITESPACE.sub("", inner).lstrip("<")
    else:
        words = value.split()
        inner = words[0].replace(">", "") if words else ""
    return f"<{inner}>" if inner else None


def normalize_address(value: str | None) -> str | None:
    """Put an email address in the form used to compare and group senders.

    Strips white space and angle brackets, then lowercases the whole address. Domains ignore
    case, and in practice so does every provider's mailbox part, so ``Ines@Example.COM`` and
    ``ines@example.com`` are one sender. Nothing else changes: dots and ``+tags`` are kept,
    because what they mean differs between providers.

    Args:
        value: An address such as ``Ines@Example.com``, or ``mailbox`` alone when the server
            reported no host, or None.

    Returns:
        The address, such as ``"ines@example.com"``, or None if the value is empty.
    """
    if value is None:
        return None
    address = value.strip().removeprefix("<").removesuffix(">").strip()
    return address.lower() or None


def message_identity(*, gm_msgid: int | None, message_id: str | None, size: int) -> str | None:
    """Return a message's identity key: what it is matched by across folders and the vault.

    Args:
        gm_msgid: Its ``X-GM-MSGID`` on Gmail, else None.
        message_id: Its Message-ID header as written, else None. It is normalized here.
        size: Its RFC822.SIZE as the server reported it.

    Returns:
        ``"gm:<X-GM-MSGID>"`` when there is one, else ``"mid:<size>:<normalized Message-ID>"``,
        or None for a message with neither.
    """
    if gm_msgid is not None:
        return f"gm:{gm_msgid}"
    normalized = normalize_message_id(message_id)
    if normalized is None:
        return None
    return f"mid:{size}:{normalized}"
