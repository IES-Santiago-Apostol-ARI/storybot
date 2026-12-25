"""TTSPipeline — sentence to WAV segment persistence."""

import asyncio
import wave
from pathlib import Path

# Fallback sample rate when the synthesizer does not report a valid one.
DEFAULT_SAMPLE_RATE = 22050


class TTSPipeline:
    """Orchestrates sentence → synthesizer → WAV file persistence.

    The synthesizer is duck-typed: any object with ``synthesize(text) -> bytes``
    returning raw mono PCM int16 data. Multi-speaker synthesizers
    may additionally accept ``synthesize(text, speaker_id)`` and expose
    ``pick_speaker() -> int | None`` (see TTSEngine). A synthesizer may also
    expose ``sample_rate -> int``: the WAV segments are written at that rate,
    falling back to :data:`DEFAULT_SAMPLE_RATE` otherwise.
    """

    def __init__(self, synthesizer) -> None:
        self._synth = synthesizer

    def pick_speaker(self) -> int | None:
        """Pick a per-story speaker via the synthesizer, if it supports it."""
        picker = getattr(self._synth, "pick_speaker", None)
        return picker() if callable(picker) else None

    async def synthesize_segment(
        self, text: str, out_dir: Path, index: int, speaker_id: int | None = None
    ) -> dict:
        audio_dir = out_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{index:03d}.wav"
        wav_path = audio_dir / filename

        # Use the voice's sample rate when the synthesizer reports a valid
        # one; doubles and MagicMocks in tests fall back to the default.
        rate = getattr(self._synth, "sample_rate", None)
        if isinstance(rate, bool) or not isinstance(rate, int) or rate <= 0:
            rate = DEFAULT_SAMPLE_RATE

        try:
            # Only forward speaker_id when set so plain synthesize(text)
            # synthesizers keep working.
            if speaker_id is None:
                pcm_bytes = await asyncio.to_thread(self._synth.synthesize, text)
            else:
                pcm_bytes = await asyncio.to_thread(
                    self._synth.synthesize, text, speaker_id
                )
            # Write to temp then rename to avoid partial files
            tmp_path = wav_path.with_suffix(".tmp")
            with wave.open(str(tmp_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(rate)
                wf.writeframes(pcm_bytes)
            tmp_path.rename(wav_path)
        except Exception as exc:
            # Remove tmp file if it exists
            tmp_path = wav_path.with_suffix(".tmp")
            if tmp_path.exists():
                tmp_path.unlink()
            return {"index": index, "text": text, "error": str(exc), "audio": None}

        return {"index": index, "text": text, "audio": f"audio/{filename}"}
