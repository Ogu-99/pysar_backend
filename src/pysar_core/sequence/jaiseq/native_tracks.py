"""Convert native JaiSeq track state into Python snapshots.

tracks_of() rebuilds the track tree and its active voices from the C core's exported fields.
Generation-specific callbacks add fields that are absent from the common JaiTrack representation.
"""

from collections.abc import Callable, Sequence
from typing import Any

from pysar_core.sequence.jaiseq.tracks import JaiTrack, Mover, track_number
from pysar_core.sequence.voices import Voice, VoiceInfo

# These fields use the same representation in JaiTrack and the native snapshot.
_PLAIN = (
    "is_open",
    "position",
    "depth",
    "wait",
    "waits_for_note",
    "interrupt_table",
    "interrupt_mask",
    "interrupts",
    "interrupted_at",
    "timer_count",
    "timer",
    "timer_interval",
    "imports",
    "exports",
    "movers_moving",
    "transpose",
    "latest_key",
    "bend_sense",
    "gate_rate",
    "skip_samples",
    "bank",
    "program",
    "note_on_priority",
    "release_priority",
    "pan_power",
    "direct_release",
    "vibrato_depth",
    "vibrato_rate",
    "tremolo_depth",
    "tremolo_rate",
    "vibrato_delay",
    "tremolo_delay",
    "adsr",
    "envelope_scales",
    "mix",
    "fir",
    "iir",
    "filter_mode",
    "iir_cutoff",
    "muted",
    "timebase",
    "ticks_per_subframe",
    "tied",
    "gate_release",
    "key_sweep",
    "returns",
    "counts",
    "ports",
    "envelopes",
)
REGISTERS = 14


def _voice(fields: Sequence[Any] | None, track: int) -> Voice | None:
    if fields is None:
        return None

    number, key, has_duration, duration, release, peak, start, end = fields[:8]
    priority, released, started, has_end, ends_at, order = fields[8:]
    info = VoiceInfo(duration if has_duration else None, release, peak, (start, end))
    voice = Voice(number, track, key, -1, info, priority, released, started)
    voice.ends_at = ends_at if has_end else None
    voice.order = order
    return voice


def tracks_of(
    handed: tuple[list[dict[str, Any]], int, int],
    make: Callable[[tuple[int, ...]], JaiTrack] = lambda path: JaiTrack(path),
    more: Callable[[JaiTrack, dict[str, Any]], None] | None = None,
) -> tuple[list[JaiTrack], JaiTrack | None]:
    fields, open_count, root_slot = handed
    made: dict[int, JaiTrack] = {}
    for item in fields:
        path = tuple(item["path"])
        track = make(path)
        for name in _PLAIN:
            value = item[name]
            setattr(track, name, list(value) if isinstance(value, list) else value)

        track.registers.values = list(item["registers"][:REGISTERS])
        track.movers = [Mover(value, target, ticks) for value, target, ticks in item["movers"]]
        number = track_number(path)
        track.slots = [_voice(voice, number) for voice in item["slots"]]
        if more is not None:
            more(track, item)

        made[item["slot"]] = track

    for item in fields:
        track = made[item["slot"]]
        track.parent = made.get(item["parent"])
        track.children = [made.get(child) for child in item["children"]]

    tracks = [made[item["slot"]] for item in fields[:open_count]]
    return tracks, made.get(root_slot)
