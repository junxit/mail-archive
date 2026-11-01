"""safe_text() and safe_line(): mail and server strings print inert, one-line fields on one line.

replace_surrogates(), safe_text()'s last step, also stands alone, for stored text.

Decisions D20. Every character under test is made from its code point, so none of them sits in
this file.
"""

from mail_archive.core.text import replace_surrogates, safe_line, safe_text

C0 = [chr(code) for code in range(0x20) if code not in (0x09, 0x0A)]
DEL_AND_C1 = [chr(code) for code in range(0x7F, 0xA0)]
# Embeddings and overrides (LRE, RLE, PDF, LRO, RLO), then isolates (LRI, RLI, FSI, PDI).
BIDI = [chr(code) for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))]
ESC = chr(0x1B)
BEL = chr(0x07)
TAB, LF, CR = chr(0x09), chr(0x0A), chr(0x0D)
# NEXT LINE, LINE SEPARATOR and PARAGRAPH SEPARATOR.
NEL, LS, PS = chr(0x85), chr(0x2028), chr(0x2029)
# The line breaks D20 names, and a CRLF, which is one line break.
LINE_BREAKS = [CR, LF, CR + LF, NEL, LS, PS]


def test_c0_controls_go_but_tabs_and_newlines_stay() -> None:
    """Every C0 control but tab and newline is stripped, carriage return included."""
    assert len(C0) == 30
    assert safe_text("a" + "".join(C0) + "\tb\nc") == "a\tb\nc"
    assert safe_text("Paid" + chr(0x0D) + "Overdue") == "PaidOverdue"


def test_del_and_c1_controls_go() -> None:
    """DEL and the C1 controls, CSI and OSC among them, are stripped."""
    assert len(DEL_AND_C1) == 33
    assert safe_text("x" + "".join(DEL_AND_C1) + "y") == "xy"


def test_bidirectional_controls_go() -> None:
    """U+202A to U+202E and U+2066 to U+2069 are stripped, so nothing displays reordered."""
    assert len(BIDI) == 9
    for control in BIDI:
        assert safe_text(f"invoice{control}fdp.exe") == "invoicefdp.exe"
    assert safe_text("".join(BIDI)) == ""


def test_the_bidirectional_ranges_end_where_they_should() -> None:
    """The characters either side of each range are ordinary, and stay."""
    neighbors = [chr(code) for code in (0x2029, 0x202F, 0x2065, 0x206A)]
    text = "a".join(neighbors)
    assert safe_text(text) == text


def test_escape_sequences_print_as_harmless_text() -> None:
    """Without ESC, BEL and the C1 introducers, an escape sequence is just characters."""
    assert safe_text(f"{ESC}[31mred{ESC}[0m") == "[31mred[0m"
    assert safe_text(f"{ESC}]0;owned{BEL}Inbox") == "]0;ownedInbox"
    assert safe_text(f"{chr(0x9B)}2J{chr(0x9D)}0;owned{chr(0x9C)}") == "2J0;owned"


def test_unpaired_surrogates_become_replacement_characters() -> None:
    """A lone surrogate can't be printed, so it shows as U+FFFD instead of raising."""
    assert safe_text("a" + chr(0xD800) + "b" + chr(0xDFFF)) == "a" + chr(0xFFFD) + "b" + chr(0xFFFD)
    safe_text(chr(0xDC80)).encode("utf-8")  # Encodable now.


def test_replace_surrogates_changes_nothing_else() -> None:
    """Alone, for text that is stored, it replaces each surrogate and keeps every other character.

    Controls, line breaks and bidirectional controls stay: what reaches a terminal goes through
    safe_text() or safe_line() later.
    """
    kept = ESC + BEL + LF + CR + NEL + BIDI[4] + chr(0xE9) + chr(0x1F389)
    text = "a" + chr(0xD800) + kept + chr(0xDFFF)
    assert replace_surrogates(text) == "a" + chr(0xFFFD) + kept + chr(0xFFFD)
    assert replace_surrogates(kept) == kept
    assert replace_surrogates("") == ""


def test_other_text_is_kept_as_it_is() -> None:
    """Accents, other scripts, right-to-left letters, emoji and spaces are all kept."""
    text = "".join(
        chr(code)
        for code in (0x43, 0x61, 0x66, 0xE9, 0x20, 0x6771, 0x4EAC, 0x5E9, 0x5DC, 0x1F389, 0xA0)
    )
    assert safe_text(text) == text
    assert safe_text("") == ""


def test_each_line_break_in_a_one_line_field_becomes_a_space() -> None:
    """A folder name, a subject or a name holding any line break comes out on one line.

    CR and NEXT LINE become spaces too, though safe_text() alone strips them as controls.
    """
    for line_break in LINE_BREAKS:
        assert safe_line(f"Bills{line_break}2026") == "Bills 2026"
        assert safe_line(f"Invoice 4471{line_break}is overdue") == "Invoice 4471 is overdue"
        assert safe_line(f"Accounts{line_break}Payable") == "Accounts Payable"
    subject = f"Your{CR}invoice{LF}from{CR}{LF}the{NEL}bank{LS}is{PS}ready"
    assert safe_line(subject) == "Your invoice from the bank is ready"


def test_nothing_safe_line_returns_is_a_line_boundary() -> None:
    """Of every code point there is, none comes out as a line boundary that splitlines() sees.

    VT, FF and the file, group and record separators are among them: safe_text() strips those.
    """
    every = "".join(map(chr, range(0x110000)))
    assert len(safe_line(every).splitlines()) == 1


def test_safe_line_strips_what_safe_text_strips() -> None:
    """Apart from line breaks, safe_line() is safe_text(): controls go, surrogates are replaced."""
    hostile = "".join(char for char in C0 + DEL_AND_C1 + BIDI if char not in (CR, NEL))
    text = f"Bills{hostile}{ESC}]0;owned{BEL}{chr(0xD800)}2026"
    assert safe_line(text) == safe_text(text) == "Bills]0;owned" + chr(0xFFFD) + "2026"


def test_safe_line_keeps_tabs_and_everything_else() -> None:
    """Only line breaks change: tabs, spaces, accents, other scripts and emoji are kept."""
    text = TAB.join(
        chr(code) for code in (0x43, 0x61, 0x66, 0xE9, 0x20, 0x6771, 0x4EAC, 0x5E9, 0x1F389, 0xA0)
    )
    assert safe_line(text) == text
    assert safe_line("") == ""


def test_bodies_keep_their_newlines_and_tabs() -> None:
    """A body goes through safe_text(), which keeps its lines and tabs; a CRLF ends as an LF."""
    body = f"Hello,{CR}{LF}{CR}{LF}{TAB}The invoice is attached.{CR}{LF}{TAB}Accounts{CR}{LF}"
    assert safe_text(body) == f"Hello,{LF}{LF}{TAB}The invoice is attached.{LF}{TAB}Accounts{LF}"
