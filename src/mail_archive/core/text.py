"""The sanitizer for untrusted text: anything from mail or a server, before it reaches a terminal.

Subjects, names, addresses, bodies, folder names, file names and server messages can all carry
control characters. An escape sequence in a folder name could recolor the terminal, retitle its
window, move the cursor or rewrite what was printed before it, and a bidirectional control in a
subject or a sender's name could make it display reordered. :func:`safe_text` removes them, so
such text prints inert (docs/decisions.md, D20).

The CLI passes every server-supplied string through it, folder names included. The TUI does the
same, and renders the result as Rich ``Text``, never as markup.

Typical usage example:

    print(f"{safe_text(folder.name)}: {count} new")
"""

import re

# What safe_text() strips:
# - C0 controls except tab and newline, then DEL and the C1 controls. Without ESC and the C1
#   introducers (CSI, OSC, DCS and the rest), an escape sequence is harmless printable text;
# - the bidirectional embeddings and overrides, U+202A to U+202E, and isolates, U+2066 to
#   U+2069, which reorder the text around them.
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
# Unpaired surrogates: a malformed modified UTF-7 name can decode to one, and printing one raises.
_SURROGATES = re.compile(r"[\ud800-\udfff]")


def safe_text(text: str) -> str:
    """Make untrusted text safe to print in a terminal.

    Strips C0 control characters other than tab and newline (carriage return included, since it
    can overprint a line), DEL, C1 control characters, and the bidirectional controls U+202A to
    U+202E and U+2066 to U+2069. Unpaired surrogates, which can't be printed, become U+FFFD.
    Everything else is kept as it was.

    Args:
        text: Text from mail or a server.

    Returns:
        The text without those characters.
    """
    return _SURROGATES.sub("\ufffd", _CONTROLS.sub("", text))
