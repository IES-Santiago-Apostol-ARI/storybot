"""Tests for SentenceBuffer — incremental Spanish sentence detector."""

import random

import pytest

from app.services.sentence_buffer import SentenceBuffer, ends_sentence


class TestSentenceBufferEmpty:
    def test_feed_empty_returns_empty(self):
        buf = SentenceBuffer()
        assert buf.feed("") == []

    def test_flush_empty_returns_empty(self):
        buf = SentenceBuffer()
        assert buf.flush() == []


class TestSentenceBufferSingleSentence:
    def test_incremental_chars(self):
        buf = SentenceBuffer()
        results = []
        for ch in "Hola.":
            results.extend(buf.feed(ch))
        # Period alone doesn't complete — need whitespace or flush
        results.extend(buf.flush())
        assert results == ["Hola."]

    def test_incremental_chars_with_trailing_space(self):
        buf = SentenceBuffer()
        results = []
        for ch in "Hola. ":
            results.extend(buf.feed(ch))
        assert results == ["Hola."]

    def test_exclamation_mark(self):
        buf = SentenceBuffer()
        results = buf.feed("¡Hola! ")
        assert results == ["¡Hola!"]

    def test_question_mark(self):
        buf = SentenceBuffer()
        results = buf.feed("¿Qué tal? ")
        assert results == ["¿Qué tal?"]


class TestSentenceBufferMultiSentence:
    def test_multi_sentence_single_chunk(self):
        buf = SentenceBuffer()
        results = buf.feed("Hola. Adiós!")
        results.extend(buf.flush())
        assert results == ["Hola.", "Adiós!"]

    def test_multi_sentence_across_chunks(self):
        buf = SentenceBuffer()
        results = []
        results.extend(buf.feed("Había una vez un dragón. "))
        results.extend(buf.feed("Vivía en una montaña."))
        results.extend(buf.flush())
        assert results == [
            "Había una vez un dragón.",
            "Vivía en una montaña.",
        ]

    def test_spanish_punctuation_terminators(self):
        buf = SentenceBuffer()
        results = buf.feed("Primero. Segundo! Tercero? ")
        assert results == ["Primero.", "Segundo!", "Tercero?"]


class TestSentenceBufferEllipsis:
    def test_ellipsis_splits(self):
        buf = SentenceBuffer()
        results = buf.feed("Esperó… y nada.")
        results.extend(buf.flush())
        assert results == ["Esperó…", "y nada."]


class TestSentenceBufferAbbreviations:
    def test_sr_no_split(self):
        buf = SentenceBuffer()
        results = buf.feed("El Sr. García saludó. Luego se fue.")
        results.extend(buf.flush())
        assert results == ["El Sr. García saludó.", "Luego se fue."]

    def test_sra_no_split(self):
        buf = SentenceBuffer()
        results = buf.feed("La Sra. López llegó. Se sentó.")
        results.extend(buf.flush())
        assert results == ["La Sra. López llegó.", "Se sentó."]

    def test_dr_no_split(self):
        buf = SentenceBuffer()
        results = buf.feed("El Dr. Pérez habló. Todos escucharon.")
        results.extend(buf.flush())
        assert results == ["El Dr. Pérez habló.", "Todos escucharon."]

    def test_etc_no_split(self):
        buf = SentenceBuffer()
        results = buf.feed("Compró frutas, verduras, etc. y volvió.")
        results.extend(buf.flush())
        # "etc." followed by space should NOT split (abbreviation guard)
        assert len(results) == 1

    def test_vs_no_split(self):
        buf = SentenceBuffer()
        results = buf.feed("Era perros vs. gatos. Ganaron los gatos.")
        results.extend(buf.flush())
        assert results == ["Era perros vs. gatos.", "Ganaron los gatos."]


class TestSentenceBufferWhitespace:
    def test_leading_whitespace_trimmed(self):
        buf = SentenceBuffer()
        results = buf.feed("  Hola.  Adiós.")
        results.extend(buf.flush())
        assert results[0] == "Hola."
        assert results[1] == "Adiós."

    def test_internal_spacing_preserved(self):
        buf = SentenceBuffer()
        results = buf.feed("Hola  mundo. ")
        assert results == ["Hola  mundo."]

    def test_flush_returns_remaining(self):
        buf = SentenceBuffer()
        buf.feed("Sin punto final")
        assert buf.flush() == ["Sin punto final"]

    def test_flush_after_complete_returns_empty(self):
        buf = SentenceBuffer()
        buf.feed("Completo. ")
        assert buf.flush() == []


class TestSentenceBufferNewlines:
    def test_newline_separates_sentences(self):
        buf = SentenceBuffer()
        results = buf.feed(
            "Erase una vez un gato.\n\nEl gato tenia hambre. Fue a comer. "
        )
        assert results == [
            "Erase una vez un gato.",
            "El gato tenia hambre.",
            "Fue a comer.",
        ]

    def test_single_newline_separates_sentences(self):
        buf = SentenceBuffer()
        results = buf.feed("Uno.\nDos. ")
        assert results == ["Uno.", "Dos."]

    def test_tab_as_whitespace(self):
        buf = SentenceBuffer()
        results = buf.feed("Uno.\tDos. ")
        assert results == ["Uno.", "Dos."]

    def test_crlf_as_whitespace(self):
        buf = SentenceBuffer()
        results = buf.feed("Uno.\r\nDos. ")
        assert results == ["Uno.", "Dos."]

    def test_abbreviation_across_newline(self):
        buf = SentenceBuffer()
        results = buf.feed("Sr.\nGarcia camino. ")
        results.extend(buf.flush())
        assert len(results) == 1
        assert "Sr." in results[0]


