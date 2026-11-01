"""safe_text(): mail and server strings print inert (decisions D20).

Every character under test is made from its code point, so none of them sits in this file.
"""

from mail_archive.core.text import safe_text

C0 = [chr(code) for code in range(0x20) if code not in (0x09, 0x0A)]
DEL_AND_C1 = [chr(code) for code in range(0x7F, 0xA0)]
# Embeddings and overrides (LRE, RLE, PDF, LRO, RLO), then isolates (LRI, RLI, FSI, PDI).
BIDI = [chr(code) for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))]
ESC = chr(0x1B)
BEL = chr(0x07)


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


def test_other_text_is_kept_as_it_is() -> None:
    """Accents, other scripts, right-to-left letters, emoji and spaces are all kept."""
    text = "".join(
        chr(code)
        for code in (0x43, 0x61, 0x66, 0xE9, 0x20, 0x6771, 0x4EAC, 0x5E9, 0x5DC, 0x1F389, 0xA0)
    )
    assert safe_text(text) == text
    assert safe_text("") == ""
