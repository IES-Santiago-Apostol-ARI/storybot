"""Audio player service for WAV and MP3 playback."""

import asyncio
import tempfile
from pathlib import Path

from app.services.base import HardwareService


class AudioPlayer(HardwareService):
    """Base audio player protocol."""

    @property
    def is_mock(self) -> bool:
        """Return True if this is a mock player."""
        ...

    async def play(self, file_path: Path) -> None:
        """Play audio file.

        Args:
            file_path: Path to audio file (WAV or MP3).
        """
        ...

    async def stop(self) -> None:
        """Stop current playback."""
        ...

    @property
    def is_playing(self) -> bool:
        """Check if audio is currently playing."""
        ...


class RealAudioPlayer(AudioPlayer):
    """Real audio player: paplay (PipeWire-Pulse default sink) plus pydub for MP3.

    Not simpleaudio: it segfaults the whole server on the Jetson, and its ALSA
    default is the onboard APE, not the Bluetooth speaker the kiosk uses.
    """

    def __init__(self) -> None:
        """Initialize real audio player."""
        self._playback_obj: object | None = None
        self._wait_task: asyncio.Task | None = None
        self._playing = False
        self._available = self._check_availability()

    @property
    def is_mock(self) -> bool:
        """Return False - this is real audio player."""
        return False

    def _check_availability(self) -> bool:
        """Check if audio system is available."""
        import shutil

        return shutil.which("paplay") is not None

    async def play(self, file_path: Path, skip_initial_silence: float = 0.0) -> None:
        """Play audio file (WAV or MP3).

        Args:
            file_path: Path to audio file.
            skip_initial_silence: Seconds of silence to skip at the beginning
                (for Bluetooth wakeup compensation). If > 0, a pre-roll of
                silence is prepended to the audio so the Bluetooth speaker
                has time to wake up before the actual content starts.
        """
        if not self._available:
            raise RuntimeError("Audio system not available")

        # Stop any in-flight playback first: otherwise the old stream keeps
        # playing (self._playback_obj gets overwritten) and its wait task races
        # the new one.
        await self.stop()

        file_path = Path(file_path)

        # Convert MP3 to WAV if needed
        if file_path.suffix.lower() == ".mp3":
            file_path = await self._convert_mp3_to_wav(file_path)

        # If skip_initial_silence > 0, prepend silence to compensate for
        # Bluetooth speaker wakeup delay
        if skip_initial_silence > 0:
            file_path = await self._prepend_silence(file_path, skip_initial_silence)

        try:
            self._playback_obj = await asyncio.create_subprocess_exec(
                "paplay",
                str(file_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._playing = True

            # Wait for playback to complete in background. Keep a strong
            # reference so the task cannot be garbage-collected while pending
            # ("Task was destroyed but it is pending").
            self._wait_task = asyncio.create_task(self._wait_for_completion())

        except Exception as e:
            self._playing = False
            raise RuntimeError(f"Failed to play audio: {e}") from e

    async def _convert_mp3_to_wav(self, mp3_path: Path) -> Path:
        """Convert MP3 to WAV using pydub.

        Args:
            mp3_path: Path to MP3 file.

        Returns:
            Path to converted WAV file.
        """
        try:
            from pydub import AudioSegment

            wav_path = mp3_path.with_suffix(".wav")
            audio = AudioSegment.from_mp3(str(mp3_path))
            audio.export(str(wav_path), format="wav")
            return wav_path

        except ImportError as e:
            raise RuntimeError("pydub not installed - required for MP3 playback") from e
        except Exception as e:
            raise RuntimeError(f"Failed to convert MP3: {e}") from e

    async def _prepend_silence(self, wav_path: Path, silence_seconds: float) -> Path:
        """Create a temporary WAV file with silence prepended.

        This compensates for Bluetooth speaker wakeup delay: the speaker
        needs 3-4 seconds to "wake up" before it can play audio properly.

        Args:
            wav_path: Path to the original WAV file.
            silence_seconds: Duration of silence to prepend.

        Returns:
            Path to the new temporary WAV file with prepended silence.
        """
        try:
            import wave
            import struct

            # Read original WAV file
            with wave.open(str(wav_path), "rb") as wf:
                params = wf.getparams()
                frames = wf.readframes(params.nframes)

            # Create silence: 16-bit PCM, same sample rate as original
            silence_frames = int(params.framerate * silence_seconds)
            silence_data = b"\x00" * (silence_frames * params.nchannels * params.sampwidth)

            # Write to temporary file with silence prepended
            tmp_fd, tmp_path = tempfile.mkstemp(suffix=".wav")
            import os
            os.close(tmp_fd)

            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(params.nchannels)
                wf.setsampwidth(params.sampwidth)
                wf.setframerate(params.framerate)
                wf.writeframes(silence_data + frames)

            return Path(tmp_path)

        except Exception as e:
            # If prepending fails, fall back to original file
            print(f"Failed to prepend silence: {e}")
            return wav_path

    async def _wait_for_completion(self) -> None:
        """Wait for playback to complete."""
        # Snapshot the handle: a concurrent stop() sets self._playback_obj to
        # None; stop() kills the process, so wait() returns.
        playback_obj = self._playback_obj
        if playback_obj is not None:
            await playback_obj.wait()
            self._playing = False

    async def stop(self) -> None:
        """Stop current playback."""
        if self._wait_task is not None:
            # Cancel the completion waiter. The CancelledError stays contained
            # in the task; _wait_for_completion already snapshots the handle,
            # so there is no use-after-free.
            self._wait_task.cancel()
            self._wait_task = None
        if self._playback_obj is not None:
            try:
                self._playback_obj.kill()
            except ProcessLookupError:
                pass  # already exited
        self._playing = False
        self._playback_obj = None

    @property
    def is_playing(self) -> bool:
        """Check if audio is currently playing."""
        return self._playing

    async def get_status(self) -> dict:
        """Get audio player status."""
        if not self._available:
            return {
                "name": "audio",
                "is_mock": False,
                "status": "not_connected",
                "error_message": "Audio system not available",
            }

        return {
            "name": "audio",
            "is_mock": self.is_mock,
            "status": "ok",
            "error_message": None,
        }

    async def initialize(self) -> None:
        """Initialize audio player."""
        self._available = self._check_availability()

    async def shutdown(self) -> None:
        """Shutdown audio player."""
        await self.stop()


class MockAudioPlayer(AudioPlayer):
    """Mock audio player for testing without audio hardware."""

    def __init__(self) -> None:
        """Initialize mock audio player."""
        self._playing = False
        self._current_file: Path | None = None
        self._play_token: int = 0
        self._end_task: asyncio.Task | None = None

    @property
    def is_mock(self) -> bool:
        """Return True - this is mock audio player."""
        return True

    async def play(self, file_path: Path) -> None:
        """Simulate playing audio file.

        Args:
            file_path: Path to audio file (for tracking only).
        """
        self._current_file = Path(file_path)
        self._playing = True

        # Bump the generation token so a stale end-task from a previous play()
        # cannot flip _playing off. Keep a strong reference to the task so it
        # is not garbage-collected while pending.
        self._play_token += 1
        token = self._play_token
        self._end_task = asyncio.create_task(self._simulate_playback_end(token))

    async def _simulate_playback_end(self, token: int) -> None:
        """Simulate playback ending."""
        await asyncio.sleep(0.5)  # Simulate short playback
        if token == self._play_token:
            self._playing = False

    async def stop(self) -> None:
        """Stop simulated playback."""
        # Invalidate any pending end-task so it cannot flip _playing off later.
        self._play_token += 1
        self._playing = False
        self._current_file = None

    @property
    def is_playing(self) -> bool:
        """Check if audio is 'playing'."""
        return self._playing

    async def get_status(self) -> dict:
        """Get mock audio player status."""
        return {
            "name": "audio",
            "is_mock": self.is_mock,
            "status": "ok",
            "error_message": None,
        }

    async def initialize(self) -> None:
        """Initialize mock audio player."""
        self._playing = False

    async def shutdown(self) -> None:
        """Shutdown mock audio player."""
        await self.stop()


def create_audio_player() -> AudioPlayer:
    """Create appropriate audio player based on hardware availability.

    Returns:
        RealAudioPlayer if audio system available, else MockAudioPlayer.
    """
    # Try real first
    real_player = RealAudioPlayer()
    if real_player._available:
        return real_player
    return MockAudioPlayer()
