"""Choose loop boundaries that avoid discontinuities in rendered audio.

rotated() compares consecutive loop passes and moves the loop into matching audio. This removes most of the extra pass
needed for notes from the intro to fade out. Inexact loops use the first matching stretch instead of a matching tail.

Without a match, crossfaded() blends the loop end into the audio before its start. Input samples are interleaved stereo.
Loop positions count frames rather than individual channel samples.
"""

import operator
from collections.abc import Callable, Sequence

from pysar_core.codec.audio import SampleArray
from pysar_core.rendering.engine import CHANNELS

AGREEING_SECONDS = 0.02
TOLERANCE = 1


# Leave enough matching audio around the boundary for later resampling filters.
MARGIN = 64

COMPARED = 64


CROSSFADE_SECONDS = 0.02


def rotated(
    renders: Sequence[SampleArray], loop: tuple[int, int], sample_rate: int, *, exact: bool, first: int = 0
) -> tuple[int, int] | None:
    """Move a rendered loop earlier into matching audio or return None.

    Args:
        renders: Interleaved stereo renders that share the same loop boundaries.
        exact: Prefer a matching tail when loop passes repeat exactly. Otherwise use the first matching stretch.
        first: Earliest allowed loop-start frame.
    """
    start, end = loop
    length = end - start
    if length < 2 * MARGIN:
        return None

    previous = start - length

    lowest = max(-MARGIN, first - previous - MARGIN, -previous)
    blocks = list(range(lowest, length, COMPARED))
    agreeing = min(max(round(AGREEING_SECONDS * sample_rate), 2 * MARGIN), length)

    def agree(offset: int) -> bool:
        count = min(COMPARED, length - offset)
        return all(_alike(samples, previous + offset, start + offset, count) for samples in renders)

    if exact:
        found = _alike_to_the_end(blocks, length, agreeing, agree)
        if found is not None:
            return _moved(loop, found)

    found = _first_alike(blocks, length, agreeing, agree)
    return None if found is None else _moved(loop, found)


def _alike_to_the_end(blocks: list[int], length: int, agreeing: int, agree: Callable[[int], bool]) -> int | None:
    since = length
    for offset in reversed(blocks):
        if not agree(offset):
            break

        since = offset

    if length - since < agreeing:
        return None

    return since + MARGIN


def _first_alike(blocks: list[int], length: int, agreeing: int, agree: Callable[[int], bool]) -> int | None:
    since = None
    for offset in blocks:
        if not agree(offset):
            since = None
            continue

        if since is None:
            since = offset

        if min(offset + COMPARED, length) - since >= agreeing:
            return since + MARGIN

    return None


def _alike(samples: SampleArray, first: int, second: int, count: int) -> bool:
    one = samples[first * CHANNELS : (first + count) * CHANNELS]
    other = samples[second * CHANNELS : (second + count) * CHANNELS]
    if one == other:
        return True

    # map keeps sample comparison in C for long renders.
    farthest: int = max(map(abs, map(operator.sub, one, other)))
    return farthest <= TOLERANCE


def _moved(loop: tuple[int, int], offset: int) -> tuple[int, int]:
    start, end = loop
    back = end - start - offset
    return start - back, end - back


def crossfaded(samples: SampleArray, loop: tuple[int, int], sample_rate: int, first: int = 0) -> None:
    """Blend the loop end into the audio before its start in place.

    The fade spans at most 20 ms or half the loop. first bounds the lead-in available before the loop start.
    All positions count stereo frames.
    """
    start, end = loop
    count = min(round(CROSSFADE_SECONDS * sample_rate), (end - start) // 2)
    count = min(count, start - first)
    for index in range(count):
        share = (index + 1) / count
        faded = (end - count + index) * CHANNELS
        lead = (start - count + index) * CHANNELS
        for channel in range(CHANNELS):
            own = samples[faded + channel]
            into = samples[lead + channel]
            samples[faded + channel] = round(own + share * (into - own))
