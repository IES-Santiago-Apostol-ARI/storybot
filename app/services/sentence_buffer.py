"""SentenceBuffer — incremental Spanish sentence detector."""

ABBREVIATIONS = frozenset(
    {"Sr", "Sra", "Sres", "Dr", "Dra", "Srta", "etc", "p", "P", "ej", "vs"}
)

TERMINATORS = frozenset(".!?…")
# Signs that may follow a terminator without breaking the sentence group
# («¡Hola!»): closing quotes, apostrophes and brackets.
CLOSERS = frozenset("»”’\"')]")


def _is_abbreviation(buf: str, pos: int) -> bool:
    """True if the '.' at *pos* ends an abbreviation word (Sr., p.ej.)."""
    start = pos - 1
    while start >= 0 and buf[start].isalpha():
        start -= 1
    word = buf[start + 1 : pos]
    return word in ABBREVIATIONS


def ends_sentence(text: str) -> bool:
    """True if *text* ends at a sentence boundary.

    Trailing whitespace and CLOSERS are ignored; the text must end in a
    TERMINATORS sign that is not an abbreviation period.
    """
    stripped = text.rstrip()
    while stripped and (stripped[-1] in CLOSERS or stripped[-1].isspace()):
        stripped = stripped[:-1]
    if not stripped or stripped[-1] not in TERMINATORS:
        return False
    if stripped[-1] == "." and _is_abbreviation(stripped, len(stripped) - 1):
        return False
    return True


class SentenceBuffer:
    """Accumulates text chunks and returns complete sentences.

    Detects sentence boundaries at terminators (. ! ? …) followed by
    whitespace or end-of-input, while guarding against Spanish abbreviations.
    """

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> list[str]:
        self._buf += chunk
        return self._extract()

    def flush(self) -> list[str]:
        if not self._buf.strip():
            self._buf = ""
            return []
        sentence = self._buf.strip()
        self._buf = ""
        # Sign-only remainders («...», ») are never sentences.
        if not any(c.isalnum() for c in sentence):
            return []
        return [sentence]

    def pending(self) -> str:
        """The text still in the buffer, stripped. Does not empty it."""
        return self._buf.strip()

    def _extract(self) -> list[str]:
        sentences = []
        i = 0
        while i < len(self._buf):
            if self._buf[i] in TERMINATORS:
                # Take the full group: the sign and all TERMINATORS and
                # CLOSERS that follow without whitespace («¡Hola!»).
                j = i
                while j < len(self._buf) and (
                    self._buf[j] in TERMINATORS or self._buf[j] in CLOSERS
                ):
                    j += 1
                group = self._buf[i:j]
                # A lone abbreviation period does not cut ("Sr.", "p.ej.");
                # "etc..." does (more than one terminator sign in the group).
                if (
                    group[0] == "."
                    and not any(c in TERMINATORS for c in group[1:])
                    and self._is_abbreviation(i)
                ):
                    i += 1
                    continue
                # If the group reaches the end of the buffer, wait for more
                # text — flush() covers the end.
                if j == len(self._buf):
                    break
                # The sentence ends after the group only if whitespace
                # follows; otherwise (3.5, Hola.Adiós) keep searching after
                # the group.
                if not self._buf[j].isspace():
                    i = j
                    continue
                # Cut: consume the whitespace after the group.
                end = j
                while end < len(self._buf) and self._buf[end].isspace():
                    end += 1
                raw = self._buf[:end].strip()
                # Sign-only fragments («...», ») are never sentences.
                if raw and any(c.isalnum() for c in raw):
                    sentences.append(raw)
                self._buf = self._buf[end:]
                i = 0
                continue
            i += 1
        return sentences

    def _is_abbreviation(self, period_pos: int) -> bool:
        return _is_abbreviation(self._buf, period_pos)
