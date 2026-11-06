"""Play PCM audio through an available system output.

play() uses sounddevice when available. Otherwise it renders a WAV for a platform player. PlayingSound.wait() reports
completion and raises errors from the playback thread.
"""

import importlib
import shutil
import subprocess
import sys
import tempfile
import threading
from abc import ABC, abstractmethod
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol

from pysar_core.codec.audio import Audio, SampleArray
from pysar_core.errors import UnsupportedError
from pysar_core.formats.wav import write_wav

PLAYERS = ("afplay", "pw-play", "paplay", "aplay")


class Playable(Protocol):
    sample_rate: int
    channels: int

    def read_now(self, count: int) -> SampleArray: ...

    def read_to_end(self) -> Audio: ...

    def stop(self) -> None: ...


class PlayingSound(ABC):
    def __init__(self) -> None:
        self._finished = threading.Event()
        self._error: Exception | None = None

    @property
    def playing(self) -> bool:
        """Return whether playback has not yet finished."""
        return not self._finished.is_set()

    @abstractmethod
    def stop(self) -> None:
        """Request playback to end before its natural completion."""

    def wait(self, timeout: float | None = None) -> bool:
        """Wait up to timeout seconds and return whether playback finished.

        Raises the playback error if the output thread failed. None waits without a deadline."""
        try:
            finished = self._finished.wait(timeout)
        except KeyboardInterrupt:
            # Stop playback so its non-daemon thread cannot keep an interrupted process alive.
            self.stop()
            raise

        if self._error is not None:
            raise self._error

        return finished


def can_stream() -> bool:
    return _sounddevice() is not None


def play(playback: Playable) -> PlayingSound:
    sounddevice = _sounddevice()
    if sounddevice is not None:
        return _StreamedSound(playback, sounddevice)

    wav = write_wav(playback.read_to_end())
    if sys.platform == "win32":
        return _WindowsSound(wav)

    for player in PLAYERS:
        command = shutil.which(player)
        if command is not None:
            return _PlayerSound(command, wav)

    if sys.platform == "linux":
        raise UnsupportedError(
            "no audio player is available. Install PortAudio with your package manager "
            "(Debian/Ubuntu: sudo apt install libportaudio2)"
        )
    raise UnsupportedError("no audio player is available, check the sounddevice and PortAudio installation")


def _sounddevice() -> ModuleType | None:
    try:
        return importlib.import_module("sounddevice")
    except (ImportError, OSError):
        # Importing sounddevice raises OSError when PortAudio is missing.
        return None


class _StreamedSound(PlayingSound):
    def __init__(self, playback: Playable, sounddevice: ModuleType) -> None:
        super().__init__()
        self._playback = playback
        self._sounddevice = sounddevice
        self._stream = sounddevice.RawOutputStream(
            samplerate=playback.sample_rate,
            channels=playback.channels,
            dtype="int16",
            callback=self._fill,
            finished_callback=self._finished.set,
        )
        try:
            self._stream.start()
        except Exception:
            # Starting can fail after the device has been opened.
            self._stream.close()
            raise

        # PortAudio callbacks cannot close their own stream. This thread also keeps playback alive at process exit.
        threading.Thread(target=self._close_when_finished).start()

    def stop(self) -> None:
        self._playback.stop()

    def _fill(self, output: Any, count: int, time: object, status: object) -> None:
        try:
            data = self._playback.read_now(count).tobytes()
        except Exception as error:
            self._error = error
            raise self._sounddevice.CallbackAbort from error

        output[: len(data)] = data
        if len(data) < len(output):
            output[len(data) :] = bytes(len(output) - len(data))
            raise self._sounddevice.CallbackStop

    def _close_when_finished(self) -> None:
        self._finished.wait()
        self._stream.close()


class _PlayerSound(PlayingSound):
    def __init__(self, command: str, wav: bytes) -> None:
        super().__init__()
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as file:
            file.write(wav)

        self._path = Path(file.name)
        self._command = command
        self._stopped = False
        try:
            self._process = subprocess.Popen([command, file.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self._path.unlink(missing_ok=True)
            raise

        threading.Thread(target=self._clean_up_when_finished).start()

    def stop(self) -> None:
        self._stopped = True
        self._process.terminate()

    def _clean_up_when_finished(self) -> None:
        code = self._process.wait()
        self._path.unlink(missing_ok=True)
        if code != 0 and not self._stopped:
            name = Path(self._command).name
            self._error = OSError(f"audio player {name!r} exited with status {code}")

        self._finished.set()


class _WindowsSound(PlayingSound):
    def __init__(self, wav: bytes) -> None:
        super().__init__()
        threading.Thread(target=self._play, args=(wav,)).start()

    def stop(self) -> None:
        if sys.platform == "win32":
            import winsound

            # winsound stops every sound started by this process.
            winsound.PlaySound(None, 0)

    def _play(self, wav: bytes) -> None:
        if sys.platform == "win32":
            import winsound

            try:
                winsound.PlaySound(wav, winsound.SND_MEMORY)
            except RuntimeError as error:
                self._error = error

        self._finished.set()
