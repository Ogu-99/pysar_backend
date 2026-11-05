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

# The players that play a WAV file from the command line
PLAYERS = ("afplay", "pw-play", "paplay", "aplay")


class Playable(Protocol):
    sample_rate: int
    channels: int

    def read_now(self, count: int) -> SampleArray:
        ...

    def read_to_end(self) -> Audio:
        ...

    def stop(self) -> None:
        ...


class PlayingSound(ABC):
    def __init__(self) -> None:
        self._finished = threading.Event()
        self._error: Exception | None = None

    @property
    def playing(self) -> bool:
        """Whether the sound still plays"""
        return not self._finished.is_set()

    @abstractmethod
    def stop(self) -> None:
        """Stop the sound before its end"""

    def wait(self, timeout: float | None = None) -> bool:
        """Wait until the sound is over and return whether it finished"""
        try:
            finished = self._finished.wait(timeout)
        except KeyboardInterrupt:
            # Otherwise the program would wait for the sound before it ends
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

    raise UnsupportedError("Playing sounds needs sounddevice: pip install pysar-core[play].")


def _sounddevice() -> ModuleType | None:
    try:
        return importlib.import_module("sounddevice")
    except (ImportError, OSError):
        # OSError is for a system without the PortAudio library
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
            # A device that another program holds can refuse to start
            # so close the stream regardless
            self._stream.close()
            raise

        # A stream can't close itself from its callbacks. The thread keeps the
        # program running while the sound plays.
        threading.Thread(target=self._close_when_finished).start()

    def stop(self) -> None:
        self._playback.stop()

    def _fill(self, output: Any, count: int, time: object, status: object) -> None:
        try:
            data = self._playback.read_now(count).tobytes()
        except Exception as error:
            self._error = error
            raise self._sounddevice.CallbackAbort from None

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
            self._process = subprocess.Popen(
                [command, file.name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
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
            self._error = OSError(f"{name} couldn't play the sound")

        self._finished.set()


class _WindowsSound(PlayingSound):
    def __init__(self, wav: bytes) -> None:
        super().__init__()
        threading.Thread(target=self._play, args=(wav,)).start()

    def stop(self) -> None:
        if sys.platform == "win32":
            import winsound

            # Stops every sound the process plays through winsound
            winsound.PlaySound(None, 0)

    def _play(self, wav: bytes) -> None:
        if sys.platform == "win32":
            import winsound

            try:
                winsound.PlaySound(wav, winsound.SND_MEMORY)
            except RuntimeError as error:
                self._error = error

        self._finished.set()
