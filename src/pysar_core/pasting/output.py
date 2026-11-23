"""Compare rendered playback before committing an output-fidelity paste.

pasted_alike() tries a native conversion in a nested history edit. If playback differs it rolls back the attempt and
inserts a rendered replacement. renders_alike() compares loudness and audible duration across sample rates.
"""

import math
from array import array

from pysar_core.codec.audio import Audio
from pysar_core.filesystem import StrPath
from pysar_core.model import SoundArchive
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.items import Sound
from pysar_core.pasting.pastings import Pasted, Pasting
from pysar_core.pasting.remaking import remade
from pysar_core.playback.renderers import renderer_for
from pysar_core.rendering import CHANNELS, Rendering

COMPARED_SECONDS = 30.0


DECIBELS_APART = 0.2
WINDOWS_APART = 0.5
WINDOW_SECONDS = 0.01
SECONDS_APART = 0.02
DECIBELS_PER_POWER = 10
DECIBELS_PER_AMPLITUDE = 20


HEARD_DECIBELS = 60
COUNTED_DECIBELS = 40


class _NotAlike(Exception):
    """Roll back a native conversion before retrying with rendered audio."""


def pasted_alike(pasting: Pasting) -> Pasted[Sound]:
    """Paste a native conversion when its render matches or use rendered source audio."""
    before, until = _rendered(pasting.source, pasting.old, pasting.directory)
    try:
        with pasting.target.history.edit("Paste the same output"):
            pasted = remade(pasting, exact=True)
            after, _ = _rendered(pasting.target, pasted.sound, pasting.directory)
            if not renders_alike(before, after, until=until):
                raise _NotAlike

            return pasted
    except _NotAlike:
        return remade(pasting, rendered=True)


def renders_alike(before: Audio, after: Audio, *, until: float | None = None) -> bool:
    """Compare total loudness and loudness windows plus audible duration.

    Args:
        until: Limit in seconds. None compares the audible duration unless either render was cut short.
    """
    first, second = _loudness(before), _loudness(after)
    cut = until is not None or _cut(first) or _cut(second)
    if cut:
        count = min(len(first), len(second))
        if until is not None:
            count = min(count, round(until / WINDOW_SECONDS))

        first, second = first[:count], second[:count]
    else:
        count = max(len(first), len(second))
        first += [0.0] * (count - len(first))
        second += [0.0] * (count - len(second))

    power, power_after = _power(first), _power(second)
    if not power or not power_after:
        return power == power_after

    decibels = DECIBELS_PER_POWER * math.log10(power_after / power)
    ends = 0 if cut else _end(first) - _end(second)
    return (
        abs(decibels) <= DECIBELS_APART
        and abs(ends) * WINDOW_SECONDS <= SECONDS_APART
        and _windows_apart(first, second) <= WINDOWS_APART
    )


def _rendered(archive: SoundArchive, sound: Sound, where: ExternalFiles | StrPath | None) -> tuple[Audio, float | None]:
    renderer = renderer_for(archive, sound, directory=where)
    rendering = Rendering(renderer, loops=1, max_seconds=COMPARED_SECONDS, unhurried=True)
    samples = array("h")
    for piece in rendering:
        samples += piece

    channels = [samples[channel::CHANNELS] for channel in range(CHANNELS)]
    rate = renderer.system.output_rate
    repeated = rendering.repeated
    return Audio(channels, rate), None if repeated is None else repeated[1] / rate


def _loudness(audio: Audio) -> list[float]:
    rate = audio.sample_rate
    windows = math.ceil(audio.sample_count / (rate * WINDOW_SECONDS))
    loudness = []
    for window in range(windows):
        start = round(window * WINDOW_SECONDS * rate)
        end = round((window + 1) * WINDOW_SECONDS * rate)
        each = [math.hypot(*channel[start:end]) for channel in audio.channels]
        count = max((end - start) * audio.channel_count, 1)
        loudness.append(math.hypot(*each) / math.sqrt(count))

    return loudness


def _cut(loudness: list[float]) -> bool:
    return bool(loudness) and _end(loudness) == len(loudness)


def _end(loudness: list[float]) -> int:
    quietest = max(loudness, default=0.0) * _amplitude(-HEARD_DECIBELS)
    heard = [index for index, value in enumerate(loudness) if value > quietest]
    return heard[-1] + 1 if heard else 0


def _windows_apart(first: list[float], second: list[float]) -> float:
    quietest = max(*first, *second) * _amplitude(-COUNTED_DECIBELS)
    apart = [
        DECIBELS_PER_AMPLITUDE * math.log10(max(b, quietest) / max(a, quietest))
        for a, b in zip(first, second, strict=True)
        if max(a, b) > quietest
    ]
    return math.sqrt(_power(apart) / len(apart)) if apart else 0.0


def _amplitude(decibels: float) -> float:
    return float(10 ** (decibels / DECIBELS_PER_AMPLITUDE))


def _power(values: list[float]) -> float:
    return sum(value * value for value in values)
