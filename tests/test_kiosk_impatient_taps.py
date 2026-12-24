"""Impatient taps and unknown cards must not cut a story.

A card the kiosk does not know, or several screen taps in a row, used to
interrupt playback: an unknown card dropped the kiosk to IDLE even while a
story (or the AI composing one) was on screen, and taps before the first
audio or between generated sentences paused a playback that was not
running. Runs the real script.js in Node, see tests/kiosk_harness/README.md.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS_DIR = Path(__file__).parent / "kiosk_harness"
SCENARIO = HARNESS_DIR / "scenario_impatient_taps.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is required to execute the kiosk JS"
)


@pytest.fixture(scope="module")
def result() -> dict:
    proc = subprocess.run(
        ["node", str(SCENARIO)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=HARNESS_DIR,
    )
    assert proc.returncode == 0, f"harness failed:\n{proc.stderr}"
    last = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")][-1]
    return json.loads(last)


def test_unknown_card_while_recorded_story_plays(result):
    """(a) An unknown card while a recorded story sounds changes nothing."""
    a = result["a"]
    assert a["state"] == "playing", "an unknown card cut the story"
    assert a["story"] == "story-a"
    assert a["audioPaused"] is False, "the story audio was stopped"
    assert "story-a" in a["src"]


def test_unknown_card_while_ai_composes(result):
    """(b) An unknown card while the AI prepares the story is ignored."""
    b = result["b"]
    assert b["state"] == "playing", "an unknown card cut the generation"
    assert b["aborted"] is False, "the generation request was aborted"


def test_unknown_card_in_collecting_still_returns_to_idle(result):
    """(c) In COLLECTING an unknown card clears the chips, as today."""
    assert result["c"]["state"] == "idle"
    assert result["c"]["chips"] == 0


def test_two_taps_before_first_audio_do_not_pause(result):
    """(d) Taps before the first audio (audio ended from a previous story)
    do not pause; the first generated sentence then sounds."""
    d_taps = result["d_taps"]
    assert d_taps["state"] == "playing"
    assert d_taps["paused"] is False, "taps before the first audio paused the kiosk"
    d_audio = result["d_audio"]
    assert d_audio["audioPaused"] is False, "the first sentence did not sound"
    assert d_audio["src"] == "/gen/seg0.mp3"


def test_two_taps_between_sentences(result):
    """(e) Taps between two sentences do not pause; the second sentence
    sounds and the story ends at THANKYOU."""
    e_taps = result["e_taps"]
    assert e_taps["state"] == "playing"
    assert e_taps["paused"] is False, "taps between sentences paused the kiosk"
    e_second = result["e_second"]
    assert e_second["audioPaused"] is False, "the second sentence did not sound"
    assert e_second["src"] == "/gen/seg1.mp3"
    assert result["e_end"]["state"] == "thankyou"


def test_single_tap_between_sentences(result):
    """(f) A single tap between sentences leaves no pause; the next sounds."""
    assert result["f_tap"]["paused"] is False
    f_next = result["f_next"]
    assert f_next["audioPaused"] is False, "the next sentence did not sound"
    assert f_next["src"] == "/gen/f1.mp3"


def test_pause_mid_sentence_holds_the_next_one(result):
    """(g) Paused mid-sentence, an arriving sentence does not sound; on
    resume the same sentence continues, then the other one."""
    g = result
    assert g["g_paused"]["paused"] is True
    assert g["g_paused"]["audioPaused"] is True
    assert (
        g["g_queued"]["audioPaused"] is True
    ), "the queued sentence sounded while paused"
    assert g["g_queued"]["src"] == "/gen/g0.mp3"
    assert g["g_resumed"]["paused"] is False
    assert g["g_resumed"]["audioPaused"] is False
    assert g["g_next"]["src"] == "/gen/g1.mp3"


def test_generation_error_stops_the_audio(result):
    """(h) {"error": ..., "done": true} while a sentence sounds: IDLE and
    the audio stopped."""
    h = result["h"]
    assert h["state"] == "idle"
    assert h["audioPaused"] is True, "the generation error left the audio playing"


def test_idle_mid_sentence_stops_audio_and_recorded_story_plays_whole(result):
    """(i) Dropping to IDLE mid-sentence stops the audio; a recorded story
    afterwards plays whole."""
    i = result
    assert i["i_idle"]["state"] == "idle"
    assert i["i_idle"]["audioPaused"] is True, "the abandoned generation kept playing"
    assert i["i_story"]["state"] == "playing"
    assert i["i_story"]["audioPaused"] is False
    assert i["i_end"]["state"] == "thankyou"


def test_abort_error_on_recorded_story_stays_playing(result):
    """(j) An AbortError from play() is an interruption, not a failure."""
    assert (
        result["j_abort"]["state"] == "playing"
    ), "an AbortError dropped the kiosk to IDLE"


def test_other_error_on_recorded_story_goes_idle(result):
    """(j) Any other play() error still goes to IDLE, as today."""
    assert result["j_error"]["state"] == "idle"


def test_abort_error_on_generated_sentence_does_not_skip(result):
    """(k) An AbortError on a generated sentence does not skip to the next
    one; the queue still moves on to it afterwards."""
    k = result["k"]
    assert k["src"] == "/gen/k0.mp3", "the queue skipped to the next sentence"
    assert k["playCalls"] == 1
    assert result["k_next"]["src"] == "/gen/k1.mp3"


def test_recorded_story_retap_pauses_and_resumes(result):
    """(l) A recorded story pauses and resumes with its card, as today."""
    assert result["l_paused"]["paused"] is True
    assert result["l_paused"]["audioPaused"] is True
    assert result["l_resumed"]["paused"] is False
    assert result["l_resumed"]["audioPaused"] is False


@pytest.mark.parametrize("kind", ["m_recorded", "m_generated"])
def test_tap_resumes_audio_paused_from_outside(result, kind):
    """(m) The speaker's own button paused the audio: a tap resumes it."""
    assert result[kind]["state"] == "playing"
    assert result[kind]["paused"] is False
    assert result[kind]["audioPaused"] is False, "the kiosk stayed silent"


def test_tap_while_composing_does_not_revive_the_old_sentence(result):
    """(n) An abandoned sentence stays silent while the next story is composed."""
    assert result["n"]["state"] == "playing"
    assert result["n"]["audioPaused"] is True
