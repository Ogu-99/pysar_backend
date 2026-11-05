"""Read loop boundaries encoded in MIDI events.

loop_of() accepts events in tick order. Both sequence importers use the same marker and controller conventions.
"""

from pysar_core.convert.midi.constants import CC_RPG_MAKER_LOOP, LOOP_END_MARKERS, LOOP_START_MARKERS
from pysar_core.formats import smf
from pysar_core.formats.smf import Event


def loop_of(events: list[Event]) -> tuple[int | None, int | None]:
    """Find a loop from marker events or RPG Maker controller 111.

    A start without an end marker loops to the last event. Missing or empty loops return (None, None).
    """
    start = end = None
    for event in events:
        is_controller = event.is_channel_message and event.kind == smf.CONTROL_CHANGE
        if event.meta_type == smf.META_MARKER:
            text = event.body.decode("latin-1").strip().lower()
            if text in LOOP_START_MARKERS and start is None:
                start = event.tick
            elif text in LOOP_END_MARKERS and start is not None and end is None:
                end = event.tick
        elif is_controller and event.data[1] == CC_RPG_MAKER_LOOP and start is None:
            start = event.tick

    if start is not None and end is None:
        end = max(event.tick for event in events)

    if start is not None and end is not None and end <= start:
        return None, None

    return start, end