# T13: every text must split the same way whether it arrives whole or in
# small chunks. Expected splits are the correct Spanish ones.
SPLIT_CASES = [
    ("Medía 3.5 metros.", ["Medía 3.5 metros."]),
    ("Esperó... y se fue.", ["Esperó...", "y se fue."]),
    ("«¡Hola!» dijo el lobo.", ["«¡Hola!»", "dijo el lobo."]),
    ("¿¡Qué!? No.", ["¿¡Qué!?", "No."]),
    ("Trajo fruta, p.ej. peras.", ["Trajo fruta, p.ej. peras."]),
    ("(Era tarde.) Durmió.", ["(Era tarde.)", "Durmió."]),
    ('Dijo: "Vamos." Y salieron.', ['Dijo: "Vamos."', "Y salieron."]),
    (
        "Trajo fruta, p. ej. peras. Comieron.",
        ["Trajo fruta, p. ej. peras.", "Comieron."],
    ),
    (
        "El Sr. Oso medía 2.75 metros… ¡Qué grande!",
        ["El Sr. Oso medía 2.75 metros…", "¡Qué grande!"],
    ),
    ("¡Hola! —dijo el lobo. Fin.", ["¡Hola!", "—dijo el lobo.", "Fin."]),
    ("Uno.\n\nDos.", ["Uno.", "Dos."]),
]


def _split(text, size=None):
    """Feed *text* whole (size=None) or in chunks of *size*, then flush."""
    buf = SentenceBuffer()
    results = []
    if size is None:
        results.extend(buf.feed(text))
    else:
        for i in range(0, len(text), size):
            results.extend(buf.feed(text[i : i + size]))
    results.extend(buf.flush())
    return results


class TestSentenceSplitting:
    @pytest.mark.parametrize("text,expected", SPLIT_CASES)
    def test_whole_text(self, text, expected):
        assert _split(text) == expected

    @pytest.mark.parametrize("text,expected", SPLIT_CASES)
    @pytest.mark.parametrize("size", [1, 2, 3, 5])
    def test_chunked_text(self, text, expected, size):
        assert _split(text, size) == expected


# A ~10-sentence story covering every case above, split at random.
STORY = (
    "Medía 3.5 metros. Esperó... y se fue. «¡Hola!» dijo el lobo. "
    "¿¡Qué!? No. Trajo fruta, p.ej. peras. (Era tarde.) Durmió. "
    'Dijo: "Vamos." Y salieron. El Sr. Oso medía 2.75 metros… ¡Qué grande! '
    "¡Hola! —dijo el lobo. Fin."
)


class TestSentenceSplittingRandom:
    def test_random_chunking_same_result(self):
        rng = random.Random(0)
        expected = _split(STORY)
        for _ in range(200):
            buf = SentenceBuffer()
            results = []
            i = 0
            while i < len(STORY):
                size = rng.randint(1, 5)
                results.extend(buf.feed(STORY[i : i + size]))
                i += size
            results.extend(buf.flush())
            assert results == expected

    def test_random_chunking_loses_nothing(self):
        rng = random.Random(0)
        original = [c for c in STORY if c.isalnum()]
        for _ in range(200):
            buf = SentenceBuffer()
            results = []
            i = 0
            while i < len(STORY):
                size = rng.randint(1, 5)
                results.extend(buf.feed(STORY[i : i + size]))
                i += size
            results.extend(buf.flush())
            assert [c for c in "".join(results) if c.isalnum()] == original


class TestSentenceBufferEndOfInput:
    def test_feed_complete_sentence_waits_for_more(self):
        buf = SentenceBuffer()
        assert buf.feed("Hola.") == []
        assert buf.feed(" ") == ["Hola."]

    def test_flush_covers_end(self):
        buf = SentenceBuffer()
        assert buf.feed("Hola.") == []
        assert buf.flush() == ["Hola."]

    def test_leading_dots_dropped(self):
        buf = SentenceBuffer()
        results = buf.feed("... Entonces llegó.")
        results.extend(buf.flush())
        assert results == ["Entonces llegó."]

    @pytest.mark.parametrize("tail", ["»", "...", "¿"])
    def test_flush_signs_only_returns_empty(self, tail):
        buf = SentenceBuffer()
        buf.feed(tail)
        assert buf.flush() == []


class TestEndsSentence:
    @pytest.mark.parametrize("text", ["Fin.", "«¡Hola!»", "Esperó…", "(Fin.) "])
    def test_true(self, text):
        assert ends_sentence(text) is True

    @pytest.mark.parametrize("text", ["Fin", "El Sr.", "p. ej.", "¿", ""])
    def test_false(self, text):
        assert ends_sentence(text) is False


class TestPending:
    def test_pending_does_not_empty(self):
        buf = SentenceBuffer()
        buf.feed("Sin punto final")
        assert buf.pending() == "Sin punto final"
        assert buf.pending() == "Sin punto final"
        assert buf.flush() == ["Sin punto final"]
