"""The sanitizer for untrusted text: anything from mail or a server, before it reaches a terminal.

Subjects, names, addresses, bodies, folder names, file names and server messages can all carry
control characters. An escape sequence in a folder name could recolor the terminal, retitle its
window, move the cursor or rewrite what was printed before it, and a bidirectional control in a
subject or a sender's name could make it display reordered. :func:`safe_text` removes them, so
such text prints inert (docs/decisions.md, D20).

A line break in a one-line field could forge a line of output, such as a sync summary the
server made up. :func:`safe_line`, the variant for one-line fields (subjects, names, addresses,
folder names, file names and server messages), also replaces each line break with a space.
Bodies keep theirs, through :func:`safe_text`.

The CLI prints every server-supplied string through :func:`safe_line`, folder names included.
The TUI does the same, and renders the result as Rich ``Text``, never as markup. Log messages
take server strings through :func:`safe_line` too: logs never hold message contents (D16), so
each server string in one, such as a folder name or an error, is a one-line field.

An unpaired surrogate can't be printed or stored, so :func:`replace_surrogates`, the last step
of :func:`safe_text`, also stands alone, for decoded text that is stored rather than printed.

Typical usage example:

    print(f"{safe_line(folder.name)}: {count} new")
    print(safe_text(body))
"""

import re

# What safe_text() strips:
# - C0 controls except tab and newline, then DEL and the C1 controls. Without ESC and the C1
#   introducers (CSI, OSC, DCS and the rest), an escape sequence is harmless printable text;
# - the bidirectional embeddings and overrides, U+202A to U+202E, and isolates, U+2066 to
#   U+2069, which reorder the text around them.
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
# Unpaired surrogates: a malformed modified UTF-7 name, or a UTF-7 encoded word in a header, can
# decode to one, and printing or storing one raises.
_SURROGATES = re.compile(r"[\ud800-\udfff]")
# What safe_line() replaces with a space: a CRLF, as one line break, then CR, LF, NEXT LINE
# (U+0085), LINE SEPARATOR (U+2028) and PARAGRAPH SEPARATOR (U+2029).
_LINE_BREAKS = re.compile(r"\r\n|[\r\n\x85\u2028\u2029]")


def safe_text(text: str) -> str:
    """Make untrusted text safe to print in a terminal.

    Strips C0 control characters other than tab and newline (carriage return included, since it
    can overprint a line), DEL, C1 control characters, and the bidirectional controls U+202A to
    U+202E and U+2066 to U+2069. Unpaired surrogates, which can't be printed, become U+FFFD.
    Everything else is kept as it was.

    This is the sanitizer for bodies, which keep their newlines and tabs. A one-line field goes
    through :func:`safe_line` instead.

    Args:
        text: Text from mail or a server.

    Returns:
        The text without those characters.
    """
    return replace_surrogates(_CONTROLS.sub("", text))


def safe_line(text: str) -> str:
    """Make an untrusted one-line field safe to print, on one line, in a terminal.

    For subjects, names, addresses, folder names, file names and server messages. Each line
    break (CR, LF, U+0085, U+2028 and U+2029) becomes a space, a CRLF counting as one, so the
    text can't forge extra lines of output. Then :func:`safe_text` does the rest. The line
    breaks are replaced first, because it would strip CR and U+0085, which are controls,
    instead of leaving a space. Tabs are kept.

    Args:
        text: A one-line field from mail or a server.

    Returns:
        The text, safe to print and on one line.
    """
    return safe_text(_LINE_BREAKS.sub(" ", text))


def replace_surrogates(text: str) -> str:
    """Replace each unpaired surrogate with U+FFFD, the replacement character.

    A surrogate on its own isn't a character, and UTF-8 can't encode one, so text holding one
    can't be printed, or stored in SQLite. A charset such as UTF-7 can decode to one, as the
    subject ``=?utf-7?Q?+2AA-?=`` does. :func:`safe_text` does this as its last step;
    :func:`~mail_archive.core.imap.decode_text` does it alone, since the cache keeps what mail
    says, controls included.

    Args:
        text: The text.

    Returns:
        The text with U+FFFD in place of each surrogate, and nothing else changed.
    """
    return _SURROGATES.sub("\N{REPLACEMENT CHARACTER}", text)
